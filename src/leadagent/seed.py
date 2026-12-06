"""Demo leads. Each one exercises a different path of the system."""

from __future__ import annotations

from sqlmodel import select

from leadagent import db
from leadagent.config import Settings


def seed(settings: Settings) -> None:
    with db.session_scope() as s:
        if s.exec(select(db.Lead)).first() is not None:
            return
        leads = [
            db.Lead(
                name="Demo Homeowner",  # you: calls your own phone / browser
                phone=settings.demo_phone or "+15005550006",
                email=settings.demo_email,
                address="4410 N 7th St, Phoenix, AZ 85014",
                state="AZ", timezone="America/Phoenix",
                notes="Filled the 'Go solar' form on sunpeak.example 5 minutes ago.",
            ),
            db.Lead(name="Maria Lopez", phone="+16025550142", email="maria@example.com",
                    address="2231 E Camelback Rd, Phoenix, AZ", state="AZ", timezone="America/Phoenix",
                    source="Facebook ad"),
            db.Lead(name="James Carter", phone="+15125550199", email="james@example.com",
                    address="901 W 6th St, Austin, TX", state="TX", timezone="America/Chicago",
                    notes="Asked not to be contacted on a previous call."),
            db.Lead(name="Kevin Brooks", phone="+13055550123", email="kevin@example.com",
                    address="77 Ocean Dr, Miami, FL", state="FL", timezone="America/New_York",
                    consent=False, source="purchased list (no consent)"),
            db.Lead(name="Leilani Kahale", phone="+18085550111", email="leilani@example.com",
                    address="12 Kalakaua Ave, Honolulu, HI", state="HI", timezone="Pacific/Honolulu",
                    notes="Different timezone: often outside calling hours when the mainland is working."),
        ]
        s.add_all(leads)
        s.commit()
    db.add_dnc("+15125550199", "requested on a previous call")
