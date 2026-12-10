"""Tests for the free voice stack: how text is cut up, and the live speak-while-thinking path."""

import asyncio
import os

os.environ["APEX_VOICE"] = "0"

import pytest  # noqa: E402
from pathlib import Path  # noqa: E402

import freevoice as fv  # noqa: E402


# ── cutting a finished reply into pieces ──
def test_short_reply_is_one_piece():
    assert fv.chunks("I'm here, boss.") == ["I'm here, boss."]


def test_opening_piece_is_cut_short():
    """The first piece is the only wait he can't hide, so it must not be the whole paragraph."""
    long_first = "Right, I'm checking the thing for you now, give me a moment and I will tell you what is going on."
    out = fv.chunks(long_first + " Second sentence here.")
    assert len(out[0]) <= fv.FIRST_MAX
    assert out[0].endswith(",") or out[0].endswith(".")


def test_later_pieces_are_glued_up():
    out = fv.chunks("One. Two. Three. Four. Five. Six. Seven. Eight. Nine. Ten.")
    assert len(out) <= 3, f"too many requests: {out}"


def test_nothing_is_lost_when_cutting():
    for text in (
        "I'm here, boss.",
        "Well, how are you? All good. No problem at all, let me check it for you now.",
        "A single very long clause with no punctuation anywhere in it that just keeps going on",
    ):
        assert "".join(fv.chunks(text)).replace(" ", "") == text.replace(" ", "")


def test_chunks_of_nothing():
    assert fv.chunks("") == []
    assert fv.chunks("   \n  ") == []


# ── cutting a reply that is still arriving ──
def test_opening_clause_is_released_as_soon_as_it_is_complete():
    """A finished sentence goes off to be spoken without waiting for the rest of the answer."""
    p, rest = fv.next_piece("I'm fine, thanks. How are you?", first=True, done=False)
    assert p == "I'm fine, thanks."
    assert rest.strip() == "How are you?"


def test_a_long_opening_is_cut_at_a_comma_rather_than_waited_out():
    buf = "Right, I'm checking the thing for you now, and I will tell you what is going on"
    p, rest = fv.next_piece(buf, first=True, done=False)
    assert p == "Right, I'm checking the thing for you now,"
    assert rest.strip().startswith("and I will tell")


def test_a_stub_is_not_released_on_its_own():
    """"Well," alone would be a silly thing to say and then pause."""
    p, _ = fv.next_piece("Well,", first=True, done=False)
    assert p == ""


def test_incomplete_text_waits_for_more():
    p, rest = fv.next_piece("I'm fine and", first=True, done=False)
    assert p == ""
    assert rest == "I'm fine and"


def test_finished_text_is_released_whatever_it_looks_like():
    p, rest = fv.next_piece("Well", first=True, done=True)
    assert p == "Well"
    assert rest == ""


def test_a_long_opening_with_no_comma_is_cut_at_a_word():
    buf = "The quick brown fox jumped over the lazy dog and kept running to the river bank"
    p, rest = fv.next_piece(buf, first=True, done=False)
    assert 0 < len(p) <= fv.FIRST_MAX
    assert not p.endswith(" ")
    assert (p + " " + rest).split() == buf.split(), "no words lost"


def test_later_pieces_hold_out_for_a_sentence_end():
    short = "One. Two. Three."
    p, rest = fv.next_piece(short, first=False, done=False)
    assert p == "", "shouldn't bother synthesizing 16 characters while more is coming"
    p, rest = fv.next_piece(short, first=False, done=True)
    assert p == short


def test_a_rambling_piece_is_cut_rather_than_growing_forever():
    buf = "and then, " * 40  # 400 characters, not one full stop
    p, rest = fv.next_piece(buf, first=False, done=False)
    assert p, "a reply with no full stop must still get spoken"
    assert len(p) >= fv.MIN_CHUNK - 2  # the cut lands on MIN_CHUNK, then trailing space is stripped


# ── speaking while the brain is still writing ──
class FakeTTS:
    """Records what it was asked to say, and how much of the text existed at that moment."""

    def __init__(self, delay=0.0):
        self.delay = delay
        self.asked: list[str] = []

    async def piece(self, text: str) -> bytes:
        self.asked.append(text)
        if self.delay:
            await asyncio.sleep(self.delay)
        return b"\x00\x01" * len(text)  # stand-in PCM, length proportional to the text


async def written(parts, gap=0.0):
    for p in parts:
        if gap:
            await asyncio.sleep(gap)
        yield p


def test_speak_live_says_everything_exactly_once():
    tts = FakeTTS()
    parts = ["I'm fine, thanks. ", "How are you? ", "Everything's good."]

    async def go():
        return [c async for c in fv.speak_live(tts.piece, written(parts, gap=0.01))]

    chunks = asyncio.run(go())
    assert chunks, "nothing was spoken"
    assert "".join(tts.asked).replace(" ", "") == "".join(parts).replace(" ", "")


