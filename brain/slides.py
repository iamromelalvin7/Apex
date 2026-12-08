"""Presentation mode: Apex explains the boss's slides out loud, in time with him.

Two halves, and the split is the whole design:

  Prepare (once, before the talk). The deck goes to Claude Code (claudecode.py: billed to the
  Claude subscription, not API credit), which reads the *whole* deck and writes a short spoken
  explanation for every slide. Reading it whole is what makes it accurate: each script knows
  what came before and what comes next, which no slide-at-a-time screenshot reader can.
  Every slide is also rendered to a small grey fingerprint (the same one study mode uses).
  All of it is cached by the file's hash, so the same deck is free the second time.

  Present (live). No model is in the loop at all. Apex fingerprints the screen a few times a
  second, finds the slide it matches, and the moment a new slide has settled he speaks its
  script. Recognising the slide costs ~2 ms, so the only wait is his voice starting.

  Questions mid-talk ("go deeper on this", "explain that chart") send the current slide image
  and its script to the vision model, which is the one paid call, and only when asked.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

import claudecode
import eyes
from memory import data_dir

log = logging.getLogger("brain.slides")

POLL = float(os.environ.get("APEX_SLIDES_POLL", "0.25"))
SETTLE = int(os.environ.get("APEX_SLIDES_SETTLE", "2"))  # matching polls before he speaks
# A rendered slide against the same slide on screen differs by font smoothing and scaling only:
# measured well under this. Different slides on one template differ by more than MARGIN allows.
MATCH = float(os.environ.get("APEX_SLIDES_MATCH", "0.05"))
MARGIN = 0.8  # the best slide must beat the runner-up by this ratio, or it is a guess
RENDER_EDGE = 1280
# Finer than study mode's 48: slides on one template differ only in their text, and at 48 two
# text-only slides came within 20% of each other; 128 roughly doubles the gap. A whole
# sense, screen capture included, measured 63 ms.
GRID = 128
DECK_TYPES = (".pdf", ".pptx", ".ppt", ".key")

SYSTEM = (
    "You are writing the spoken commentary for a slide presentation. A voice assistant will read "
    "your words aloud, live, while the presenter shows each slide. Be accurate above all: explain "
    "only what is on the slides and what follows directly from it; never invent numbers or facts."
)

PROMPT = """Read the whole presentation in the PDF file {pdf} (it is in your working folder).
It has {n} slides. Read every page (use the Read tool's pages parameter, 20 pages at a time).

Then write a spoken explanation for every slide, 1 to {n}:
- 40 to 90 words each; a title or section slide can be one or two sentences.
- Explain the slide, don't read it out: what it means, why it matters, and how it connects
  to the slides around it. Walk through any chart, table or diagram: what to look at first.
- Plain spoken English: no markdown, bullets, emoji or symbols; numbers as they are said.
- Don't open with "This slide shows" or the slide number.

Reply with ONLY this JSON, no other text:
{{"title": "<deck title>", "slides": [{{"n": 1, "script": "..."}}, ...]}}"""

DEEPER_SYSTEM = (
    "You are explaining one slide of a presentation, out loud, to an audience. Spoken words "
    "only: no markdown or lists. Be accurate: say only what the slide supports."
)


class SlidesError(Exception):
    pass


# ── the deck ──


def decks_dir() -> Path:
    return data_dir() / "decks"


def find_deck() -> Path | None:
    """The deck he most likely means: the one open in PowerPoint, else the newest deck file."""
    open_now = powerpoint_open()
    if open_now:
        return open_now
    home = Path.home()
    best: tuple[float, Path] | None = None
    for root in (home / "Desktop", home / "Downloads", home / "Documents"):
        if not root.is_dir():
            continue
        for depth in ("*", "*/*"):
            for p in root.glob(depth):
                if p.suffix.lower() in DECK_TYPES and p.is_file() and not p.name.startswith("~$"):
                    t = p.stat().st_mtime
                    if best is None or t > best[0]:
                        best = (t, p)
    return best[1] if best else None


def powerpoint_open() -> Path | None:
    """The presentation PowerPoint has in front, if it is running. Never starts PowerPoint."""
    if os.name != "nt":
        return None
    ps = (
        "try { $pp = [Runtime.InteropServices.Marshal]::GetActiveObject('PowerPoint.Application');"
        " $pp.ActivePresentation.FullName } catch { }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    p = Path(out) if out else None
    return p if p and p.is_file() else None


def to_pdf(src: Path, dest: Path) -> Path:
    """A deck as PDF. PowerPoint does the converting for .pptx (it is installed with Office)."""
    if src.suffix.lower() == ".pdf":
        dest.write_bytes(src.read_bytes())
        return dest
    ps = (
        "$pp = New-Object -ComObject PowerPoint.Application;"
        f" $p = $pp.Presentations.Open('{_q(src)}', $true, $false, $false);"
        f" $p.SaveAs('{_q(dest)}', 32); $p.Close()"
    )
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=180,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if not dest.is_file():
        raise SlidesError(f"couldn't turn {src.name} into a PDF: {(r.stderr or r.stdout).strip()[:200]}")
    return dest


def _q(p: Path) -> str:
    return str(p).replace("'", "''")


def render(pdf: Path, out: Path) -> list[Path]:
    """Every page as a PNG, longest edge RENDER_EDGE."""
    import pypdfium2 as pdfium

    out.mkdir(parents=True, exist_ok=True)
    doc = pdfium.PdfDocument(str(pdf))
    pages = []
    try:
        for i in range(len(doc)):
            page = doc[i]
            w, h = page.get_size()
            img = page.render(scale=RENDER_EDGE / max(w, h)).to_pil()
            path = out / f"{i + 1:03d}.png"
            img.convert("RGB").save(path)
            pages.append(path)
    finally:
        doc.close()
    return pages


def slide_print(img: Image.Image, screen: tuple[int, int]) -> np.ndarray:
    """A slide's fingerprint as it looks in a full-screen slideshow on this screen.

    The slideshow letterboxes the slide in black to fit the screen's shape, so the slide is
    placed the same way before it is reduced: then it compares straight against eyes.sense().
    """
    sw, sh = screen
    scale = min(sw / img.width, sh / img.height)
    w, h = max(1, round(img.width * scale)), max(1, round(img.height * scale))
    canvas = Image.new("RGB", (sw, sh), "black")
    canvas.paste(img.convert("RGB").resize((w, h), Image.BILINEAR), ((sw - w) // 2, (sh - h) // 2))
    return grey(canvas)


def grey(img: Image.Image) -> np.ndarray:
    small = img.reduce(4) if min(img.size) >= 4 * GRID else img
    return np.asarray(small.convert("L").resize((GRID, GRID), Image.BOX), dtype=np.float32) / 255.0


def sense(which: int | None) -> np.ndarray:
    return grey(eyes._capture(eyes.SCREEN if which is None else which))


def screen_size(which: int | None) -> tuple[int, int]:
    img = eyes._capture(eyes.SCREEN if which is None else which)
    return img.size


def parse_scripts(raw: str, n: int) -> list[str]:
    """Claude Code's JSON, as one script per slide. Missing slides get an empty script."""
    a, b = raw.find("{"), raw.rfind("}")
    if a < 0 or b < a:
        raise SlidesError(f"no JSON in the deck scripts: {raw[:160]}")
    try:
        data = json.loads(raw[a : b + 1])
    except json.JSONDecodeError as e:
        raise SlidesError(f"the deck scripts weren't valid JSON ({e})") from None
    out = [""] * n
    for s in data.get("slides", []):
        try:
            i = int(s.get("n", 0)) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= i < n:
            out[i] = re.sub(r"\s+", " ", str(s.get("script", ""))).strip()
    if not any(out):
        raise SlidesError("the deck scripts came back empty")
    return out


class Deck:
    def __init__(self, folder: Path, title: str, scripts: list[str], pages: list[Path]):
        self.folder, self.title, self.scripts, self.pages = folder, title, scripts, pages
        self.prints: np.ndarray | None = None
        self.printed_for: tuple[int, int] | None = None

    def __len__(self) -> int:
        return len(self.scripts)

    def fingerprints(self, screen: tuple[int, int]) -> np.ndarray:
        if self.prints is None or self.printed_for != screen:
            self.prints = np.stack([slide_print(Image.open(p), screen) for p in self.pages])
            self.printed_for = screen
        return self.prints


async def prepare(src: Path, run: Callable[..., Awaitable[str]] = claudecode.run) -> Deck:
    """Turn a deck file into scripts + slide images. Cached by content, so a repeat is free."""
    digest = hashlib.sha256(src.read_bytes()).hexdigest()[:16]
    folder = decks_dir() / digest
    folder.mkdir(parents=True, exist_ok=True)
    cache = folder / "scripts.json"
    pdf = folder / "deck.pdf"
    if not pdf.is_file():
        await asyncio.to_thread(to_pdf, src, pdf)
    pages = sorted((folder / "slides").glob("*.png")) or await asyncio.to_thread(render, pdf, folder / "slides")
    if cache.is_file():
        data = json.loads(cache.read_text(encoding="utf-8"))
        return Deck(folder, data["title"], data["scripts"], pages)
    raw = await run(
        PROMPT.format(pdf=pdf.name, n=len(pages)),
        f"slides: {src.stem}",
        system=SYSTEM,
        files=[pdf],
    )
    scripts = parse_scripts(raw, len(pages))
    title = src.stem
    try:
        title = json.loads(raw[raw.find("{") : raw.rfind("}") + 1]).get("title") or title
    except json.JSONDecodeError:
        pass
    cache.write_text(json.dumps({"title": title, "source": str(src), "scripts": scripts}, indent=1), encoding="utf-8")
    return Deck(folder, title, scripts, pages)


def match(prints: np.ndarray, now: np.ndarray, current: int | None) -> int | None:
    """Which slide is on screen, or None if it isn't clearly one of them.

    The slide next to the current one gets the benefit of the doubt on a close call: that is
    where a presenter almost always goes.
    """
    d = np.abs(prints - now[None]).mean(axis=(1, 2))
    order = np.argsort(d)
    best = int(order[0])
    if d[best] > MATCH:
        return None
    if len(order) == 1:
        return best
    second = int(order[1])
    if d[best] <= d[second] * MARGIN:
        return best
    if current is not None and {best, second} & {current + 1, current - 1, current}:
        near = [i for i in (best, second) if abs(i - current) <= 1]
        return near[0] if near else None
    return None


# ── live ──


class Presenter:
    def __init__(
        self,
        say: Callable[[str], Awaitable[None]],
        emit: Callable[[str, dict[str, Any]], Awaitable[None]],
        look: Callable[..., Awaitable[str]],
        hush: Callable[[], Awaitable[None]] | None = None,
        screen: int | None = None,
    ):
        self.say, self.emit, self.look, self.hush, self.screen = say, emit, look, hush, screen
        self.deck: Deck | None = None
        self.on = False
        self.current: int | None = None
        self.task: asyncio.Task[None] | None = None
        self.preparing: asyncio.Task[None] | None = None
        self.speaking: asyncio.Task[None] | None = None

    async def start(self, path: str | None = None) -> str:
        """Find and prepare the deck (in the background), then follow along. Returns a line."""
        if not eyes.HAVE_EYES:
            return "I can't see your screen, boss, so I can't follow your slides."
        src = Path(path).expanduser() if path else await asyncio.to_thread(find_deck)
        if not src or not src.is_file():
            return "I couldn't find your deck, boss. Open it in PowerPoint or tell me where the file is."
        if self.preparing and not self.preparing.done():
            return "Still reading the deck, boss."
        self.preparing = asyncio.create_task(self._prepare_then_follow(src))
        return f"Reading {src.stem} now, boss. I'll tell you when I'm ready; start the slideshow whenever you like."

    async def _prepare_then_follow(self, src: Path) -> None:
        t = time.monotonic()
        try:
            self.deck = await prepare(src)
        except (SlidesError, claudecode.ClaudeCodeError, OSError) as e:
            log.warning("deck prep failed: %s", e)
            await self.say("I couldn't read that deck, boss. " + str(e)[:120])
            return
        log.info("deck %r ready: %d slides in %.0fs", self.deck.title, len(self.deck), time.monotonic() - t)
        await self.emit("ui.slides", {"on": True, "title": self.deck.title, "slides": len(self.deck)})
        self.on, self.current = True, None
        self.task = asyncio.create_task(self._follow())
        await self.say(f"Ready, boss: {len(self.deck)} slides. Put it in slideshow and I'll take it from there.")

    async def stop(self) -> str:
        self.on = False
        for t in (self.task, self.preparing, self.speaking):
            if t and not t.done():
                t.cancel()
        self.task = self.preparing = self.speaking = None
        await self.emit("ui.slides", {"on": False})
        return "Presentation mode off, boss."

    async def _follow(self) -> None:
        assert self.deck is not None
        size = await asyncio.to_thread(screen_size, self.screen)
        prints = await asyncio.to_thread(self.deck.fingerprints, size)
        seen, held = None, 0
        while self.on:
            await asyncio.sleep(POLL)
            try:
                now = await asyncio.to_thread(sense, self.screen)
            except eyes.Blind:
                await asyncio.sleep(2)
                continue
            hit = match(prints, now, self.current)
            if hit is None or hit == self.current:
                seen, held = hit, 0
                continue
            held = held + 1 if hit == seen else 1
            seen = hit
            if held >= SETTLE:
                await self._speak_slide(hit)

    async def _speak_slide(self, i: int) -> None:
        assert self.deck is not None
        self.current = i
        await self.emit("ui.slides", {"on": True, "slide": i + 1, "slides": len(self.deck)})
        if self.speaking and not self.speaking.done():
            if self.hush:
                await self.hush()  # he has moved on: stop explaining the last slide
            self.speaking.cancel()
        script = self.deck.scripts[i]
        if script:
            self.speaking = asyncio.create_task(self.say(script))

    async def again(self) -> str | None:
        if not self.deck or self.current is None:
            return None
        return self.deck.scripts[self.current] or None

    async def deeper(self, ask: str = "") -> str | None:
        """A closer explanation of the slide on screen: the one model call, only when asked."""
        if not self.deck or self.current is None:
            return None
        png = self.deck.pages[self.current].read_bytes()
        prompt = (
            f"The audience heard this about the slide: {self.deck.scripts[self.current]}\n\n"
            f"Now {ask.strip() or 'go deeper'}: explain it more fully, in about 120 words."
        )
        return await self.look(DEEPER_SYSTEM, prompt, png, "image/png")


ON = re.compile(
    r"\b(present(ation)?\s*mode(\s*on)?|explain\s+my\s+(slides|deck|presentation)|"
    r"(present|follow|narrate)\s+(my|the)\s+(slides|deck|presentation)|load\s+my\s+(slides|deck))\b",
    re.I,
)
OFF = re.compile(r"\b(stop\s+presenting|presentation\s*mode\s*off|(exit|end|leave)\s+presentation(\s*mode)?)\b", re.I)
AGAIN = re.compile(r"\b(repeat|again)\b.*\b(slide|that)\b|\b(say|explain)\s+(that|this)\s+(slide\s+)?again\b", re.I)
DEEPER = re.compile(r"\b(go\s+deeper|explain\s+(that|this)\s+(chart|graph|table|diagram|part|slide)|more\s+on\s+this)\b", re.I)


def wanted(text: str, on: bool) -> str | None:
    t = text.strip()
    if OFF.search(t):
        return "off"
    if ON.search(t):
        return "on"
    if on and AGAIN.search(t):
        return "again"
    if on and DEEPER.search(t):
        return "deeper"
    return None
