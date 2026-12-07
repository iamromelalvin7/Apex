"""Terminal access: he can run shell commands on the boss's machine, and say what came back.

This is the most dangerous thing he can do, and he does it on the strength of speech-to-text,
which mishears, in a room where the television also talks. So there are three tiers:

  * Read-only commands ("ls", "df -h", "git status") run at once. Looking costs nothing.
  * Everything else is two-step, and the second step must come from the boss in a *later* turn.
    The model saying confirmed=true is not enough on its own - it has been seen setting that on
    the first call - so arming records which turn it happened in, and only a fresh sentence from
    the boss can fire it. That fresh sentence is his "yes".
  * Some things are refused outright: sudo (it needs a password he must never hold - the boss
    runs those himself) and the handful of commands that destroy a machine in one line.

Commands run through bash in the boss's home folder, with no stdin, a time limit, and only the
tail of the output kept: enough to answer "did it work", never a 10 MB log read aloud.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

log = logging.getLogger("brain.terminal")

TIMEOUT = float(os.environ.get("BOOGEYMAN_TERMINAL_TIMEOUT", "60"))
MAX_OUTPUT = 3000  # characters of output handed back to the model
ARM_WINDOW = 90.0  # seconds an armed command stays ready for the boss's yes
ON = os.environ.get("BOOGEYMAN_TERMINAL", "1").lower() not in ("0", "off", "false", "no")


class Refused(Exception):
    """A command he won't run; the message is said to the boss."""


# Bumped by main for every sentence the boss says. Confirmation must arrive in a later turn
# than the one that armed the command, which is what makes it the boss's yes and not the model's.
_turn = 0
_armed: dict[str, tuple[int, float]] = {}  # command -> (turn armed in, when)


def new_turn() -> None:
    global _turn
    _turn += 1


# Programs that only look. A command made only of these, with no way to write or chain, runs
# without asking.
READ_ONLY = {
    "ls", "pwd", "whoami", "id", "uname", "hostname", "uptime", "date", "cal", "df", "du", "free",
    "lsblk", "lscpu", "lsusb", "lspci", "nproc", "ps", "pgrep", "which", "whereis", "type", "file",
    "stat", "wc", "head", "tail", "cat", "tree", "echo", "ip", "ifconfig",
    "ping", "nslookup", "dig", "host", "sensors", "nvidia-smi", "lsb_release", "neofetch", "fastfetch",
    "python3", "python", "node", "npm", "pip", "pip3", "git", "apt", "apt-cache", "dpkg", "snap",
    "flatpak", "systemctl", "journalctl", "pactl", "xrandr", "find", "grep", "locate",
}
# Those that only look *with the right subcommand*. Anything else they do needs a yes.
READ_ONLY_SUB = {
    "git": {"status", "log", "diff", "branch", "show", "remote", "rev-parse", "describe", "tag", "shortlog", "blame"},
    "apt": {"list", "search", "show", "policy"},
    "apt-cache": {"search", "show", "policy", "depends", "rdepends"},
    "dpkg": {"-l", "-L", "-s", "--list", "--status", "--listfiles"},
    "snap": {"list", "info", "find"},
    "flatpak": {"list", "info", "search"},
    "systemctl": {"status", "list-units", "list-unit-files", "is-active", "is-enabled"},
    "pip": {"list", "show", "freeze", "--version"},
    "pip3": {"list", "show", "freeze", "--version"},
    "npm": {"list", "ls", "view", "outdated", "--version", "-v"},
    "python3": {"--version", "-V"},
    "python": {"--version", "-V"},
    "node": {"--version", "-v"},
    "pactl": {"list", "info", "get-sink-volume", "get-source-volume", "get-sink-mute", "get-source-mute"},
    "xrandr": {"--query", "-q", "--listmonitors"},
    "ping": None,  # any arguments, but see PING_COUNT
    "find": None,  # checked for -delete / -exec below
}
# Chaining, redirection and substitution turn a harmless first word into anything at all.
SHELL_SPECIAL = re.compile(r"[;&|<>`$]|\$\(|\n")
# Looking at these still needs a yes: their contents would go to the model provider.
SECRETS = re.compile(r"\.ssh|\.gnupg|\.env\b|id_rsa|id_ed25519|shadow|\.netrc|\.aws|credentials|\.password-store|keyring", re.I)
FIND_WRITES = re.compile(r"(^|\s)-(delete|exec|execdir|ok|okdir|fprint|fprintf|fls)\b")