def test_speak_live_starts_before_the_text_is_finished():
    """The whole point: the first request goes out while the brain is still writing."""
    tts = FakeTTS()
    seen_at_first_request: list[int] = []
    sent = []

    async def slow():
        for p in ["I'm fine, thanks. ", "How are you? ", "Still typing. ", "And more. "]:
            await asyncio.sleep(0.02)
            sent.append(p)
            yield p

    async def go():
        async for _ in fv.speak_live(tts.piece, slow()):
            if not seen_at_first_request:
                seen_at_first_request.append(len(sent))

    asyncio.run(go())
    assert seen_at_first_request[0] < 4, (
        f"waited for {seen_at_first_request[0]}/4 of the reply before speaking: no overlap"
    )


def test_speak_live_handles_a_single_short_reply():
    tts = FakeTTS()

    async def go():
        return [c async for c in fv.speak_live(tts.piece, written(["Noted, boss."]))]

    assert asyncio.run(go())
    assert tts.asked == ["Noted, boss."]


def test_speak_live_survives_an_empty_reply():
    tts = FakeTTS()

    async def go():
        return [c async for c in fv.speak_live(tts.piece, written(["", "  "]))]

    assert asyncio.run(go()) == []
    assert tts.asked == []


def test_speak_live_cancels_synthesis_on_barge_in():
    """If he's cut off mid-reply, nothing should be left synthesizing in the background."""
    tts = FakeTTS(delay=0.05)
    parts = ["One sentence here, with a comma. ", "Two. ", "Three. ", "Four. ", "Five. "]

    async def go():
        agen = fv.speak_live(tts.piece, written(parts))
        async for _ in agen:
            break  # barge-in: stop listening immediately
        await agen.aclose()
        await asyncio.sleep(0.15)  # long enough for anything stray to finish
        return len(tts.asked)

    asked = asyncio.run(go())
    assert asked <= fv.LOOKAHEAD, f"{asked} requests kept running after he was interrupted"


# ── decoding ──
def test_decode_wav_resamples_to_the_speaker_rate():
    import io
    import wave

    import numpy as np

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:  # 16 kHz stereo, neither of which the Speaker wants
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes((np.zeros(16000 * 2, dtype=np.int16)).tobytes())
    pcm = fv.decode_wav(buf.getvalue())
    secs = len(pcm) / 2 / fv.TTS_RATE
    assert 0.95 < secs < 1.05, f"a second of audio came back as {secs:.2f}s"


@pytest.mark.parametrize(
    "err,permanent",
    [
        ("quota_exceeded: 0 credits remaining", True),
        ("missing_permissions", True),
        ("HTTP 401 Unauthorized", True),
        ("ReadTimeout", False),
        ("temporarily unavailable", False),
    ],
)
def test_is_permanent(err, permanent):
    assert fv.is_permanent(Exception(err)) is permanent


# ── streaming a piece as it arrives ──────────────────────────────────────────


class StreamingTTS(FakeTTS):
    """Hands the same PCM back in instalments instead of one lump."""

    async def piece_live(self, text: str):
        self.asked.append(text)
        pcm = b"\x00\x01" * len(text)
        for i in range(0, len(pcm), 8):
            if self.delay:
                await asyncio.sleep(self.delay)
            yield pcm[i : i + 8]


def test_one_shot_dresses_a_whole_file_voice_up_as_a_stream():
    tts = FakeTTS()

    async def go():
        return [c async for c in fv.one_shot(tts.piece)("hello")]

    assert asyncio.run(go()) == [b"\x00\x01" * 5]


def test_an_empty_piece_yields_nothing_at_all():
    async def nothing(_text):
        return b""

    async def go():
        return [c async for c in fv.one_shot(nothing)("hello")]

    assert asyncio.run(go()) == []


def test_streaming_says_exactly_what_the_whole_file_path_says():
    # The point of the whole exercise: sooner, not different. A reply that streams must be
    # byte-for-byte what he would have said waiting for the complete file.
    parts = ["I'm fine, thanks. ", "How are you? ", "Everything's good."]

    async def go(live):
        tts = StreamingTTS()
        out = b"".join(
            [c async for c in fv.speak_live(tts.piece, written(parts, gap=0.01), live=live and tts.piece_live)]
        )
        return out, tts.asked

    whole, asked_whole = asyncio.run(go(False))
    streamed, asked_live = asyncio.run(go(True))
    assert streamed == whole
    assert asked_live == asked_whole, "the text should be cut into the same pieces either way"


