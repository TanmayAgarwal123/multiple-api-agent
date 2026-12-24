"""Demo leads. Each one exercises a different path of the system."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlmodel import select

from leadagent import consent, db, suppression
from leadagent.config import Settings
from leadagent.consent import ConsentInput, ConsentRecord

DEMO_NAME = "Demo Homeowner"
NO_PHONE = "+15005550006"  # Twilio's magic test number, used until DEMO_PHONE is set
JAMES = "+15125550199"
# Leads that get a consent fixture. Kevin Brooks has none, to show a block.
WITH_CONSENT = {"Maria Lopez": "+16025550142", "James Carter": JAMES, "Leilani Kahale": "+18085550111"}


def seed(settings: Settings) -> None:
    """Runs on every start: adds the demo leads to an empty database and any fixture that is missing."""
    with db.write_session() as s:
        if s.exec(select(db.Lead)).first() is None:
            s.add_all(_leads(settings))
        demo = s.exec(select(db.Lead).where(db.Lead.name == DEMO_NAME)).first()
        if demo is not None and settings.demo_phone and demo.phone != settings.demo_phone:
            demo.phone = settings.demo_phone  # DEMO_PHONE was set or changed after the first start
            s.add(demo)
    if demo is not None:
        _add_consent(demo, settings)
    for name, phone in WITH_CONSENT.items():
        with db.session_scope() as s:
            lead = s.exec(select(db.Lead).where(db.Lead.name == name, db.Lead.phone == phone)).first()
        if lead is None:
            continue
        added = _add_consent(lead, settings)
        if phone == JAMES and added:
            suppression.suppress(phone, "requested on a previous call", "demo fixture")


def _add_consent(lead: db.Lead, settings: Settings) -> bool:
    """Add the fixture once per number and seller, and never for a number that has opted out."""
    with db.session_scope() as s:
        known = s.exec(select(ConsentRecord.id).where(ConsentRecord.phone == lead.phone,
                                                      ConsentRecord.seller == settings.seller)).first()
        opted_out = s.get(db.DncEntry, lead.phone) is not None
    # James is on the list by design. In a database from before consent records, he still needs his.
    if known is not None or (opted_out and lead.phone != JAMES):
        return False
    consent.record(lead.id, ConsentInput(
        phone=lead.phone,
        seller=settings.seller,
        text=f"DEMO FIXTURE, not a real person's consent. I agree that {settings.seller} may call me about solar at this "
             "number using automated technology and an artificial (AI) voice. Consent is not a condition of purchase.",
        source_url="https://sunpeak.example/demo-fixture",
        captured_at=datetime(2026, 1, 2, 17, 0, tzinfo=UTC),
        ai_voice_disclosed=True,
        not_condition_of_purchase=True,
        demo_fixture=True,
    ))
    return True


def _leads(settings: Settings) -> list[db.Lead]:
    return [
        db.Lead(
            name=DEMO_NAME,  # you: calls your own phone / browser
            phone=settings.demo_phone or NO_PHONE,
            email=settings.demo_email,
            address="4410 N 7th St, Phoenix, AZ 85014",
            state="AZ", timezone="America/Phoenix",
            notes="Filled the 'Go solar' form on sunpeak.example 5 minutes ago.",
        ),
        db.Lead(name="Maria Lopez", phone="+16025550142", email="maria@example.com",
                address="2231 E Camelback Rd, Phoenix, AZ", state="AZ", timezone="America/Phoenix",
                source="Facebook ad"),
        db.Lead(name="James Carter", phone=JAMES, email="james@example.com",
                address="901 W 6th St, Austin, TX", state="TX", timezone="America/Chicago",
                notes="Asked not to be contacted on a previous call."),
        db.Lead(name="Kevin Brooks", phone="+13055550123", email="kevin@example.com",
                address="77 Ocean Dr, Miami, FL", state="FL", timezone="America/New_York",
                consent=False, source="purchased list (no consent)"),
        db.Lead(name="Leilani Kahale", phone="+18085550111", email="leilani@example.com",
                address="12 Kalakaua Ave, Honolulu, HI", state="HI", timezone="Pacific/Honolulu",
                notes="Different timezone: often outside calling hours when the mainland is working."),
    ]