# Never, confirmed or not.
NEEDS_PASSWORD = re.compile(r"(^|[;&|]\s*|\s)(sudo|su|pkexec|doas)(\s|$)")
DESTRUCTIVE = re.compile(
    r"rm\s+(-[a-zA-Z]*\s+)*(/|~|\$HOME|/\*|~/\*|\.\.?)(\s|/?$)"  # rm -rf / ~ . ..
    r"|\bmkfs(\.\w+)?\b|\bdd\b.*\bof=/dev/|>\s*/dev/(sd|nvme|hd|mmcblk)"
    r"|:\(\)\s*\{|\b(shutdown|reboot|poweroff|halt|init\s+0|init\s+6)\b"
    r"|\bchmod\s+(-R\s+)?[0-7]*777\s+/(\s|$)|\bchown\s+-R\s+\S+\s+/(\s|$)"
    r"|(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba|z|da)?sh\b"
    r"|\bkillall\s+-9\b|\bkill\s+-9\s+(-1|1)\b|\bcrontab\s+-r\b"
    r"|\bgit\s+push\b[^\n]*(--force|-f)\b"
)


def is_read_only(command: str) -> bool:
    if SHELL_SPECIAL.search(command) or SECRETS.search(command):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if not words or words[0] not in READ_ONLY:
        return False
    prog = words[0]
    if prog == "find":
        return not FIND_WRITES.search(command)
    if prog == "ping":
        return "-c" in words  # an endless ping would just sit there until the timeout
    allowed = READ_ONLY_SUB.get(prog, "any")
    if allowed == "any":
        return True
    return len(words) > 1 and words[1] in allowed  # type: ignore[operator]


def check(command: str) -> str:
    """The command as it will be run, or Refused."""
    cmd = " ".join(str(command or "").strip().splitlines()).strip()
    if not cmd:
        raise Refused("you didn't say what to run")
    if len(cmd) > 1000:
        raise Refused("that command is too long to run by voice")
    if NEEDS_PASSWORD.search(cmd):
        raise Refused(
            "that needs your password, and I never hold it. Run it yourself in a terminal: " + cmd
        )
    if DESTRUCTIVE.search(cmd):
        raise Refused("that command can wreck the machine, so I won't run it, even if you say yes")
    return cmd


# The brain's own environment carries every API key from .env. A command he runs must never
# inherit them: "printenv", or any script that phones home, would hand them over.
SECRET_VAR = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|^EMAIL_|^SMTP_", re.I)


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not SECRET_VAR.search(k)}
    env.update({"DEBIAN_FRONTEND": "noninteractive", "GIT_TERMINAL_PROMPT": "0", "PAGER": "cat", "GIT_PAGER": "cat"})
    return env


def _run(cmd: str) -> str:
    log.info("terminal: running %r", cmd)
    t0 = time.monotonic()
    try:
        p = subprocess.run(
            ["bash", "-lc", cmd],
            cwd=str(Path.home()),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            env=clean_env(),
        )
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") if isinstance(e.stdout, str) else ""
        return f"Still running after {TIMEOUT:.0f}s, so I stopped waiting. Output so far:\n{out[-MAX_OUTPUT:]}"
    out = (p.stdout or "") + (("\n[stderr]\n" + p.stderr) if p.stderr.strip() else "")
    out = out.strip() or "(no output)"
    if len(out) > MAX_OUTPUT:
        out = "...(earlier output cut)...\n" + out[-MAX_OUTPUT:]
    log.info("terminal: exit %d after %.1fs", p.returncode, time.monotonic() - t0)
    return f"Exit code {p.returncode}.\n{out}"


def run_command(command: str, confirmed: bool = False) -> str:
    if not ON:
        raise Refused("terminal access is switched off (BOOGEYMAN_TERMINAL=0)")
    cmd = check(command)
    if is_read_only(cmd):
        return _run(cmd)

    armed = _armed.get(cmd)
    fresh = armed is not None and time.monotonic() - armed[1] < ARM_WINDOW
    later = armed is not None and _turn > armed[0]
    if not (confirmed and fresh and later):
        if not fresh:
            _armed[cmd] = (_turn, time.monotonic())
        return (
            f"Not run yet. This command changes things, so the boss must approve it first. "
            f"Ask him exactly this: 'I'm about to run {cmd!r} in the terminal. Go ahead, boss?' "
            "Then stop and wait for his answer. Only if he says yes, call run_command again with the "
            "same command and confirmed=true."
        )
    _armed.pop(cmd, None)
    return _run(cmd)
