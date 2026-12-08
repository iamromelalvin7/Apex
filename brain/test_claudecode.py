"""Claude Code jobs and the paced cutting for the local voice."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import claudecode
from freevoice import Pace, paced_chunks, paced_piece


# ── Claude Code ──


def test_parse_success():
    raw = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Apex link OK"})
    assert claudecode.parse(raw) == "Apex link OK"


def test_parse_skips_noise_before_json():
    raw = "some warning\n" + json.dumps({"subtype": "success", "is_error": False, "result": "ok"})
    assert claudecode.parse(raw) == "ok"


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps({"subtype": "error_max_turns", "is_error": True, "result": "nope"}),
        "claude.CMD : Error: Invalid MCP configuration",
    ],
)
def test_parse_failure_raises(raw):
    with pytest.raises(claudecode.ClaudeCodeError):
        claudecode.parse(raw)


def test_job_script_bills_the_subscription(tmp_path: Path):
    s = claudecode.job_script(tmp_path, "deck", "sys", [tmp_path / "deck"], "opus", None)
    # The API key must be gone before claude runs, or it bills the key instead.
    assert s.index("Remove-Item Env:ANTHROPIC_API_KEY") < s.index(" -p --output-format json")
    assert "Remove-Item Env:ANTHROPIC_AUTH_TOKEN" in s
    # Lean and safe: no user hooks or MCP servers, read-only tools.
    assert "--setting-sources project" in s and "--mcp-config mcp.json" in s
    assert "--allowedTools Read" in s and "Bash Edit Write" in s
    assert "--add-dir" in s and "--model 'opus'" in s


def test_job_script_quotes_awkward_text(tmp_path: Path):
    s = claudecode.job_script(tmp_path, "Romel's deck", "it's fine", [], "opus", None)
    assert "Romel''s deck" in s and "it''s fine" in s


def test_run_falls_back_to_hidden_without_hivetty(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_DATA", str(tmp_path))
    monkeypatch.setattr(claudecode, "hivetty", lambda: None)
    monkeypatch.setattr(claudecode, "claude_cli", lambda: "claude")
    started = {}

    def fake_popen(argv, cwd, env, creationflags):
        started.update(argv=argv, cwd=Path(cwd), env=env)
        (Path(cwd) / "result.json").write_text(json.dumps({"subtype": "success", "is_error": False, "result": "done"}))

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    monkeypatch.setattr(claudecode.subprocess, "Popen", fake_popen)
    import asyncio

    assert asyncio.run(claudecode.run("hi", "t", timeout=5)) == "done"
    assert started["argv"][-1] == "job.ps1"  # relative: the path has a space in it
    assert "ANTHROPIC_API_KEY" not in started["env"]
    assert (started["cwd"] / "mcp.json").is_file()


# ── Paced pieces for Kokoro ──

TEXT = (
    "I've looked through the three sources, and the short version is that the deadline moved "
    "to Friday, so you have two extra days. The client also wants a revised budget by Monday, "
    "which means we should draft it tomorrow morning. Shall I block out time?"
)


def test_paced_chunks_keep_every_word():
    assert " ".join(paced_chunks(TEXT, Pace())).split() == TEXT.split()


def test_paced_opening_is_short_and_later_pieces_stay_bounded():
    pieces = paced_chunks(TEXT, Pace())
    assert len(pieces[0]) <= 40
    assert all(len(p) <= Pace().cap * 1.2 for p in pieces)


def test_paced_opening_never_a_lone_word():
    first = paced_chunks("Certainly. The capital of Australia is Canberra, not Sydney.", Pace())[0]
    assert first != "Certainly."


def test_paced_piece_waits_for_more_text_while_streaming():
    assert paced_piece("Right away", 30, done=False, first=True) == ("", "Right away")
    assert paced_piece("Right away", 30, done=True, first=True) == ("Right away", "")
