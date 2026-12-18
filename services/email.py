"""Transactional email via Resend (https://resend.com/docs/api-reference/emails/send-email).

With RESEND_API_KEY set, emails go out through Resend's REST API. In development
without a key, they're written to the log instead, so flows can be tested
locally without sending anything. Elsewhere without a key, sending raises
EmailNotConfigured.
"""
from __future__ import annotations

import html
import logging
from typing import Optional

import requests

from config.settings import get_settings

log = logging.getLogger("aerovia.email")

RESEND_URL = "https://api.resend.com/emails"
TIMEOUT_SECONDS = 10

# The last emails written by the console backend (newest last); handy in tests and local runs.
console_outbox: list[dict] = []


class EmailError(Exception):
    """Sending failed; the message is safe to show."""


class EmailNotConfigured(EmailError):
    pass


def send(to: str, subject: str, text: str, html_body: Optional[str] = None,
         idempotency_key: Optional[str] = None) -> Optional[str]:
    """Send one email. Returns the provider's message id (None for the console backend)."""
    settings = get_settings()
    body = html_body or "<p>" + html.escape(text).replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>"

    if not settings.resend_api_key:
        if settings.environment != "development":
            raise EmailNotConfigured("Email isn't set up on this server yet.")
        console_outbox.append({"to": to, "subject": subject, "text": text})
        del console_outbox[:-50]
        log.warning("EMAIL (console backend, not sent)\nTo: %s\nSubject: %s\n\n%s", to, subject, text)
        print(f"\n----- EMAIL (not sent: no RESEND_API_KEY) -----\nTo: {to}\nSubject: {subject}\n\n{text}\n"
              "-----------------------------------------------\n", flush=True)
        return None

    headers = {"Authorization": f"Bearer {settings.resend_api_key}", "Content-Type": "application/json"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key[:256]
    payload = {"from": settings.email_from, "to": [to], "subject": subject, "text": text, "html": body}
    try:
        r = requests.post(RESEND_URL, json=payload, headers=headers, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as e:
        log.warning("Couldn't reach Resend: %s", e)
        raise EmailError("Couldn't send the email right now. Please try again shortly.") from e
    if r.status_code >= 400:
        log.warning("Resend rejected an email (%s): %s", r.status_code, r.text[:500])
        if r.status_code == 429:
            raise EmailError("Too many emails are being sent right now. Please try again in a minute.")
        raise EmailError("The email couldn't be sent. Please try again later.")
    return (r.json() or {}).get("id")
