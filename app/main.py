
from contextlib import asynccontextmanager

from app.routers.admin_kyc import router as admin_kyc_router
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

import app.models  # noqa: F401  (registers tables)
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
    profile,
    rules,
    splits,
    transactions,
    wallets,
    webhooks,
)
from app.seed import seed_admin


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        ensure_system_accounts(db)
        seed_admin(db)
        db.commit()
    yield


app = FastAPI(
    title=settings.app_name,
    version="0.3.0",
    description=(
        "PaySplit: automatically split salary into wallets and beneficiaries. "
        "All amounts are integer kobo; percentages are basis points (10% = 1000)."
    ),
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Bearer-token API (no cookies), so a permissive origin list is safe for web/mobile clients.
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
):
    app.include_router(router)
    app.include_router(admin_kyc_router)


@app.get("/health", tags=["system"])
def health():
    return {"status": "ok", "environment": settings.environment}
