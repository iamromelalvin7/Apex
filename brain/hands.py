"""The Boogeyman's hands: apps, links, files and documents, music, and the raw mouse and keyboard.

The raw mouse and keyboard functions (click, press_combo, type_raw...) are only called by the
take-control loop in control.py, which looks at the screen before every action. The chat brain
never gets a "click at x,y" tool of its own: it would be clicking blind.

He hears you through a microphone and decides with a language model, so both of those can be
wrong. Three rules keep a mis-heard sentence from doing real damage:

  1. File work is confined to one workspace folder (BOOGEYMAN_WORKSPACE, default ~/Boogeyman).
     Anything that resolves outside it is refused, symlinks included.
  2. Deleting is two-step and the gate is enforced here, not in the prompt: the first call only
     arms it and hands back the question to ask. The real delete needs a second call for the
     same path within ARM_WINDOW seconds, and moves the file into .trash instead of destroying
     it, so "undo" is always possible.
  3. Closing an app refuses anything protected: the shell, the desktop, and the Boogeyman itself.

Opening never goes through a shell, so nothing the model says can be parsed as shell syntax.
"""

from __future__ import annotations

import logging
import os
import platform
import re
import shutil
import subprocess
import time
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("brain.hands")

WINDOWS = platform.system() == "Windows"
ARM_WINDOW = 60.0  # seconds an armed deletion stays valid
MAX_WRITE = 200_000  # characters accepted in one create_file
MAX_LIST = 60  # entries returned by list_files

# Spoken names mapped to what to actually launch. Anything else is tried as a command name.
ALIASES: dict[str, dict[str, str]] = {
    "windows": {
        "browser": "msedge", "edge": "msedge", "chrome": "chrome", "firefox": "firefox",
        "brave": "brave", "notepad": "notepad", "notes": "notepad", "calculator": "calc",
        "calc": "calc", "explorer": "explorer", "files": "explorer", "file explorer": "explorer",
        "terminal": "wt", "command prompt": "cmd", "powershell": "powershell", "paint": "mspaint",
        "task manager": "taskmgr", "spotify": "spotify", "vs code": "code", "vscode": "code",
        "code": "code", "word": "winword", "excel": "excel",
    },
    "linux": {
        # x-www-browser is Debian's "the default browser" command. xdg-open used to sit here,
        # and xdg-open with nothing to open does nothing at all.
        "browser": "x-www-browser", "firefox": "firefox", "chrome": "google-chrome",
        "brave": "brave-browser", "files": "nautilus", "file manager": "nautilus",
        "terminal": "gnome-terminal", "calculator": "gnome-calculator", "text editor": "gedit",
        "vs code": "code", "vscode": "code", "code": "code", "spotify": "spotify",
        "word": "lowriter", "writer": "lowriter", "documents": "lowriter",
        "excel": "localc", "spreadsheet": "localc", "email": "thunderbird", "mail": "thunderbird",
    },
}

# Never close these: it would take the desktop, or us, down with them.
PROTECTED = {
    "explorer.exe", "winlogon.exe", "csrss.exe", "services.exe", "lsass.exe", "smss.exe",
    "wininit.exe", "svchost.exe", "dwm.exe", "taskmgr.exe", "system", "registry", "memory compression",
    "boogeyman.exe", "python.exe", "pythonw.exe", "node.exe",
    "systemd", "init", "gnome-shell", "xorg", "wayland", "pulseaudio", "pipewire",
    "boogeyman", "python3", "node",
}

# Compare without the extension, so "explorer" is as protected as "explorer.exe".
PROTECTED_STEMS = {Path(n).stem.lower() for n in PROTECTED}

# Characters that only make sense if someone is trying to smuggle in a second command.
SHELL_CHARS = set(';|&$`\n\r><')


class Unsafe(Exception):
    """Refused: outside the workspace, protected, or malformed."""


def aliases() -> dict[str, str]:
    return ALIASES["windows" if WINDOWS else "linux"]


# ── the workspace ──
def workspace() -> Path:
    base = os.environ.get("BOOGEYMAN_WORKSPACE") or (Path.home() / "Boogeyman")
    ws = Path(base).expanduser()
    ws.mkdir(parents=True, exist_ok=True)
    return ws.resolve()


def trash_dir() -> Path:
    t = workspace() / ".trash"
    t.mkdir(parents=True, exist_ok=True)
    return t


def safe_path(name: str) -> Path:
    """Resolve `name` inside the workspace. Raises Unsafe if it escapes, symlinks included."""
    raw = str(name).strip().strip('"').strip("'")
    if not raw:
        raise Unsafe("you didn't say which file")
    ws = workspace()
    p = Path(os.path.expandvars(raw)).expanduser()
    if not p.is_absolute():
        p = ws / p
    # Resolve the deepest part that already exists, so a symlinked parent can't point outside.
    probe = p
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    base = probe.resolve()
    if base != ws and ws not in base.parents:
        raise Unsafe(f"that's outside your workspace ({ws})")
    final = base if p == probe else base / p.relative_to(probe)
    resolved = final.resolve()
    if resolved != ws and ws not in resolved.parents:
        raise Unsafe(f"that's outside your workspace ({ws})")
    return final


