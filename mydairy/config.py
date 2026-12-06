"""Environment-based configuration. Nothing secret is hardcoded here."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND_DIR / ".env")


def _bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    env: str
    demo_mode: bool
    database_url: str
    jwt_secret: str
    otp_hmac_secret: str
    access_minutes: int
    refresh_days: int
    otp_ttl_seconds: int
    otp_max_attempts: int
    otp_max_requests: int
    cors_origins: list[str]
    locations_db: str
    # Admin panel: browser origins allowed to call the API (e.g. https://static-pages.<you>.workers.dev), and staff
    # session lengths: signed out after `staff_idle_hours` without use, and after `staff_session_days` at most.
    admin_panel_origins: list[str] = field(default_factory=list)
    staff_idle_hours: int = 12
    staff_session_days: int = 7
    # Public https address of this API (used for ad image links); empty = taken from each request.
    public_base_url: str = ""
    # Phone push notifications through Expo (PUSH_ENABLED=false turns the sender off; the app still checks in the background).
    push_enabled: bool = True

    @property
    def is_production(self) -> bool:
        return self.env == "production"


def load_settings() -> Settings:
    env = os.environ.get("APP_ENV", "development").lower()
    prod = env == "production"
    s = Settings(
        env=env,
        # Demo OTP is never on by default in production.
        demo_mode=_bool("DEMO_MODE", False),
        database_url=os.environ.get("DATABASE_URL", f"sqlite:///{BACKEND_DIR / 'data' / 'mydairy.db'}"),
        jwt_secret=os.environ.get("JWT_SECRET", ""),
        otp_hmac_secret=os.environ.get("OTP_HMAC_SECRET", ""),
        access_minutes=int(os.environ.get("ACCESS_TOKEN_MINUTES", "30")),
        refresh_days=int(os.environ.get("REFRESH_TOKEN_DAYS", "60")),
        otp_ttl_seconds=int(os.environ.get("OTP_TTL_SECONDS", "300")),
        otp_max_attempts=int(os.environ.get("OTP_MAX_ATTEMPTS", "5")),
        otp_max_requests=int(os.environ.get("OTP_MAX_REQUESTS_PER_15MIN", "5")),
        cors_origins=[o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()],
        locations_db=os.environ.get("LOCATIONS_DB", str(BACKEND_DIR / "data" / "villages.db")),
        admin_panel_origins=[o.strip().rstrip("/") for o in os.environ.get("ADMIN_PANEL_ORIGINS", "").split(",") if o.strip()],
        staff_idle_hours=int(os.environ.get("STAFF_IDLE_HOURS", "12")),
        staff_session_days=int(os.environ.get("STAFF_SESSION_DAYS", "7")),
        public_base_url=os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/"),
        push_enabled=_bool("PUSH_ENABLED", True),
    )
    if len(s.jwt_secret) < 32 or len(s.otp_hmac_secret) < 32:
        raise RuntimeError("JWT_SECRET and OTP_HMAC_SECRET must be set (32+ chars) in the environment")
    if prod and s.demo_mode:
        raise RuntimeError("DEMO_MODE must be off when APP_ENV=production")
    if prod and ("*" in s.cors_origins or "*" in s.admin_panel_origins):
        raise RuntimeError("CORS_ORIGINS must list explicit origins in production")
    return s
