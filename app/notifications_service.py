
"""Central service for idempotent in-app notifications and email queuing."""

from datetime import datetime, timezone
from html import escape
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Notification, User
from app.models_notifications import EmailOutbox, NotificationEvent


def create_notification(
    db: Session,
    *,
    user: User,
    event_key: str,
    type_: str,
    title: str,
    body: str,
) -> bool:
    """Create one notification and one email queue entry per event."""

    notification_id = uuid4().hex

    # The unique event key protects against duplicate notifications.
    try:
        with db.begin_nested():
            event = NotificationEvent(
                event_key=event_key,
                user_id=user.id,
                notification_id=notification_id,
            )
            db.add(event)
            db.flush()
    except IntegrityError:
        # This event has already been recorded.
        return False

    notification = Notification(
        id=notification_id,
        user_id=user.id,
        type=type_,
        title=title,
        body=body[:500],
    )
    db.add(notification)

    # Escape user-controlled content before putting it in HTML.
    safe_title = escape(title)
    safe_body = escape(body)

    email_html = f"""
    <!DOCTYPE html>
    <html>
      <body>
        <h2>{safe_title}</h2>
        <p>{safe_body}</p>
        <p>Sign in to your PaySplit account for more information.</p>
      </body>
    </html>
    """

    if user.email:
        db.add(
            EmailOutbox(
                id=uuid4().hex,
                event_key=event_key,
                user_id=user.id,
                to_email=user.email,
                subject=title[:200],
                html=email_html,
                status="pending",
            )
        )

    return True
