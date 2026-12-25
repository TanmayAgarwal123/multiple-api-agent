"""Application settings, loaded from environment variables / `.env`."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class StateRate(BaseModel):
    """A state electricity rate. `source` is a citation; rates without one must not be configured."""

    usd_per_kwh: float = Field(gt=0)
    source: str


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
    electricity_rate_usd_per_kwh: float = Field(default=0.30, gt=0)
    state_electricity_rates: dict[str, StateRate] = {}  # {"AZ": {"usd_per_kwh": 0.15, "source": "https://..."}}
    dry_run_pace_seconds: float = 1.2  # delay between scripted turns in dry runs
    demo_phone: str = ""  # your own phone, used to seed the "demo" lead
    demo_email: str = ""

    # --- Access --------------------------------------------------------------
    api_token: str = ""  # blank: generated at startup and saved to api_token_path
    host: str = "127.0.0.1"
    twilio_validate_signatures: bool = True  # only honoured as False when force_mocks is on

    # --- Compliance ------------------------------------------------------------
    seller_name: str = ""  # name consent was given to; blank: company_name
    dnc_registry_policy: Literal["required", "optional"] = "required"
    dnc_registry_path: Path | None = None
    max_attempts_24h: int = 3  # may lower the cap of 3, never raise it
    crm_block_statuses: list[str] = ["UNQUALIFIED"]

    # --- Voicemail ---------------------------------------------------------------
    voicemail_policy: Literal["hangup", "message"] = "hangup"
    callback_number: str = ""
    tollfree_optout_number: str = ""

    # --- Campaigns -----------------------------------------------------------------
    intake_secret: str = ""  # HMAC key for POST /api/intake/{campaign_id}; blank disables intake
    campaign_tick_seconds: float = 1.0
    max_concurrent_calls: int = 2

    # --- Voice pipeline (required for real conversations) ---------------------
    aws_bearer_token_bedrock: str = ""  # a Bedrock API key; Claude then runs on Amazon Bedrock
    bedrock_region: str = Field(default="us-east-1", pattern=r"^[a-z]{2}(-[a-z]+)+-\d$")  # becomes part of the address
    anthropic_api_key: str = ""  # used only without a Bedrock key
    anthropic_call_model: str = "claude-haiku-5-5"
    anthropic_summary_model: str = "claude-sonnet-5-5"
    deepgram_api_key: str = ""
    # nova-3, or a Flux model such as flux-general-en-v1.5, which also decides when the caller has finished.
    deepgram_model: str = Field(default="nova-3", pattern=r"^(nova-3|flux-general-en(-v\d+\.\d+)?)$")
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
    booking_fallback_email: str = ""  # used when a lead has no email

    # --- Post-call delivery ----------------------------------------------------
    hubspot_token: str = ""
    resend_api_key: str = ""
    email_from: str = "SunPeak Agent <onboarding@resend.dev>"
    email_to: str = ""
    slack_webhook_url: str = ""

    @field_validator("public_base_url")
    @classmethod
    def _no_trailing_slash(cls, v: str) -> str:
        return v.rstrip("/")  # paths are appended, and Twilio signs the exact URL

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
    def api_token_path(self) -> Path:
        return self.data_dir / "api_token"

    @property
    def seller(self) -> str:
        return self.seller_name or self.company_name

    @property
    def must_validate_twilio(self) -> bool:
        return self.twilio_validate_signatures or not self.force_mocks

    @property
    def leaves_voicemail(self) -> bool:
        """A voicemail must name the seller, a callback number and a toll-free opt-out number."""
        complete = self.seller and self.callback_number and self.tollfree_optout_number
        return self.voicemail_policy == "message" and bool(complete)

    @property
    def claude_ready(self) -> bool:
        return bool(self.aws_bearer_token_bedrock or self.anthropic_api_key)

    @property
    def voice_ready(self) -> bool:
        return bool(self.claude_ready and self.deepgram_api_key and self.cartesia_api_key)

    @property
    def public_ws_url(self) -> str:
        return self.public_base_url.replace("https://", "wss://").replace("http://", "ws://")


@lru_cache
def get_settings() -> Settings:
    return Settings()