def test_streaming_delivers_in_instalments():
    tts = StreamingTTS()

    async def go():
        return [c async for c in fv.speak_live(tts.piece, written(["Noted, boss."]), live=tts.piece_live)]

    out = asyncio.run(go())
    assert len(out) > 1, "a streamed piece should arrive in more than one go"
    assert b"".join(out) == b"\x00\x01" * len("Noted, boss.")


def test_a_synthesis_failure_is_raised_not_swallowed():
    # _speak turns this into "text-to-speech failed" on screen. Dropping it would leave him
    # silently mouthing nothing with no clue why.
    async def broken(_text):
        raise RuntimeError("edge fell over")
        yield b""  # pragma: no cover - makes this an async generator

    async def go():
        f = fv.InFlight(broken, "hello")
        return [c async for c in f.audio()]

    with pytest.raises(RuntimeError, match="edge fell over"):
        asyncio.run(go())


def test_streaming_is_cancelled_on_barge_in():
    tts = StreamingTTS(delay=0.02)

    async def go():
        agen = fv.speak_live(tts.piece, written(["One. ", "Two. ", "Three."]), live=tts.piece_live)
        async for _ in agen:
            break  # he gets cut off after the first instalment
        await agen.aclose()
        # Cancellation is not instant; give it room rather than racing a fixed sleep.
        for _ in range(100):
            left = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
            if not left:
                return []
            await asyncio.sleep(0.01)
        return left

    assert asyncio.run(go()) == [], "barge-in must not leave synthesis running in the background"


def test_a_growing_buffer_emits_each_sample_exactly_once():
    """The decode-and-diff trick: re-decoding the buffer must never repeat or drop audio."""
    import sys
    import types

    data = bytes(range(60))

    class Communicate:
        def __init__(self, text, voice, **kw):
            pass

        async def stream(self):
            for i in range(0, len(data), 7):  # ragged chunks, as Edge actually sends them
                yield {"type": "audio", "data": data[i : i + 7]}

    fake = types.ModuleType("edge_tts")
    fake.Communicate = Communicate
    old_mod, old_dec, old_min = sys.modules.get("edge_tts"), fv.decode_mp3, fv.STREAM_MIN
    sys.modules["edge_tts"] = fake
    fv.decode_mp3 = bytes  # identity: a truncated decode is a prefix of the whole one
    fv.STREAM_MIN = 16
    try:

        async def go():
            return [c async for c in fv.EdgeTTS()._stream_once("whatever")]

        out = asyncio.run(go())
    finally:
        fv.decode_mp3, fv.STREAM_MIN = old_dec, old_min
        if old_mod is None:
            del sys.modules["edge_tts"]
        else:
            sys.modules["edge_tts"] = old_mod
    assert b"".join(out) == data, "every byte exactly once, in order"
    assert len(out) > 1, "it should have emitted before the stream finished"


# ── the local voice ──────────────────────────────────────────────────────────


