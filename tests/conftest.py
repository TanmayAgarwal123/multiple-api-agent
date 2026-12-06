import pytest

from leadagent import db
from leadagent.agent.session import CallSession
from leadagent.config import Settings
from leadagent.events import EventBus
from leadagent.integrations import Integrations


@pytest.fixture
def settings(tmp_path) -> Settings:
    # _env_file=None: tests never read the developer's real .env
    return Settings(_env_file=None, data_dir=tmp_path, force_mocks=True, anthropic_api_key="")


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
        call = db.Call(id="call1", lead_id=lead.id, mode="browser")
        s.add(call)
        s.commit()
        return lead


@pytest.fixture
def session(settings, lead) -> CallSession:
    return CallSession(call_id="call1", lead=lead, settings=settings,
                       integrations=Integrations.from_settings(settings), bus=EventBus())
