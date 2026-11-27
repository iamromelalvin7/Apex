"""Study mode: he watches the screen and calls the answer as each question appears.

Not a conversation. While this is on he says nothing at all unless there is a question in
front of him, and when there is he gives the answer and one short line of why - enough to
learn from without turning a drill session into a lecture. "Further more" opens up the last
one properly.

How it avoids burning money and talking over itself:

  * Looking costs a model call; noticing costs about 50 ms. The loop only ever senses (eyes.py),
    and spends a look when the screen has moved and then gone still for SETTLE polls. A page
    being drawn, a list animating in, a scroll in progress - none of those get read half-done.
  * Every look is deduplicated on the question itself, so clicking an option, moving the mouse
    or a timer ticking down re-reads nothing. A repeat answer is never spoken twice.
  * His own captions are on the same screen he is watching, so his own talking can look like a
    change. He used to go deliberately blind while speaking because of that, and it turned out
    to be the slowest thing about the whole mode: an answer plus its reason takes a couple of
    seconds to say, and a question that arrived during them sat there unanswered until he
    finished. Now he keeps watching while he talks, with the threshold raised by SPEAKING to
    allow for his own subtitles, and the dedup above means that guessing wrong about a caption
    costs one look rather than a wrong answer.
  * When the next question really does arrive mid-sentence he stops talking - but only once the
    new answer is in his hand, never at the moment he notices the screen move. A movement might
    yet turn out to be his own captions, and cutting himself off for those would be worse than
    letting him finish.
  * Change detection uses eyes.sense() for every reading, never a mix of sense() and
    fingerprint(grab()). The two downscale by different routes and disagree by about 0.014,
    which is larger than MOVED: mixing them invents changes that never happened.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

import eyes

log = logging.getLogger("brain.study")

POLL = float(os.environ.get("BOOGEYMAN_STUDY_POLL", "0.15"))  # seconds between senses
# Deliberately tiny: a quiz app swapping the question inside an identical layout only moves
# the fingerprint by about 0.0016, while a blinking caret moves it 0.00003. See eyes.drift()
# for the measurements this sits between. Set it too high - 0.010 was the first guess - and he
# silently never notices the next question, which is the one failure that looks like success.
MOVED = float(os.environ.get("BOOGEYMAN_STUDY_MOVED", "0.0005"))
SETTLE = int(os.environ.get("BOOGEYMAN_STUDY_SETTLE", "2"))  # still senses before he reads
COOLDOWN = float(os.environ.get("BOOGEYMAN_STUDY_COOLDOWN", "0.6"))  # floor between looks
# While he is talking, his own captions move the very screen he is watching, so the bar for
# "that was the page, not me" goes up by this much. It deliberately does not go up far. A
# question swapped inside the same layout drifts about 0.0016, so at 2x the default MOVED the
# bar sits at 0.0010 and a new question still clears it mid-sentence - which is the whole point,
# because he is supposed to stop talking when it appears. How much his own captions drift has
# not been measured (it depends on where the window is, and on whether it is even on the screen
# being watched), so this is the one number here that is a judgement rather than a measurement.
# Being too eager costs a look and no words, because the dedup catches it; being too deaf costs
# the thing the boss actually asked for. So it leans eager, and _watch() looks once more the
# moment he stops talking as the backstop for getting it wrong.
SPEAKING = float(os.environ.get("BOOGEYMAN_STUDY_SPEAKING", "2.0"))
# The safety net. Drift notices a changed question because the new words carry a different
# amount of ink, but two questions can happen to carry the same: measured on rendered pages,
# a line of text replaced by one of equal length drifts 0.00018 and a single changed option
# 0.00033, both under MOVED. Those would be missed in silence, which is the one failure that
# looks exactly like working. So he looks anyway this often, and the dedup keeps him quiet
# unless the question really did move on.
SWEEP = float(os.environ.get("BOOGEYMAN_STUDY_SWEEP", "30"))
BACKOFF = 5.0  # pause after a failed look, so a dead key doesn't spin the loop
RETRIES = 3  # attempts at the same screen before he waits for it to change on its own

SYSTEM = (
    "You read a screen for someone who is studying. You are not having a conversation and you "
    "are not an assistant here: you are an answer key.\n"
    "Reply in exactly this shape, three lines, nothing before or after:\n"
    "QUESTION: <the question in at most 12 words, or NONE>\n"
    "ANSWER: <the answer itself, as short as it can be said>\n"
    "WHY: <at most 10 words, and fewer is better>\n\n"
    "Rules:\n"
    "- If nothing on the screen is asking a question, reply with exactly: QUESTION: NONE\n"
    "- Multiple choice: ANSWER is the option letter, then the option's own words.\n"
    "- ANSWER is the answer and nothing else. Do not restate the question in it, do not open "
    "with 'the answer is', and do not say 'the correct option'. He can see the question - he "
    "is looking straight at it. Say the thing he cannot see.\n"
    "- The QUESTION line is for you, not for him: it is how you are checked against the last "
    "screen. It is never read out, so keep it short and never answer inside it.\n"
    "- Never greet, never describe the screen, never mention looking, never offer help.\n"
    "- Unsure: still commit to your best answer, and start WHY with 'Not certain:'.\n"
    "- WHY jogs the memory, it does not teach. \"It makes most of the cell's ATP\" - that "
    "short. He is drilling, and every extra word is another second before the next question. "
    "If he wants the lesson, he asks for it."
)
PROMPT = "What is the question on this screen, and what is the answer?"
DEEPER = (
    "Explain this question properly now: why the right answer is right, and why each other "
    "option is wrong. Six sentences at most, spoken plainly, no lists and no headings."
)

FIELD = re.compile(r"^[^A-Za-z]*(QUESTION|ANSWER|WHY)\s*:\s*(.*)$", re.I | re.M)
NONE = re.compile(r"^(none|n/?a|nothing|no question)\b", re.I)
# Models like a run-up, and the prompt alone doesn't reliably stop it. "The answer is B" and
# "The correct option would be B" are three wasted words each, in front of somebody trying to
# get through a paper who is already looking at the question. The "is" or the colon is required
# rather than optional so that an answer which simply begins with one of these words - "Choice
# theory", "Option pricing" - survives intact.
LEAD = re.compile(
    r"^(?:(?:the|a)\s+)?(?:correct|right|best)?\s*"
    r"(?:answer|option|choice|response)\s*(?:is|would\s+be)\s*[:,-]?\s*"
    r"|^(?:answer|ans)\s*[:,-]\s*",
    re.I,
)

# Spoken triggers. They live here rather than in commands.py because turning this on can fail
# (no screen, no vision model) and the reply has to come from start(), which is async.
OFF = re.compile(
    r"\b((exit|leave|quit|stop|end|disable|turn\s*off|cancel|close|kill|drop)\s*(the\s*)?"
    r"(study|quiz|revision)(\s*mode)?|(study|quiz|revision)\s*mode\s*off|"
    r"stop\s*(watching|reading)(\s*(my|the))?(\s*screen)?|stop\s*studying)\b"
)
ON = re.compile(
    r"\b((study|quiz|revision|studying)\s*mode|(watch|follow)\s*(my|the)\s*screen|"
    r"let'?s\s*study|start\s*study(ing)?|study\s*with\s*me|help\s*me\s*(study|revise))\b"
)
MORE = re.compile(r"\b(further\s*more|furthermore|go\s*deeper|break\s*it\s*down|explain\s*(that|it|this))\b")


def wanted(text: str) -> str | None:
    """Which study command a sentence is - "on", "off", "more" - or None.

    Short sentences only, like the rest of the built-in commands: "stop studying" is an
    instruction, but a sentence that happens to contain those words is just talk.
    """
    from commands import normalize

    t = normalize(text)
    if len(t.split()) > 8:
        return None
    if OFF.search(t):
        return "off"
    if ON.search(t):
        return "on"
    if MORE.search(t):
        return "more"
    return None


def parse(raw: str) -> dict[str, str]:
    """Pull the three fields out of a reply, tolerating stray markdown or a lost line."""
    out: dict[str, str] = {}
    for key, val in FIELD.findall(raw or ""):
        out.setdefault(key.upper(), val.strip().strip("*_` "))
    return out


def bare(answer: str) -> str:
    """The answer with the run-up taken off the front. See LEAD."""
    out = LEAD.sub("", answer.strip(), count=1).strip()
    return out or answer.strip()


def key_of(question: str) -> str:
    """A comparable form of a question, so trivial rewording doesn't read as a new one."""
    return re.sub(r"[^a-z0-9 ]", "", question.lower()).strip()


