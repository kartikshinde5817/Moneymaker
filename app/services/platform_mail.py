"""Email the platform itself sends: verify an address, reset a password,
contact-form messages. These come from the server's own mailbox (SMTP_* in the
environment), never from a customer's mailbox.
"""

from __future__ import annotations

import logging
import smtplib
import socket
import threading
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from app.config import settings
from app.models import utcnow

log = logging.getLogger(__name__)

# What happened to the most recent attempts, so the admin panel can say why
# mail is not arriving without anyone reading server logs.
last_result: dict = {"ok": None, "error": None, "at": None, "to": None}


# The last few things that happened, newest first, for the admin panel.
recent: list[dict] = []


def note(text: str, ok: bool | None = None) -> None:
    recent.insert(0, {"at": utcnow().isoformat(), "text": text, "ok": ok})
    del recent[15:]


def _record(to: str, error: str | None, subject: str = "") -> None:
    last_result.update(ok=error is None, error=error, at=utcnow().isoformat(), to=to)
    note(f"{subject or 'Email'} to {to}: " + ("sent" if error is None else f"FAILED - {error}"), error is None)


def sender_address() -> str:
    return (settings.sender_email or settings.smtp_user or "").strip()


def provider() -> str:
    """How account emails are sent: an HTTPS email API when a key is set (it works on
    hosts that block SMTP), otherwise the server's SMTP mailbox."""
    if settings.brevo_api_key:
        return "brevo"
    if settings.resend_api_key:
        return "resend"
    return "smtp" if settings.smtp_host else ""


def ready() -> bool:
    return bool(provider() and sender_address())


def _deliver_api(to: str, subject: str, text: str, html: str | None, reply_to: str | None) -> str | None:
    """Send through Brevo or Resend over HTTPS (port 443, never blocked)."""
    import httpx

    sender, name, which = sender_address(), settings.platform_name, provider()
    try:
        if which == "brevo":
            body = {"sender": {"name": name, "email": sender}, "to": [{"email": to}], "subject": subject,
                    "textContent": text, **({"htmlContent": html} if html else {}),
                    **({"replyTo": {"email": reply_to}} if reply_to else {})}
            r = httpx.post("https://api.brevo.com/v3/smtp/email", json=body, timeout=30,
                           headers={"api-key": settings.brevo_api_key, "accept": "application/json"})
        else:
            body = {"from": f"{name} <{sender}>", "to": [to], "subject": subject, "text": text,
                    **({"html": html} if html else {}), **({"reply_to": reply_to} if reply_to else {})}
            r = httpx.post("https://api.resend.com/emails", json=body, timeout=30,
                           headers={"Authorization": f"Bearer {settings.resend_api_key}"})
    except httpx.HTTPError as exc:
        return f"Could not reach {which.title()} ({type(exc).__name__}). Check the server's internet access."
    if r.status_code in (200, 201, 202):
        log.info("platform email sent via %s to %s: %s", which, to, subject)
        return None
    try:
        detail = (r.json().get("message") or r.text)[:200]
    except ValueError:
        detail = r.text[:200]
    if r.status_code in (401, 403):
        return f"{which.title()} rejected the API key ({detail})."
    if r.status_code in (400, 422) and "sender" in detail.lower():
        return f"{which.title()} does not accept {sender} as a sender yet: verify it in {which.title()} first ({detail})."
    return f"{which.title()} refused the message (HTTP {r.status_code}): {detail}"


def verification_enforced() -> bool:
    """Verification is only demanded while we can actually deliver the email."""
    return bool(settings.require_email_verification and ready())


def _send(to: str, subject: str, text: str, html: str | None, reply_to: str | None) -> bool:
    error = _deliver(to, subject, text, html, reply_to)
    _record(to, error, subject)
    return error is None


