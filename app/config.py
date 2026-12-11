import os
from datetime import timedelta, timezone
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

# Nigeria has no daylight saving: WAT is always UTC+1.
LAGOS_TZ = timezone(timedelta(hours=1), "WAT")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    database_url: str = "sqlite:///./paysplit.db"
    jwt_secret: str = "dev-only-insecure-secret-change-me-please-0000"
    field_encryption_key: str = ""
    cron_secret: str = ""
    public_base_url: str = "http://localhost:8000"
    cors_origins: str = "*"

    access_token_minutes: int = 15
    refresh_token_days: int = 30
    password_reset_minutes: int = 30
    admin_session_minutes: int = 120
    # Administrators created at start-up if missing: "email|argon2-hash;email2|hash2". Only a password hash is
    # stored here; an entry with an empty hash gets no password and is set up with the forgot-password flow.
    admin_bootstrap: str = ""

    hepaid_base_url: str = "https://hepaid-be-dev-14573850302.europe-west1.run.app/v1"
    hepaid_secret_key: str = ""
    hepaid_webhook_secret: str = ""
    # In HePaid test mode bank-name lookup may be unavailable; allow a
    # client-supplied account name in that case (never in production).
    allow_unresolved_beneficiaries_in_test: bool = True

    sentry_dsn: str = ""  # error tracking; leave empty to disable

    kyc_provider: str = "auto"  # dojah | prembly | auto (Prembly if its key is set)
    prembly_base_url: str = "https://api.prembly.com"
    prembly_api_key: str = ""
    kyc_liveness_threshold: float = 90.0  # Prembly liveness confidence %, its suggested accept level

    dojah_base_url: str = "https://sandbox.dojah.io"
    dojah_app_id: str = ""
    dojah_secret_key: str = ""
    kyc_require_name_match: bool = True
    kyc_selfie_threshold: int = 80

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = "PaySplit <noreply@talentnation.ai>"

    min_transfer_kobo: int = 100
    tier1_daily_payout_limit_kobo: int = 10_000_000  # NGN 100,000
    tier2_daily_payout_limit_kobo: int = 500_000_000  # NGN 5,000,000

    @property
    def is_serverless(self) -> bool:
        """Running on Vercel: no work may continue after a response is sent."""
        return bool(os.environ.get("VERCEL"))

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def sqlalchemy_url(self) -> str:
        url = self.database_url
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        if url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url[len("postgresql://"):]
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()
