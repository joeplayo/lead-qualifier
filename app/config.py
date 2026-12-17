import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

@dataclass(frozen=True)
class Settings:
    app_name: str = os.getenv("APP_NAME", "LeadLift")
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./leadsignal.db")
    groq_api_key: str | None = os.getenv("GROQ_API_KEY")
    groq_model: str = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
    admin_api_key: str | None = os.getenv("ADMIN_API_KEY")
    qualification_timeout_seconds: float = float(os.getenv("QUALIFICATION_TIMEOUT_SECONDS", "20"))

    session_cookie_name: str = os.getenv("SESSION_COOKIE_NAME", "leadsignal_session")
    session_ttl_days: int = int(os.getenv("SESSION_TTL_DAYS", "14"))
    session_cookie_secure: bool = os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"

    stripe_secret_key: str | None = os.getenv("STRIPE_SECRET_KEY")
    stripe_webhook_secret: str | None = os.getenv("STRIPE_WEBHOOK_SECRET")
    stripe_price_starter: str | None = os.getenv("STRIPE_PRICE_STARTER")
    stripe_price_growth: str | None = os.getenv("STRIPE_PRICE_GROWTH")
    app_base_url: str = os.getenv("APP_BASE_URL", "http://localhost:8000").rstrip("/")
    worker_poll_seconds: float = float(os.getenv("WORKER_POLL_SECONDS", "1"))
    worker_stale_seconds: int = int(os.getenv("WORKER_STALE_SECONDS", "180"))
    qualification_max_attempts: int = int(os.getenv("QUALIFICATION_MAX_ATTEMPTS", "3"))
    notification_timeout_seconds: float = float(os.getenv("NOTIFICATION_TIMEOUT_SECONDS", "10"))

    email_credentials_key: str | None = os.getenv("EMAIL_CREDENTIALS_KEY")
    email_oauth_state_secret: str | None = os.getenv("EMAIL_OAUTH_STATE_SECRET")
    email_reply_token_secret: str | None = os.getenv("EMAIL_REPLY_TOKEN_SECRET")
    email_http_timeout_seconds: float = float(os.getenv("EMAIL_HTTP_TIMEOUT_SECONDS", "20"))
    postmark_inbound_domain: str | None = os.getenv("POSTMARK_INBOUND_DOMAIN")
    password_reset_postmark_token: str = os.getenv("PASSWORD_RESET_POSTMARK_TOKEN", "").strip()
    password_reset_from: str = os.getenv("PASSWORD_RESET_FROM", "").strip()
    google_client_id: str | None = os.getenv("GOOGLE_CLIENT_ID")
    google_client_secret: str | None = os.getenv("GOOGLE_CLIENT_SECRET")
    google_redirect_uri: str = os.getenv(
        "GOOGLE_REDIRECT_URI",
        os.getenv("APP_BASE_URL", "http://localhost:8000").rstrip("/") + "/api/v1/email/gmail/callback",
    )
    gmail_poll_seconds: int = int(os.getenv("GMAIL_POLL_SECONDS", "30"))

    # Internal team alerts are independent of lead-facing outreach.
    team_alert_mode: str = os.getenv("TEAM_ALERT_MODE", "off").strip()
    team_alert_org_id: str = os.getenv("TEAM_ALERT_ORG_ID", "").strip()
    team_alert_email_to: str = os.getenv("TEAM_ALERT_EMAIL_TO", "").strip()
    team_alert_email_from: str = os.getenv("TEAM_ALERT_EMAIL_FROM", "").strip()
    team_alert_postmark_token: str = os.getenv("TEAM_ALERT_POSTMARK_TOKEN", "").strip()
    team_alert_sms_to: str = os.getenv("TEAM_ALERT_SMS_TO", "").strip()
    team_alert_sms_from: str = os.getenv("TEAM_ALERT_SMS_FROM", "").strip()
    team_alert_twilio_account_sid: str = os.getenv("TEAM_ALERT_TWILIO_ACCOUNT_SID", "").strip()
    team_alert_twilio_auth_token: str = os.getenv("TEAM_ALERT_TWILIO_AUTH_TOKEN", "").strip()

    # Automatic bootstrap is opt-in and restricted to SQLite by the bootstrap service.
    bootstrap_superuser_enabled: bool = os.getenv("BOOTSTRAP_SUPERUSER_ENABLED", "false").lower() == "true"
    bootstrap_superuser_username: str = os.getenv("BOOTSTRAP_SUPERUSER_USERNAME", "admin")
    bootstrap_superuser_password: str | None = os.getenv("BOOTSTRAP_SUPERUSER_PASSWORD")

settings = Settings()

PLAN_LIMITS = {
    "free": 25,
    "starter": 500,
    "growth": 2500,
}
