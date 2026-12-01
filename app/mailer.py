"""Plain-text invitation email over SMTP (stdlib only).

Plain text on purpose: there's no HTML to inject into, and links stay visible to the reader. Header values pass through EmailMessage, which rejects CR/LF, and names are also stripped of control characters before use.
"""

import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from flask import current_app

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class MailError(Exception):
    pass


def mail_enabled():
    cfg = current_app.config
    return bool(cfg["SMTP_HOST"] and cfg["MAIL_FROM"])


def clean(text, limit=200):
    return _CONTROL.sub(" ", text or "").strip()[:limit]


def invite_message(to_email, name, exam_title, url, expires_at, note=""):
    cfg = current_app.config
    org = clean(cfg["ORG_NAME"])
    msg = EmailMessage()
    msg["Subject"] = f"{org}: your screening exam invitation"
    msg["From"] = cfg["MAIL_FROM"]
    msg["To"] = formataddr((clean(name), to_email)) if name else to_email
    if cfg["MAIL_REPLY_TO"]:
        msg["Reply-To"] = cfg["MAIL_REPLY_TO"]
    msg["Message-ID"] = make_msgid(domain=cfg["MAIL_FROM"].rsplit("@", 1)[-1].strip("> "))
    greeting = f"Hello {clean(name)}," if name else "Hello,"
    body = [
        greeting,
        "",
        f"{org} has invited you to complete a short screening exam: {clean(exam_title)}.",
        "",
        "Start here (this link is personal, so please don't share it):",
        url,
        "",
        f"You'll be asked to sign in with the account for {to_email} to confirm it's you.",
        f"Please start before {expires_at:%Y-%m-%d %H:%M} UTC. Once you begin, the exam is timed,",
        "so set aside uninterrupted time and use a stable connection.",
    ]
    if note.strip():
        body += ["", "A note from the hiring team:", note.strip()[:2000]]
    body += ["", "If you weren't expecting this email, you can ignore it.", "", org]
    msg.set_content("\n".join(body))
    return msg


def send(messages):
    """Send messages over one connection. Returns {to_address: error_or_None}."""
    cfg = current_app.config
    results = {}
    context = ssl.create_default_context()
    try:
        if cfg["SMTP_SECURITY"] == "ssl":
            server = smtplib.SMTP_SSL(cfg["SMTP_HOST"], cfg["SMTP_PORT"], timeout=cfg["SMTP_TIMEOUT"], context=context)
        else:
            server = smtplib.SMTP(cfg["SMTP_HOST"], cfg["SMTP_PORT"], timeout=cfg["SMTP_TIMEOUT"])
        with server:
            if cfg["SMTP_SECURITY"] == "starttls":
                server.starttls(context=context)
            if cfg["SMTP_USERNAME"]:
                server.login(cfg["SMTP_USERNAME"], cfg["SMTP_PASSWORD"])
            for msg in messages:
                to = msg["To"].addresses[0].addr_spec
                try:
                    server.send_message(msg)
                    results[to] = None
                except smtplib.SMTPException as exc:
                    results[to] = exc.__class__.__name__
    except (OSError, smtplib.SMTPException) as exc:
        current_app.logger.warning("SMTP connection failed: %s", exc.__class__.__name__)
        for msg in messages:
            results.setdefault(msg["To"].addresses[0].addr_spec, "connection failed")
    return results