def _deliver(to: str, subject: str, text: str, html: str | None, reply_to: str | None) -> str | None:
    """Send one message. Returns None on success, else a short reason in plain words."""
    if provider() in ("brevo", "resend"):
        return _deliver_api(to, subject, text, html, reply_to)
    msg = EmailMessage()
    sender = sender_address()
    msg["From"] = f"{settings.platform_name} <{sender}>"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] or None)
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    host, port = settings.smtp_host, settings.smtp_port
    try:
        if settings.smtp_use_ssl or port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.ehlo()
            if server.has_extn("starttls"):
                server.starttls()
                server.ehlo()
            elif settings.smtp_user:
                raise RuntimeError(f"{host}:{port} cannot encrypt; not sending credentials")
        with server:
            if settings.smtp_user:
                server.login(settings.smtp_user, settings.smtp_pass)
            server.send_message(msg)
        log.info("platform email sent to %s: %s", to, subject)
        return None
    except smtplib.SMTPAuthenticationError:
        reason = "The mail server rejected the username or password (SMTP_USER / SMTP_PASS)."
    except smtplib.SMTPRecipientsRefused:
        reason = "The mail server refused the recipient address."
    except smtplib.SMTPSenderRefused:
        reason = f"The mail server refused the sender address ({sender}). Use an address on your own domain."
    except (smtplib.SMTPException, socket.error, OSError, RuntimeError) as exc:
        detail = f"{type(exc).__name__}: {exc}"
        if "unreachable" in detail.lower() or "timed out" in detail.lower() or "refused" in detail.lower():
            reason = (f"Could not reach {host}:{port} ({detail}). This host blocks outgoing email ports "
                      f"(Render's free plan does). Fix: add a Brevo API key under Settings → Lead platforms → "
                      f"Brevo (sends over HTTPS, free), or move to a paid plan. Also check SMTP_HOST and SMTP_PORT.")
        else:
            reason = detail
    except Exception as exc:  # noqa: BLE001 - never let a mail problem crash a request
        reason = f"{type(exc).__name__}: {exc}"
    log.error("platform email to %s failed: %s", to, reason)
    return reason


def send_checked(to: str, subject: str, text: str, html: str | None = None) -> str | None:
    """Send now (not in the background) and return the failure reason, or None."""
    if not ready():
        return "Mail is not set up: SMTP_HOST and SENDER_EMAIL (or SMTP_USER) are missing on the server."
    error = _deliver(to, subject, text, html, None)
    _record(to, error, subject)
    return error


def send(to: str, subject: str, text: str, html: str | None = None,
         reply_to: str | None = None, *, background: bool = True) -> bool:
    """Send one email. In the background by default so a slow mail server never
    holds up the page; returns whether it was handed off (or sent)."""
    if not ready():
        log.warning("platform email not configured (SMTP_HOST / SENDER_EMAIL); would send %r to %s:\n%s",
                    subject, to, text)
        _record(to, "Mail is not set up: SMTP_HOST and SENDER_EMAIL (or SMTP_USER) are missing on the server.")
        return False
    if background:
        threading.Thread(target=_send, args=(to, subject, text, html, reply_to), daemon=True).start()
        return True
    return _send(to, subject, text, html, reply_to)


def button_html(intro: str, button: str, url: str, outro: str = "") -> str:
    """A plain, client-safe HTML body with one button and the link as text."""
    name = settings.platform_name
    return f"""<div style="font-family:Arial,sans-serif;max-width:520px;margin:0 auto;color:#0B1220;line-height:1.55">
<p style="font-size:20px;font-weight:700;margin:0 0 18px">{name}</p>
<p>{intro}</p>
<p style="margin:24px 0"><a href="{url}" style="background:#0E7490;color:#fff;text-decoration:none;padding:12px 22px;border-radius:8px;font-weight:600;display:inline-block">{button}</a></p>
<p style="font-size:13px;color:#5D6D7B">Or paste this link into your browser:<br><span style="word-break:break-all">{url}</span></p>
<p style="font-size:13px;color:#5D6D7B">{outro}</p></div>"""