def pretty(p: Path) -> str:
    try:
        return str(p.relative_to(workspace()))
    except ValueError:
        return str(p)


# ── finding what's actually installed (Windows) ──
#
# The alias table above only ever covered the dozen apps worth hard-coding. Everything else
# fell through to shutil.which, which sees PATH and nothing else - and on Windows almost no
# application puts itself on PATH. Spotify, Brave, Word, Telegram, VLC, Zoom and OBS are all
# installed on this machine and not one of them is on it, so he reported every one of them as
# not installed.
#
# Windows' own answer to "what is installed" is the Start menu, so ask that: ~120 shortcuts
# naming every desktop app, sitting on disk as ordinary files, no subprocess needed. Store
# apps have no shortcut file, and those fall back to Get-StartApps - a PowerShell launch, so
# it is only paid once the free path has already missed.

APP_SUFFIXES = (".lnk", ".url")
APP_TTL = 60.0  # seconds to trust a scan: long enough to be free, short enough to spot an install
APP_SCAN_TIMEOUT = 12.0

# Start menu entries that share a name with the app but are emphatically not the app. Without
# this, "open telegram" is a coin flip between Telegram and Uninstall Telegram.
NOT_THE_APP = re.compile(
    r"\b(uninstall|uninstaller|remove|repair|readme|read\s?me|release\s?notes|documentation|"
    r"docs|help|manual|website|home\s?page|support|licen[cs]e|changelog|safe\s?mode|"
    r"troubleshoot|reset|recovery|debug|skinned|configuration\s+tool)\b",
    re.I,
)

_shortcuts: tuple[float, dict[str, str]] = (0.0, {})
_store: tuple[float, dict[str, str]] = (0.0, {})


def start_menu_dirs() -> list[Path]:
    """Where Windows keeps the Start menu: one for everyone, one for this user."""
    out = []
    for var in ("ProgramData", "APPDATA"):
        base = os.environ.get(var)
        if base:
            out.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return [d for d in out if d.is_dir()]


def shortcut_apps(refresh: bool = False) -> dict[str, str]:
    """Every Start menu shortcut, as {lowercased name: path to the .lnk}."""
    global _shortcuts
    at, cached = _shortcuts
    # `at`, not `cached`: an empty scan is still an answer, and testing the dict made a machine
    # with no Start menu rescan on every single lookup.
    if not refresh and at and time.monotonic() - at < APP_TTL:
        return cached
    found: dict[str, str] = {}
    for d in start_menu_dirs():
        try:
            for p in d.rglob("*"):
                if p.suffix.lower() in APP_SUFFIXES:
                    found.setdefault(p.stem.lower(), str(p))
        except OSError as e:  # a permission hole somewhere in the tree shouldn't stop the rest
            log.debug("couldn't read %s: %s", d, e)
    _shortcuts = (time.monotonic(), found)
    return found


def store_apps(refresh: bool = False) -> dict[str, str]:
    """Start menu entries with no shortcut file - Store apps - as {name: launch id}.

    `shell:AppsFolder\\<id>` is how Explorer itself starts these; there is no path to run.
    """
    global _store
    at, cached = _store
    if not refresh and cached and time.monotonic() - at < APP_TTL:
        return cached
    apps: dict[str, str] = {}
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Get-StartApps | ForEach-Object { $_.Name + '|' + $_.AppID }"],
            capture_output=True, text=True, timeout=APP_SCAN_TIMEOUT, check=False,
        )
        for line in done.stdout.splitlines():
            name, _, app_id = line.partition("|")
            if name.strip() and app_id.strip():
                apps.setdefault(name.strip().lower(), app_id.strip())
    except (OSError, subprocess.SubprocessError) as e:
        log.debug("couldn't list store apps: %s", e)
    _store = (time.monotonic(), apps)
    return apps


def best_match(want: str, names: Iterable[str]) -> str | None:
    """The closest installed app name to what he was asked for, or None.

    Exact beats prefix beats whole-word, and shorter beats longer, so "vlc" lands on VLC media
    player rather than VLC media player skinned.

    An uninstaller is not merely ranked below the app, it is unreachable: asking for Telegram
    must never be able to arrive at Uninstall Telegram, not even when the shortcut for the app
    itself is missing and the uninstaller is the only thing left matching the name. The one way
    through is to ask for it in those words, which is what `odd` allows.
    """
    want = " ".join(want.lower().split())
    if not want:
        return None
    odd = bool(NOT_THE_APP.search(want))
    word = re.compile(rf"\b{re.escape(want)}\b")
    best: str | None = None
    score: tuple = ()
    for n in names:
        if NOT_THE_APP.search(n) and not odd:
            continue
        if n == want:
            rank = 0
        elif n.startswith(want) and not n[len(want) : len(want) + 1].isalnum():
            # A prefix only counts if it ends a word: "zoom" may reach Zoom Workplace and
            # "notepad" may reach Notepad++, but "spot" must not quietly become Spotify.
            rank = 1
        elif word.search(n):
            rank = 2
        else:
            continue
        here = (rank, len(n), n)
        if best is None or here < score:
            best, score = n, here
    return best


