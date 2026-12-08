"""Presentation mode: deck prep, slide recognition and the voice triggers."""

from __future__ import annotations

import asyncio
import io
import json

import numpy as np
import pytest
from PIL import Image, ImageDraw

import slides


def make_deck(path, n=5):
    imgs = []
    for i in range(n):
        im = Image.new("RGB", (1600, 900), "white")
        d = ImageDraw.Draw(im)
        d.rectangle([0, 0, 1600, 110], fill=(20, 40, 90))
        d.text((60, 40), f"Part {i + 1}", fill="white")
        for j in range(4):
            d.rectangle([90, 200 + j * 120, 300 + ((i * 3 + j) % 7) * 150, 240 + j * 120], fill="black")
        imgs.append(im)
    imgs[0].save(path, save_all=True, append_images=imgs[1:])
    return imgs


def on_screen(im, screen=(1920, 1080)):
    canvas = Image.new("RGB", screen, "black")
    canvas.paste(im.resize(screen, Image.LANCZOS), (0, 0))
    buf = io.BytesIO()
    canvas.save(buf, "JPEG", quality=70)
    return slides.grey(Image.open(io.BytesIO(buf.getvalue())))


def test_parse_scripts_fills_by_number():
    raw = 'Here you go:\n{"title": "T", "slides": [{"n": 2, "script": "two  words"}, {"n": 1, "script": "one"}]}'
    assert slides.parse_scripts(raw, 3) == ["one", "two words", ""]


@pytest.mark.parametrize("raw", ["no json here", '{"slides": []}', "{broken"])
def test_parse_scripts_rejects_bad_output(raw):
    with pytest.raises(slides.SlidesError):
        slides.parse_scripts(raw, 2)


def test_prepare_renders_matches_and_caches(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_DATA", str(tmp_path / "data"))
    deck = tmp_path / "talk.pdf"
    imgs = make_deck(deck)
    calls = []

    async def fake_run(prompt, title, system, files):
        calls.append(prompt)
        assert "5 slides" in prompt and files[0].name == "deck.pdf"
        return json.dumps({"title": "Talk", "slides": [{"n": i + 1, "script": f"Script {i + 1}"} for i in range(5)]})

    d = asyncio.run(slides.prepare(deck, run=fake_run))
    assert d.title == "Talk" and d.scripts[2] == "Script 3" and len(d.pages) == 5
    prints = d.fingerprints((1920, 1080))
    for i, im in enumerate(imgs):
        assert slides.match(prints, on_screen(im), None) == i
    blank = np.full((slides.GRID, slides.GRID), 0.1, dtype=np.float32)
    assert slides.match(prints, blank, 2) is None
    # Same file again: no second Claude Code job.
    asyncio.run(slides.prepare(deck, run=fake_run))
    assert len(calls) == 1


@pytest.mark.parametrize(
    "text,on,want",
    [
        ("Apex, explain my slides", False, "on"),
        ("presentation mode", False, "on"),
        ("stop presenting", True, "off"),
        ("say that again", True, "again"),
        ("go deeper on this", True, "deeper"),
        ("go deeper on this", False, None),
        ("what's the weather", True, None),
    ],
)
def test_wanted(text, on, want):
    assert slides.wanted(text, on) == want
