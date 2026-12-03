"""Tests for the hands: the guard rails matter more than the happy path."""

import os
import tempfile

os.environ["BOOGEYMAN_VOICE"] = "0"
os.environ["BOOGEYMAN_WORKSPACE"] = tempfile.mkdtemp()

import time  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

import hands  # noqa: E402


def ws() -> Path:
    return hands.workspace()


# ── confinement ──
@pytest.mark.parametrize(
    "escape",
    ["../outside.txt", "../../etc/passwd", "a/../../outside.txt", "~/secret.txt", "/etc/passwd", "C:\\Windows\\win.ini"],
)
def test_safe_path_refuses_escaping_the_workspace(escape):
    # ~ and absolute paths only pass if they happen to land inside the workspace.
    try:
        p = hands.safe_path(escape)
    except hands.Unsafe:
        return
    assert ws() == p or ws() in p.parents, f"{escape} escaped to {p}"


def test_safe_path_allows_names_inside():
    assert hands.safe_path("notes.txt") == ws() / "notes.txt"
    assert hands.safe_path("sub/deep/notes.txt") == ws() / "sub" / "deep" / "notes.txt"


def test_safe_path_rejects_empty():
    with pytest.raises(hands.Unsafe):
        hands.safe_path("   ")


# ── creating ──
def test_create_then_list():
    hands.create_file("ideas.txt", "jollof recipe")
    assert (ws() / "ideas.txt").read_text(encoding="utf-8") == "jollof recipe"
    assert "ideas.txt" in hands.list_files()


def test_create_makes_subfolders():
    hands.create_file("deep/nested/note.txt", "hi")
    assert (ws() / "deep" / "nested" / "note.txt").exists()


def test_create_refuses_silent_overwrite():
    hands.create_file("keep.txt", "original")
    out = hands.create_file("keep.txt", "replacement")
    assert "already exists" in out
    assert (ws() / "keep.txt").read_text(encoding="utf-8") == "original"


def test_overwrite_keeps_a_copy_in_trash():
    hands.create_file("replaced.txt", "v1")
    hands.create_file("replaced.txt", "v2", overwrite=True)
    assert (ws() / "replaced.txt").read_text(encoding="utf-8") == "v2"
    assert any("replaced.txt" in p.name for p in hands.trash_dir().iterdir())


def test_create_refuses_a_huge_write():
    with pytest.raises(hands.Unsafe):
        hands.create_file("big.txt", "x" * (hands.MAX_WRITE + 1))


# ── deleting: the two-step gate ──
def test_first_delete_call_only_arms_it():
    hands.create_file("doomed.txt", "bye")
    out = hands.delete_file("doomed.txt")
    assert "Not deleted yet" in out
    assert (ws() / "doomed.txt").exists(), "the first call must not delete anything"


def test_confirmed_delete_after_arming_moves_it_to_trash():
    hands.create_file("doomed2.txt", "bye")
    hands.delete_file("doomed2.txt")  # arm
    out = hands.delete_file("doomed2.txt", confirmed=True)
    assert "Deleted" in out
    assert not (ws() / "doomed2.txt").exists()
    assert any("doomed2.txt" in p.name for p in hands.trash_dir().iterdir()), "deletes must be recoverable"


def test_confirmed_true_without_arming_does_not_delete():
    """The gate lives in the code, not the prompt: a model that just claims confirmed=true fails."""
    hands.create_file("safe.txt", "still here")
    out = hands.delete_file("safe.txt", confirmed=True)
    assert "Not deleted yet" in out
    assert (ws() / "safe.txt").exists()


def test_arming_expires():
    hands.create_file("stale.txt", "x")
    hands.delete_file("stale.txt")
    hands._armed[str(ws() / "stale.txt")] = time.monotonic() - hands.ARM_WINDOW - 1
    out = hands.delete_file("stale.txt", confirmed=True)
    assert "Not deleted yet" in out
    assert (ws() / "stale.txt").exists()


def test_arming_one_file_does_not_confirm_another():
    hands.create_file("a.txt", "a")
    hands.create_file("b.txt", "b")
    hands.delete_file("a.txt")  # arm a
    out = hands.delete_file("b.txt", confirmed=True)  # try to ride it for b
    assert "Not deleted yet" in out
    assert (ws() / "b.txt").exists()


def test_delete_refuses_a_non_empty_folder():
    hands.create_file("folder/inside.txt", "x")
    with pytest.raises(hands.Unsafe):
        hands.delete_file("folder")


def test_delete_missing_file_is_harmless():
    assert "no" in hands.delete_file("never-existed.txt").lower()


# ── apps ──
def test_close_refuses_protected_processes():
    for name in ("explorer", "systemd", "boogeyman", "python"):
        with pytest.raises(hands.Unsafe):
            hands.close_app(name)


def test_open_refuses_shell_metacharacters():
    for bad in ("notepad & calc", "x; rm -rf /", "a | b", "$(whoami)", "a`b`"):
        with pytest.raises(hands.Unsafe):
            hands.resolve_command(bad)


def test_open_refuses_empty():
    with pytest.raises(hands.Unsafe):
        hands.resolve_command("  ")