# ── finding what's installed (Linux) ──
#
# The same problem as the Start menu, with the same answer. Flatpak and snap apps are nowhere
# near PATH - Telegram here is `flatpak run org.telegram.desktop`, WhatsApp is ZapZap under
# /snap/bin - but every desktop app leaves a .desktop file behind so the menu can show it. Its
# Name is what people call it, and its Keywords catch the rest: nobody says "open ZapZap", they
# say "open WhatsApp", and ZapZap lists WhatsApp as a keyword.

DESKTOP_DIRS = (
    "/usr/share/applications",
    "/usr/local/share/applications",
    "~/.local/share/applications",
    "/var/lib/flatpak/exports/share/applications",
    "~/.local/share/flatpak/exports/share/applications",
    "/var/lib/snapd/desktop/applications",
)

# name -> desktop file, keyword -> desktop file
_desktop: tuple[float, dict[str, str], dict[str, str]] = (0.0, {}, {})


def _desktop_entry(path: Path) -> dict[str, str]:
    """The [Desktop Entry] group of a .desktop file. Actions like "Quit Telegram" live in their
    own groups further down, and must not be mistaken for the app."""
    out: dict[str, str] = {}
    group = ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            group = line
            continue
        if group == "[Desktop Entry]" and "=" in line:
            k, _, v = line.partition("=")
            out.setdefault(k.strip(), v.strip())
    return out


def desktop_apps(refresh: bool = False) -> tuple[dict[str, str], dict[str, str]]:
    """Every launchable app on this desktop: ({name: .desktop path}, {keyword: .desktop path})."""
    global _desktop
    at, names, words = _desktop
    if not refresh and at and time.monotonic() - at < APP_TTL:
        return names, words
    names, words = {}, {}
    for d in DESKTOP_DIRS:
        base = Path(d).expanduser()
        if not base.is_dir():
            continue
        for p in sorted(base.glob("*.desktop")):
            e = _desktop_entry(p)
            if e.get("Type", "Application") != "Application":
                continue
            if e.get("NoDisplay", "").lower() == "true" or e.get("Hidden", "").lower() == "true":
                continue
            name = " ".join(e.get("Name", "").lower().split())
            if name:
                names.setdefault(name, str(p))
            extra = e.get("Keywords", "").split(";") + [e.get("GenericName", "")]
            for w in extra:
                w = " ".join(w.lower().split())
                if w:
                    words.setdefault(w, str(p))
    _desktop = (time.monotonic(), names, words)
    return names, words


def _launch_desktop(path: str) -> list[str]:
    """Argv that starts a .desktop file the way the menu would."""
    if shutil.which("gtk-launch"):
        return ["gtk-launch", Path(path).name]
    return ["gio", "launch", path]


def find_installed(want: str) -> list[str] | None:
    """Argv for an installed app matching `want`, or None if there isn't one."""
    if not WINDOWS:
        for refresh in (False, True):
            names, words = desktop_apps(refresh=refresh)
            hit = best_match(want, names)
            if hit is not None:
                return _launch_desktop(names[hit])
            hit = best_match(want, words)
            if hit is not None:
                return _launch_desktop(words[hit])
        return None
    for refresh in (False, True):  # a miss is worth one re-scan: it may have just been installed
        apps = shortcut_apps(refresh=refresh)
        hit = best_match(want, apps)
        if hit is not None:
            return [apps[hit]]  # a .lnk; ShellExecute knows what to do with it
    store = store_apps()
    hit = best_match(want, store)
    if hit is not None:
        return ["explorer.exe", f"shell:AppsFolder\\{store[hit]}"]
    return None


# ── opening apps ──
def resolve_command(name: str) -> list[str]:
    """Turn a spoken app name into argv. Never involves a shell."""
    want = " ".join(str(name).split()).strip().strip('"').strip("'")
    if not want:
        raise Unsafe("you didn't say which app")
    if any(c in SHELL_CHARS for c in want):
        raise Unsafe("that app name has characters I won't run")
    target = aliases().get(want.lower(), want)
    found = shutil.which(target)
    if found:
        return [found]
    # Not on PATH, which on Windows means nearly everything. Try what is actually installed,
    # under the spoken name first and the alias second: "word" is a Start menu entry while
    # the alias "winword" is not, and for "vs code" it is the other way round.
    for candidate in dict.fromkeys((want, target)):
        argv = find_installed(candidate)
        if argv:
            return argv
    # It may still be a document in the workspace, or a shell-registered app.
    try:
        p = safe_path(want)
        if p.exists():
            # On Linux a bare path in argv means "execute this", which is not what opening a
            # document is. xdg-open hands it to whatever the desktop opens that type with.
            return [str(p)] if WINDOWS else ["xdg-open", str(p)]
    except Unsafe:
        pass
    if WINDOWS:
        return [target]  # let ShellExecute try it (ms-settings:, store apps, ...)
    raise Unsafe(f"I couldn't find an app called {want!r}")


