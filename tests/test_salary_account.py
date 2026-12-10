from sqlalchemy import select

from app.models import AuditLog, KycStatus, User
from tests.fakes import FakeProvider
from tests.test_api import auth, make_user
from tests.test_payments import use

BVN = {"bvn": "12345678901"}


def test_provisioning_issues_a_real_account_and_stores_no_bvn(client, db):
    user = make_user(db)
    provider = FakeProvider()
    use(provider)

    r = client.post("/profile/salary-account", json=BVN, headers=auth(user))

    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "active"
    assert body["account_number"] == "0067100155" and body["bank_name"] == "Mock Bank"
    assert provider.va_calls[0]["bvn"] == BVN["bvn"]  # forwarded to the provider once

    db.refresh(user)
    assert user.va_account_number == "0067100155"
    stored = " ".join(str(c.name) + str(getattr(user, c.name)) for c in User.__table__.columns)
    assert BVN["bvn"] not in stored
    audit = " ".join(str(a.meta) for a in db.scalars(select(AuditLog)))
    assert BVN["bvn"] not in audit and "0067100155" not in audit


def test_calling_again_never_issues_a_second_account(client, db):
    user = make_user(db)
    provider = FakeProvider()
    use(provider)

    first = client.post("/profile/salary-account", json=BVN, headers=auth(user)).json()
    second = client.post("/profile/salary-account", json=BVN, headers=auth(user)).json()

    assert first == second
    assert len(provider.va_calls) == 1


def test_requires_kyc_approval(client, db):
    user = make_user(db, kyc=KycStatus.PENDING_REVIEW.value)
    provider = FakeProvider()
    use(provider)

    r = client.post("/profile/salary-account", json=BVN, headers=auth(user))

    assert r.status_code == 403 and r.json()["detail"]["code"] == "kyc_required"
    assert provider.va_calls == []


def test_bvn_must_be_eleven_digits(client, db):
    user = make_user(db)
    use(FakeProvider())
    for bad in ({"bvn": "123"}, {"bvn": "abcdefghijk"}, {}):
        assert client.post("/profile/salary-account", json=bad, headers=auth(user)).status_code == 422


def test_provider_timeout_is_retryable_and_leaves_no_account_details(client, db):
    user = make_user(db)
    provider = FakeProvider()
    provider.va_error = "uncertain"
    use(provider)

    r = client.post("/profile/salary-account", json=BVN, headers=auth(user))
    assert r.status_code == 503
    db.refresh(user)
    assert user.va_account_number is None
    assert client.get("/profile/salary-account", headers=auth(user)).json()["status"] == "pending"

    provider.va_error = None  # provider recovers
    assert client.post("/profile/salary-account", json=BVN, headers=auth(user)).json()["status"] == "active"


def test_provider_refusal_gives_a_generic_error(client, db):
    user = make_user(db)
    provider = FakeProvider()
    provider.va_error = "refused"
    use(provider)

    r = client.post("/profile/salary-account", json=BVN, headers=auth(user))
    assert r.status_code == 502
    assert "Provider refused" not in r.text  # provider wording is not leaked


def test_requires_login(client, db):
    assert client.post("/profile/salary-account", json=BVN).status_code == 401
