"""Application settings, loaded from environment variables / `.env`."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- App -----------------------------------------------------------------
    public_base_url: str = "http://localhost:8000"
    data_dir: Path = Path("data")
    force_mocks: bool = False
    company_name: str = "SunPeak Solar"
    agent_name: str = "Ava"
    # States SunPeak services (used by verify_address).
    service_states: list[str] = ["CA", "AZ", "NV", "TX", "FL", "CO", "NJ", "NY"]
    calling_window_start: int = 8  # local hour, inclusive
    calling_window_end: int = 21  # local hour, exclusive
    electricity_rate_usd_per_kwh: float = 0.30
    dry_run_pace_seconds: float = 1.2  # delay between scripted turns in dry runs
    demo_phone: str = ""  # your own phone, used to seed the "demo" lead
    demo_email: str = ""

    # --- Voice pipeline (required for real conversations) ---------------------
    anthropic_api_key: str = ""
    anthropic_call_model: str = "claude-haiku-5-5"
    anthropic_summary_model: str = "claude-sonnet-5-5"
    deepgram_api_key: str = ""
    cartesia_api_key: str = ""
    cartesia_voice_id: str = "f786b574-daa5-4673-aa0c-cbe3e8534c02"

    # --- Telephony -----------------------------------------------------------
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""
    transfer_number: str = ""  # human closer for warm transfer

    # --- In-call APIs --------------------------------------------------------
    nrel_api_key: str = "DEMO_KEY"  # NREL (now developer.nlr.gov) accepts DEMO_KEY, rate limited
    calcom_api_key: str = ""
    calcom_event_type_id: int = 0

    # --- Post-call delivery ----------------------------------------------------
    hubspot_token: str = ""
    resend_api_key: str = ""
    email_from: str = "SunPeak Agent <onboarding@resend.dev>"
    email_to: str = ""
    slack_webhook_url: str = ""

    @property
    def recordings_dir(self) -> Path:
        return self.data_dir / "recordings"

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "leadagent.db"

    @property
    def voice_ready(self) -> bool:
        return bool(self.anthropic_api_key and self.deepgram_api_key and self.cartesia_api_key)

    @property
    def public_ws_url(self) -> str:
        return self.public_base_url.replace("https://", "wss://").replace("http://", "ws://")


@lru_cache
def get_settings() -> Settings:
    return Settings()