def test_aliases_resolve_to_a_command():
    argv = hands.resolve_command("calculator" if hands.WINDOWS else "text editor")
    assert argv and isinstance(argv[0], str)


# ── typing into other windows ──
def test_typing_first_call_does_not_type(monkeypatch):
    typed = []
    monkeypatch.setattr(hands, "focused_window", lambda: "Google - Brave")
    out = hands.type_text("jollof recipe")
    assert "Not typed yet" in out
    assert "Google - Brave" in out, "he must name the window before typing into it"
    assert not typed


def test_typing_refuses_when_our_own_window_is_focused(monkeypatch):
    monkeypatch.setattr(hands, "focused_window", lambda: "The Boogeyman")
    with pytest.raises(hands.Unsafe):
        hands.type_text("hello")


def test_typing_refuses_empty_and_overlong(monkeypatch):
    monkeypatch.setattr(hands, "focused_window", lambda: "Notepad")
    with pytest.raises(hands.Unsafe):
        hands.type_text("   ")
    with pytest.raises(hands.Unsafe):
        hands.type_text("x" * (hands.MAX_TYPE + 1))


def test_confirmed_typing_without_arming_does_not_type(monkeypatch):
    """Same gate as deleting: claiming confirmed=true without asking first gets refused."""
    monkeypatch.setattr(hands, "focused_window", lambda: "Notepad")
    hands._armed_typing.clear()
    out = hands.type_text("rm -rf something", confirmed=True)
    assert "Not typed yet" in out


def test_armed_then_confirmed_types(monkeypatch):
    sent = {"text": "", "enter": False}

    class FakeKb:
        def type(self, s):
            sent["text"] += s

        def press(self, k):
            sent["enter"] = True

        def release(self, k):
            pass

    import types as _t

    fake = _t.ModuleType("pynput.keyboard")
    fake.Controller = FakeKb
    fake.Key = _t.SimpleNamespace(enter="enter")
    pkg = _t.ModuleType("pynput")
    pkg.keyboard = fake
    monkeypatch.setitem(__import__("sys").modules, "pynput", pkg)
    monkeypatch.setitem(__import__("sys").modules, "pynput.keyboard", fake)
    monkeypatch.setattr(hands, "focused_window", lambda: "Notepad")
    monkeypatch.setattr(hands, "FOCUS_PAUSE", 0)

    hands.type_text("hello world")  # arm
    out = hands.type_text("hello world", confirmed=True, press_enter=True)
    assert "Typed" in out
    assert sent["text"] == "hello world"
    assert sent["enter"] is True


def test_arming_one_phrase_does_not_confirm_another(monkeypatch):
    monkeypatch.setattr(hands, "focused_window", lambda: "Notepad")
    hands._armed_typing.clear()
    hands.type_text("safe phrase")
    out = hands.type_text("totally different phrase", confirmed=True)
    assert "Not typed yet" in out


# ── finding what's installed ──

INSTALLED = [
    "spotify", "brave", "word", "excel", "telegram", "uninstall telegram",
    "vlc media player", "vlc media player skinned",
    "vlc media player - reset preferences and cache files",
    "zoom workplace", "uninstall zoom workplace", "obs studio", "adobe acrobat",
    "visual studio code", "notepad++", "readme",
]


def test_the_app_wins_over_its_own_uninstaller():
    assert hands.best_match("telegram", INSTALLED) == "telegram"
    assert hands.best_match("zoom", INSTALLED) == "zoom workplace"


def test_an_uninstaller_is_unreachable_even_when_it_is_the_only_match():
    # The dangerous case: the app's shortcut is gone and only the uninstaller carries the
    # name. Ranking it last is not enough - last of one still wins.
    assert hands.best_match("telegram", ["uninstall telegram"]) is None
    assert hands.best_match("photoshop", ["uninstall photoshop", "repair photoshop"]) is None


def test_you_can_still_ask_for_an_uninstaller_in_so_many_words():
    assert hands.best_match("uninstall telegram", INSTALLED) == "uninstall telegram"


def test_the_plain_app_beats_its_odd_variants():
    assert hands.best_match("vlc", INSTALLED) == "vlc media player"


def test_an_exact_name_beats_a_longer_one_that_starts_the_same():
    assert hands.best_match("word", INSTALLED) == "word"
    assert hands.best_match("vlc media player", INSTALLED) == "vlc media player"


def test_a_word_inside_the_name_is_found():
    assert hands.best_match("code", INSTALLED) == "visual studio code"
    assert hands.best_match("acrobat", INSTALLED) == "adobe acrobat"


def test_half_a_word_is_not_a_match():
    # "spot" must not reach Spotify: a mis-heard fragment should fail, not guess.
    assert hands.best_match("spot", INSTALLED) is None
    assert hands.best_match("exce", INSTALLED) is None


def test_nothing_matches_nothing():
    assert hands.best_match("a totally made up app", INSTALLED) is None
    assert hands.best_match("   ", INSTALLED) is None
    assert hands.best_match("anything", []) is None


def test_matching_ignores_case_and_padding():
    assert hands.best_match("  SpOtIfY  ", INSTALLED) == "spotify"


