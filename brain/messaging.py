"""Messages and email: the only things he does that leave this machine.

Everything else his hands do can be undone: a file goes to the trash, an app can be reopened.
A WhatsApp message to the wrong person, or an email with a misheard sentence in it, cannot. So
both go through the same two-step gate as deleting a file, and the gate is enforced here, not
in the prompt:

  1. The first call never sends. It arms that exact (recipient, text) and hands back the
     question to read out, word for word, so the boss hears who it is going to and what it says.
  2. Only a second call for the same recipient and the same text, within ARM_WINDOW seconds,
     goes through. A model that skips the question and claims confirmed=true lands back at
     step 1, and so does one that changes a single word of the message after he said yes.

How it goes out:
  * Email is sent directly over SMTP when EMAIL_ADDRESS and EMAIL_APP_PASSWORD are set (a Gmail
    app password works). Without them nothing can be sent for him, so the draft opens in his
    mail app, filled in, and he presses Send himself.
  * WhatsApp and Telegram have no API a personal account can use, so a confirmed message is
    handed to the control loop (control.py), which drives the real app on screen the way he
    would: search the contact, check the chat header, type, Enter.
"""

from __future__ import annotations

import logging
import os
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from urllib.parse import quote

from hands import ARM_WINDOW, Unsafe, open_url

log = logging.getLogger("brain.messaging")

MAX_MESSAGE = 2000
MAX_SUBJECT = 200
MAX_BODY = 20_000
MAX_RECIPIENTS = 5
EMAIL_RX = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

# Chat apps by how he'd say them -> how the control loop should name the app on screen.
CHAT_APPS = {
    "whatsapp": "WhatsApp", "whats app": "WhatsApp", "zapzap": "WhatsApp",
    "telegram": "Telegram", "tg": "Telegram",
}

# key -> when it was armed
_armed: dict[tuple, float] = {}


def _check(key: tuple, confirmed: bool) -> bool:
    """True if this exact action was armed recently and is now confirmed. Arms it otherwise."""
    fresh = time.monotonic() - _armed.get(key, 0.0) < ARM_WINDOW
    if confirmed and fresh:
        _armed.pop(key, None)
        return True
    _armed[key] = time.monotonic()
    return False


def _clean(text: str) -> str:
    return str(text or "").replace("\r\n", "\n").strip()


# ── chat apps ──
def chat_app(app: str) -> str:
    want = " ".join(str(app or "").lower().split())
    if want in CHAT_APPS:
        return CHAT_APPS[want]
    raise Unsafe(f"I can send through WhatsApp or Telegram, not {app!r}")


def prepare_message(app: str, to: str, text: str, confirmed: bool = False) -> tuple[str, str | None]:
    """(what to tell the model, the control task to run or None).

    The task is only ever returned for a message he has just heard read back and approved.
    """
    name = chat_app(app)
    who = " ".join(str(to or "").split())
    body = _clean(text)
    if not who:
        raise Unsafe("you didn't say who it's for")
    if len(who) > 80:
        raise Unsafe("that contact name is too long")
    if not body:
        raise Unsafe("you didn't say what to send")
    if len(body) > MAX_MESSAGE:
        raise Unsafe(f"that message is too long ({len(body)} characters)")

    if not _check(("chat", name, who.lower(), body), confirmed):
        preview = body if len(body) <= 160 else body[:160] + "..."
        return (
            f"Not sent yet. Ask the boss exactly this: 'Send {who} on {name}: \"{preview}\". Should I send it, boss?' "
            "If he says yes, call send_message again with the same app, to and text, and confirmed=true. "
            "If he changes anything, call again with confirmed=false and read it back again.",
            None,
        )
    task = (
        f"Send one {name} message.\n"
        f"Recipient: {who}\n"
        f"Message text, exactly, between the markers:\n<<<\n{body}\n>>>\n\n"
        f"The boss has already heard this exact message and recipient read back and said yes, so pressing "
        f"Enter to send THIS message is approved. Nothing else is.\n"
        f"Steps: bring {name} to the front (it has been launched for you; it may take a few seconds to "
        f"appear). Use its search to find the chat with {who}. Open it only if the chat header clearly "
        f"shows that name; if there is no match, or more than one that could be it, stop and say who you "
        f"found instead of guessing. Click the message box, type the text exactly, press Enter, then take "
        f"a screenshot and check the message shows as sent in that chat."
    )
    return f"Sending to {who} on {name} now. I'm driving the app on screen; you'll hear when it's done.", task


