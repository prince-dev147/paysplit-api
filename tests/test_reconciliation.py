from datetime import timedelta

from sqlalchemy import func, select

from app.ledger import get_balance, get_system_account, is_ledger_balanced
from app.models import AccountType, AuditLog, Transfer, utcnow
from app.providers.base import TransferResult
from app.reconciliation import (
    MISMATCH,
    NEEDS_REVIEW,
    check_recent_mismatches,
    reconcile_open_transfers,
    run_reconciliation,
)
from tests.fakes import FakeProvider
from tests.test_api import N, auth, make_user
from tests.test_payments import payin, setup, use


def held(db):
    return get_balance(db, get_system_account(db, AccountType.PENDING_PAYOUT).id)


def stuck_transfer(client, db):
    """A split whose beneficiary transfer timed out: money held, outcome unknown."""
    user, _ = setup(client, db)
    use(FakeProvider(uncertain=True))
    assert payin(client, user.id, 6000).status_code == 200
    transfer = db.scalar(select(Transfer))
    return user, transfer


def age(db, transfer, minutes=10):
    transfer.updated_at = utcnow() - timedelta(minutes=minutes)
    db.commit()


def flags(db, action):
    return db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == action))


def test_timed_out_transfer_is_settled_when_provider_says_success(client, db):
    user, transfer = stuck_transfer(client, db)
    assert transfer.status == "pending" and held(db) == N(1000)
    age(db, transfer)

    provider = FakeProvider()
    provider.lookup_results[transfer.idempotency_key] = TransferResult("success", "9001")
    summary = reconcile_open_transfers(db, provider)

    db.refresh(transfer)
    assert summary["settled_success"] == 1
    assert transfer.status == "success" and transfer.provider_reference == "9001"
    assert held(db) == 0
    assert get_balance(db, user.salary_account_id) == N(3000)
    assert is_ledger_balanced(db)


def test_provider_failure_returns_the_money_exactly_once(client, db):
    user, transfer = stuck_transfer(client, db)
    age(db, transfer)

    provider = FakeProvider()
    provider.lookup_results[transfer.idempotency_key] = TransferResult("failed", "9002", "Account resolve failed")
    assert reconcile_open_transfers(db, provider)["settled_failed"] == 1
    assert reconcile_open_transfers(db, provider)["checked"] == 0  # already final: nothing to do

    db.refresh(transfer)
    assert transfer.status == "failed"
    assert held(db) == 0
    assert get_balance(db, user.salary_account_id) == N(4000)
    assert is_ledger_balanced(db)


def test_still_pending_changes_nothing(client, db):
    user, transfer = stuck_transfer(client, db)
    age(db, transfer)

    provider = FakeProvider()
    provider.lookup_results[transfer.idempotency_key] = TransferResult("pending", "9003")
    summary = reconcile_open_transfers(db, provider)

    db.refresh(transfer)
    assert summary["still_pending"] == 1
    assert transfer.status == "pending" and transfer.provider_reference == "9003"
    assert held(db) == N(1000)


def test_no_provider_record_is_flagged_never_reversed_or_resent(client, db):
    user, transfer = stuck_transfer(client, db)
    age(db, transfer)

    provider = FakeProvider()  # no record for this reference
    assert reconcile_open_transfers(db, provider)["needs_review"] == 1
    age(db, transfer)
    reconcile_open_transfers(db, provider)  # second pass must not duplicate the flag

    db.refresh(transfer)
    assert transfer.status == "pending" and held(db) == N(1000)  # money stays held
    assert provider.calls == []  # nothing was resent
    assert flags(db, NEEDS_REVIEW) == 1


def test_lookup_outage_leaves_everything_untouched(client, db):
    user, transfer = stuck_transfer(client, db)
    age(db, transfer)

    provider = FakeProvider()
    provider.lookup_uncertain = True
    summary = reconcile_open_transfers(db, provider)

    db.refresh(transfer)
    assert summary["provider_unavailable"] == 1
    assert transfer.status == "pending" and held(db) == N(1000)
    assert flags(db, NEEDS_REVIEW) == 0


def test_brand_new_transfers_are_left_to_the_webhook(client, db):
    user, transfer = stuck_transfer(client, db)  # just created: inside the grace period

    provider = FakeProvider()
    provider.lookup_results[transfer.idempotency_key] = TransferResult("success", "9004")
    summary = reconcile_open_transfers(db, provider)

    db.refresh(transfer)
    assert summary["checked"] == 0 and provider.lookups == []
    assert transfer.status == "pending"


def test_status_mismatch_with_provider_is_flagged_once(client, db):
    user, _ = setup(client, db)
    use(FakeProvider(status="success"))
    assert payin(client, user.id, 6000).status_code == 200
    transfer = db.scalar(select(Transfer))
    transfer.provider_reference = "9005"  # settled locally as success
    db.commit()
    assert transfer.status == "success"

    provider = FakeProvider()
    provider.lookup_results[transfer.idempotency_key] = TransferResult("failed", "9005", "Reversed by bank")

    assert check_recent_mismatches(db, provider)["mismatches"] == 1
    assert check_recent_mismatches(db, provider)["mismatches"] == 0
    assert flags(db, MISMATCH) == 1


def test_matching_statuses_raise_no_flag(client, db):
    user, _ = setup(client, db)
    use(FakeProvider(status="success"))
    payin(client, user.id, 6000)
    transfer = db.scalar(select(Transfer))
    transfer.provider_reference = "9006"
    db.commit()

    provider = FakeProvider()
    provider.lookup_results[transfer.idempotency_key] = TransferResult("success", "9006")
    assert check_recent_mismatches(db, provider)["mismatches"] == 0
    assert flags(db, MISMATCH) == 0


def test_admin_can_run_reconciliation_and_see_flags(client, db):
    user, transfer = stuck_transfer(client, db)
    age(db, transfer)
    admin = make_user(db, "boss@test.com")
    admin.role = "admin"
    db.commit()
    h = auth(admin)
    use(FakeProvider())  # provider has no record -> flagged for review

    ran = client.post("/admin/reconciliation/run", headers=h)
    assert ran.status_code == 200
    assert ran.json()["open_transfers"]["needs_review"] == 1

    listed = client.get("/admin/reconciliation/flags", headers=h).json()
    assert len(listed) == 1
    assert listed[0]["kind"] == "needs_review" and listed[0]["transfer_id"] == transfer.id


def test_customers_cannot_use_reconciliation_endpoints(client, db):
    h = auth(make_user(db))
    assert client.post("/admin/reconciliation/run", headers=h).status_code == 403
    assert client.get("/admin/reconciliation/flags", headers=h).status_code == 403
    assert client.post("/admin/reconciliation/run").status_code == 401


def test_run_reconciliation_returns_both_summaries(client, db):
    summary = run_reconciliation(db, FakeProvider())
    assert summary["open_transfers"]["checked"] == 0
    assert summary["recent_final_transfers"] == {"checked": 0, "mismatches": 0}
