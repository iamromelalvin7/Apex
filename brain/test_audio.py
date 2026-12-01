"""Tests for choosing a microphone.

Nothing here opens a real device, so these pass on a headless box and on a machine whose
only microphone is already busy. `sounddevice` is replaced wholesale, because the thing
under test is the *choosing* - which devices get tried, in what order, and which answers
are believed - and none of that needs a sound card.

The case that drove this: on Windows, MME, DirectSound and WASAPI all run through the
audio engine, so one denied microphone permission takes the default down while the
hardware is fine and WDM-KS still works. `test_he_falls_through_a_whole_dead_host_api`
is that machine, written down.
"""

import asyncio
import os
import sys
import types

os.environ["BOOGEYMAN_VOICE"] = "0"

import numpy as np  # noqa: E402
import pytest  # noqa: E402

import audio  # noqa: E402

MME, KS = 0, 1
APIS = ("MME", "Windows WDM-KS")


def dev(name: str, api: int = MME, rate: int = 16000, ins: int = 1) -> dict:
    return {
        "name": name,
        "hostapi": api,
        "default_samplerate": float(rate),
        "max_input_channels": ins,
        "max_output_channels": 0,
    }


class FakeStream:
    """Delivers one block of however many frames it was told to, then nothing."""

    def __init__(self, device, frames, callback):
        self.device, self.frames, self.callback = device, frames, callback
        self.stopped = self.closed = False

    def start(self):
        if self.frames:
            self.callback(np.zeros((self.frames, 1), dtype=np.int16), self.frames, None, None)

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


class FakeSD(types.ModuleType):
    """Just enough of sounddevice. `delivers` maps a device to the frames it hands back;
    anything absent opens and stays silent, and anything in `refuses` won't open at all."""

    def __init__(self, devices, delivers=None, refuses=(), apis=APIS):
        super().__init__("sounddevice")
        self.devices, self.apis = devices, apis
        self.delivers, self.refuses = delivers or {}, set(refuses)
        self.opened: list = []

    def query_hostapis(self):
        return [{"name": n} for n in self.apis]

    def query_devices(self, index=None):
        return self.devices if index is None else self.devices[index]

    def InputStream(self, *, samplerate, channels, dtype, blocksize, device, callback):
        assert samplerate == audio.MIC_RATE and channels == 1 and dtype == "int16"
        self.opened.append(device)
        if device in self.refuses:
            raise RuntimeError(f"cannot open {device}")
        return FakeStream(device, self.delivers.get(device, 0), callback)


@pytest.fixture
def sd(monkeypatch):
    """Install a fake sounddevice and make the silence probe cheap."""
    monkeypatch.setattr(audio, "PROBE_MS", 20)

    def install(devices, **kw):
        fake = FakeSD(devices, **kw)
        monkeypatch.setitem(sys.modules, "sounddevice", fake)
        return fake

    return install


# ── listing ──────────────────────────────────────────────────────────────────


def test_only_devices_that_can_record_are_listed(sd):
    sd([dev("Mic"), dev("Speakers", ins=0), dev("Headset")])
    assert [d["name"] for d in audio.inputs()] == ["Mic", "Headset"]


def test_each_device_carries_the_host_api_that_owns_it(sd):
    sd([dev("Mic", api=MME), dev("Mic", api=KS)])
    assert [d["api"] for d in audio.inputs()] == ["MME", "Windows WDM-KS"]


def test_devices_already_at_our_rate_are_tried_first(sd):
    sd([dev("Fourty-Four", rate=44100), dev("Sixteen", rate=16000)])
    assert [d["name"] for d in audio.inputs()] == ["Sixteen", "Fourty-Four"]


def test_a_loopback_is_the_very_last_resort(sd):
    # Recording the speakers would feed his own voice back as the next question.
    sd([dev("Stereo Mix"), dev("What U Hear"), dev("Mic", rate=44100)])
    assert [d["name"] for d in audio.inputs()][-2:] == ["Stereo Mix", "What U Hear"]


def test_a_loopback_loses_even_when_it_has_the_better_rate(sd):
    sd([dev("Stereo Mix", rate=16000), dev("Mic", rate=44100)])
    assert audio.inputs()[0]["name"] == "Mic"