def open_app(name: str) -> str:
    argv = resolve_command(name)
    target = argv[0]
    try:
        if WINDOWS and len(argv) == 1:
            # ShellExecute rather than CreateProcess: it is the only one that will open a
            # shortcut, a document or a protocol like ms-settings:, and it still does no shell
            # parsing. CreateProcess refuses a .lnk outright, which is most of what we find.
            os.startfile(target)  # type: ignore[attr-defined]
        elif WINDOWS:
            subprocess.Popen(argv, close_fds=True)
        else:
            subprocess.Popen(argv, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        raise Unsafe(f"I couldn't find an app called {name!r}") from None
    except OSError as e:
        raise Unsafe(f"that wouldn't open: {e}") from None
    log.info("opened %s (%s)", name, target)
    return f"Opened {name}."


# ── closing apps ──
def _processes() -> list[Any]:
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is in requirements
        raise Unsafe("closing apps needs the psutil package; run 'make setup' again") from None
    return list(psutil.process_iter(["pid", "name"]))


def close_app(name: str) -> str:
    want = " ".join(str(name).split()).strip().lower()
    if not want:
        raise Unsafe("you didn't say which app")
    target = aliases().get(want, want).lower()
    stem = Path(target).stem.lower()
    if stem in PROTECTED_STEMS or Path(want).stem.lower() in PROTECTED_STEMS:
        raise Unsafe(f"I won't close {name}: the system needs it")

    me = os.getpid()
    hits = []
    for proc in _processes():
        pname = (proc.info.get("name") or "").lower()
        if not pname or proc.info["pid"] == me:
            continue
        if Path(pname).stem.lower() in PROTECTED_STEMS:
            continue
        if pname == target or Path(pname).stem.lower() == stem:
            hits.append(proc)
    if not hits:
        return f"{name} isn't running."

    closed = 0
    for proc in hits:
        try:
            proc.terminate()  # ask nicely first; a window app gets to save
            closed += 1
        except Exception as e:  # already gone, or not ours to touch
            log.info("couldn't close pid %s: %s", proc.info.get("pid"), e)
    gone, alive = _wait_gone(hits, 3.0)
    for proc in alive:
        try:
            proc.kill()
        except Exception:
            pass
    log.info("closed %s (%d process(es))", name, closed)
    return f"Closed {name}." if closed else f"I couldn't close {name}."


def _wait_gone(procs: list[Any], timeout: float) -> tuple[list[Any], list[Any]]:
    try:
        import psutil

        return psutil.wait_procs(procs, timeout=timeout)
    except Exception:
        time.sleep(timeout)
        return [], []


# ── files ──
def list_files(folder: str = "") -> str:
    d = safe_path(folder) if folder else workspace()
    if not d.exists():
        return f"There's no folder called {pretty(d)}."
    if not d.is_dir():
        return f"{pretty(d)} is a file, not a folder."
    rows = [e for e in sorted(d.iterdir(), key=lambda x: x.name.lower()) if e.name != ".trash"]
    if not rows:
        return f"{pretty(d) or 'Your workspace'} is empty."
    out = [f"{'[dir] ' if e.is_dir() else ''}{e.name}" for e in rows[:MAX_LIST]]
    more = f" (+{len(rows) - MAX_LIST} more)" if len(rows) > MAX_LIST else ""
    return f"{len(rows)} item(s) in {pretty(d) or 'your workspace'}: " + ", ".join(out) + more


def create_file(name: str, content: str = "", overwrite: bool = False) -> str:
    p = safe_path(name)
    text = str(content or "")
    if len(text) > MAX_WRITE:
        raise Unsafe(f"that's too long to write ({len(text)} characters)")
    if p.is_dir():
        raise Unsafe(f"{pretty(p)} is a folder")
    if p.exists() and not overwrite:
        return f"{pretty(p)} already exists. Ask the boss if you should overwrite it, then call again with overwrite=true."
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():  # keep the old copy; overwriting is destructive too
        _to_trash(p)
    p.write_text(text, encoding="utf-8")
    log.info("wrote %s (%d chars)", p, len(text))
    return f"Saved {pretty(p)} ({len(text)} characters) in your workspace."


# ── typing into whatever window is focused ──
MAX_TYPE = 2000  # characters accepted in one go
FOCUS_PAUSE = 1.2  # seconds between "go" and the first keystroke, so focus can settle


def focused_window() -> str:
    """Name of the window that would receive keystrokes right now, or '' if we can't tell.

    This is the safety story for typing: he says where the text is going before it goes there.
    """
    try:
        if WINDOWS:
            import ctypes

            u = ctypes.windll.user32
            h = u.GetForegroundWindow()
            n = u.GetWindowTextLengthW(h)
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(h, buf, n + 1)
            return buf.value.strip()
        out = subprocess.run(
            ["xdotool", "getactivewindow", "getwindowname"], capture_output=True, text=True, timeout=2
        )
        return out.stdout.strip()
    except Exception:  # no xdotool, no desktop, locked screen - not worth failing over
        return ""


def _looks_like_us(title: str) -> bool:
    return "boogeyman" in title.lower()


# target -> when it was armed
_armed_typing: dict[str, float] = {}


def type_text(text: str, confirmed: bool = False, press_enter: bool = False) -> str:
    """Type into whatever window is focused. Two-step, like deleting, and for the same reason:
    speech-to-text mishears, and these keystrokes land in somebody else's application."""
    body = str(text or "")
    if not body.strip():
        raise Unsafe("you didn't say what to type")
    if len(body) > MAX_TYPE:
        raise Unsafe(f"that's too long to type ({len(body)} characters)")

    where = focused_window()
    if _looks_like_us(where):
        raise Unsafe("the Boogeyman's own window is focused; give the other window focus first")

    key = body
    fresh = time.monotonic() - _armed_typing.get(key, 0.0) < ARM_WINDOW
    if not (confirmed and fresh):
        _armed_typing[key] = time.monotonic()
        target = f"'{where}'" if where else "whatever window you leave focused"
        enter = " and press Enter" if press_enter else ""
        preview = body if len(body) <= 120 else body[:120] + "..."
        return (
            f"Not typed yet. Ready to type {len(body)} characters{enter} into {target}. "
            f"Ask the boss exactly this: 'I'm about to type \"{preview}\" into {target}. Go ahead, boss?' "
            "If he says yes, call type_text again with confirmed=true."
        )

    _armed_typing.pop(key, None)
    try:
        from pynput.keyboard import Controller, Key
    except ImportError:
        raise Unsafe("typing needs the pynput package; run 'make setup' again") from None

    time.sleep(FOCUS_PAUSE)  # let him finish speaking and the window settle
    landed = focused_window()
    if _looks_like_us(landed):
        raise Unsafe("my own window took focus; nothing typed")
    kb = Controller()
    try:
        kb.type(body)
        if press_enter:
            kb.press(Key.enter)
            kb.release(Key.enter)
    except Exception as e:
        raise Unsafe(f"typing failed: {e}") from None
    log.info("typed %d chars into %r (enter=%s)", len(body), landed, press_enter)
    return f"Typed {len(body)} characters into {landed or 'the focused window'}."


# path -> when it was armed
_armed: dict[str, float] = {}


def _to_trash(p: Path) -> Path:
    dest = trash_dir() / f"{datetime.now():%Y%m%d-%H%M%S}-{p.name}"
    i = 1
    while dest.exists():
        dest = trash_dir() / f"{datetime.now():%Y%m%d-%H%M%S}-{i}-{p.name}"
        i += 1
    shutil.move(str(p), str(dest))
    return dest


def delete_file(name: str, confirmed: bool = False) -> str:
    """Two-step. The first call only arms it; the second actually moves it to trash."""
    p = safe_path(name)
    if not p.exists():
        return f"There's no {pretty(p)} in your workspace."
    if p.is_dir() and any(p.iterdir()):
        raise Unsafe(f"{pretty(p)} is a folder with things in it; I won't delete that by voice")

    key = str(p)
    armed_at = _armed.get(key, 0.0)
    fresh = time.monotonic() - armed_at < ARM_WINDOW
    if not (confirmed and fresh):
        # Arm it and make the model ask out loud. Claiming confirmed=true without having
        # asked first lands here too, which is the point: the gate is here, not in the prompt.
        _armed[key] = time.monotonic()
        size = p.stat().st_size if p.is_file() else 0
        return (
            f"Not deleted yet. {pretty(p)} ({size} bytes) is ready to go. Ask the boss exactly this: "
            f"'Should I delete {pretty(p)}, boss?' If he says yes, call delete_file again with confirmed=true."
        )
    _armed.pop(key, None)
    dest = _to_trash(p)
    log.info("deleted %s -> %s", p, dest)
    return f"Deleted {pretty(p)}. It's in the workspace trash folder if you want it back."


# ── opening things that aren't apps: documents and links ──
# Schemes a link may use. Web pages, a pre-filled email, and the deep links the chat apps
# register for themselves. Anything else (file:, javascript:, a custom handler some installer
# left behind) is refused, because xdg-open will happily run whatever claims a scheme.
URL_SCHEMES = {"http", "https", "mailto", "tg", "whatsapp", "spotify"}


def open_path(p: Path) -> None:
    """Open a file the way double-clicking it would."""
    try:
        if WINDOWS:
            os.startfile(str(p))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(p)], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise Unsafe(f"that wouldn't open: {e}") from None


