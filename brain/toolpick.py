"""Which tools to send with a quick Groq turn.

Groq's free tier allows 8,000 tokens a minute, and the full tool list is about 4,000 of them: one
or two turns used to spend the whole minute, and the next "Apex?" came back rate-limited. Most
turns are plain talk that needs no tool at all, so a quick turn carries only a small core set plus
whichever tools the words of the request (or the turn just before it) point at.

The Anthropic path keeps every tool: its tool list sits inside the cached prefix, so it is cheap
there, and changing the set from turn to turn would break that cache.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable

ENABLED = os.environ.get("APEX_TOOL_ROUTING", "1").strip().lower() not in ("0", "false", "no", "off")

# Only the big, specialised tools are left out unless asked for. The small controls (shutdown,
# screens, music, opening apps...) stay on every turn: people phrase those too freely to match
# ("disappear for the day", "take me home"), and each one costs only ~100 tokens. These are the
# ~2,000 tokens of long schemas that plain talk never needs. A tool is sent when one of its words
# appears; kept loose on purpose, since a needless tool costs a few hundred tokens while a missing
# one means "I can't do that".
WORDS: dict[str, str] = {
    "set_personality": r"personalit|preset|sidekick|operator|butler|tone|voice|call me|address me|"
    r"sarcas|funny|formal|casual|polite|nicer|be (more|less)|switch to|talk like|attitude",
    "forget": r"forget|remove|delete|wrong|not true|memory",
    "list_files": r"files?|folder|workspace|delete|what'?s in|saved",
    "create_file": r"save|write|file|note|jot",
    "delete_file": r"delete|remove|trash|bin|get rid",
    "focused_window": r"window|focus|typ|where am i",
    "type_text": r"type|write|enter|search for|fill|put in|reply",
    "study_mode": r"study|quiz|question|exam|revis|test me",
    "present_slides": r"slide|deck|present|powerpoint|pptx|pdf",
    "take_control": r"take (over|control)|click|control|for me|yourself|navigate|scroll|go through|sign in|log ?in",
    "stop_control": r"stop|let go|hands off|enough|cancel",
    "create_document": r"document|docx|word|report|letter|draft|essay|write|plan|pdf|cv|resume",
    "send_message": r"whatsapp|telegram|message|text|tell \w+|let \w+ know|dm",
    "send_email": r"e-?mail|mail|send|yes|confirm|go ahead|do it",
    "draft_email": r"e-?mail|mail|draft",
}
_PATTERNS = {name: re.compile(rf"\b(?:{words})", re.IGNORECASE) for name, words in WORDS.items()}


def pick(tools: Iterable[dict[str, Any]], text: str, recent: str = "") -> list[dict[str, Any]]:
    """The tools worth sending for `text`, in their original order.

    `recent` is the last exchange: "yes, send it" names no tool but follows one that asked.
    Every tool not named in WORDS is always sent, so a new tool is never silently unreachable.
    """
    tools = list(tools)
    if not ENABLED:
        return tools
    said = f"{text}\n{recent}"
    out = []
    for t in tools:
        name = t["name"]
        if name not in _PATTERNS or _PATTERNS[name].search(said):
            out.append(t)
    return out
