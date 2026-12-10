from datetime import date

from app.api_utils import next_expected_salary_date
from app.engine import receive_salary
from app.ledger import (
    credit, debit, ensure_system_accounts, get_system_account, open_account, post_transaction,
)
from app.models import AccountType, KycStatus, User, Wallet
from app.security import create_access_token, hash_password

_HASH = hash_password("Str0ngPass!")


def N(naira: int) -> int:
    return naira * 100


def make_user(db, email="ada@test.com", kyc=KycStatus.APPROVED.value):
    ensure_system_accounts(db)
    user = User(email=email, password_hash=_HASH, first_name="Ada", last_name="Obi",
                email_verified=True, kyc_status=kyc)
    db.add(user)
    db.flush()
    salary = open_account(db, user_id=user.id, account_type=AccountType.SALARY)
    user.salary_account_id = salary.id
    db.commit()
    return user


def auth(user):
    return {"Authorization": f"Bearer {create_access_token(user)}"}


def create_wallet(client, h, name="Savings", **extra):
    r = client.post("/wallets", json={"name": name, "category": "Savings", **extra}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def create_beneficiary(client, h, name="Mother", account="0123456789"):
    r = client.post("/beneficiaries", json={
        "name": name, "category": "Family", "bank_name": "Test Bank", "bank_code": "058",
        "account_number": account, "account_name": "MOTHER A"}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def create_rule(client, h, dest_type, dest_id, method="fixed", value=N(1000), priority=1, name="rule"):
    return client.post("/rules", json={
        "name": name, "destination_type": dest_type, "destination_id": dest_id,
        "method": method, "value": value, "priority": priority}, headers=h)


def activate(client, h, rule_id):
    r = client.post(f"/rules/{rule_id}/activate", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def test_next_expected_salary_date_clamps_to_month_end():
    assert next_expected_salary_date(31, date(2027, 2, 10)) == date(2027, 2, 28)
    assert next_expected_salary_date(30, date(2028, 2, 1)) == date(2028, 2, 29)
    assert next_expected_salary_date(31, date(2027, 3, 1)) == date(2027, 3, 31)
    assert next_expected_salary_date(15, date(2026, 12, 20)) == date(2027, 1, 15)
    assert next_expected_salary_date(15, date(2026, 12, 15)) == date(2026, 12, 15)


def test_wallet_crud(client, db):
    h = auth(make_user(db))
    w = create_wallet(client, h, target_kobo=N(500_000), description="rainy day")
    assert w["balance_kobo"] == 0 and w["progress_percent"] == 0 and w["has_rule"] is False
    assert client.get("/wallets", headers=h).json()[0]["id"] == w["id"]

    r = client.patch(f"/wallets/{w['id']}", json={"name": "Emergency fund", "target_kobo": None}, headers=h)
    assert r.status_code == 200
    assert r.json()["name"] == "Emergency fund"
    assert r.json()["target_kobo"] is None and r.json()["progress_percent"] is None

    detail = client.get(f"/wallets/{w['id']}", headers=h).json()
    assert detail["total_allocated_kobo"] == 0 and detail["linked_rule"] is None

    assert client.post("/wallets", json={"name": "x", "category": "Nonsense"}, headers=h).status_code == 422
    bad_target = {"name": "x", "category": "Savings", "target_kobo": -5}
    assert client.post("/wallets", json=bad_target, headers=h).status_code == 422


def test_users_cannot_access_each_others_resources(client, db):
    a, b = make_user(db, "a@test.com"), make_user(db, "b@test.com")
    w = create_wallet(client, auth(a))
    hb = auth(b)
    assert client.get(f"/wallets/{w['id']}", headers=hb).status_code == 404
    assert client.patch(f"/wallets/{w['id']}", json={"name": "hack"}, headers=hb).status_code == 404
    assert client.delete(f"/wallets/{w['id']}", headers=hb).status_code == 404
    assert create_rule(client, hb, "wallet", w["id"]).status_code == 404
    assert client.get("/wallets", headers=hb).json() == []
    assert client.get("/wallets").status_code == 401


def test_rules_one_per_destination(client, db):
    h = auth(make_user(db))
    w = create_wallet(client, h)
    first = create_rule(client, h, "wallet", w["id"])
    assert first.status_code == 201 and first.json()["status"] == "draft"

    second = create_rule(client, h, "wallet", w["id"])
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "rule_exists"
    assert second.json()["detail"]["rule_id"] == first.json()["id"]

    assert client.delete(f"/rules/{first.json()['id']}", headers=h).status_code == 204
    third = create_rule(client, h, "wallet", w["id"])
    assert third.status_code == 201
    assert client.get(f"/wallets/{w['id']}", headers=h).json()["linked_rule"]["id"] == third.json()["id"]


def test_rule_activation_requires_kyc(client, db):
    user = make_user(db, kyc=KycStatus.NOT_STARTED.value)
    h = auth(user)
    w = create_wallet(client, h)
    rule = create_rule(client, h, "wallet", w["id"]).json()
    assert rule["status"] == "draft"  # configuring is allowed before KYC

    blocked = client.post(f"/rules/{rule['id']}/activate", headers=h)
    assert blocked.status_code == 403 and blocked.json()["detail"]["code"] == "kyc_required"

    user.kyc_status = KycStatus.APPROVED.value
    db.commit()
    live = activate(client, h, rule["id"])
    assert live["status"] == "active" and live["operational"] is True

    user.kyc_status = KycStatus.REVERIFICATION_REQUIRED.value
    db.commit()
    shown = client.get(f"/rules/{rule['id']}", headers=h).json()
    assert shown["operational"] is False and shown["blocked_reason"] == "kyc_required"


def test_percentage_rules_cannot_exceed_100_percent(client, db):
    h = auth(make_user(db))
    w1, w2 = create_wallet(client, h, "A"), create_wallet(client, h, "B")
    r1 = create_rule(client, h, "wallet", w1["id"], "percentage", 6000, 1).json()
    activate(client, h, r1["id"])
    r2 = create_rule(client, h, "wallet", w2["id"], "percentage", 5000, 2).json()
    assert client.post(f"/rules/{r2['id']}/activate", headers=h).status_code == 422

    assert client.patch(f"/rules/{r2['id']}", json={"value": 4000}, headers=h).status_code == 200
    activate(client, h, r2["id"])
    assert client.patch(f"/rules/{r1['id']}", json={"value": 7000}, headers=h).status_code == 422


def test_rule_values_and_priority_validated(client, db):
    h = auth(make_user(db))
    w = create_wallet(client, h)
    assert create_rule(client, h, "wallet", w["id"], priority=0).status_code == 422
    assert create_rule(client, h, "wallet", w["id"], priority=11).status_code == 422
    assert create_rule(client, h, "wallet", w["id"], "percentage", 10_001).status_code == 422
    assert create_rule(client, h, "wallet", w["id"], "fixed", 0).status_code == 422


def test_beneficiary_masking_and_validation(client, db):
    h = auth(make_user(db))
    b = create_beneficiary(client, h)
    assert b["account_number_masked"] == "******6789" and "account_number" not in b

    bad = {"name": "X", "category": "Family", "bank_name": "T", "bank_code": "058", "account_number": "123"}
    assert client.post("/beneficiaries", json=bad, headers=h).status_code == 422
    dup = {"name": "Dup", "category": "Family", "bank_name": "Test Bank", "bank_code": "058",
           "account_number": "0123456789"}
    assert client.post("/beneficiaries", json=dup, headers=h).status_code == 409

    d = client.get(f"/beneficiaries/{b['id']}", headers=h).json()
    assert d["recent_transfers"] == [] and d["linked_rule"] is None

    r = client.patch(f"/beneficiaries/{b['id']}", json={"account_number": "0987654321"}, headers=h)
    assert r.status_code == 200
    assert r.json()["account_name"] is None  # must be re-confirmed after bank details change
    assert r.json()["account_number_masked"] == "******4321"


def test_wallet_and_beneficiary_delete_guards(client, db):
    h = auth(make_user(db))
    w, b = create_wallet(client, h), create_beneficiary(client, h)
    rw = create_rule(client, h, "wallet", w["id"]).json()
    rb = create_rule(client, h, "beneficiary", b["id"]).json()

    assert client.delete(f"/wallets/{w['id']}", headers=h).status_code == 409
    assert client.delete(f"/beneficiaries/{b['id']}", headers=h).status_code == 409
    client.delete(f"/rules/{rw['id']}", headers=h)
    client.delete(f"/rules/{rb['id']}", headers=h)

    wallet_row = db.get(Wallet, w["id"])
    external = get_system_account(db, AccountType.EXTERNAL)
    post_transaction(db, reference="fund-1", kind="test",
                     lines=[debit(external.id, 500), credit(wallet_row.account_id, 500)])
    db.commit()
    assert client.delete(f"/wallets/{w['id']}", headers=h).status_code == 409  # still has money

    assert client.delete(f"/beneficiaries/{b['id']}", headers=h).status_code == 204
    assert client.get("/beneficiaries", headers=h).json() == []


def test_profile_and_salary_day(client, db):
    h = auth(make_user(db, kyc=KycStatus.NOT_STARTED.value))
    r = client.put("/profile", json={"country": "ng", "phone": "0803 123 4567"}, headers=h)
    assert r.status_code == 200
    assert r.json()["country"] == "NG" and r.json()["phone"] == "+2348031234567"
    assert client.put("/profile", json={"country": "NG", "phone": "12345"}, headers=h).status_code == 422

    assert client.put("/profile/salary-day", json={"day": 0}, headers=h).status_code == 422
    assert client.put("/profile/salary-day", json={"day": 32}, headers=h).status_code == 422
    ok = client.put("/profile/salary-day", json={"day": 31}, headers=h)
    assert ok.status_code == 200 and ok.json()["is_estimate"] is True
    date.fromisoformat(ok.json()["next_expected_salary_date"])

    assert client.get("/profile/salary-account", headers=h).json()["status"] == "unavailable"
    assert client.post("/profile/salary-account", json={"bvn": "12345678901"}, headers=h).status_code == 403


def test_run_now_without_funds_or_rules(client, db):
    user = make_user(db)
    h = auth(user)
    assert client.post("/splits/run-now", headers=h).status_code == 409  # nothing to split

    receive_salary(db, user=user, amount_kobo=N(10_000), provider_reference="evt-x")
    db.commit()
    r = client.post("/splits/run-now", headers=h)
    assert r.status_code == 409 and "no active split rules" in r.json()["detail"].lower()

    unverified = make_user(db, "u@test.com", kyc=KycStatus.NOT_STARTED.value)
    r = client.post("/splits/run-now", headers=auth(unverified))
    assert r.status_code == 403 and r.json()["detail"]["code"] == "kyc_required"


def test_end_to_end_salary_split_flow(client, db):
    user = make_user(db)
    h = auth(user)
    assert client.put("/profile/salary-day", json={"day": 25}, headers=h).status_code == 200

    savings = create_wallet(client, h, "Savings", target_kobo=N(500_000))
    tithe = create_wallet(client, h, "Tithe")
    mother = create_beneficiary(client, h)
    for dtype, did, method, value, prio in [
        ("beneficiary", mother["id"], "fixed", N(100_000), 1),
        ("wallet", savings["id"], "fixed", N(200_000), 2),
        ("wallet", tithe["id"], "percentage", 1000, 3),
    ]:
        rule = create_rule(client, h, dtype, did, method, value, prio).json()
        activate(client, h, rule["id"])

    receive_salary(db, user=user, amount_kobo=N(600_000), provider_reference="evt-1")
    db.commit()

    pre = client.get("/splits/preview", headers=h).json()
    assert pre["eligible"] is True and pre["payment"]["amount_kobo"] == N(600_000)
    assert [i["status"] for i in pre["items"]] == ["would_succeed"] * 3
    assert pre["remaining_after_kobo"] == N(240_000)

    run = client.post("/splits/run-now", headers=h)
    assert run.status_code == 201, run.text
    ex = run.json()
    assert ex["status"] == "pending" and ex["trigger"] == "manual"
    assert ex["wallet_total_kobo"] == N(260_000) and ex["remaining_kobo"] == N(240_000)
    assert [i["destination_name"] for i in ex["items"]] == ["Mother", "Savings", "Tithe"]
    assert ex["items"][0]["status"] == "pending"

    wallet = client.get(f"/wallets/{savings['id']}", headers=h).json()
    assert wallet["balance_kobo"] == N(200_000) and wallet["progress_percent"] == 40
    assert wallet["total_allocated_kobo"] == N(200_000)

    assert client.post("/splits/run-now", headers=h).status_code == 409  # same salary never split twice

    history = client.get("/splits", headers=h).json()
    assert history["total"] == 1
    detail = client.get(f"/splits/{ex['id']}", headers=h).json()
    assert detail["items"][0]["transfer_status"] == "pending"

    txs = client.get("/transactions", headers=h).json()
    assert txs["total"] == 4
    assert {t["type"] for t in txs["items"]} == {"salary_received", "wallet_allocation", "beneficiary_transfer"}
    assert client.get("/transactions?status=success", headers=h).json()["total"] == 3

    pending = client.get("/transactions?status=pending", headers=h).json()
    assert pending["total"] == 1 and pending["items"][0]["amount_kobo"] == N(100_000)
    only_wallet = client.get(f"/transactions?wallet_id={savings['id']}", headers=h).json()
    assert only_wallet["total"] == 1 and only_wallet["items"][0]["destination"] == "Savings"
    assert client.get("/transactions?q=evt-1", headers=h).json()["total"] == 1
    ref = pending["items"][0]["reference"]
    assert client.get(f"/transactions/{ref}", headers=h).json()["status"] == "pending"

    dash = client.get("/dashboard", headers=h).json()
    assert dash["salary_received_kobo"] == N(600_000)
    assert dash["total_allocated_kobo"] == N(260_000)
    assert dash["total_wallet_balance_kobo"] == N(260_000)
    assert dash["salary_remaining_kobo"] == N(240_000)
    assert dash["salary_status"] == "received" and dash["run_now_available"] is False
    assert len(dash["recent_transactions"]) == 4