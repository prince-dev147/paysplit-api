from contextlib import asynccontextmanager

import app.models_notifications
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

import app.models  # noqa: F401
import app.models_auth  # noqa: F401

from app.config import settings
from app.db import Base, SessionLocal, engine
from app.ledger import ensure_system_accounts
from app.limiter import limiter
from app.routers import (
    auth,
    beneficiaries,
    dashboard,
    kyc,
    notifications,
    profile,
    rules,
    splits,
    transactions,
    wallets,
    webhooks,
)
from app.routers.admin import router as admin_router
from app.routers.admin_kyc import router as admin_kyc_router
from app.routers.admin_reconciliation import router as admin_reconciliation_router
from app.scheduler import start_scheduler
from app.seed import seed_admin


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)

    with SessionLocal() as db:
        ensure_system_accounts(db)
        seed_admin(db)
        db.commit()

    scheduler = start_scheduler()

    yield

    if scheduler is not None:
        scheduler.shutdown(wait=False)


app = FastAPI(
    title=settings.app_name,
    version="0.4.0",
    description=(
        "PaySplit: automatically split salary into wallets and beneficiaries. "
        "All amounts are integer kobo; percentages are basis points (10% = 1000)."
    ),
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(
    RateLimitExceeded,
    _rate_limit_exceeded_handler,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

for router in (
    auth.router,
    kyc.router,
    profile.router,
    dashboard.router,
    wallets.router,
    beneficiaries.router,
    rules.router,
    splits.router,
    transactions.router,
    webhooks.router,
    notifications.router,
    admin_kyc_router,
    admin_reconciliation_router,
    admin_router,
):
    app.include_router(router)


@app.get("/health", tags=["system"])
def health():
    return {
        "status": "ok",
        "environment": settings.environment,
    }