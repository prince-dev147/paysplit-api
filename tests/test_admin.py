from sqlalchemy import func, select

from app.models import KycStatus, Role, SalaryPayment
from tests.test_api import N, activate, auth, create_rule, create_wallet, make_user


def make_admin(db):
    admin = make_user(db, email="admin@test.com")
    admin.role = Role.ADMIN.value
    db.commit()
    return admin


def setup_user_with_wallet_rule(client, db, email="ada@test.com", amount=1000):
    user = make_user(db, email=email)
    h = auth(user)
    wallet = create_wallet(client, h)
    rule = create_rule(client, h, "wallet", wallet["id"], value=N(amount)).json()
    activate(client, h, rule["id"])
    return user, h, wallet


def test_payin_requires_admin(client, db):
    user, h, _ = setup_user_with_wallet_rule(client, db)
    r = client.post("/admin/payins", json={"user_id": user.id, "amount_kobo": N(5000)}, headers=h)
    assert r.status_code == 403


def test_payin_requires_login(client, db):
    user = make_user(db)
    r = client.post("/admin/payins", json={"user_id": user.id, "amount_kobo": N(5000)})
    assert r.status_code == 401


def test_payin_rejects_unverified_user(client, db):
    admin = make_admin(db)
    user = make_user(db, email="new@test.com", kyc=KycStatus.NOT_STARTED.value)
    r = client.post(
        "/admin/payins",
        json={"user_id": user.id, "amount_kobo": N(5000)},
        headers=auth(admin),
    )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "user_not_eligible"
    assert db.scalar(select(func.count()).select_from(SalaryPayment)) == 0


def test_payin_unknown_user(client, db):
    admin = make_admin(db)
    r = client.post(
        "/admin/payins",
        json={"user_id": "0" * 32, "amount_kobo": N(5000)},
        headers=auth(admin),
    )
    assert r.status_code == 404


def test_payin_rejects_bad_amount(client, db):
    admin = make_admin(db)
    user = make_user(db, email="u@test.com")
    for bad in (0, -5):
        r = client.post(
            "/admin/payins",
            json={"user_id": user.id, "amount_kobo": bad},
            headers=auth(admin),
        )
        assert r.status_code == 422


def test_payin_runs_split_and_reconciles(client, db):
    admin = make_admin(db)
    user, h, wallet = setup_user_with_wallet_rule(client, db, amount=1000)

    r = client.post(
        "/admin/payins",
        json={"user_id": user.id, "amount_kobo": N(5000)},
        headers=auth(admin),
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["duplicate"] is False
    assert body["admin_id"] == admin.id
    execution = body["execution"]
    assert execution is not None
    assert execution["salary_kobo"] == N(5000)
    assert execution["wallet_total_kobo"] == N(1000)
    assert execution["remaining_kobo"] == N(4000)
    assert (
        execution["wallet_total_kobo"]
        + execution["beneficiary_total_kobo"]
        + execution["remaining_kobo"]
        == execution["salary_kobo"]
    )

    balance = client.get(f"/wallets/{wallet['id']}", headers=h).json()["balance_kobo"]
    assert balance == N(1000)


def test_payin_is_idempotent(client, db):
    admin = make_admin(db)
    user, h, wallet = setup_user_with_wallet_rule(client, db, amount=1000)
    payload = {
        "user_id": user.id,
        "amount_kobo": N(5000),
        "idempotency_key": "demo-run-0001",
    }

    first = client.post("/admin/payins", json=payload, headers=auth(admin))
    second = client.post("/admin/payins", json=payload, headers=auth(admin))

    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["duplicate"] is False
    assert second.json()["duplicate"] is True
    assert first.json()["salary_payment_id"] == second.json()["salary_payment_id"]
    assert db.scalar(select(func.count()).select_from(SalaryPayment)) == 1

    balance = client.get(f"/wallets/{wallet['id']}", headers=h).json()["balance_kobo"]
    assert balance == N(1000)  # not N(2000): the split ran once


def test_payin_without_rules_still_records_salary(client, db):
    admin = make_admin(db)
    user = make_user(db, email="norules@test.com")
    r = client.post(
        "/admin/payins",
        json={"user_id": user.id, "amount_kobo": N(2000)},
        headers=auth(admin),
    )
    assert r.status_code == 201
    assert r.json()["execution"] is None
    assert r.json()["note"]


def test_payin_rejects_bad_idempotency_key(client, db):
    admin = make_admin(db)
    user = make_user(db, email="k@test.com")
    r = client.post(
        "/admin/payins",
        json={"user_id": user.id, "amount_kobo": N(100), "idempotency_key": "bad key!"},
        headers=auth(admin),
    )
    assert r.status_code == 422


def test_admin_user_list_shows_eligibility(client, db):
    admin = make_admin(db)
    make_user(db, email="ok@test.com")
    make_user(db, email="pending@test.com", kyc=KycStatus.NOT_STARTED.value)

    r = client.get("/admin/users", headers=auth(admin))
    assert r.status_code == 200
    by_email = {u["email"]: u for u in r.json()["items"]}
    assert "admin@test.com" not in by_email  # admins are not customers
    assert by_email["ok@test.com"]["payin_eligible"] is True
    assert by_email["pending@test.com"]["payin_eligible"] is False
    assert by_email["pending@test.com"]["payin_ineligible_reason"]

    assert client.get("/admin/users", headers=auth(make_user(db, email="x@test.com"))).status_code == 403


def test_admin_payin_history(client, db):
    admin = make_admin(db)
    user, _, _ = setup_user_with_wallet_rule(client, db)
    created = client.post(
        "/admin/payins",
        json={"user_id": user.id, "amount_kobo": N(3000)},
        headers=auth(admin),
    ).json()

    listing = client.get("/admin/payins", headers=auth(admin)).json()
    assert listing["total"] == 1
    assert listing["items"][0]["salary_payment_id"] == created["salary_payment_id"]

    detail = client.get(f"/admin/payins/{created['salary_payment_id']}", headers=auth(admin))
    assert detail.status_code == 200
    assert detail.json()["execution"]["items"]
    assert client.get("/admin/payins/doesnotexist", headers=auth(admin)).status_code == 404