def open_url(url: str) -> str:
    from urllib.parse import urlsplit

    u = str(url or "").strip()
    if not u:
        raise Unsafe("you didn't say which website")
    scheme_like = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*):(?!\d)", u)
    if "://" not in u and scheme_like and scheme_like.group(1).lower() not in URL_SCHEMES:
        # "javascript:..." or "file:..." without slashes: a scheme, not a bare host name.
        raise Unsafe(f"I don't open {scheme_like.group(1)} links")
    if "://" not in u and not (scheme_like and scheme_like.group(1).lower() in URL_SCHEMES):
        u = "https://" + u  # "open youtube.com", "localhost:3000"
    if any(c.isspace() or ord(c) < 32 for c in u):
        raise Unsafe("that link has spaces or control characters in it")
    scheme = urlsplit(u).scheme.lower()
    if scheme not in URL_SCHEMES:
        raise Unsafe(f"I don't open {scheme or 'that kind of'} links")
    try:
        if WINDOWS:
            os.startfile(u)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", u], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise Unsafe(f"that wouldn't open: {e}") from None
    log.info("opened link %s", u[:200])
    return f"Opened {u[:80]}."


# ── mouse and keyboard ──
#
# The raw primitives behind "take control" (control.py). These are deliberately NOT tools the
# chat brain can call on its own: a click at a coordinate is only safe when whoever picked the
# coordinate has just looked at the screen, and only the control loop does that.