def test_ties_keep_the_order_the_system_gave_them(sd):
    sd([dev("First"), dev("Second"), dev("Third")])
    assert [d["index"] for d in audio.inputs()] == [0, 1, 2]


# ── believing a device ───────────────────────────────────────────────────────


def test_a_device_that_hands_back_samples_is_believed(sd):
    sd([dev("Mic")], delivers={0: 480})
    assert audio.hears(0) is True


def test_a_device_that_will_not_open_is_not(sd):
    sd([dev("Mic")], refuses=[0])
    assert audio.hears(0) is False


def test_opening_is_not_proof(sd):
    # A stale endpoint accepts the stream and then says nothing for ever, which looks
    # exactly like a quiet room. This is the whole reason the probe waits for samples.
    sd([dev("Mic")])
    assert audio.hears(0) is False


def test_the_probe_always_closes_what_it_opened(sd):
    fake = sd([dev("Mic")], delivers={0: 480})
    streams = []
    real = fake.InputStream

    def spy(**kw):
        s = real(**kw)
        streams.append(s)
        return s

    fake.InputStream = spy
    audio.hears(0)
    assert streams and all(s.stopped and s.closed for s in streams)


# ── choosing ─────────────────────────────────────────────────────────────────


def test_a_working_default_is_left_well_alone(sd):
    fake = sd([dev("Mic")], delivers={None: 480})
    assert audio.find_input() is None
    assert fake.opened == [None], "it should not go shopping when the default works"


def test_a_dead_default_sends_him_looking(sd):
    fake = sd([dev("Mic")], delivers={0: 480}, refuses=[None])
    assert audio.find_input() == 0
    assert fake.opened == [None, 0]


def test_he_skips_a_device_that_opens_but_says_nothing(sd):
    sd([dev("Silent"), dev("Real")], delivers={1: 480}, refuses=[None])
    assert audio.find_input() == 1


def test_he_falls_through_a_whole_dead_host_api(sd):
    # The real machine: every audio-engine path refused, WDM-KS underneath still fine.
    fake = sd(
        [
            dev("Microphone Array", api=MME, rate=44100),
            dev("Microphone Array", api=MME, rate=44100),
            dev("Microphone Array 2", api=KS),
            dev("Microphone Array 3", api=KS),
        ],
        delivers={3: 480},
        refuses=[None, 0, 1],
    )
    assert audio.find_input() == 3
    # The two 16 kHz WDM-KS pins are tried before the 44.1 kHz engine ones, and he stops
    # the moment one of them speaks up - the dead MME pair is never even reached.
    assert fake.opened == [None, 2, 3]


def test_nothing_works_so_the_caller_gets_the_real_error(sd):
    # Returning None hands the open back to PortAudio, whose complaint is the useful one.
    sd([dev("Mic")], refuses=[None, 0])
    assert audio.find_input() is None


def test_a_loopback_is_only_chosen_when_it_is_all_there_is(sd):
    sd([dev("Stereo Mix"), dev("Mic")], delivers={0: 480, 1: 480}, refuses=[None])
    assert audio.find_input() == 1


# ── the mic itself ───────────────────────────────────────────────────────────


def made(device):
    """Build a Mic the way the brain does - inside a running loop."""

    async def go():
        return audio.Mic(device)

    return asyncio.run(go())


def test_an_explicit_choice_is_obeyed_without_shopping(sd):
    # BOOGEYMAN_MIC is an instruction. Quietly substituting another device would hide a
    # typo behind a microphone the boss never asked for.
    fake = sd([dev("Mic"), dev("Other")], delivers={0: 480, 1: 480})
    mic = made(1)
    assert mic.device == 1 and mic.name == "Other"
    assert fake.opened == [1], "no probing when told which one to use"


def test_with_no_choice_he_works_it_out(sd):
    sd([dev("Dead"), dev("Good")], delivers={1: 480}, refuses=[None, 0])
    mic = made(None)
    assert mic.device == 1 and mic.name == "Good"


def test_a_named_device_that_cannot_open_is_reported_not_replaced(sd):
    sd([dev("Mic")], delivers={0: 480}, refuses=["Typo"])
    with pytest.raises(RuntimeError):
        made("Typo")