# ── email ──
def email_ready() -> bool:
    return bool(os.environ.get("EMAIL_ADDRESS") and os.environ.get("EMAIL_APP_PASSWORD"))


def _recipients(to: str) -> list[str]:
    out = [a.strip() for a in re.split(r"[,;\s]+", str(to or "")) if a.strip()]
    if not out:
        raise Unsafe("you didn't say who the email is for")
    if len(out) > MAX_RECIPIENTS:
        raise Unsafe(f"that's more than {MAX_RECIPIENTS} recipients; I won't mass-email by voice")
    bad = [a for a in out if not EMAIL_RX.match(a)]
    if bad:
        raise Unsafe(f"{bad[0]!r} isn't an email address I can use; get the exact address from the boss")
    return out


def _compose_link(to: list[str], subject: str, body: str) -> str:
    return f"mailto:{','.join(to)}?subject={quote(subject)}&body={quote(body)}"


def draft_email(to: str, subject: str, body: str) -> str:
    """Open a filled-in draft in his mail app. Sends nothing, so it needs no gate."""
    rcpt = _recipients(to)
    subj, text = _clean(subject)[:MAX_SUBJECT], _clean(body)
    if len(text) > MAX_BODY:
        raise Unsafe("that email is too long")
    link = _compose_link(rcpt, subj, text)
    if len(link) > 8000:  # mail clients truncate long mailto links; better to say so than lose text
        raise Unsafe("that email is too long to hand to the mail app; save it as a document instead")
    open_url(link)
    return f"The draft to {', '.join(rcpt)} is open in his mail app. It is NOT sent; he presses Send."


def send_email(to: str, subject: str, body: str, confirmed: bool = False) -> str:
    rcpt = _recipients(to)
    subj, text = _clean(subject), _clean(body)
    if not subj:
        raise Unsafe("the email needs a subject")
    if len(subj) > MAX_SUBJECT or len(text) > MAX_BODY:
        raise Unsafe("that email is too long")
    if not text:
        raise Unsafe("the email is empty")
    if not email_ready():
        return (
            "Direct sending isn't set up (no EMAIL_ADDRESS / EMAIL_APP_PASSWORD), so "
            + draft_email(to, subj, text)
        )

    if not _check(("email", tuple(a.lower() for a in rcpt), subj, text), confirmed):
        preview = text if len(text) <= 200 else text[:200] + "..."
        return (
            f"Not sent yet. Read it back and ask exactly this: 'Email to {', '.join(rcpt)}, subject \"{subj}\": "
            f"\"{preview}\". Should I send it, boss?' If he says yes, call send_email again with the same "
            "to, subject and body, and confirmed=true. If he changes anything, start again with confirmed=false."
        )

    sender = os.environ["EMAIL_ADDRESS"]
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(rcpt)
    msg["Subject"] = subj
    msg.set_content(text)
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    ctx = ssl.create_default_context()
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
                s.login(sender, os.environ["EMAIL_APP_PASSWORD"])
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.starttls(context=ctx)
                s.login(sender, os.environ["EMAIL_APP_PASSWORD"])
                s.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise Unsafe("the mail server rejected the login; check EMAIL_APP_PASSWORD (Gmail needs an app password)") from None
    except (smtplib.SMTPException, OSError) as e:
        raise Unsafe(f"the email didn't go: {e}") from None
    log.info("emailed %s (%d chars)", rcpt, len(text))
    return f"Sent to {', '.join(rcpt)}."
