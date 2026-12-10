import os

# Force safe test settings BEFORE the app is imported (env vars beat .env).
os.environ["JWT_SECRET"] = "test-secret-not-for-production-use-1234567890"
os.environ["ENVIRONMENT"] = "test"
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ["RESEND_API_KEY"] = ""
os.environ["ADMIN_EMAIL"] = ""
os.environ["ADMIN_PASSWORD"] = ""
os.environ["FLUTTERWAVE_SECRET_KEY"] = ""
os.environ["FLUTTERWAVE_WEBHOOK_HASH"] = "test-hash"
os.environ["PAYOUT_MODE"] = "live"
os.environ["SCHEDULER_ENABLED"] = "false"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401,E402
import app.models_auth  # noqa: F401,E402
from app import email_service  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import app as fastapi_app  # noqa: E402
from app.providers import get_provider  # noqa: E402
from tests.fakes import FakeProvider  # noqa: E402


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def client(db):
    def override_get_db():
        yield db

    fastapi_app.dependency_overrides[get_db] = override_get_db
    fastapi_app.dependency_overrides[get_provider] = lambda: FakeProvider()  # never hit the network
    email_service.outbox.clear()
    yield TestClient(fastapi_app)  # no `with`: lifespan (real DB) is not started
    fastapi_app.dependency_overrides.clear()
    email_service.outbox.clear()