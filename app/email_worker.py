
"""Worker for delivering queued transactional emails."""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

# Import models before create_all so SQLAlchemy registers their tables.
import app.models  # noqa: F401
import app.models_auth  # noqa: F401
import app.models_notifications  # noqa: F401

from app.db import Base, SessionLocal, engine
from app.email_service import send_email
from app.models_notifications import EmailOutbox

log = logging.getLogger("paysplit.email_worker")

MAX_ATTEMPTS = 5
BATCH_SIZE = 50


def process_email_outbox(db, limit: int = BATCH_SIZE) -> dict:
    """Attempt delivery of due emails and update their queue records."""

    now = datetime.now(timezone.utc)

    messages = db.scalars(
        select(EmailOutbox)
        .where(
            EmailOutbox.status == "pending",
            EmailOutbox.next_attempt_at <= now,
        )
        .order_by(EmailOutbox.created_at.asc())
        .limit(limit)
    ).all()

    sent = 0
    failed = 0

    for message in messages:
        try:
            delivered = send_email(
                message.to_email,
                message.subject,
                message.html,
            )
        except Exception:
            log.exception(
                "Unexpected email worker error for message %s",
                message.id,
            )
            delivered = False

        if delivered:
            message.status = "sent"
            message.sent_at = datetime.now(timezone.utc)
            message.last_error = None
            sent += 1
        else:
            message.attempts += 1
            message.last_error = "Email provider did not confirm delivery"

            if message.attempts >= MAX_ATTEMPTS:
                message.status = "failed"
            else:
                delay_minutes = 2 ** message.attempts
                message.next_attempt_at = (
                    datetime.now(timezone.utc)
                    + timedelta(minutes=delay_minutes)
                )

            failed += 1

        db.commit()

    return {
        "processed": len(messages),
        "sent": sent,
        "failed": failed,
    }


def main():
    """Create missing tables, then process one batch of emails."""

    Base.metadata.create_all(bind=engine)

    with SessionLocal() as db:
        result = process_email_outbox(db)
        print(result)


if __name__ == "__main__":
    main()
