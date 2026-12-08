"""Personalities: picking one, remembering it, and how each one addresses the boss."""

import os

os.environ["APEX_VOICE"] = "0"

import pytest  # noqa: E402

import personality as pers  # noqa: E402
from commands import Commands  # noqa: E402


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    monkeypatch.delenv("APEX_PERSONALITY", raising=False)
    monkeypatch.delenv("APEX_ADDRESS", raising=False)
    monkeypatch.delenv("KOKORO_VOICE", raising=False)
    return lambda: pers.Personality(tmp_path / "personality.json")


def test_the_default_is_the_butler(fresh):
    p = fresh()
    assert p.key == "butler" and p.address == "sir" and p.voice.startswith("b")


def test_env_picks_one_by_any_of_its_names(fresh, monkeypatch):
    monkeypatch.setenv("APEX_PERSONALITY", "tactical")
    assert fresh().key == "operator"


def test_an_unknown_name_in_env_falls_back_to_the_default(fresh, monkeypatch):
    monkeypatch.setenv("APEX_PERSONALITY", "pirate")
    assert fresh().key == "butler"


def test_a_choice_made_by_voice_survives_a_restart_and_beats_env(fresh, monkeypatch):
    p = fresh()
    assert p.set("the sarcastic one").key == "sidekick"
    monkeypatch.setenv("APEX_PERSONALITY", "mentor")
    assert fresh().key == "sidekick"


def test_setting_nonsense_changes_nothing(fresh):
    p = fresh()
    assert p.set("bananas") is None and p.key == "butler"


@pytest.mark.parametrize("line,want", [
    ("Yes, boss?", "Yes, sir?"),
    ("Okay boss, take care.", "Okay sir, take care."),
    ("Boss, what do you want to do?", "Sir, what do you want to do?"),
    ("Done. Boss, anything else?", "Done. Sir, anything else?"),
    ("My boss at work called.", "My boss at work called."),  # not him: left alone
    ("Welcome back, boss. Say apex when you need me.", "Welcome back, sir. Say apex when you need me."),
])
def test_the_butler_says_sir_and_only_where_boss_was_his_name(fresh, line, want):
    assert fresh().addressed(line) == want


def test_a_boss_personality_changes_nothing(fresh):
    p = fresh()
    p.set("noir")
    assert p.addressed("Yes, boss?") == "Yes, boss?"


def test_apex_address_overrules_every_preset(fresh, monkeypatch):
    monkeypatch.setenv("APEX_ADDRESS", "Romel")
    p = fresh()
    assert p.addressed("Yes, boss?") == "Yes, Romel?"
    assert "Romel" in p.prompt()


def test_every_preset_has_its_tone_file_and_no_pidgin(fresh):
    p = fresh()
    for key in pers.PRESETS:
        p.set(key)
        text = p.prompt()
        assert text.startswith("# Personality:"), key
        assert "{address}" not in text, key
        assert "pidgin" not in text.lower() and "chale" not in text.lower(), key


@pytest.mark.parametrize("said,action", [
    ("deep mode", "deep:on"),
    ("let's do deep work", "deep:on"),
    ("go deep", "deep:on"),
    ("exit deep mode", "deep:off"),
    ("back to the quick brain", "deep:off"),
    ("operator mode", "persona:operator"),
    ("switch your personality to butler", "persona:butler"),
    ("be my mentor", "persona:mentor"),
    ("change your personality to the sarcastic one", "persona:sidekick"),
])
def test_voice_commands_for_brains_and_personalities(said, action):
    hit = Commands().handle(said)
    assert hit is not None and hit[1] == action


@pytest.mark.parametrize("said", ["go to work mode", "work mode", "devil mode", "study mode", "be quiet", "I was in deep thought"])
def test_other_modes_are_not_mistaken_for_a_personality_or_deep_mode(said):
    hit = Commands().handle(said)
    assert hit is None or not hit[1] or not hit[1].startswith(("persona:", "deep:"))


def test_deep_mode_without_a_claude_key_says_so_instead():
    out, action = Commands(deep_ok=lambda: False).handle("deep mode")
    assert action is None and "Anthropic" in out
