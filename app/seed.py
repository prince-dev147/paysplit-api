from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Role, User
from app.security import hash_password


def seed_admin(db: Session) -> None:
    """Create the admin account from ADMIN_EMAIL / ADMIN_PASSWORD if it does not exist."""
    if not (settings.admin_email and settings.admin_password):
        return
    email = settings.admin_email.lower()
    if db.scalar(select(User.id).where(User.email == email)) is not None:
        return
    db.add(
        User(
            email=email,
            password_hash=hash_password(settings.admin_password),
            first_name="PaySplit",
            last_name="Admin",
            role=Role.ADMIN.value,
            email_verified=True,
        )
    )