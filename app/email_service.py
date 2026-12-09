import logging

import httpx

from app.config import settings

log = logging.getLogger("paysplit.email")

# Test/dev only: captured messages so tests can read verification links.
outbox: list[dict] = []


def send_email(to: str, subject: str, html: str) -> bool:
    if settings.resend_api_key:
        try:
            response = httpx.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {settings.resend_api_key}"},
                json={"from": settings.email_from, "to": [to], "subject": subject, "html": html},
                timeout=10,
            )
            response.raise_for_status()
            return True
        except httpx.HTTPError:
            log.exception("Email delivery failed (subject=%s)", subject)
            return False

    # No provider configured. Never log the body: it can contain tokens.
    log.warning("No email provider configured; message not sent (subject=%s)", subject)
    if settings.environment != "production":
        outbox.append({"to": to, "subject": subject, "html": html})
    return False