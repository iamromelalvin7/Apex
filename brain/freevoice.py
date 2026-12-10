"""The free voice stack: ears and a voice that cost nothing and need no extra key.

  Ears  GroqSTT   - Whisper large v3 on Groq, using the GROQ_API_KEY he already has.
  Voice KokoroTTS - Kokoro-82M, running on this machine. No network, no key: the default.
        PiperTTS  - Piper, also local. Lighter and plainer than Kokoro.
        EdgeTTS   - Microsoft Edge's neural voices. No key at all, 300+ voices. The online standby.
        GroqTTS  - Orpheus (open source, Apache-2.0) on Groq. Quicker off the mark than Edge,
                   but the model's terms must be accepted once at console.groq.com first.

All of them match the ElevenLabs interface (`transcribe(wav) -> str`,
`speak(text) -> AsyncIterator[bytes]`), so VoiceLoop can't tell the difference.

Latency here is measured, not guessed. Edge charges about 1.6 s per *request* almost regardless
of how much text is in it (1.15 s for 17 characters, 1.69 s for 104), and that cost is Microsoft
synthesizing, not a connection being set up - pooling a keep-alive connection across turns came
out slower than reconnecting, so it isn't done. What the fixed-cost-per-request shape does mean
is that the opening piece should be small and later pieces large: see split_first and chunks.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import threading
import time
import wave
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from reply import CONNECT_RETRIES, CONNECT_TIMEOUT, GROQ_URL, KEEPALIVE_S

log = logging.getLogger("brain.freevoice")

TTS_RATE = 24000  # what Edge gives us, and what the Speaker is opened at
# "turbo" is the smaller, supposedly quicker Whisper, and it is neither here: interleaved
# against plain large-v3 on the same 3 s clip, turbo ran 1269 ms median against 1052 ms, and
# its tail was far worse (1983 ms against 1105 ms). On a hosted model the round trip and the
# queue dominate, so the smaller model wins nothing and loses accuracy. Measured, not assumed.
GROQ_STT_MODEL = os.environ.get("GROQ_STT_MODEL", "whisper-large-v3")
# ...but turbo has its own rate limit (20 requests a minute each, on the free tier), so it is
# the overflow: when large-v3 answers 429, the clip goes to turbo instead of being lost.
GROQ_STT_OVERFLOW = os.environ.get("GROQ_STT_OVERFLOW", "whisper-large-v3-turbo")
# Pinned to English: left to guess, Whisper turned TV chatter into Italian, Ukrainian, Chinese
# and Urdu. Set GROQ_STT_LANGUAGE= (empty) to let it detect the language again.
STT_LANGUAGE = os.environ.get("GROQ_STT_LANGUAGE", "en").strip()
# Whisper leans hard on context. Seeding it with his name and the words this boss actually
# uses is what keeps "Apex" from coming back as "a pecks" - fixes most of that for free.
STT_PROMPT = os.environ.get(
    "GROQ_STT_PROMPT",
    # His name only. A list of command words here gets echoed back on noise: background
    # chatter once came back as "Apex, boss, sir, deep mode" and switched deep mode on.
    "Hey Apex.",
)

# Override with EDGE_VOICE; `edge-tts --list-voices` shows all 300-odd.
DEFAULT_VOICE = os.environ.get("EDGE_VOICE", "en-US-BrianMultilingualNeural")
DEVIL_VOICE = os.environ.get("EDGE_DEVIL_VOICE") or DEFAULT_VOICE
# A voice's reading pace is its own, and the spread is wide: measured over one reply at
# +0%, the English male voices run from 17.4 chars/sec (Brian and Andrew Multilingual,
# the newest generation) down to 12.0 (Prabhat). Steffan sat at 14.9, eleventh of 23.
# That spread is worth more than the rate knob, because a slow voice cranked far enough
# to keep up starts to sound artificial: Steffan needed +53% to reach the pace Brian
# Multilingual reaches at +30%. Pick a quick reader first, then push it gently.
# Re-measure if you change EDGE_VOICE - this number belongs to the voice, not to him.
DEFAULT_RATE = os.environ.get("EDGE_RATE", "+40%")
# A single Edge request occasionally hangs far past its usual 1.6 s. Give up and ask again.
EDGE_TIMEOUT = float(os.environ.get("EDGE_TIMEOUT", "6"))
# New MP3 bytes to collect before decoding again while streaming a piece. Each pass decodes
# the buffer from the start, so decoding on every 700-byte chunk is all cost and no benefit.
STREAM_MIN = int(os.environ.get("EDGE_STREAM_MIN", "2048"))
EDGE_TRIES = int(os.environ.get("EDGE_TRIES", "3"))
# Devil mode: slower and pitched down, relative to the livelier default above.
DEVIL_RATE = os.environ.get("EDGE_DEVIL_RATE", "+4%")
DEVIL_PITCH = os.environ.get("EDGE_DEVIL_PITCH", "-25Hz")

# Orpheus on Groq. The hosted voices are NOT the open-source model card's list
# (tara/leo/zac/...): Groq serves autumn, diana, hannah, austin, daniel and troy. Asking for
# one of the others is a 400, which is how this was found.
GROQ_TTS_MODEL = os.environ.get("GROQ_TTS_MODEL", "canopylabs/orpheus-v1-english")

# Piper: the local voice. See PiperTTS for why 0.65 and why alan rather than a -high model.
PIPER_VOICE = os.environ.get("PIPER_VOICE", "en_GB-alan-medium")
# Piper comes out at about 0.18 rms against Edge's 0.086 on the same line: twice as loud, which
# is twice the echo the barge-in watcher has to tell apart from the boss. Halved to match Edge.
PIPER_GAIN = float(os.environ.get("PIPER_GAIN", "0.5"))
PIPER_LENGTH = float(os.environ.get("PIPER_LENGTH", "0.65"))
PIPER_DEVIL = float(os.environ.get("PIPER_DEVIL_LENGTH", "1.15"))  # devil mode: slower, heavier
GROQ_TTS_VOICE = os.environ.get("GROQ_TTS_VOICE", "austin")
GROQ_TTS_DEVIL_VOICE = os.environ.get("GROQ_TTS_DEVIL_VOICE", "daniel")

FIRST_SENTENCE_MIN = 8  # a finished sentence is worth saying at almost any length
FIRST_MIN = 25  # a mid-sentence comma is not: don't open with a bare "Well," and stop
FIRST_MAX = 70  # the opening piece is cut short: it is the only wait you actually hear
MIN_CHUNK = 140  # later pieces are prefetched behind playback, so make them big and smooth
LOOKAHEAD = 2  # pieces synthesized ahead of playback, so there are no gaps
SENTENCE = re.compile(r"(?<=[.!?…])\s+|\n+")
CLAUSE = re.compile(r"(?<=[,;:])\s+|\s+[—–]\s+")


def transport() -> httpx.AsyncHTTPTransport:
    return httpx.AsyncHTTPTransport(
        retries=CONNECT_RETRIES,
        limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=KEEPALIVE_S),
    )


def split_first(text: str) -> tuple[str, str]:
    """Cut an opening piece of at most FIRST_MAX characters off `text`, on a clause boundary.

    Edge costs about the same for a short request as a long one, so the opening piece is made
    small: it is the one wait he cannot hide behind playback. The rest is synthesized while the
    first words are already coming out of the speaker.
    """
    if len(text) <= FIRST_MAX:
        return text, ""
    cut = 0
    for m in CLAUSE.finditer(text):
        if m.end() > FIRST_MAX:
            break
        cut = m.end()
    if not cut:  # no comma to lean on; fall back to the last word boundary
        sp = text.rfind(" ", 0, FIRST_MAX)
        cut = sp + 1 if sp > FIRST_MAX // 2 else 0
    if not cut:
        return text, ""
    return text[:cut].strip(), text[cut:].strip()


def chunks(text: str) -> list[str]:
    """Sentence-sized pieces, smallest first, so the first words play while the rest is made."""
    parts = [p.strip() for p in SENTENCE.split(text.strip()) if p.strip()]
    if not parts:
        return []
    head, tail = split_first(parts[0])
    out = [head]
    for part in ([tail] if tail else []) + parts[1:]:
        if len(out) > 1 and len(out[-1]) < MIN_CHUNK:
            out[-1] = f"{out[-1]} {part}"
        else:
            out.append(part)
    return out


def decode_mp3(mp3: bytes) -> bytes:
    """MP3 -> raw PCM16 mono at TTS_RATE. Runs in a thread; miniaudio releases the GIL."""
    import miniaudio

    dec = miniaudio.decode(mp3, output_format=miniaudio.SampleFormat.SIGNED16, nchannels=1, sample_rate=TTS_RATE)
    return np.asarray(dec.samples, dtype=np.int16).tobytes()


def decode_wav(buf: bytes) -> bytes:
    """WAV -> raw PCM16 mono at TTS_RATE, resampling if the provider picked another rate.

    The header is not trusted for length. Groq streams Orpheus with a placeholder data size of
    0x7FFFFFFF, so getnframes() claims 89,478 seconds of audio for a one-second clip; handing
    that straight to readframes() asks it for a 4 GB read and only works because the buffer
    runs out first. Reading until it stops giving anything is the same answer without the trap.
    """
    with wave.open(io.BytesIO(buf), "rb") as w:
        rate, chans = w.getframerate(), w.getnchannels()
        got = []
        while True:
            frames = w.readframes(16384)
            if not frames:
                break
            got.append(frames)
        pcm = np.frombuffer(b"".join(got), dtype=np.int16)
    if chans > 1:
        pcm = pcm.reshape(-1, chans).mean(axis=1).astype(np.int16)
    return resample(pcm, rate).tobytes()


def resample(pcm: np.ndarray, rate: int) -> np.ndarray:
    """PCM16 at `rate` -> PCM16 at TTS_RATE, which is what the Speaker is open at."""
    if rate == TTS_RATE or not pcm.size:
        return pcm
    n = int(round(pcm.size * TTS_RATE / rate))
    return np.interp(np.linspace(0, pcm.size - 1, n), np.arange(pcm.size), pcm).astype(np.int16)


def next_piece(buf: str, first: bool, done: bool) -> tuple[str, str]:
    """Pull one speakable piece off the front of `buf`, for text that is still arriving.

    Returns (piece, rest). An empty piece means "not enough text to cut safely yet" - unless
    `done`, in which case whatever is left is spoken as it stands.
    """
    if not buf.strip():
        return "", "" if done else buf
    if first:
        # The opening piece is cut at the earliest decent boundary, because this is the only
        # silence the boss actually sits through. A finished sentence is always worth sending,
        # however short - "All good, sir." is a whole answer. A mid-sentence comma needs
        # more behind it, so he doesn't open with a bare "Well," and then stop dead.
        ends: dict[int, bool] = {m.end(): True for m in SENTENCE.finditer(buf)}
        for m in CLAUSE.finditer(buf):
            ends.setdefault(m.end(), False)
        for b in sorted(ends):
            if b >= (FIRST_SENTENCE_MIN if ends[b] else FIRST_MIN):
                return buf[:b].strip(), buf[b:]
        if done:
            return buf.strip(), ""
        if len(buf) >= FIRST_MAX:  # a long opening clause with no comma to lean on
            sp = buf.rfind(" ", 0, FIRST_MAX)
            if sp > FIRST_MIN:
                return buf[:sp].strip(), buf[sp:]
        return "", buf
    # Later pieces are hidden behind playback, so prefer big ones: better prosody, fewer requests.
    for m in SENTENCE.finditer(buf):
        if m.end() >= MIN_CHUNK:
            return buf[:m.end()].strip(), buf[m.end():]
    if done:
        return buf.strip(), ""
    if len(buf) >= MIN_CHUNK * 2:  # rambling on with no full stop; cut at a clause instead
        for m in CLAUSE.finditer(buf):
            if m.end() >= MIN_CHUNK:
                return buf[:m.end()].strip(), buf[m.end():]
    return "", buf


@dataclass(frozen=True)
class Pace:
    """How a voice that runs on this machine wants its text cut.

    A network voice costs the same per request whatever its length, so next_piece makes the
    later pieces big. A local voice costs time in proportion to the text - Kokoro on a laptop
    CPU takes about 0.65 s per second of speech - so a big second piece means a silent gap
    while it is made. Here every piece is kept near a target length, starting small (the only
    wait he can't hide) and growing by `growth` each time: each piece is then ready before the
    one in front of it has finished playing.
    """

    # Not smaller: each piece has a fixed cost, and 20-character pieces measured *more* gaps.
    first: int = 30  # characters in the opening piece: about 0.7 s of synthesis on this CPU
    growth: float = 1.25  # well under 1/RTF (1.5 here), so synthesis keeps ahead of playback
    cap: int = MIN_CHUNK


def paced_piece(buf: str, target: int, done: bool, first: bool) -> tuple[str, str]:
    """Cut one piece of about `target` characters off `buf`, on the best boundary in reach.

    Order of preference: the end of a sentence, then a clause, then a plain word boundary.
    The opening piece takes the *earliest* acceptable boundary, later ones the *latest*.
    """
    if not buf.strip():
        return "", "" if done else buf
    hi = int(target * (1.3 if first else 1.15))
    # Not even a whole sentence opens shorter than this: "Certainly." alone plays for 0.7 s,
    # too short to hide the next piece's synthesis behind, and the gap is worse than the wait.
    sentence_floor = 16 if first else target // 2
    clause_floor = 16 if first else target // 2
    for rx, floor in ((SENTENCE, sentence_floor), (CLAUSE, clause_floor)):
        ok = [m.end() for m in rx.finditer(buf) if floor <= m.end() <= hi]
        if ok:
            b = ok[0] if first else ok[-1]
            return buf[:b].strip(), buf[b:]
    if len(buf) <= hi:
        return (buf.strip(), "") if done else ("", buf)
    sp = buf.rfind(" ", 0, target)
    if sp <= target // 3:  # one enormous word; take it whole rather than split it
        sp = buf.find(" ", target)
        if sp < 0:
            return (buf.strip(), "") if done else ("", buf)
    return buf[:sp].strip(), buf[sp:]


def next_target(pace: Pace, said: str) -> int:
    """Size the next piece from the one before it: it has to be ready before that one ends."""
    return min(pace.cap, max(20, int(len(said) * pace.growth)))


def paced_chunks(text: str, pace: Pace) -> list[str]:
    """A finished text, cut the way speak_live cuts a streaming one for a local voice."""
    out, buf, target, first = [], text.strip(), pace.first, True
    while buf.strip():
        p, buf = paced_piece(buf, target, True, first)
        if not p:
            break
        out.append(p)
        first = False
        target = next_target(pace, p)
    return out


class InFlight:
    """One piece being synthesized in the background, handing back audio as it arrives.

    A plain task can only be awaited once, for one lump of bytes. This keeps the eager start
    that the prefetch depends on while letting a piece arrive in instalments.
    """

    def __init__(self, synth, text: str):
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.error: BaseException | None = None
        self.task = asyncio.create_task(self._run(synth, text))

    async def _run(self, synth, text: str) -> None:
        try:
            async for pcm in synth(text):
                if pcm:
                    self.queue.put_nowait(pcm)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.error = e  # carried, not swallowed: _speak turns it into a message on screen
        finally:
            self.queue.put_nowait(None)

    async def audio(self) -> AsyncIterator[bytes]:
        while True:
            got = await self.queue.get()
            if got is None:
                if self.error is not None:
                    raise self.error
                return
            yield got

    def cancel(self) -> None:
        self.task.cancel()


def one_shot(piece):
    """Dress a whole-file `piece(text) -> bytes` up as a stream of one."""

    async def synth(text: str) -> AsyncIterator[bytes]:
        pcm = await piece(text)
        if pcm:
            yield pcm

    return synth


async def speak_live(piece, text_iter: AsyncIterator[str], live=None, pace: Pace | None = None) -> AsyncIterator[bytes]:
    """Speak a reply while the brain is still writing it.

    The brain's last token and the voice's first request used to be strictly sequential, which
    cost about a second and a half of silence on every single turn. Here the text is drained in
    the background, so the opening clause goes off to be synthesized the moment it is complete
    and the rest of the thinking happens behind the first words.

    `live` is an optional streaming synthesizer. Given one, the opening clause starts playing
    as its audio arrives instead of when the file is finished, which is another half a second
    off the only silence the boss actually sits through.

    `pace` is for a voice that runs on this machine: pieces start small and grow (see Pace).
    """
    synth = live or one_shot(piece)
    parts: list[str] = []
    finished = asyncio.Event()
    arrived = asyncio.Event()

    async def pump() -> None:
        try:
            async for t in text_iter:
                if t:
                    parts.append(t)
                    arrived.set()
        except Exception:
            log.exception("reply stream died while he was talking")
        finally:
            finished.set()
            arrived.set()

    pumping = asyncio.create_task(pump())
    flight: list[InFlight] = []
    # The piece being spoken right now. It has already left `flight`, and while it was a task
    # that had to finish before a single byte came back it could not outlive us. Streaming, it
    # can: barge-in leaves it mid-synthesis, so it needs cancelling by name.
    saying: InFlight | None = None
    buf, first = "", True
    target = pace.first if pace else 0
    try:
        while True:
            if parts:  # whatever the brain wrote while the last piece was being synthesized
                buf += "".join(parts)
                parts.clear()
            done = finished.is_set()
            while len(flight) < LOOKAHEAD:
                if pace:
                    p, buf = paced_piece(buf, target, done, first)
                else:
                    p, buf = next_piece(buf, first, done)
                if not p:
                    break
                if pace:
                    target = next_target(pace, p)
                first = False
                flight.append(InFlight(synth, p))
            if flight:
                saying = flight.pop(0)
                async for pcm in saying.audio():
                    yield pcm
                saying = None
                continue  # round again: more text may have landed during that synthesis
            if done:
                return
            arrived.clear()
            await arrived.wait()
    finally:  # barge-in closes the generator early; don't leave anything running
        pumping.cancel()
        if saying is not None:
            saying.cancel()
        for f in flight:
            f.cancel()


async def pipeline(synth, pieces: list[str]) -> AsyncIterator[bytes]:
    """Run `synth` over `pieces` ahead of playback, so only the first piece is ever waited for.

    Playback is real time and both providers synthesize faster than that, so keeping a couple of
    pieces in flight means he never pauses in the middle of a reply.
    """
    flight: list[asyncio.Task[bytes]] = []
    try:
        for i in range(len(pieces)):
            if i == 0:
                # The first piece runs alone. Prefetching alongside it shares the link and
                # pushes time-to-first-word out by well over a second, which is exactly the
                # silence we are trying to remove.
                flight.append(asyncio.create_task(synth(pieces[0])))
            else:
                while len(flight) < min(LOOKAHEAD, len(pieces) - i):
                    flight.append(asyncio.create_task(synth(pieces[i + len(flight)])))
            pcm = await flight.pop(0)
            if pcm:
                yield pcm
    finally:  # barge-in closes the generator early; don't leave synthesis running
        for t in flight:
            t.cancel()


class EdgeTTS:
    """Microsoft Edge neural voices. Free, no key, no account.

    Its ~1.6 s is server-side synthesis, not connection setup: pooling a keep-alive connection
    across turns was measured at 1876 ms average against 1712 ms for a fresh connection each
    time, so there is nothing to win there and the pooling was taken back out.

    Racing two identical requests and taking whichever answered first was tried as well. Across
    eight pairs the two finished within 10 ms of each other *every* time - 2353 ms median for
    the winner against 2359 ms for a lone request - so the wait is a shared bottleneck, not
    per-request luck, and hedging buys nothing but bandwidth. Rejected.

    What does help is not waiting for the end of the file: see `piece_live`.
    """

    def __init__(self, voice: str = DEFAULT_VOICE, devil_voice: str = DEVIL_VOICE):
        self.voice = voice
        self.devil_voice = devil_voice
        self.devil = False

    @property
    def label(self) -> str:
        return f"edge:{self.devil_voice if self.devil else self.voice}"

    async def _mp3(self, text: str) -> bytes:
        import edge_tts

        kw = {"rate": DEVIL_RATE, "pitch": DEVIL_PITCH} if self.devil else {"rate": DEFAULT_RATE}
        comm = edge_tts.Communicate(text, self.devil_voice if self.devil else self.voice, **kw)
        buf = bytearray()
        async for part in comm.stream():
            if part["type"] == "audio" and part.get("data"):
                buf += part["data"]
        return bytes(buf)

    async def piece(self, text: str) -> bytes:
        """Synthesize one piece, abandoning the request if Edge stalls.

        Edge normally answers in about 1.6 s but every so often a single request hangs for 15 s
        or more, and that one stall is the difference between an assistant that feels quick and
        one that feels broken. How much text is in the request barely affects how long it takes
        (1.8 s for 17 characters, 1.7 s for 104), so a flat cap is safe, and a fresh request
        almost always comes straight back - far better than sitting on a dead one.
        """
        for attempt in range(1, EDGE_TRIES + 1):
            try:
                mp3 = await asyncio.wait_for(self._mp3(text), EDGE_TIMEOUT)
            except (TimeoutError, asyncio.TimeoutError):
                log.warning("edge stalled past %.0fs, retrying (%d/%d)", EDGE_TIMEOUT, attempt, EDGE_TRIES)
                continue
            return await asyncio.to_thread(decode_mp3, mp3) if mp3 else b""
        raise TimeoutError(f"Edge didn't answer in {EDGE_TRIES} tries of {EDGE_TIMEOUT:.0f}s")

    async def _stream_once(self, text: str) -> AsyncIterator[bytes]:
        """One attempt at streaming synthesis: PCM out as the MP3 comes in."""
        import edge_tts

        kw = {"rate": DEVIL_RATE, "pitch": DEVIL_PITCH} if self.devil else {"rate": DEFAULT_RATE}
        comm = edge_tts.Communicate(text, self.devil_voice if self.devil else self.voice, **kw)
        parts = comm.stream().__aiter__()
        buf, sent, decoded = bytearray(), 0, 0
        while True:
            try:
                part = await asyncio.wait_for(parts.__anext__(), EDGE_TIMEOUT)
            except StopAsyncIteration:
                break
            if part["type"] != "audio" or not part.get("data"):
                continue
            buf += part["data"]
            if len(buf) - decoded < STREAM_MIN:
                continue  # re-decoding on every tiny chunk is all cost and no benefit
            decoded = len(buf)
            pcm = await asyncio.to_thread(decode_mp3, bytes(buf))
            if len(pcm) > sent:
                yield pcm[sent:]
                sent = len(pcm)
        if buf:  # the tail, and the whole thing if it was too short to stream
            pcm = await asyncio.to_thread(decode_mp3, bytes(buf))
            if len(pcm) > sent:
                yield pcm[sent:]

    async def piece_live(self, text: str) -> AsyncIterator[bytes]:
        """Synthesize one piece, handing audio back as it arrives rather than at the end.

        Edge sends its first audio about 500 ms before its last - 1387 ms against 1896 ms
        median here - and waiting for the complete file spends that difference on silence.

        Re-decoding a growing buffer is safe: a truncated MP3 decodes to a byte-identical
        prefix of the whole one, checked at 25%, 50% and 75% of the bytes, so each pass only
        has to emit what is new.
        """
        for attempt in range(1, EDGE_TRIES + 1):
            sent = 0
            try:
                async for pcm in self._stream_once(text):
                    sent += len(pcm)
                    yield pcm
                return
            except (TimeoutError, asyncio.TimeoutError):
                if sent:
                    # Retrying now would make him repeat words he has already said out loud.
                    log.warning("edge stalled mid-piece; keeping the %d bytes he got", sent)
                    return
                log.warning("edge stalled past %.0fs, retrying (%d/%d)", EDGE_TIMEOUT, attempt, EDGE_TRIES)
        raise TimeoutError(f"Edge didn't answer in {EDGE_TRIES} tries of {EDGE_TIMEOUT:.0f}s")

    async def warm(self) -> None:
        """Pay the cold start at boot instead of in front of the first answer.

        Measured on this machine: first request of a fresh process 3968 ms against a warm
        median of 2595 ms. Nothing was calling warm() at all, so every session was spending
        that extra 1.4 s on its opening reply, which is the one that sets the impression.
        """
        try:
            await self.piece("ready")
        except Exception as e:
            log.debug("edge warm-up skipped: %s", e)

    async def speak(self, text: str) -> AsyncIterator[bytes]:
        async for pcm in pipeline(self.piece, chunks(text)):
            yield pcm


# ── Kokoro ──
# Kokoro-82M: the best-sounding voice that runs here. It runs through ONNX Runtime
# (kokoro-onnx) rather than PyTorch: measured on this laptop the two synthesize at the same
# speed, but ONNX loads in 1.5 s against 47 s and needs no 1 GB torch install.
# The voice and pace normally come from the personality preset; KOKORO_VOICE / KOKORO_SPEED
# in .env overrule it.
KOKORO_MODEL_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
KOKORO_MODEL = os.environ.get("KOKORO_MODEL", "kokoro-v1.0.int8.onnx")
KOKORO_VOICES = "voices-v1.0.bin"
KOKORO_DEVIL_VOICE = os.environ.get("KOKORO_DEVIL_VOICE", "am_onyx")
KOKORO_DEVIL_SPEED = float(os.environ.get("KOKORO_DEVIL_SPEED", "0.9"))
# Measured output is 0.06-0.10 rms, already level with Edge's ~0.086, which is what the
# barge-in watcher is tuned to. Leave it at 1 unless he is louder or quieter than you like.
KOKORO_GAIN = float(os.environ.get("KOKORO_GAIN", "1.0"))
# cpu (default) | gpu. "gpu" uses DirectML (pip install onnxruntime-directml), but on an AMD
# Radeon iGPU it fails on the int8 model ("ConvTranspose ... parameter is incorrect"), so test first.
KOKORO_DEVICE = os.environ.get("KOKORO_DEVICE", "cpu").lower()
# Lines he says over and over - "Right away, sir.", "Opening Spotify." - are synthesized once
# and replayed from memory: the second time costs nothing at all.
KOKORO_CACHE = int(os.environ.get("KOKORO_CACHE", "256"))
KOKORO_CACHE_CHARS = 80  # only short lines repeat; a long answer never comes round again


def kokoro_dir() -> Path:
    return voices_dir() / "kokoro"


def kokoro_files() -> tuple[Path, Path] | None:
    """The model and the voice pack, if both are downloaded."""
    d = kokoro_dir()
    model, voices = d / KOKORO_MODEL, d / KOKORO_VOICES
    return (model, voices) if model.is_file() and voices.is_file() else None


def download_kokoro() -> tuple[Path, Path]:
    """Fetch the model (~90 MB) and voices (~28 MB) once. Partial files never count as done."""
    d = kokoro_dir()
    d.mkdir(parents=True, exist_ok=True)
    for name in (KOKORO_MODEL, KOKORO_VOICES):
        dest = d / name
        if dest.is_file():
            continue
        part = dest.with_suffix(dest.suffix + ".part")
        log.info("downloading Kokoro %s ...", name)
        with httpx.stream("GET", KOKORO_MODEL_URL + name, follow_redirects=True, timeout=httpx.Timeout(60.0)) as r:
            r.raise_for_status()
            with open(part, "wb") as f:
                for block in r.iter_bytes(1 << 20):
                    f.write(block)
        part.replace(dest)
    files = kokoro_files()
    assert files is not None
    return files


class KokoroTTS:
    """Kokoro-82M on this machine: no network, so no slow request and no request that hangs.

    Where the time goes, and what is done about each:

      - Loading: 1.5 s, once. warm() pays it at boot along with a first synthesis.
      - Synthesis: about 0.65 s per second of speech on a laptop CPU, in proportion to the
        text. So pieces are cut small and grow (`pace`, see Pace): the first word comes after
        the opening piece alone, and every later piece is ready before the one in front of it
        has finished playing.
      - Repeats: short lines are cached, so "Right away, sir." is instant after the first time.
      - The lock: one synthesis at a time. Two at once would only fight over the same cores.
    """

    pace = Pace()

    def __init__(self, voice: str = "bm_george", speed: float = 1.1):
        self.voice = voice
        self.speed = speed
        self.devil = False
        self._kokoro: Any = None
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, float, str], bytes] = {}
        self.device = "cpu"

    @property
    def label(self) -> str:
        return f"kokoro:{KOKORO_DEVIL_VOICE if self.devil else self.voice}"

    def set_voice(self, voice: str, speed: float) -> None:
        """Personalities each have their own voice; all of them live in the one voice pack."""
        self.voice, self.speed = voice, speed

    def _load(self) -> Any:
        if self._kokoro is None:
            import onnxruntime as ort
            from kokoro_onnx import Kokoro

            model, voices = kokoro_files() or download_kokoro()
            have = ort.get_available_providers()
            providers = ["CPUExecutionProvider"]
            if KOKORO_DEVICE in ("gpu", "dml") and "DmlExecutionProvider" in have:
                providers.insert(0, "DmlExecutionProvider")
            opts = ort.SessionOptions()
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            sess = ort.InferenceSession(str(model), sess_options=opts, providers=providers)
            self.device = "gpu" if sess.get_providers()[0] == "DmlExecutionProvider" else "cpu"
            self._kokoro = Kokoro.from_session(sess, str(voices))
        return self._kokoro

    def _synth(self, text: str) -> bytes:
        voice = KOKORO_DEVIL_VOICE if self.devil else self.voice
        speed = KOKORO_DEVIL_SPEED if self.devil else self.speed
        key = (voice, speed, text)
        if key in self._cache:
            return self._cache[key]
        lang = "en-gb" if voice.startswith("b") else "en-us"
        with self._lock:
            audio, rate = self._load().create(text, voice=voice, speed=speed, lang=lang)
        wav = np.asarray(audio, dtype=np.float32) * KOKORO_GAIN
        pcm = (np.clip(wav, -1.0, 1.0) * 32767).astype(np.int16)
        out = resample(pcm, rate).tobytes()
        if len(text) <= KOKORO_CACHE_CHARS:
            if len(self._cache) >= KOKORO_CACHE:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = out
        return out

    async def piece(self, text: str) -> bytes:
        """CPU work, so it goes to a thread: on the event loop it would freeze the mic and UI."""
        if not text.strip():
            return b""
        return await asyncio.to_thread(self._synth, text)

    async def warm(self) -> None:
        """Load the model and voice and run the slow first synthesis at boot, not mid-answer."""
        try:
            await asyncio.to_thread(self._synth, "Ready.")
            log.info("kokoro warm: %s on %s", self.voice, self.device)
        except Exception as e:
            log.debug("kokoro warm-up skipped: %s", e)

    async def available(self) -> bool:
        try:
            await asyncio.to_thread(self._synth, "Ready.")
            return True
        except Exception as e:
            log.info("kokoro can't be used (%s)", str(e)[:160])
            return False

    async def speak(self, text: str) -> AsyncIterator[bytes]:
        async for pcm in pipeline(self.piece, paced_chunks(text, self.pace)):
            yield pcm


def kokoro_installed() -> bool:
    import importlib.util

    return importlib.util.find_spec("kokoro_onnx") is not None


def voices_dir() -> Path:
    """Where downloaded Piper voices live - never the repo: they are 60-110 MB of binary."""
    if base := os.environ.get("APEX_VOICES"):
        return Path(base).expanduser()
    if local := os.environ.get("LOCALAPPDATA"):
        return Path(local) / "Apex" / "voices"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "apex" / "voices"


def piper_model(name: str = PIPER_VOICE) -> Path | None:
    """The voice file for `name`, if it is fully downloaded. Both halves or nothing: an
    interrupted download leaves the .onnx without its .json and loading dies on the config."""
    onnx = voices_dir() / f"{name}.onnx"
    return onnx if onnx.is_file() and onnx.with_suffix(".onnx.json").is_file() else None


class PiperTTS:
    """Piper: a neural voice that runs here, on the CPU, with no network in the loop.

    Measured on this machine, same sentence, against Edge:

        first audio    140 ms   vs  1439 ms   <- 10x
        speech        2.01 s    vs  1.87 s
        reading      20.9 c/s   vs 21.9 c/s   <- at length_scale 0.65

    And that 1439 ms is Edge's *good* case. Being a network call it also has a bad one: three
    consecutive 6-second timeouts was an ordinary evening on this connection. Piper has no bad
    case, because there is nothing left to time out.

    `length_scale` is the pace - lower is faster - and 0.65 lands on Edge's reading speed.
    Unlike Orpheus's `speed`, which is accepted and silently ignored, it genuinely works.

    en_GB-alan-medium is the default voice. The `-high` models are not worth their weight:
    en_US-ryan-high took 591 ms against alan's 140 ms and read no faster.
    """

    def __init__(self, model: Path, length_scale: float = PIPER_LENGTH):
        self.model = Path(model)
        self.length_scale = length_scale
        self.devil = False
        self._voice: Any = None

    @property
    def label(self) -> str:
        return f"piper:{self.model.stem}"

    def _load(self) -> Any:
        if self._voice is None:
            from piper import PiperVoice

            self._voice = PiperVoice.load(self.model)
        return self._voice

    def _synth(self, text: str) -> bytes:
        from piper import SynthesisConfig

        voice = self._load()
        scale = self.length_scale * (PIPER_DEVIL if self.devil else 1.0)
        parts = [c.audio_int16_bytes for c in voice.synthesize(text, syn_config=SynthesisConfig(length_scale=scale))]
        pcm = np.frombuffer(b"".join(parts), dtype=np.int16)
        if PIPER_GAIN != 1.0:
            pcm = np.clip(pcm.astype(np.float32) * PIPER_GAIN, -32768, 32767).astype(np.int16)
        return resample(pcm, voice.config.sample_rate).tobytes()

    async def piece(self, text: str) -> bytes:
        """Synthesis is CPU work, so it goes to a thread. Running it on the event loop would
        freeze the mic, the barge-in watcher and every UI update for the whole of it."""
        if not text.strip():
            return b""
        return await asyncio.to_thread(self._synth, text)

    async def warm(self) -> None:
        """Loading the model costs about 800 ms, once. Pay it at boot, not mid-sentence."""
        try:
            await asyncio.to_thread(self._load)
        except Exception as e:
            log.debug("piper warm-up skipped: %s", e)

    async def available(self) -> bool:
        try:
            await asyncio.to_thread(self._load)
            return True
        except Exception as e:
            log.info("piper can't be used (%s)", str(e)[:140])
            return False

    async def speak(self, text: str) -> AsyncIterator[bytes]:
        async for pcm in pipeline(self.piece, chunks(text)):
            yield pcm


class GroqTTS:
    """Orpheus on Groq: open source, quicker to start, slower to finish, and rate-limited.

    Opt-in with APEX_TTS=groq. It is not the default, and the measurements are why. On the
    same short reply, against Edge on en-US-BrianMultilingualNeural at +40%:

        synth        954 ms   vs  1560 ms   <- Orpheus starts ~600 ms sooner
        speech      4.96 s    vs  3.53 s    <- and then talks 1.43 s longer
        total       5.91 s    vs  5.09 s    <- so it loses by ~800 ms per reply

    Orpheus reads at 9.5 characters a second on that line against Edge's 13.3, and it cannot be
    pushed: the `speed` parameter is accepted with a 200 and silently ignored - 0.5, 1.5 and the
    default all return byte-identical audio. Edge's rate knob is the thing that made the voice
    quick, and Orpheus has no equivalent.

    The free tier also allows only 100 requests per four-hour window, and speak_live spends two
    to four of those per reply, so a study session would exhaust it in well under an hour.

    The model's terms must be accepted once per org at console.groq.com before any key may call
    it; until then every request is a 400 with code model_terms_required.
    """

    def __init__(
        self,
        api_key: str,
        voice: str = GROQ_TTS_VOICE,
        devil_voice: str = GROQ_TTS_DEVIL_VOICE,
        model: str = GROQ_TTS_MODEL,
        http: httpx.AsyncClient | None = None,
    ):
        self.voice = voice
        self.devil_voice = devil_voice
        self.model = model
        self.devil = False
        self.http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(45.0, connect=CONNECT_TIMEOUT), transport=transport()
        )
        self.headers = {"Authorization": f"Bearer {api_key}"}

    @property
    def label(self) -> str:
        return f"groq:orpheus:{self.devil_voice if self.devil else self.voice}"

    async def piece(self, text: str) -> bytes:
        r = await self.http.post(
            f"{GROQ_URL}/audio/speech",
            headers=self.headers,
            json={
                "model": self.model,
                "input": text,
                "voice": self.devil_voice if self.devil else self.voice,
                "response_format": "wav",
            },
        )
        r.raise_for_status()
        return await asyncio.to_thread(decode_wav, r.content)

    async def available(self) -> bool:
        """Is this key allowed to use the model yet? One cheap request, asked once at boot."""
        try:
            await self.piece("ready")
            return True
        except Exception as e:
            log.info("Orpheus not available (%s); staying on Edge", str(e)[:160])
            return False

    async def warm(self) -> None:
        try:
            await self.piece("ready")
        except Exception as e:
            log.debug("orpheus warm-up skipped: %s", e)

    async def speak(self, text: str) -> AsyncIterator[bytes]:
        async for pcm in pipeline(self.piece, chunks(text)):
            yield pcm


class GroqSTT:
    """Whisper on Groq. Free tier, and it reuses the brain key that's already configured."""

    def __init__(
        self,
        api_key: str,
        model: str = GROQ_STT_MODEL,
        http: httpx.AsyncClient | None = None,
        prompt: str = STT_PROMPT,
        overflow: str = GROQ_STT_OVERFLOW,
        language: str = STT_LANGUAGE,
    ):
        self.model = model
        self.prompt = prompt
        self.overflow = overflow if overflow and overflow != model else ""
        self.language = language
        self._resting: dict[str, float] = {}  # model -> monotonic time its rate limit lifts
        self.http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(45.0, connect=CONNECT_TIMEOUT), transport=transport()
        )
        self.headers = {"Authorization": f"Bearer {api_key}"}

    async def transcribe(self, wav: bytes) -> str:
        models = [m for m in (self.model, self.overflow) if m]
        now = time.monotonic()
        ready = [m for m in models if self._resting.get(m, 0) <= now] or models[:1]
        for i, model in enumerate(ready):
            data = {"model": model, "response_format": "json", "temperature": "0", "prompt": self.prompt}
            if self.language:
                data["language"] = self.language
            r = await self.http.post(
                f"{GROQ_URL}/audio/transcriptions",
                headers=self.headers,
                data=data,
                files={"file": ("speech.wav", wav, "audio/wav")},
            )
            if r.status_code == 429 and i < len(ready) - 1:
                self._resting[model] = now + _retry_seconds(r)
                log.info("%s is rate-limited; hearing this one on %s", model, ready[i + 1])
                continue
            if r.status_code == 429:
                self._resting[model] = now + _retry_seconds(r)
            r.raise_for_status()
            return str(r.json().get("text", "")).strip()
        return ""


