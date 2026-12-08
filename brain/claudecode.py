"""Claude Code as a worker: big, slow jobs billed to the boss's Claude subscription, not API credit.

Some jobs don't need an answer this second - writing the scripts for a whole slide deck, a
research write-up - and those are the expensive ones. Claude Code's headless mode
(`claude -p`) runs them on his Claude Code login instead of ANTHROPIC_API_KEY.

How a job runs:

  1. The prompt and a small PowerShell script go into a job folder under his data folder.
  2. The script opens in a new Hivetty tab ("Apex: <title>") so he can watch it work. If
     Hivetty isn't running, it runs hidden instead; the job is the same either way.
     The tab closes itself when the job succeeds and stays open (with a Hivetty
     notification) when it fails, so a failure is always there to read.
  3. The script removes ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN from its own environment
     first. If either were set, Claude Code would bill the API key instead of the
     subscription: that one line is the whole point of the exercise.
  4. Claude Code writes its JSON result to a file; Apex waits for the file.

Headless mode never shows the "trust this folder" prompt, and the only tool the job may use
without asking is Read, so a job can never stall waiting for someone to click.

Lean on purpose: no user settings (so no hooks), no MCP servers, no skills, and a short system
prompt of our own. A bare call measured 4.5 s and ~14k tokens of context this way, against
17 s and the whole global CLAUDE.md without it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from memory import data_dir

log = logging.getLogger("brain.claudecode")

MODEL = os.environ.get("APEX_CLAUDE_CODE_MODEL", "opus")
TIMEOUT = float(os.environ.get("APEX_CLAUDE_CODE_TIMEOUT", "900"))
HIVETTY = os.environ.get("APEX_HIVETTY", r"C:\Program Files\Hivetty\bin\hivetty.exe")
USE_HIVETTY = os.environ.get("APEX_USE_HIVETTY", "1").lower() not in ("0", "off", "false", "no")


class ClaudeCodeError(Exception):
    pass


def claude_cli() -> str | None:
    return os.environ.get("APEX_CLAUDE_CLI") or shutil.which("claude")


def available() -> bool:
    return claude_cli() is not None


def hivetty() -> str | None:
    if not USE_HIVETTY:
        return None
    exe = HIVETTY if Path(HIVETTY).is_file() else shutil.which("hivetty")
    return exe or None


def jobs_dir() -> Path:
    return data_dir() / "claude-jobs"


def _ps(s: str) -> str:
    """A PowerShell single-quoted literal."""
    return "'" + s.replace("'", "''") + "'"


def job_script(job: Path, title: str, system: str, add_dirs: list[Path], model: str, notify: str | None) -> str:
    cli = claude_cli() or "claude"
    dirs = " ".join(f"--add-dir {_ps(str(d))}" for d in add_dirs)
    note = (
        f"& {_ps(notify)} notify -t 'Apex' {_ps('Claude Code job failed: ' + title)} 2>$null | Out-Null"
        if notify
        else "$null"
    )
    return f"""$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$Host.UI.RawUI.WindowTitle = {_ps('Apex: ' + title)}
# Bill the Claude subscription, never the API key.
Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_AUTH_TOKEN -ErrorAction SilentlyContinue
Set-Location -LiteralPath {_ps(str(job))}
Write-Host {_ps('Apex -> Claude Code (' + model + '): ' + title)} -ForegroundColor Cyan
Write-Host 'Working... the result appears here when it is done.' -ForegroundColor DarkGray
# The prompt goes in on stdin: Windows PowerShell mangles double quotes inside an argument.
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$out = Get-Content -Raw -Encoding UTF8 -LiteralPath 'prompt.txt' | & {_ps(cli)} -p --output-format json --model {_ps(model)} --no-session-persistence `
  --system-prompt {_ps(system)} --setting-sources project --strict-mcp-config --mcp-config mcp.json `
  --disable-slash-commands --allowedTools Read --disallowedTools 'Bash Edit Write NotebookEdit WebFetch WebSearch Agent' {dirs} 2> 'stderr.txt'
