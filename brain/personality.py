"""Who Apex is today: a personality preset, chosen by voice or in .env, remembered across restarts.

persona.md holds what never changes - what he can do, his rules, how he uses memory. A preset
holds only the voice of it: tone, how he addresses the boss, and which Kokoro voice reads it.
Splitting them means a new personality can never forget a safety rule, because it never had
them to begin with.

Pick one with APEX_PERSONALITY in .env, or say "Apex, switch to operator mode". A choice made
by voice is saved in the data folder and wins over .env until changed again.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

from memory import data_dir

log = logging.getLogger("brain.personality")

HERE = Path(__file__).parent / "personalities"


@dataclass(frozen=True)
class Preset:
    key: str
    name: str
    summary: str
    address: str  # what he calls the boss: "sir", "boss", ...
    voice: str  # Kokoro voice id; the first letter picks the accent (a = American, b = British)
    speed: float  # Kokoro reading speed, 1.0 = natural


PRESETS: dict[str, Preset] = {
    p.key: p
    for p in [
        Preset("butler", "Butler", "Formal British butler. Impeccably polite, unflappable, quietly witty. Calls you sir.",
               "sir", "bm_george", 1.1),
        Preset("sidekick", "Sidekick", "Quick, cocky, sarcastic banter. Roasts you, always has your back. Calls you boss.",
               "boss", "am_michael", 1.15),
        Preset("operator", "Operator", "Tactical and mission-focused. Clipped status reports, zero fluff. Calls you sir.",
               "sir", "am_fenrir", 1.15),
        Preset("chief", "Chief of Staff", "Executive and proactive. Priorities first, keeps you on schedule, flags risks.",
               "boss", "af_heart", 1.1),
        Preset("mentor", "Mentor", "Calm coach. Asks the sharp question, pushes you to grow, holds you accountable.",
               "boss", "am_puck", 1.05),
        Preset("noir", "Noir", "Calm, sharp, a little dark. Dry wit, few words, quietly loyal. Calls you boss.",
               "boss", "am_fenrir", 1.05),
        Preset("companion", "Companion", "Warm, upbeat and friendly. Casual, encouraging, easy to talk to.",
               "boss", "af_bella", 1.1),
    ]
}
DEFAULT = "butler"

# Spoken names people use for each preset, so "switch to tactical mode" lands on operator.
ALIASES = {
    "butler": "butler", "jarvis": "butler", "formal": "butler", "british": "butler", "classic": "butler",
    "sidekick": "sidekick", "sarcastic": "sidekick", "funny": "sidekick", "stark": "sidekick", "witty": "sidekick",
    "operator": "operator", "tactical": "operator", "military": "operator", "soldier": "operator", "combat": "operator",
    "chief": "chief", "chief of staff": "chief", "executive": "chief", "assistant": "chief", "secretary": "chief",
    "mentor": "mentor", "coach": "mentor", "teacher": "mentor",
    "noir": "noir", "dark": "noir", "boogeyman": "noir",
    "companion": "companion", "friend": "companion", "friendly": "companion", "warm": "companion", "casual": "companion",
}


def state_file() -> Path:
    return data_dir() / "personality.json"


def resolve(name: str | None) -> str | None:
    """A preset key from anything the boss might call it, or None."""
    if not name:
        return None
    n = re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", name.lower())).strip()
    n = re.sub(r"\b(the|mode|personality|persona|one|style|voice)\b", " ", n)
    n = re.sub(r"\s+", " ", n).strip()
    if n in PRESETS:
        return n
    if n in ALIASES:
        return ALIASES[n]
    for word in n.split():
        if word in ALIASES:
            return ALIASES[word]
    return None


class Personality:
    def __init__(self, path: Path | None = None):
        self.path = path or state_file()
        self.key = self._initial()

    def _initial(self) -> str:
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8")).get("personality")
            if saved in PRESETS:
                return saved
        except (OSError, ValueError):
            pass
        env = resolve(os.environ.get("APEX_PERSONALITY"))
        if os.environ.get("APEX_PERSONALITY") and env is None:
            log.warning("APEX_PERSONALITY=%r is not a known personality; using %s",
                        os.environ.get("APEX_PERSONALITY"), DEFAULT)
        return env or DEFAULT

    @property
    def preset(self) -> Preset:
        return PRESETS[self.key]

    @property
    def address(self) -> str:
        """APEX_ADDRESS (e.g. your first name) overrules the preset's own form of address."""
        return (os.environ.get("APEX_ADDRESS") or "").strip() or self.preset.address

    @property
    def voice(self) -> str:
        return os.environ.get("KOKORO_VOICE") or self.preset.voice

    @property
    def speed(self) -> float:
        env = os.environ.get("KOKORO_SPEED")
        try:
            return float(env) if env else self.preset.speed
        except ValueError:
            return self.preset.speed

    def set(self, name: str) -> Preset | None:
        key = resolve(name)
        if key is None:
            return None
        self.key = key
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"personality": key}), encoding="utf-8")
        except OSError as e:
            log.warning("couldn't save the personality choice: %s", e)
        log.info("personality: %s", key)
        return self.preset

    def prompt(self) -> str:
        """The tone half of the system prompt for the current preset."""
        try:
            body = (HERE / f"{self.key}.md").read_text(encoding="utf-8").strip()
        except OSError:
            body = f"# Personality: {self.preset.name}\n{self.preset.summary}"
        addr = self.address
        return body.replace("{address}", addr) + (
            f'\n\nAddress him as "{addr}" now and then - not in every reply.'
        )

    def addressed(self, text: str) -> str:
        """Swap the built-in lines' "boss" for whatever this personality calls him.

        Only the vocative is touched - ", boss", "Boss, ...", "Okay boss" - so "my boss at work"
        survives intact. With the default form of address there is nothing to do.
        """
        addr = self.address
        if not text or addr.lower() == "boss":
            return text
        cap = addr[:1].upper() + addr[1:]
        out = re.sub(r"(?<=,\s)boss\b", addr, text)
        out = re.sub(r"\b(Okay|Alright|Hello|Hey|Welcome back|Welcome|Yes|Sure|Later|Thanks)\s+boss\b",
                     lambda m: f"{m.group(1)} {addr}", out)
        out = re.sub(r"(^|(?<=[.!?]\s))Boss,", lambda m: f"{m.group(1)}{cap},", out)
        return out


def catalogue() -> str:
    """Every preset, for the help card and for the model to read out."""
    return "\n".join(f"- {p.key}: {p.summary}" for p in PRESETS.values())