def _pynput() -> tuple[Any, Any]:
    try:
        from pynput import keyboard, mouse
    except ImportError:
        raise Unsafe("mouse and keyboard control needs the pynput package; run 'make setup' again") from None
    return keyboard, mouse


def _key(name: str) -> Any:
    """One key, as Claude's computer tool spells it (xdotool names: Return, ctrl, Page_Down,
    super, F5, a) or as a person would (enter, esc)."""
    keyboard, _ = _pynput()
    K = keyboard.Key
    raw = name.strip()
    n = raw.lower().replace("-", "_")
    table = {
        "return": K.enter, "enter": K.enter, "kp_enter": K.enter, "tab": K.tab, "space": K.space,
        "escape": K.esc, "esc": K.esc, "backspace": K.backspace, "delete": K.delete, "del": K.delete,
        "up": K.up, "down": K.down, "left": K.left, "right": K.right, "home": K.home, "end": K.end,
        "page_up": K.page_up, "pageup": K.page_up, "prior": K.page_up,
        "page_down": K.page_down, "pagedown": K.page_down, "next": K.page_down,
        "ctrl": K.ctrl, "control": K.ctrl, "control_l": K.ctrl, "ctrl_l": K.ctrl, "control_r": K.ctrl_r,
        "alt": K.alt, "alt_l": K.alt, "alt_r": K.alt_r, "shift": K.shift, "shift_l": K.shift,
        "shift_r": K.shift_r, "super": K.cmd, "super_l": K.cmd, "cmd": K.cmd, "win": K.cmd,
        "meta": K.cmd, "caps_lock": K.caps_lock, "capslock": K.caps_lock,
        "minus": "-", "plus": "+", "equal": "=", "comma": ",", "period": ".", "slash": "/",
        "xf86audioplay": K.media_play_pause, "xf86audiopause": K.media_play_pause,
        "xf86audionext": K.media_next, "xf86audioprev": K.media_previous,
        "xf86audioraisevolume": K.media_volume_up, "xf86audiolowervolume": K.media_volume_down,
        "xf86audiomute": K.media_volume_mute,
    }
    for opt in ("insert", "print_screen", "menu", "pause", "num_lock", "scroll_lock"):
        if hasattr(K, opt):
            table[opt] = getattr(K, opt)
    if n in table:
        return table[n]
    if re.fullmatch(r"f([1-9]|1[0-9]|20)", n) and hasattr(K, n):
        return getattr(K, n)
    if len(raw) == 1:
        return raw
    raise Unsafe(f"I don't know the key {name!r}")


def parse_combo(text: str) -> list[Any]:
    """"ctrl+shift+t" -> [ctrl, shift, 't']. A lone "+" is the plus key."""
    t = str(text or "").strip()
    if not t:
        raise Unsafe("you didn't say which key")
    if t == "+":
        return ["+"]
    parts = [p for p in t.split("+") if p.strip()]
    if not parts or len(parts) > 5:
        raise Unsafe(f"I can't press {text!r}")
    return [_key(p) for p in parts]


def press_combo(text: str, repeat: int = 1) -> None:
    keyboard, _ = _pynput()
    kb = keyboard.Controller()
    keys = parse_combo(text)
    for _ in range(max(1, min(int(repeat or 1), 100))):
        for k in keys:
            kb.press(k)
        for k in reversed(keys):
            kb.release(k)
        time.sleep(0.02)


def hold_combo(text: str, seconds: float) -> None:
    keyboard, _ = _pynput()
    kb = keyboard.Controller()
    keys = parse_combo(text)
    for k in keys:
        kb.press(k)
    try:
        time.sleep(max(0.0, min(float(seconds or 0), 10.0)))
    finally:
        for k in reversed(keys):
            kb.release(k)


def type_raw(text: str) -> None:
    """Type with no confirmation step. Only the control loop uses this: it has looked."""
    body = str(text or "")
    if len(body) > MAX_TYPE:
        raise Unsafe(f"that's too long to type ({len(body)} characters)")
    keyboard, _ = _pynput()
    keyboard.Controller().type(body)


def cursor() -> tuple[int, int]:
    _, mouse = _pynput()
    x, y = mouse.Controller().position
    return int(x), int(y)


def move(x: int, y: int) -> None:
    _, mouse = _pynput()
    mouse.Controller().position = (int(x), int(y))