$text = ($out | Out-String)
if (-not $text.Trim()) {{ $text = Get-Content -Raw -ErrorAction SilentlyContinue 'stderr.txt' }}
[System.IO.File]::WriteAllText((Join-Path (Get-Location) 'result.tmp'), $text, [System.Text.UTF8Encoding]::new($false))
Move-Item -Force 'result.tmp' 'result.json'
try {{ $r = $text | ConvertFrom-Json; Write-Host ''; Write-Host $r.result }} catch {{ Write-Host $text }}
Write-Host ''
Write-Host 'Done. Apex has the result; this tab closes itself.' -ForegroundColor Green
if ($text -match '"is_error":\\s*true' -or -not $r) {{ {note} }}
"""


async def run(
    prompt: str,
    title: str,
    system: str = "You are a careful assistant working for Apex, a personal AI. Follow the task exactly.",
    add_dirs: list[Path] | None = None,
    files: list[Path] | None = None,
    model: str | None = None,
    timeout: float = TIMEOUT,
) -> str:
    """Run one headless Claude Code job and return its final text. Raises ClaudeCodeError."""
    if not available():
        raise ClaudeCodeError("Claude Code isn't installed (no `claude` on PATH)")
    model = model or MODEL
    job = jobs_dir() / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    job.mkdir(parents=True, exist_ok=True)
    (job / "prompt.txt").write_text(prompt, encoding="utf-8")
    # Files the job reads go *into* its folder: headless Claude Code can't ask to read elsewhere.
    for f in files or []:
        shutil.copyfile(f, job / f.name)
    # A file, not inline JSON: Windows PowerShell strips the quotes off JSON passed to a program.
    (job / "mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
    hv = hivetty()
    script = job / "job.ps1"
    # BOM: Windows PowerShell 5.1 reads a BOM-less script as the ANSI code page.
    script.write_text(job_script(job, title, system, add_dirs or [], model, hv), encoding="utf-8-sig")
    # Relative on purpose: Hivetty types the command into the tab's shell unquoted, and the
    # user folder has a space in it. Both launches below start in the job folder.
    argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "job.ps1"]
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}

    opened, pane = False, None
    if hv:
        try:
            p = await asyncio.to_thread(
                subprocess.run, [hv, "new-tab", "--json", "--cwd", str(job), "--", *argv],
                capture_output=True, text=True, timeout=15, env=env,
            )
            opened = p.returncode == 0
            if opened:
                try:
                    pane = json.loads(p.stdout).get("pane")
                except (json.JSONDecodeError, AttributeError):
                    pane = None
            if not opened:
                log.warning("hivetty new-tab failed (%s); running the job hidden", (p.stderr or p.stdout).strip()[:160])
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("hivetty unavailable (%s); running the job hidden", e)
    if not opened:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(argv, cwd=job, env=env, creationflags=flags)  # noqa: S603
    log.info("claude code job %s started (%s)", job.name, "hivetty tab" if opened else "hidden")

    result = job / "result.json"
    deadline = time.monotonic() + timeout
    while not result.is_file():
        if time.monotonic() > deadline:
            raise ClaudeCodeError(f"Claude Code took longer than {timeout:.0f}s on: {title}")
        await asyncio.sleep(0.5)
    text = parse(result.read_text(encoding="utf-8", errors="replace"))  # raises: the tab stays open
    if hv and pane:  # it worked and Apex has the answer: tidy the tab away
        await asyncio.to_thread(subprocess.run, [hv, "close", pane], capture_output=True, timeout=15)
    return text


def parse(raw: str) -> str:
    """The final text out of `claude -p --output-format json`, or a clear error."""
    start = raw.find('{"')
    try:
        if start < 0:
            raise json.JSONDecodeError("no JSON", raw, 0)
        # raw_decode: Claude Code can print warnings around the JSON (sign-in expiry, updates).
        data, _ = json.JSONDecoder().raw_decode(raw[start:])
    except json.JSONDecodeError:
        raise ClaudeCodeError(f"Claude Code didn't return JSON: {raw.strip()[:200]}") from None
    if data.get("is_error") or data.get("subtype") not in (None, "success"):
        raise ClaudeCodeError(f"Claude Code failed: {str(data.get('result') or data)[:200]}")
    return str(data.get("result") or "")