class Study:
    """The screen watcher. Owns nothing but its own task."""

    def __init__(
        self,
        look: Callable[..., Awaitable[str]],
        say: Callable[[str], Awaitable[None]],
        emit: Callable[[str, dict[str, Any]], Awaitable[None]],
        quiet: Callable[[], bool] | None = None,
        hush: Callable[[], Awaitable[None]] | None = None,
        screen: int | None = None,
    ):
        self.look = look  # Replier.look
        self.say = say  # VoiceLoop.say, which takes the busy lock and so waits its turn
        self.emit = emit
        # "Is he quiet?" - false while he is speaking. Used to raise the change threshold, not
        # to stop watching: see the note up top about why going blind here was the slow part.
        self.quiet = quiet or (lambda: True)
        # Stop him mid-sentence, because what he is saying is about the previous question.
        self.hush = hush
        self.screen = screen
        self.on = False
        self.task: asyncio.Task[None] | None = None
        self.looks = 0  # model calls spent, for the log line when he stands down
        self.last_key = ""
        self.last_shot: bytes | None = None
        self.last_question = ""
        self.last_answer = ""
        self.last_why = ""

    # ── lifecycle ──
    async def start(self) -> str:
        """Returns what he should say about it (one line, or an explanation of why not)."""
        if not eyes.HAVE_EYES:
            return "I can't see your screen, boss: the screen libraries aren't installed."
        try:
            await eyes.sense(self.screen)
        except eyes.Blind as e:
            log.warning("study mode refused: %s", e)
            return "I can't get at your screen right now, boss."
        if self.on:
            return "Already watching, boss."
        self.on = True
        self.looks = 0
        self.last_key = ""  # so a question already on screen still gets answered
        self.task = asyncio.create_task(self._watch())
        log.info("study mode on (poll %.1fs, moved %.3f, settle %d)", POLL, MOVED, SETTLE)
        return "Watching your screen, boss."

    async def stop(self) -> str:
        self.on = False
        task, self.task = self.task, None
        if task:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: B014 - cancelling must never raise out
                pass
        log.info("study mode off after %d look(s)", self.looks)
        return "Stopped watching, boss."

    # ── the loop ──
    async def _watch(self) -> None:
        last = None
        still = 0
        moving = True  # start as if something just changed, so the first screen gets read
        last_look = 0.0
        fails = 0
        was_talking = False
        try:
            while self.on:
                await asyncio.sleep(POLL)
                try:
                    now = await eyes.sense(self.screen)
                except eyes.Blind as e:
                    log.warning("lost the screen: %s", e)
                    await asyncio.sleep(BACKOFF)
                    continue
                talking = not self.quiet()
                stopped, was_talking = was_talking and not talking, talking
                if stopped:
                    # He has just stopped, so his captions have come off the screen with him.
                    # Re-arm and drop the cooldown: the raised bar below may have let a real
                    # change through while he was speaking, and assuming it didn't is how a
                    # question ends up sitting there unanswered. If nothing did change, the
                    # dedup makes this cost one look and no words.
                    moving, still, last_look = True, 0, 0.0
                    last = now
                    continue
                if last is None:
                    last = now
                    continue
                d = eyes.drift(last, now)
                last = now
                # His own captions are on the screen he is watching, so while he talks the bar
                # for "that was the page" goes up. Not far: a new question still clears it.
                if d > MOVED * (SPEAKING if talking else 1.0):
                    moving, still = True, 0
                    continue
                if moving:
                    # Something changed and has now held still: read it, but only once it has
                    # held still for SETTLE polls, so a page mid-draw is never read half-done.
                    still += 1
                    if still < SETTLE:
                        continue
                    moving, still = False, 0
                elif talking or time.monotonic() - last_look < SWEEP:
                    # A sweep is for a screen that has gone quiet. His own voice is not that,
                    # and sweeping through it would read his captions back to himself.
                    continue
                if time.monotonic() - last_look < COOLDOWN:
                    continue
                last_look = time.monotonic()
                try:
                    await self._read()
                    fails = 0
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("study look failed")
                    fails += 1
                    if fails < RETRIES:
                        # The question is still sitting there unanswered, and nothing else will
                        # trigger a retry while the screen holds still. Re-arm instead.
                        moving, still = True, 0
                    await asyncio.sleep(BACKOFF)
        except asyncio.CancelledError:
            pass

    async def _read(self) -> None:
        shot = await eyes.grab(self.screen)
        self.looks += 1
        raw = await self.look(SYSTEM, PROMPT, shot, eyes.MEDIA)
        got = parse(raw)
        question = got.get("QUESTION", "")
        if not question or NONE.match(question):
            log.debug("nothing being asked on screen")
            return
        key = key_of(question)
        if key and key == self.last_key:
            return  # same question, re-rendered; he already said this
        answer = bare(got.get("ANSWER", "").strip())
        if not answer:
            log.info("read a question but no answer: %r", raw[:160])
            return
        why = got.get("WHY", "").strip()
        self.last_key = key
        self.last_shot = shot
        self.last_question, self.last_answer, self.last_why = question, answer, why
        log.info("study: %r -> %r", question[:70], answer[:70])
        await self.emit("study.answer", {"question": question, "answer": answer, "why": why})
        # The question has moved on, so whatever he is still saying about the last one is now
        # just noise over the top of the thing the boss is reading. Cut it off - but here, where
        # the new answer is already in hand, rather than the moment the screen moved, which
        # might only have been his own subtitles.
        if self.hush is not None and not self.quiet():
            await self.hush()
        # Answer first, then the short reason. That order is the point of the mode: he hears
        # what it is before he hears why, so a glance is enough and the why is a bonus. The
        # question itself is never spoken; he is looking straight at it.
        await self.say(f"{answer}. {why}" if why else answer)

    # ── "further more" ──
    async def further(self) -> str:
        """The full explanation of the last answer, from the same screenshot he read."""
        if not self.last_shot:
            return "Nothing to go further on yet, boss."
        try:
            out = await self.look(
                "You explain a question someone is studying. Speak plainly, no lists, no headings.",
                f"{DEEPER}\n\nThe answer you gave was: {self.last_answer}",
                self.last_shot,
                eyes.MEDIA,
            )
        except Exception as e:
            log.exception("further more failed")
            return f"Couldn't get into it, boss: {str(e)[:80]}"
        return out.strip() or "Nothing more to add, boss."