def click(x: int | None, y: int | None, button: str = "left", count: int = 1, modifiers: str = "") -> None:
    keyboard, mouse = _pynput()
    m = mouse.Controller()
    btn = {"left": mouse.Button.left, "right": mouse.Button.right, "middle": mouse.Button.middle}[button]
    if x is not None and y is not None:
        m.position = (int(x), int(y))
        time.sleep(0.05)  # let the pointer land; some toolkits read hover state before the press
    mods = parse_combo(modifiers) if modifiers else []
    kb = keyboard.Controller()
    for k in mods:
        kb.press(k)
    try:
        m.click(btn, max(1, min(int(count), 3)))
    finally:
        for k in reversed(mods):
            kb.release(k)


def button(down: bool) -> None:
    _, mouse = _pynput()
    m = mouse.Controller()
    (m.press if down else m.release)(mouse.Button.left)


def drag(x0: int, y0: int, x1: int, y1: int) -> None:
    _, mouse = _pynput()
    m = mouse.Controller()
    m.position = (int(x0), int(y0))
    time.sleep(0.05)
    m.press(mouse.Button.left)
    try:
        steps = 12  # a few intermediate points: a jump straight there doesn't register as a drag
        for i in range(1, steps + 1):
            m.position = (round(x0 + (x1 - x0) * i / steps), round(y0 + (y1 - y0) * i / steps))
            time.sleep(0.015)
    finally:
        m.release(mouse.Button.left)


def scroll(x: int | None, y: int | None, direction: str, amount: int, modifiers: str = "") -> None:
    keyboard, mouse = _pynput()
    m = mouse.Controller()
    if x is not None and y is not None:
        m.position = (int(x), int(y))
    n = max(1, min(int(amount or 1), 30))
    dx, dy = {"up": (0, n), "down": (0, -n), "left": (-n, 0), "right": (n, 0)}[direction]
    mods = parse_combo(modifiers) if modifiers else []
    kb = keyboard.Controller()
    for k in mods:
        kb.press(k)
    try:
        m.scroll(dx, dy)
    finally:
        for k in reversed(mods):
            kb.release(k)


# ── media: whatever is playing, wherever it is playing ──
#
# The media keys on a keyboard, pressed in software. The desktop routes them to whichever
# player is active (VLC, Spotify, a YouTube tab), so this works without knowing which one.
MEDIA_ACTIONS = ("play_pause", "next", "previous", "volume_up", "volume_down", "mute")


def media(action: str, times: int = 1) -> str:
    keyboard, _ = _pynput()
    K = keyboard.Key
    keys = {
        "play_pause": K.media_play_pause, "next": K.media_next, "previous": K.media_previous,
        "volume_up": K.media_volume_up, "volume_down": K.media_volume_down, "mute": K.media_volume_mute,
    }
    a = str(action or "").lower()
    if a not in keys:
        raise Unsafe(f"I don't know the media action {action!r}")
    n = max(1, min(int(times or 1), 20)) if a.startswith("volume") else 1
    kb = keyboard.Controller()
    for _ in range(n):
        kb.press(keys[a])
        kb.release(keys[a])
        time.sleep(0.03)
    return {"play_pause": "Toggled play and pause.", "next": "Skipped.", "previous": "Went back.",
            "volume_up": "Louder.", "volume_down": "Quieter.", "mute": "Toggled mute."}[a]


# ── music ──
#
# "Play Sarkodie" should play Sarkodie, not open a search page and wait for a click. When
# yt-dlp and a player are installed (both are here: yt-dlp and VLC), the first YouTube result's
# audio streams straight into the player. Without them, the YouTube search opens in the browser
# and the brain is told it is not playing yet, so it can say so or take control to click.
MUSIC_LOOKUP_TIMEOUT = 40.0
_player: subprocess.Popen | None = None


def _music_player() -> str | None:
    for name in ("mpv", "vlc"):
        found = shutil.which(name)
        if found:
            return found
    if WINDOWS:
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if base and (Path(base) / "VideoLAN" / "VLC" / "vlc.exe").exists():
                return str(Path(base) / "VideoLAN" / "VLC" / "vlc.exe")
    return None


def _ytdlp() -> list[str] | None:
    """How to run yt-dlp, preferring the copy in our own virtualenv.

    YouTube changes under yt-dlp every few weeks, and a distro package goes stale: Mint's
    2024.04 build finds the video and then reports "Requested format is not available" for
    every one. pip keeps the venv copy current; the system one is only the fallback.
    """
    import importlib.util
    import sys

    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"]
    found = shutil.which("yt-dlp")
    return [found] if found else None


def stop_music() -> str:
    global _player
    p, _player = _player, None
    if p is None or p.poll() is not None:
        return "Nothing of mine is playing. If it's another app, use the media pause."
    p.terminate()
    try:
        p.wait(3)
    except subprocess.TimeoutExpired:
        p.kill()
    return "Music stopped."


