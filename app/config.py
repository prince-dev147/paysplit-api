from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "PaySplit API"
    environment: str = "development"
    database_url: str = "sqlite:///./paysplit.db"

    jwt_secret: str
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 30

    paystack_secret_key: str = ""
    dojah_app_id: str = ""
    dojah_secret_key: str = ""
    resend_api_key: str = ""


settings = Settings()