def test_a_shortcut_is_opened_through_the_shell(monkeypatch):
    # CreateProcess refuses a .lnk outright, so this has to be ShellExecute or nothing opens.
    if not hands.WINDOWS:
        pytest.skip("Windows shortcut handling")
    started, spawned = [], []
    monkeypatch.setattr(hands, "find_installed", lambda w: [r"C:\Start Menu\Spotify.lnk"])
    monkeypatch.setattr(hands.shutil, "which", lambda t: None)
    monkeypatch.setattr(os, "startfile", started.append, raising=False)
    monkeypatch.setattr(hands.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    hands.open_app("spotify")
    assert started == [r"C:\Start Menu\Spotify.lnk"]
    assert spawned == [], "a shortcut must not go through CreateProcess"


def test_a_store_app_is_launched_through_explorer(monkeypatch):
    if not hands.WINDOWS:
        pytest.skip("Windows store app handling")
    started, spawned = [], []
    monkeypatch.setattr(hands, "find_installed", lambda w: ["explorer.exe", r"shell:AppsFolder\Some.App!id"])
    monkeypatch.setattr(hands.shutil, "which", lambda t: None)
    monkeypatch.setattr(os, "startfile", started.append, raising=False)
    monkeypatch.setattr(hands.subprocess, "Popen", lambda *a, **k: spawned.append(a[0]))
    hands.open_app("some app")
    assert spawned == [["explorer.exe", r"shell:AppsFolder\Some.App!id"]]
    assert started == []


def test_the_shortcut_scan_is_cached(monkeypatch):
    calls = []
    real = hands.start_menu_dirs
    monkeypatch.setattr(hands, "start_menu_dirs", lambda: (calls.append(1), real())[1])
    hands._shortcuts = (0.0, {})
    hands.shortcut_apps()
    hands.shortcut_apps()
    assert len(calls) == 1, "a second lookup inside the window should not rescan the disk"


# ── links, keys, documents, desktop apps ──
@pytest.mark.parametrize("bad", ["file:///etc/passwd", "javascript:alert(1)", "ftp://x.com", "https://a b.com", ""])
def test_open_url_refuses_dangerous_links(bad, monkeypatch):
    monkeypatch.setattr(hands.subprocess, "Popen", lambda *a, **k: pytest.fail("must not open"))
    with pytest.raises(hands.Unsafe):
        hands.open_url(bad)


def test_open_url_adds_https(monkeypatch):
    seen = []
    monkeypatch.setattr(hands, "WINDOWS", False)
    monkeypatch.setattr(hands.subprocess, "Popen", lambda argv, **k: seen.append(argv))
    hands.open_url("youtube.com")
    assert seen == [["xdg-open", "https://youtube.com"]]


@pytest.mark.parametrize("combo,n", [("Return", 1), ("ctrl+s", 2), ("ctrl+shift+t", 3), ("F5", 1), ("+", 1)])
def test_key_combos_parse(combo, n):
    assert len(hands.parse_combo(combo)) == n


def test_unknown_keys_are_refused():
    with pytest.raises(hands.Unsafe):
        hands.parse_combo("hyperjump")


def test_create_document_writes_a_real_docx():
    import docx

    out = hands.create_document("letters/hello", "Hello", "# Intro\nA line.\n- a bullet\n1. a step", open_after=False)
    p = ws() / "letters" / "hello.docx"
    assert "Saved" in out and p.exists()
    styles = [(x.style.name, x.text) for x in docx.Document(str(p)).paragraphs]
    assert ("Title", "Hello") in styles and ("Heading 1", "Intro") in styles
    assert ("List Bullet", "a bullet") in styles and ("List Number", "a step") in styles


def test_create_document_refuses_silent_overwrite():
    hands.create_document("keep-doc", "", "v1", open_after=False)
    assert "already exists" in hands.create_document("keep-doc", "", "v2", open_after=False)


def test_create_document_stays_in_the_workspace():
    with pytest.raises(hands.Unsafe):
        hands.create_document("../../escape", "", "x", open_after=False)


def test_desktop_entries_find_apps_by_name_and_keyword(tmp_path, monkeypatch):
    (tmp_path / "zapzap.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=ZapZap\nKeywords=WhatsApp;Chat;\n", encoding="utf-8")
    (tmp_path / "tg.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Telegram\n\n[Desktop Action quit]\nName=Quit Telegram\n", encoding="utf-8")
    (tmp_path / "hidden.desktop").write_text("[Desktop Entry]\nName=Secret\nNoDisplay=true\n", encoding="utf-8")
    monkeypatch.setattr(hands, "DESKTOP_DIRS", (str(tmp_path),))
    monkeypatch.setattr(hands, "WINDOWS", False)
    hands._desktop = (0.0, {}, {})
    assert hands.find_installed("whatsapp")[-1].endswith("zapzap.desktop")
    assert hands.find_installed("telegram")[-1].endswith("tg.desktop")
    assert hands.find_installed("quit telegram") is None, "a desktop action is not an app"
    assert hands.find_installed("secret") is None
    hands._desktop = (0.0, {}, {})