def fake_piper(monkeypatch, rate=22050, fail=False):
    """Stand in for the piper package: no model file, no onnxruntime, no 60 MB download."""
    import sys
    import types

    seen = {"scale": None, "text": None, "loads": 0}

    class SynthesisConfig:
        def __init__(self, length_scale=1.0):
            self.length_scale = length_scale

    class Voice:
        config = types.SimpleNamespace(sample_rate=rate)

        def synthesize(self, text, syn_config=None):
            seen["scale"], seen["text"] = syn_config.length_scale, text
            yield types.SimpleNamespace(audio_int16_bytes=b"\x01\x00" * (rate // 10))  # 100 ms

    class PiperVoice:
        @staticmethod
        def load(_path):
            seen["loads"] += 1
            if fail:
                raise RuntimeError("that model isn't there")
            return Voice()

    mod = types.ModuleType("piper")
    mod.PiperVoice, mod.SynthesisConfig = PiperVoice, SynthesisConfig
    monkeypatch.setitem(sys.modules, "piper", mod)
    return seen


def test_the_voices_folder_can_be_moved(monkeypatch, tmp_path):
    monkeypatch.setenv("APEX_VOICES", str(tmp_path / "elsewhere"))
    assert fv.voices_dir() == tmp_path / "elsewhere"


def test_half_a_download_is_not_a_voice(monkeypatch, tmp_path):
    # The real failure: an interrupted download leaves the .onnx with no .json beside it, and
    # loading dies on the missing config rather than reporting a missing voice.
    monkeypatch.setenv("APEX_VOICES", str(tmp_path))
    (tmp_path / "en_GB-alan-medium.onnx").write_bytes(b"not really a model")
    assert fv.piper_model("en_GB-alan-medium") is None
    (tmp_path / "en_GB-alan-medium.onnx.json").write_text("{}")
    assert fv.piper_model("en_GB-alan-medium") == tmp_path / "en_GB-alan-medium.onnx"


def test_a_missing_voice_is_not_a_voice(monkeypatch, tmp_path):
    monkeypatch.setenv("APEX_VOICES", str(tmp_path))
    assert fv.piper_model("en_US-nobody-medium") is None


def test_the_local_voice_says_which_one_it_is():
    assert fv.PiperTTS(Path("/voices/en_GB-alan-medium.onnx")).label == "piper:en_GB-alan-medium"


def test_the_local_voice_resamples_to_the_speaker_rate(monkeypatch):
    fake_piper(monkeypatch, rate=22050)
    tts = fv.PiperTTS(Path("x.onnx"))
    pcm = asyncio.run(tts.piece("hello"))
    # 100 ms is 100 ms whatever the model's own rate: the Speaker is open at TTS_RATE only.
    assert len(pcm) // 2 == pytest.approx(fv.TTS_RATE // 10, abs=2)


def test_nothing_to_say_loads_nothing(monkeypatch):
    seen = fake_piper(monkeypatch)
    tts = fv.PiperTTS(Path("x.onnx"))
    assert asyncio.run(tts.piece("   ")) == b""
    assert seen["loads"] == 0, "an empty piece should not drag a model off disk"


def test_the_model_is_loaded_once_and_kept(monkeypatch):
    seen = fake_piper(monkeypatch)
    tts = fv.PiperTTS(Path("x.onnx"))
    for _ in range(3):
        asyncio.run(tts.piece("hello"))
    assert seen["loads"] == 1


def test_warming_loads_the_model_up_front(monkeypatch):
    seen = fake_piper(monkeypatch)
    tts = fv.PiperTTS(Path("x.onnx"))
    asyncio.run(tts.warm())
    assert seen["loads"] == 1


def test_devil_mode_slows_him_down(monkeypatch):
    seen = fake_piper(monkeypatch)
    tts = fv.PiperTTS(Path("x.onnx"), length_scale=0.65)
    asyncio.run(tts.piece("hello"))
    plain = seen["scale"]
    tts.devil = True
    asyncio.run(tts.piece("hello"))
    assert seen["scale"] > plain, "devil mode should read slower, not faster"
    assert seen["scale"] == pytest.approx(0.65 * fv.PIPER_DEVIL)


def test_a_voice_that_will_not_load_reports_itself_unusable(monkeypatch):
    fake_piper(monkeypatch, fail=True)
    tts = fv.PiperTTS(Path("missing.onnx"))
    assert asyncio.run(tts.available()) is False
    asyncio.run(tts.warm())  # must not raise: a dead voice falls back, it doesn't crash boot


def test_a_voice_that_loads_reports_itself_usable(monkeypatch):
    fake_piper(monkeypatch)
    assert asyncio.run(fv.PiperTTS(Path("x.onnx")).available()) is True


def test_resampling_leaves_a_matching_rate_alone():
    import numpy as np

    pcm = np.arange(100, dtype=np.int16)
    assert fv.resample(pcm, fv.TTS_RATE) is pcm
    assert fv.resample(np.array([], dtype=np.int16), 22050).size == 0


# ── Groq ears: the turbo overflow and the English pin ──
def _stt_with(replies):
    """A GroqSTT whose HTTP answers come from `replies` (model -> status), recording each call."""
    import httpx

    seen = []

    def handle(req):
        body = req.content.decode("latin-1")
        model = "whisper-large-v3-turbo" if "whisper-large-v3-turbo" in body else "whisper-large-v3"
        seen.append((model, 'name="language"' in body))
        status = replies.get(model, 200)
        if status == 429:
            return httpx.Response(429, headers={"retry-after": "30"}, json={"error": "limited"})
        return httpx.Response(200, json={"text": f"heard on {model}"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    return fv.GroqSTT("k", http=http), seen


def test_ears_pin_english_and_use_large_v3_first():
    stt, seen = _stt_with({})
    assert asyncio.run(stt.transcribe(b"wav")) == "heard on whisper-large-v3"
    assert seen == [("whisper-large-v3", True)]


def test_a_rate_limited_clip_is_heard_on_turbo_instead_of_lost():
    stt, seen = _stt_with({"whisper-large-v3": 429})
    assert asyncio.run(stt.transcribe(b"wav")) == "heard on whisper-large-v3-turbo"
    # and while large-v3 rests, the next clip goes straight to turbo
    assert asyncio.run(stt.transcribe(b"wav")) == "heard on whisper-large-v3-turbo"
    assert [m for m, _ in seen] == ["whisper-large-v3", "whisper-large-v3-turbo", "whisper-large-v3-turbo"]


def test_both_ears_limited_still_raises():
    import httpx

    stt, _ = _stt_with({"whisper-large-v3": 429, "whisper-large-v3-turbo": 429})
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(stt.transcribe(b"wav"))
