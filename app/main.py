from contextlib import asynccontextmanager

from fastapi import FastAPI

import app.models  # noqa: F401  (registers tables)
from app.config import settings
from app.db import Base, SessionLocal, engine
from app.ledger import ensure_system_accounts


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        ensure_system_accounts(db)
        db.commit()
    yield


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="PaySplit: automatically split salary into wallets and beneficiaries.",
    lifespan=lifespan,
)


@app.get("/health", tags=["system"])
def health():
    return {"status": "ok", "environment": settings.environment}