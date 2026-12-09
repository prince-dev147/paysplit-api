import re
from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app import email_service
from app.deps import require_admin
from app.models import AuditLog, User, utcnow
from app.models_auth import EmailToken

PASSWORD = "Str0ngPass!"


def reg_body(email="ada@test.com", password=PASSWORD, confirm=None):
    return {
        "first_name": "Ada",
        "last_name": "Obi",
        "email": email,
        "password": password,
        "confirm_password": confirm if confirm is not None else password,
    }


def token_from_last_email():
    html = email_service.outbox[-1]["html"]
    return re.search(r"token=([\w-]+)", html).group(1)


def register_and_verify(client, email="ada@test.com"):
    assert client.post("/auth/register", json=reg_body(email)).status_code == 202
    token = token_from_last_email()
    assert client.post("/auth/verify-email", json={"token": token}).status_code == 200


def login(client, email="ada@test.com", password=PASSWORD):
    return client.post("/auth/login", json={"email": email, "password": password})


def test_register_sends_verification_email(client, db):
    response = client.post("/auth/register", json=reg_body())
    assert response.status_code == 202
    user = db.scalar(select(User))
    assert user.email == "ada@test.com" and user.email_verified is False
    assert user.password_hash != PASSWORD
    assert len(email_service.outbox) == 1


def test_weak_password_rejected(client):
    assert client.post("/auth/register", json=reg_body(password="weak")).status_code == 422
    assert client.post("/auth/register", json=reg_body(password="alllowercase1")).status_code == 422


def test_password_mismatch_rejected(client):
    response = client.post("/auth/register", json=reg_body(confirm="Different1Pass"))
    assert response.status_code == 422


def test_duplicate_registration_is_safe_and_generic(client, db):
    first = client.post("/auth/register", json=reg_body())
    second = client.post("/auth/register", json=reg_body())
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()
    assert db.scalar(select(func.count()).select_from(User)) == 1
    assert len(email_service.outbox) == 1


def test_login_blocked_until_email_verified(client):
    client.post("/auth/register", json=reg_body())
    assert login(client).status_code == 403


def test_verify_then_login_and_me(client, db):
    register_and_verify(client)
    response = login(client)
    assert response.status_code == 200
    token = response.json()["access_token"]

    me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["email"] == "ada@test.com"
    assert "password_hash" not in me.json()
    assert db.scalar(select(AuditLog).where(AuditLog.action == "login.success")) is not None


def test_wrong_password_and_unknown_email_look_identical(client):
    register_and_verify(client)
    wrong = login(client, password="WrongPass123")
    unknown = login(client, email="nobody@test.com")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()


def test_verification_token_is_single_use_and_garbage_rejected(client):
    client.post("/auth/register", json=reg_body())
    token = token_from_last_email()
    assert client.post("/auth/verify-email", json={"token": token}).status_code == 200
    assert client.post("/auth/verify-email", json={"token": token}).status_code == 400
    assert client.post("/auth/verify-email", json={"token": "x" * 40}).status_code == 400


def test_expired_verification_token_rejected(client, db):
    client.post("/auth/register", json=reg_body())
    token = token_from_last_email()
    row = db.scalar(select(EmailToken))
    row.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()

    assert client.post("/auth/verify-email", json={"token": token}).status_code == 400
    assert db.scalar(select(User)).email_verified is False


def test_protected_endpoint_requires_valid_token(client):
    assert client.get("/auth/me").status_code == 401
    assert client.get("/auth/me", headers={"Authorization": "Bearer garbage"}).status_code == 401


def test_password_reset_flow_invalidates_old_sessions(client):
    register_and_verify(client)
    old_access = login(client).json()["access_token"]

    assert client.post("/auth/forgot-password", json={"email": "ada@test.com"}).status_code == 202
    token = token_from_last_email()
    new_password = "NewStr0ngPass!"
    payload = {"token": token, "password": new_password, "confirm_password": new_password}

    assert client.post("/auth/reset-password", json=payload).status_code == 200
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {old_access}"}).status_code == 401
    assert login(client, password=PASSWORD).status_code == 401
    assert login(client, password=new_password).status_code == 200
    assert client.post("/auth/reset-password", json=payload).status_code == 400  # single use


def test_forgot_password_for_unknown_email_is_generic_and_sends_nothing(client):
    response = client.post("/auth/forgot-password", json={"email": "ghost@test.com"})
    assert response.status_code == 202
    assert len(email_service.outbox) == 0


def test_require_admin_blocks_customers():
    user = User(email="x@t.com", password_hash="x", first_name="A", last_name="B", role="user")
    with pytest.raises(HTTPException) as exc:
        require_admin(user)
    assert exc.value.status_code == 403
    user.role = "admin"
    assert require_admin(user) is user