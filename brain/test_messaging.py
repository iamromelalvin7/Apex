"""Messages and email leave the machine, so the gate is what's under test."""

import os
import tempfile
import time

os.environ["BOOGEYMAN_VOICE"] = "0"
os.environ.setdefault("BOOGEYMAN_WORKSPACE", tempfile.mkdtemp())

import pytest  # noqa: E402

import hands  # noqa: E402
import messaging  # noqa: E402


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    messaging._armed.clear()
    opened = []
    monkeypatch.setattr(messaging, "open_url", lambda u: opened.append(u) or "ok")
    yield opened


def test_first_message_call_never_sends():
    said, task = messaging.prepare_message("whatsapp", "Ama", "I'm on my way")
    assert task is None and "Not sent yet" in said and "Ama" in said


def test_confirmed_without_arming_does_not_send():
    _, task = messaging.prepare_message("telegram", "Kofi", "hi", confirmed=True)
    assert task is None


def test_armed_then_confirmed_gives_the_task():
    messaging.prepare_message("whatsapp", "Ama", "I'm on my way")
    _, task = messaging.prepare_message("whatsapp", "Ama", "I'm on my way", confirmed=True)
    assert task and "WhatsApp" in task and "I'm on my way" in task and "Ama" in task


def test_changing_one_word_after_yes_needs_a_new_yes():
    messaging.prepare_message("whatsapp", "Ama", "see you at 6")
    _, task = messaging.prepare_message("whatsapp", "Ama", "see you at 9", confirmed=True)
    assert task is None


def test_a_different_recipient_needs_a_new_yes():
    messaging.prepare_message("whatsapp", "Ama", "hi")
    _, task = messaging.prepare_message("whatsapp", "Kwame", "hi", confirmed=True)
    assert task is None


def test_arming_expires():
    messaging.prepare_message("whatsapp", "Ama", "hi")
    for k in messaging._armed:
        messaging._armed[k] = time.monotonic() - hands.ARM_WINDOW - 1
    _, task = messaging.prepare_message("whatsapp", "Ama", "hi", confirmed=True)
    assert task is None


def test_only_known_chat_apps():
    with pytest.raises(hands.Unsafe):
        messaging.prepare_message("signal", "Ama", "hi")


def test_email_without_smtp_opens_a_draft_and_sends_nothing(monkeypatch, clean):
    monkeypatch.delenv("EMAIL_ADDRESS", raising=False)
    monkeypatch.delenv("EMAIL_APP_PASSWORD", raising=False)
    out = messaging.send_email("a@b.com", "Hi", "Body", confirmed=True)
    assert "NOT sent" in out and clean and clean[0].startswith("mailto:a@b.com")


def test_email_gate(monkeypatch):
    monkeypatch.setenv("EMAIL_ADDRESS", "me@x.com")
    monkeypatch.setenv("EMAIL_APP_PASSWORD", "pw")
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a): pass
        def send_message(self, m): sent.append(m)

    monkeypatch.setattr(messaging.smtplib, "SMTP_SSL", FakeSMTP)
    assert "Not sent yet" in messaging.send_email("a@b.com", "Hi", "Body", confirmed=True)
    assert not sent, "confirmed=true without having asked must not send"
    messaging.send_email("a@b.com", "Hi", "Body changed", confirmed=True)  # re-arms the new text
    assert not sent
    assert messaging.send_email("a@b.com", "Hi", "Body changed", confirmed=True).startswith("Sent")
    assert len(sent) == 1 and sent[0]["To"] == "a@b.com"


@pytest.mark.parametrize("bad", ["kofi", "a@b", "a@b.com, c", ",".join(f"x{i}@y.com" for i in range(6))])
def test_bad_addresses_are_refused(bad):
    with pytest.raises(hands.Unsafe):
        messaging.draft_email(bad, "s", "b")
