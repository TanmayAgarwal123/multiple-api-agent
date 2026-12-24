"""Factory that picks a live or mock adapter per integration based on settings."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from leadagent.config import Settings
from leadagent.integrations.calendar import CalComCalendar, MockCalendar
from leadagent.integrations.crm import HubSpotCrm, MockCrm
from leadagent.integrations.geo import MockGeocoder, NominatimGeocoder
from leadagent.integrations.notify import OutboxEmail, OutboxSlack, ResendEmail, SlackWebhook
from leadagent.integrations.solar import MockSolar, PVWattsSolar
from leadagent.integrations.telephony import MockTelephony, TwilioTelephony


@dataclass
class Integrations:
    geo: Any
    solar: Any
    calendar: Any
    crm: Any
    email: Any
    slack: Any
    telephony: Any

    def modes(self) -> dict[str, str]:
        return {name: getattr(self, name).mode for name in self.__dataclass_fields__}

    @classmethod
    def from_settings(cls, s: Settings) -> Integrations:
        mock = s.force_mocks
        rate = s.electricity_rate_usd_per_kwh
        return cls(
            geo=MockGeocoder() if mock else NominatimGeocoder(),
            solar=MockSolar(rate) if mock or not s.nrel_api_key else PVWattsSolar(s.nrel_api_key, rate),
            calendar=CalComCalendar(s.calcom_api_key, s.calcom_event_type_id)
            if not mock and s.calcom_api_key and s.calcom_event_type_id
            else MockCalendar(),
            crm=HubSpotCrm(s.hubspot_token) if not mock and s.hubspot_token else MockCrm(s.data_dir / "mock_crm.json"),
            email=ResendEmail(s.resend_api_key, s.email_from)
            if not mock and s.resend_api_key and s.email_to
            else OutboxEmail(s.outbox_dir),
            slack=SlackWebhook(s.slack_webhook_url) if not mock and s.slack_webhook_url else OutboxSlack(s.outbox_dir),
            telephony=TwilioTelephony(
                s.twilio_account_sid, s.twilio_auth_token, s.twilio_from_number, s.public_base_url, s.public_ws_url,
                wait_for_greeting=s.leaves_voicemail,
            )
            if not mock and s.twilio_account_sid and s.twilio_auth_token and s.twilio_from_number
            else MockTelephony(),
        )
