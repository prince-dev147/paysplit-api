from sqlalchemy import func, select

from app.config import settings
from app.ledger import get_balance, get_system_account, is_ledger_balanced
from app.main import app as fastapi_app
from app.models import (
    AccountType, KycStatus, LedgerTransaction, SalaryPayment, SplitExecution, Transfer, Wallet,
)
from app.providers import get_provider
from tests.fakes import FakeProvider
from tests.test_api import N, activate, auth, create_beneficiary, create_rule, create_wallet, make_user

SIGNED = {"verif-hash": "test-hash"}


def use(provider):
    fastapi_app.dependency_overrides[get_provider] = lambda: provider


def setup(client, db, kyc_after=None):
    """User with a wallet rule (NGN 2,000, priority 1) and a beneficiary rule (NGN 1,000, priority 2)."""
    user = make_user(db)
    h = auth(user)
    wallet = create_wallet(client, h, "Savings")
    mother = create_beneficiary(client, h)
    activate(client, h, create_rule(client, h, "wallet", wallet["id"], "fixed", N(2000), 1).json()["id"])
    activate(client, h, create_rule(client, h, "beneficiary", mother["id"], "fixed", N(1000), 2).json()["id"])
    if kyc_after:
        user.kyc_status = kyc_after
        db.commit()
    return user, wallet


def payin(client, user_id, naira, event_id=1001, headers=SIGNED):
    payload = {
        "event": "charge.completed",
        "data": {"id": event_id, "tx_ref": f"va-{user_id}", "amount": naira, "status": "successful"},
    }
    return client.post("/webhooks/flutterwave", json=payload, headers=headers)


def transfer_event(key, status, event_id=777, naira=1000):
    return {"event": "transfer.completed",
            "data": {"id": event_id, "reference": key, "status": status, "amount": naira}}


def count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def test_salary_webhook_credits_splits_and_settles(client, db):
    user, wallet = setup(client, db)
    provider = FakeProvider(status="success")
    use(provider)

    assert payin(client, user.id, 6000).status_code == 200

    execution = db.scalar(select(SplitExecution))
    db.refresh(execution)
    transfer = db.scalar(select(Transfer))
    assert execution.trigger == "automatic" and execution.status == "successful"
    assert len(provider.calls) == 1
    assert provider.calls[0]["reference"] == transfer.idempotency_key
    assert transfer.status == "success"
    assert get_balance(db, db.get(Wallet, wallet["id"]).account_id) == N(2000)
    assert get_balance(db, user.salary_account_id) == N(3000)
    assert get_balance(db, get_system_account(db, AccountType.PENDING_PAYOUT).id) == 0
    assert is_ledger_balanced(db)


def test_duplicate_salary_webhook_is_harmless(client, db):
    user, _ = setup(client, db)
    provider = FakeProvider(status="success")
    use(provider)

    assert payin(client, user.id, 6000, event_id=2002).status_code == 200
    assert payin(client, user.id, 6000, event_id=2002).status_code == 200

    assert count(db, SalaryPayment) == 1
    assert count(db, SplitExecution) == 1
    assert len(provider.calls) == 1
    assert get_balance(db, user.salary_account_id) == N(3000)


def test_bad_signature_is_rejected(client, db):
    user, _ = setup(client, db)
    response = payin(client, user.id, 6000, headers={"verif-hash": "wrong"})
    assert response.status_code == 401
    assert count(db, SalaryPayment) == 0


def test_failed_transfer_returns_money_with_a_reversal(client, db):
    user, wallet = setup(client, db)
    use(FakeProvider(status="failed"))

    assert payin(client, user.id, 6000).status_code == 200

    execution = db.scalar(select(SplitExecution))
    db.refresh(execution)
    transfer = db.scalar(select(Transfer))
    assert transfer.status == "failed"
    assert execution.status == "partially_completed"
    assert get_balance(db, user.salary_account_id) == N(4000)
    assert get_balance(db, get_system_account(db, AccountType.PENDING_PAYOUT).id) == 0
    assert get_balance(db, db.get(Wallet, wallet["id"]).account_id) == N(2000)
    assert is_ledger_balanced(db)


def test_uncertain_outcome_keeps_money_held_until_webhook_confirms(client, db):
    user, _ = setup(client, db)
    use(FakeProvider(uncertain=True))

    assert payin(client, user.id, 6000).status_code == 200
    transfer = db.scalar(select(Transfer))
    db.refresh(transfer)
    assert transfer.status == "pending"  # not failed, not reversed
    assert get_balance(db, get_system_account(db, AccountType.PENDING_PAYOUT).id) == N(1000)
    assert get_balance(db, user.salary_account_id) == N(3000)

    body = transfer_event(transfer.idempotency_key, "SUCCESSFUL")
    assert client.post("/webhooks/flutterwave", json=body, headers=SIGNED).status_code == 200
    assert client.post("/webhooks/flutterwave", json=body, headers=SIGNED).status_code == 200  # replay

    db.refresh(transfer)
    execution = db.scalar(select(SplitExecution))
    db.refresh(execution)
    settles = db.scalar(
        select(func.count()).select_from(LedgerTransaction).where(LedgerTransaction.kind == "transfer_settle")
    )
    assert transfer.status == "success" and execution.status == "successful"
    assert settles == 1
    assert get_balance(db, get_system_account(db, AccountType.PENDING_PAYOUT).id) == 0


def test_unverified_user_is_credited_but_not_split(client, db):
    user, _ = setup(client, db, kyc_after=KycStatus.NOT_STARTED.value)
    provider = FakeProvider(status="success")
    use(provider)

    assert payin(client, user.id, 6000).status_code == 200

    assert count(db, SalaryPayment) == 1
    assert count(db, SplitExecution) == 0
    assert provider.calls == []
    assert get_balance(db, user.salary_account_id) == N(6000)


def test_simulated_payout_mode_makes_no_provider_call(client, db, monkeypatch):
    monkeypatch.setattr(settings, "payout_mode", "simulated")
    user, _ = setup(client, db)
    provider = FakeProvider(status="success")
    use(provider)

    assert payin(client, user.id, 6000).status_code == 200

    transfer = db.scalar(select(Transfer))
    assert provider.calls == []
    assert transfer.status == "success" and transfer.provider_reference.startswith("SIMULATED-")


def test_event_for_unknown_user_is_ignored(client, db):
    setup(client, db)
    assert payin(client, "doesnotexist", 6000).status_code == 200
    assert count(db, SalaryPayment) == 0