def _retry_seconds(r: httpx.Response) -> float:
    """How long a 429 says to wait, from its retry-after header (seconds), else 10."""
    try:
        return max(1.0, min(float(r.headers.get("retry-after", "10")), 120.0))
    except ValueError:
        return 10.0


def is_permanent(e: Exception) -> bool:
    """Worth giving up on this provider for the session, rather than retrying it every turn."""
    s = str(e)
    return any(k in s for k in ("quota_exceeded", "credits remaining", "missing_permissions", "401", "403"))


class FallbackSTT:
    """Hears with `primary`; the first time it fails for good, switches to `backup` for the session."""

    def __init__(self, primary, backup, on_switch=None):
        self.primary = primary
        self.backup = backup
        self.on_switch = on_switch
        self.switched = False

    async def transcribe(self, wav: bytes) -> str:
        if not self.switched:
            try:
                return await self.primary.transcribe(wav)
            except Exception as e:
                if not is_permanent(e):
                    raise
                self.switched = True
                log.warning("primary ears gave up (%s); switching to the free one", str(e)[:120])
                if self.on_switch:
                    self.on_switch(str(e))
        return await self.backup.transcribe(wav)


class FallbackTTS:
    """Speaks with `primary`; the first time it fails for good, switches to `backup` and stays there.

    Only falls back before any audio has been yielded: once he has started talking, restarting
    the sentence on another voice would stutter and repeat him.
    """

    def __init__(self, primary, backup, on_switch=None):
        self.primary = primary
        self.backup = backup
        self.on_switch = on_switch
        self.switched = False
        self._devil = False

    @property
    def devil(self) -> bool:
        return self._devil

    @devil.setter
    def devil(self, on: bool) -> None:
        self._devil = on
        for t in (self.primary, self.backup):
            if hasattr(t, "devil"):
                t.devil = on

    @property
    def label(self) -> str:
        return getattr(self.live, "label", type(self.live).__name__)

    @property
    def live(self):
        return self.backup if self.switched else self.primary

    @property
    def piece(self):
        """The live voice's single-piece synthesis, or None if it can't do one piece at a time.

        ElevenLabs can't, so while it is primary the caller buffers the whole reply and goes
        through speak() - which is also what performs the switch. Once switched, Edge takes over
        and this starts answering, so later turns get the live streaming path for free.
        """
        return getattr(self.live, "piece", None)

    @property
    def piece_live(self):
        """The live voice's streaming synthesis, if it has one. Edge does; ElevenLabs doesn't."""
        return getattr(self.live, "piece_live", None)

    @property
    def pace(self):
        """How the live voice wants text cut, if it is a local one that cares."""
        return getattr(self.live, "pace", None)

    async def warm(self) -> None:
        """Warm the backup too: it is the one that will still be cold when it's needed."""
        for t in (self.primary, self.backup):
            if hasattr(t, "warm"):
                await t.warm()

    async def speak(self, text: str) -> AsyncIterator[bytes]:
        if not self.switched:
            started = False
            try:
                async for c in self.primary.speak(text):
                    started = True
                    yield c
                return
            except Exception as e:
                if started or not is_permanent(e):
                    raise  # mid-sentence, or a blip worth retrying next turn
                self.switched = True
                log.warning("primary voice gave up (%s); switching to %s for this session", str(e)[:120], self.label)
                if self.on_switch:
                    self.on_switch(str(e))
        async for c in self.backup.speak(text):
            yield c