def play_music(query: str) -> str:
    global _player
    from urllib.parse import quote_plus

    q = " ".join(str(query or "").split())
    if not q:
        raise Unsafe("you didn't say what to play")
    if len(q) > 200:
        raise Unsafe("that's too long to search for")
    ytdlp, player = _ytdlp(), _music_player()
    if not (ytdlp and player):
        open_url(f"https://www.youtube.com/results?search_query={quote_plus(q)}")
        return (f"Opened YouTube results for {q!r}, but it is NOT playing yet (install yt-dlp and VLC "
                "for direct play). Use take_control to click the first result if he wants it playing.")
    try:
        done = subprocess.run(
            [*ytdlp, "--no-playlist", "--no-warnings", "-f", "bestaudio/best",
             "--print", "title", "--print", "urls", f"ytsearch1:{q}"],
            capture_output=True, text=True, timeout=MUSIC_LOOKUP_TIMEOUT, check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise Unsafe(f"the music search failed: {e}") from None
    lines = [ln.strip() for ln in done.stdout.splitlines() if ln.strip()]
    if done.returncode != 0 or len(lines) < 2 or not lines[1].startswith("http"):
        log.warning("yt-dlp gave nothing for %r: %s", q, done.stderr[-300:])
        open_url(f"https://www.youtube.com/results?search_query={quote_plus(q)}")
        return (f"Couldn't stream {q!r} directly (yt-dlp may need updating), so the YouTube results are "
                "open instead. It is NOT playing yet.")
    title, stream = lines[0], lines[1]
    stop_music()
    if Path(player).stem.lower() == "mpv":
        argv = [player, "--no-video", "--force-window=no", f"--title={title}", stream]
    else:
        argv = [player, "--play-and-exit", "--no-video", f"--meta-title={title}", stream]
    try:
        _player = subprocess.Popen(argv, start_new_session=not WINDOWS,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise Unsafe(f"the player wouldn't start: {e}") from None
    log.info("playing %r via %s", title, Path(player).name)
    return f"Playing {title}."


# ── documents ──
#
# A real Word document, not a .txt with ambitions. The body is written the way he'd dictate
# it, with the lightest markup: "# " for a heading, "- " for a bullet, "1. " for a numbered
# point, a blank line between paragraphs. .docx opens in Word, LibreOffice and Google Docs, and
# with LibreOffice installed it can be turned into a PDF or .odt as well.
DOC_TYPES = (".docx", ".pdf", ".odt")


def _write_docx(p: Path, title: str, body: str) -> None:
    try:
        import docx
    except ImportError:
        raise Unsafe("documents need the python-docx package; run 'make setup' again") from None
    d = docx.Document()
    if title.strip():
        d.add_heading(title.strip(), 0)
    for raw in body.splitlines():
        line = raw.rstrip()
        s = line.strip()
        if not s:
            continue
        if s.startswith("### "):
            d.add_heading(s[4:], 3)
        elif s.startswith("## "):
            d.add_heading(s[3:], 2)
        elif s.startswith("# "):
            d.add_heading(s[2:], 1)
        elif s[:2] in ("- ", "* ", "• "):
            d.add_paragraph(s[2:], style="List Bullet")
        elif re.match(r"^\d+[.)]\s", s):
            d.add_paragraph(re.sub(r"^\d+[.)]\s+", "", s), style="List Number")
        else:
            d.add_paragraph(s)
    d.save(str(p))


def create_document(name: str, title: str = "", body: str = "", overwrite: bool = False, open_after: bool = True) -> str:
    raw = str(name or "").strip() or (title.strip() or "document")
    p = safe_path(raw)
    if p.suffix.lower() not in DOC_TYPES:
        # "report.txt" becomes report.docx; "Q3.plan" keeps its dot and becomes Q3.plan.docx.
        swap = p.suffix.lower() in (".doc", ".txt", ".rtf", ".md")
        p = p.with_suffix(".docx") if swap else p.with_name(p.name + ".docx")
    text = str(body or "")
    if len(text) > MAX_WRITE:
        raise Unsafe(f"that's too long to write ({len(text)} characters)")
    if p.exists() and not overwrite:
        return f"{pretty(p)} already exists. Ask the boss if you should overwrite it, then call again with overwrite=true."
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        _to_trash(p)
    want = p.suffix.lower()
    if want == ".docx":
        _write_docx(p, str(title or ""), text)
    else:
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        if not soffice:
            raise Unsafe(f"making a {want} needs LibreOffice; I can make a .docx instead")
        tmp = p.with_suffix(".docx")
        if tmp.exists():  # the intermediate would clobber a real document of the same name
            raise Unsafe(f"{pretty(tmp)} is in the way; pick another name")
        _write_docx(tmp, str(title or ""), text)
        try:
            subprocess.run([soffice, "--headless", "--convert-to", want[1:], "--outdir", str(p.parent), str(tmp)],
                           capture_output=True, timeout=90, check=False)
        except (OSError, subprocess.SubprocessError) as e:
            raise Unsafe(f"converting to {want} failed: {e}") from None
        finally:
            tmp.unlink(missing_ok=True)
        if not p.exists():
            raise Unsafe(f"LibreOffice didn't produce the {want}")
    log.info("wrote document %s", p)
    if open_after:
        try:
            open_path(p)
        except Unsafe as e:
            return f"Saved {pretty(p)} in your workspace, but it wouldn't open: {e}"
        return f"Saved {pretty(p)} in your workspace and opened it."
    return f"Saved {pretty(p)} in your workspace."
