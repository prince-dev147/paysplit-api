"""Background jobs that run inside the API process.

- email outbox delivery (queued transactional emails)
- provider reconciliation (resolve pending transfers, flag mismatches)

Both jobs are idempotent, so overlapping or repeated runs are harmless.
"""

import logging

from apscheduler.schedulers.background import BackgroundScheduler

from app.config import settings
from app.db import SessionLocal
from app.email_worker import process_email_outbox
from app.providers import get_provider
from app.reconciliation import run_reconciliation

log = logging.getLogger("paysplit.scheduler")


def email_job() -> None:
    try:
        with SessionLocal() as db:
            process_email_outbox(db)
    except Exception:
        log.exception("Email outbox job failed")


def reconciliation_job() -> None:
    try:
        with SessionLocal() as db:
            summary = run_reconciliation(db, get_provider())
        log.info("Reconciliation run: %s", summary)
    except Exception:
        log.exception("Reconciliation job failed")


def start_scheduler() -> BackgroundScheduler | None:
    if not settings.scheduler_enabled:
        log.info("Background scheduler disabled")
        return None
    scheduler = BackgroundScheduler(timezone="UTC")
    options = {"max_instances": 1, "coalesce": True, "misfire_grace_time": 60}
    scheduler.add_job(
        email_job, "interval", seconds=settings.email_worker_interval_seconds,
        id="email_outbox", **options,
    )
    scheduler.add_job(
        reconciliation_job, "interval", seconds=settings.reconcile_interval_seconds,
        id="reconciliation", **options,
    )
    scheduler.start()
    log.info("Background scheduler started")
    return scheduler
