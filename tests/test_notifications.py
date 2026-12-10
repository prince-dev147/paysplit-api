
from sqlalchemy import select

from app.models import Notification, User
from tests.test_auth import register_and_verify, login

def get_headers(client, email):
    response = login(client, email=email)
    assert response.status_code == 200

    token = response.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}

def create_notification(
    db,
    user_id,
    title="Test notification",
    is_read=False,
):
    notification = Notification(
        user_id=user_id,
        type="test",
        title=title,
        body="This is a test notification.",
        is_read=is_read,
    )

    db.add(notification)
    db.commit()
    db.refresh(notification)

    return notification

def create_verified_user(client, db, email):
    register_and_verify(client, email)

    return db.scalar(
        select(User).where(User.email == email)
    )

def test_notifications_require_authentication(client):
    response = client.get("/notifications")

    assert response.status_code == 401

def test_user_only_sees_own_notifications(client, db):
    user_one = create_verified_user(
        client, db, "user1@test.com"
    )
    user_two = create_verified_user(
        client, db, "user2@test.com"
    )

    create_notification(db, user_one.id, "User one notification")
    create_notification(db, user_two.id, "User two notification")

    headers = get_headers(client, "user1@test.com")

    response = client.get("/notifications", headers=headers)

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert len(data["items"]) == 1
    assert data["items"][0]["title"] == "User one notification"

def test_unread_count(client, db):
    user = create_verified_user(
        client, db, "unread@test.com"
    )

    create_notification(db, user.id, "Unread one")
    create_notification(db, user.id, "Unread two")
    create_notification(db, user.id, "Already read", is_read=True)

    headers = get_headers(client, "unread@test.com")

    response = client.get(
        "/notifications/unread-count",
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["unread_count"] == 2

def test_unread_only_filter(client, db):
    user = create_verified_user(
        client, db, "filter@test.com"
    )

    create_notification(db, user.id, "Unread notification")
    create_notification(
        db, user.id, "Read notification", is_read=True
    )

    headers = get_headers(client, "filter@test.com")

    response = client.get(
        "/notifications?unread_only=true",
        headers=headers,
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert data["items"][0]["title"] == "Unread notification"

def test_user_can_mark_own_notification_as_read(client, db):
    user = create_verified_user(
        client, db, "markread@test.com"
    )

    notification = create_notification(db, user.id)

    headers = get_headers(client, "markread@test.com")

    response = client.patch(
        f"/notifications/{notification.id}/read",
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["notification"]["is_read"] is True

    db.refresh(notification)
    assert notification.is_read is True

def test_user_cannot_mark_another_users_notification_as_read(client, db):
    owner = create_verified_user(
        client, db, "owner@test.com"
    )
    create_verified_user(
        client, db, "stranger@test.com"
    )

    notification = create_notification(db, owner.id)

    headers = get_headers(client, "stranger@test.com")

    response = client.patch(
        f"/notifications/{notification.id}/read",
        headers=headers,
    )

    assert response.status_code == 404

    db.refresh(notification)
    assert notification.is_read is False

def test_mark_all_notifications_as_read(client, db):
    user = create_verified_user(
        client, db, "readall@test.com"
    )

    create_notification(db, user.id, "First")
    create_notification(db, user.id, "Second")
    create_notification(db, user.id, "Already read", is_read=True)

    headers = get_headers(client, "readall@test.com")

    response = client.patch(
        "/notifications/read-all",
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["updated_count"] == 2

    unread_count = client.get(
        "/notifications/unread-count",
        headers=headers,
    )

    assert unread_count.json()["unread_count"] == 0

def test_mark_all_does_not_change_another_users_notifications(client, db):
    owner = create_verified_user(
        client, db, "otherowner@test.com"
    )
    stranger = create_verified_user(
        client, db, "otheruser@test.com"
    )

    notification = create_notification(db, owner.id)

    headers = get_headers(client, "otheruser@test.com")

    response = client.patch(
        "/notifications/read-all",
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["updated_count"] == 0

    db.refresh(notification)
    assert notification.is_read is False