from fastapi import FastAPI

from app.config import settings

app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="PaySplit: automatically split salary into wallets and beneficiaries.",
)


@app.get("/health", tags=["system"])
def health():
    return {"status": "ok", "environment": settings.environment}