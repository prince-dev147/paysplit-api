
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "PaySplit API"
    environment: str = "development"
    database_url: str = "sqlite:///./paysplit.db"

    jwt_secret: str
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 30
    verify_token_minutes: int = 60 * 24
    reset_token_minutes: int = 30

    frontend_base_url: str = "http://localhost:3000"
    email_from: str = "PaySplit <onboarding@resend.dev>"
    rate_limit_enabled: bool = True

    admin_email: str = ""
    admin_password: str = ""

    flutterwave_base_url: str = "https://api.flutterwave.com/v3"
    flutterwave_secret_key: str = ""
    flutterwave_webhook_hash: str = ""
    payout_mode: str = "live"  # live | simulated (demo only, clearly labelled)

    # Prembly KYC configuration
    prembly_base_url: str = "https://api.prembly.com"
    prembly_secret_key: str = ""
    prembly_public_key: str = ""

    resend_api_key: str = ""

    # Background jobs (email outbox + provider reconciliation)
    scheduler_enabled: bool = True
    email_worker_interval_seconds: int = 60
    reconcile_interval_seconds: int = 120


settings = Settings()

if settings.environment == "production" and len(settings.jwt_secret) < 32:
    raise RuntimeError("JWT_SECRET must be at least 32 characters in production")