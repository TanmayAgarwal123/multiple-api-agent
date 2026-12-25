from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from leadagent import consent, db
from leadagent.agent.session import CallSession
from leadagent.config import Settings
from leadagent.events import EventBus
from leadagent.integrations import Integrations
from leadagent.integrations.telephony import RecordingMockTelephony
from leadagent.server import create_app


class FrozenClock:
    """Stands in for db.utcnow wherever a clock is injected; time moves only when a test moves it."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def set(self, now: datetime) -> None:
        self.now = now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def frozen_clock() -> FrozenClock:
    """Monday 2026-12-07 17:00 UTC: 10:00 in Phoenix, 12:00 in New York, 07:00 in Honolulu."""
    return FrozenClock(datetime(2026, 12, 7, 17, 0, tzinfo=UTC))


@pytest.fixture
def telephony() -> RecordingMockTelephony:
    return RecordingMockTelephony()


@pytest.fixture
def settings(tmp_path) -> Settings:
    # _env_file=None: tests never read the developer's real .env
    return Settings(_env_file=None, data_dir=tmp_path, force_mocks=True, anthropic_api_key="", aws_bearer_token_bedrock="",
                    api_token="test-token-0123456789abcdef")


@pytest.fixture
def database(settings):
    db.init_db(settings.db_path)
    return db


@pytest.fixture
def lead(database) -> db.Lead:
    with db.session_scope() as s:
        lead = db.Lead(name="Maria Lopez", phone="+16025550142", email="maria@example.com",
                       address="4410 N 7th St, Phoenix, Arizona", state="AZ", timezone="America/Phoenix")
        s.add(lead)
        s.commit()
        s.refresh(lead)
        call = db.Call(id="call1", lead_id=lead.id, phone=lead.phone, mode="browser")
        s.add(call)
        s.commit()
        return lead


@pytest.fixture
def session(settings, lead) -> CallSession:
    return CallSession(call_id="call1", lead=lead, settings=settings,
                       integrations=Integrations.from_settings(settings), bus=EventBus())


@pytest.fixture
def give_consent(settings, frozen_clock):
    """Records valid written consent for a lead, dated the day before the frozen clock."""

    def give(lead: db.Lead) -> None:
        consent.record(lead.id, consent.ConsentInput(
            phone=lead.phone, seller=settings.seller, text="I agree to automated calls.",
            source_url="https://example.com/form", captured_at=frozen_clock() - timedelta(days=1),
            ai_voice_disclosed=True, not_condition_of_purchase=True), now=frozen_clock())

    return give


@pytest.fixture
def auth_client(settings, frozen_clock):
    """The app on a frozen clock, called as the operator. The app itself is auth_client.app."""
    with TestClient(create_app(settings, clock=frozen_clock)) as c:
        c.headers["Authorization"] = "Bearer test-token-0123456789abcdef"
        yield c
