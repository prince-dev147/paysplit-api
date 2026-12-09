from contextlib import asynccontextmanager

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
from app.routers import auth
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
    version="0.1.0",
    description="PaySplit: automatically split salary into wallets and beneficiaries.",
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

app.include_router(auth.router)


@app.get("/health", tags=["system"])
def health():
    return {"status": "ok", "environment": settings.environment}