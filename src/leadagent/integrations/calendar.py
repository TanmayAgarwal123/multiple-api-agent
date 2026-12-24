"""Site-survey scheduling via Cal.com API v2, or an in-memory mock calendar."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from leadagent.integrations.base import IntegrationError, request_json


class BookingInDoubt(IntegrationError):
    """The provider may have accepted the booking, but we never got a clear answer. Do not try again."""


@dataclass
class Booking:
    id: str
    start: datetime  # aware, UTC
    attendee_name: str
    attendee_email: str


def speakable(dt: datetime, tz: str) -> str:
    """'Tuesday, December 8 at 2:00 PM' in the lead's timezone."""
    local = dt.astimezone(ZoneInfo(tz))
    return local.strftime("%A, %B %-d at %-I:%M %p")


class CalComCalendar:
    mode = "live"
    BASE = "https://api.cal.com/v2"

    def __init__(self, api_key: str, event_type_id: int):
        self.api_key, self.event_type_id = api_key, event_type_id

    def _headers(self, version: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "cal-api-version": version}

    async def slots(self, tz: str, days: int = 5, now: datetime | None = None) -> list[datetime]:
        now = now or datetime.now(UTC)
        data = await request_json(
            "calcom",
            "GET",
            f"{self.BASE}/slots",
            headers=self._headers("2024-09-04"),
            params={
                "eventTypeId": self.event_type_id,
                "start": (now + timedelta(days=1)).date().isoformat(),
                "end": (now + timedelta(days=days)).date().isoformat(),
                "timeZone": tz,
            },
        )
        out: list[datetime] = []
        for day_slots in (data.get("data") or {}).values():
            for s in day_slots:
                out.append(datetime.fromisoformat(s["start"].replace("Z", "+00:00")).astimezone(UTC))
        return sorted(out)

    async def book(self, start: datetime, name: str, email: str, tz: str) -> Booking:
        try:
            data = await request_json(
                "calcom",
                "POST",
                f"{self.BASE}/bookings",
                retries=0,
                headers=self._headers("2024-08-13"),
                json={
                    "start": start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                    "eventTypeId": self.event_type_id,
                    "attendee": {"name": name, "email": email or "noreply@example.com", "timeZone": tz},
                    "metadata": {"source": "voice-agent"},
                },
            )
        except IntegrationError as e:
            reason = str(e).removeprefix("calcom: ")
            # Refused, or never sent: nothing was booked. Anything else may have been accepted.
            if reason.startswith(("HTTP 4", "Connect")):
                raise
            raise BookingInDoubt("calcom", reason) from e
        uid = (data.get("data") or {}).get("uid")
        if not uid:
            raise BookingInDoubt("calcom", "booking response had no uid")
        return Booking(id=uid, start=start, attendee_name=name, attendee_email=email)

    async def cancel(self, booking_id: str) -> None:
        """Endpoint and version header follow Cal.com's v2 docs (read December 2026). Not exercised live."""
        await request_json(
            "calcom",
            "POST",
            f"{self.BASE}/bookings/{booking_id}/cancel",
            headers=self._headers("2026-02-25"),
            json={"cancellationReason": "Rescheduled on the call"},
        )


class MockCalendar:
    """Weekday slots at 10:00 and 14:00 lead-local; bookings remove the slot."""

    mode = "mock"

    def __init__(self) -> None:
        self.booked: dict[datetime, Booking] = {}

    async def slots(self, tz: str, days: int = 5, now: datetime | None = None) -> list[datetime]:
        now = now or datetime.now(UTC)
        zone = ZoneInfo(tz)
        local_today = now.astimezone(zone).date()
        out: list[datetime] = []
        for d in range(1, days + 1):
            day = local_today + timedelta(days=d)
            if day.weekday() >= 5:
                continue
            for hour in (10, 14):
                start = datetime(day.year, day.month, day.day, hour, tzinfo=zone).astimezone(UTC)
                if start not in self.booked:
                    out.append(start)
        return out

    async def book(self, start: datetime, name: str, email: str, tz: str) -> Booking:
        start = start.astimezone(UTC)
        if start in self.booked:
            raise IntegrationError("calendar", "that slot was just taken")
        b = Booking(id=f"mock-{uuid.uuid4().hex[:8]}", start=start, attendee_name=name, attendee_email=email)
        self.booked[start] = b
        return b

    async def cancel(self, booking_id: str) -> None:
        start = next((start for start, b in self.booked.items() if b.id == booking_id), None)
        if start is None:
            raise IntegrationError("calendar", "no such booking")
        del self.booked[start]
