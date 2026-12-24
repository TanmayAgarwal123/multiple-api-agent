"""CRM sync: HubSpot (private-app token) or a JSON-file mock CRM."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from leadagent.integrations.base import request_json

# HubSpot's built-in hs_lead_status options.
LEAD_STATUS = {
    "qualified": "OPEN_DEAL",
    "not_qualified": "UNQUALIFIED",
    "callback": "ATTEMPTED_TO_CONTACT",
    "transferred": "CONNECTED",
    "dnc_request": "UNQUALIFIED",
    "no_conversation": "ATTEMPTED_TO_CONTACT",
}


@dataclass
class CrmRecord:
    id: str
    status: str
    url: str = ""
    other_statuses: tuple[str, ...] = ()  # statuses of further contacts with the same email or phone


def _split_name(name: str) -> tuple[str, str]:
    first, _, last = name.strip().partition(" ")
    return first, last


class HubSpotCrm:
    mode = "live"
    BASE = "https://api.hubapi.com"

    def __init__(self, token: str):
        self.headers = {"Authorization": f"Bearer {token}"}

    async def lookup(self, email: str, phone: str) -> CrmRecord | None:
        """Contacts with this email OR phone; an email match comes first."""
        wanted = {"email": email, "phone": phone}
        groups = [{"filters": [{"propertyName": k, "operator": "EQ", "value": v}]} for k, v in wanted.items() if v]
        data = await request_json(
            "hubspot", "POST", f"{self.BASE}/crm/v3/objects/contacts/search", headers=self.headers,
            idempotent=True,  # a search, despite the POST
            json={"filterGroups": groups, "properties": ["hs_lead_status", "email", "phone"], "limit": 10},
        )
        results = data.get("results") or []
        if not results:
            return None
        results.sort(key=lambda r: (r["properties"].get("email") or "").lower() != email.lower())
        statuses = [r["properties"].get("hs_lead_status") or "NEW" for r in results]
        return CrmRecord(id=results[0]["id"], status=statuses[0], other_statuses=tuple(statuses[1:]))

    async def sync(self, lead: dict[str, Any], disposition: str, note: str) -> CrmRecord:
        first, last = _split_name(lead["name"])
        props = {
            "firstname": first, "lastname": last, "phone": lead["phone"],
            "address": lead.get("address", ""), "state": lead.get("state", ""),
            "hs_lead_status": LEAD_STATUS.get(disposition, "IN_PROGRESS"),
        }
        if lead.get("email"):
            props["email"] = lead["email"]
        existing = await self.lookup(lead.get("email", ""), lead["phone"])
        if existing:
            await request_json("hubspot", "PATCH", f"{self.BASE}/crm/v3/objects/contacts/{existing.id}",
                               headers=self.headers, json={"properties": props}, idempotent=True)
            contact_id = existing.id
        else:
            created = await request_json("hubspot", "POST", f"{self.BASE}/crm/v3/objects/contacts",
                                         headers=self.headers, json={"properties": props})
            contact_id = created["id"]
        await request_json(
            "hubspot", "POST", f"{self.BASE}/crm/v3/objects/notes", headers=self.headers,
            json={
                "properties": {"hs_timestamp": datetime.now(UTC).isoformat(), "hs_note_body": note},
                # 202 = HubSpot-defined note -> contact association
                "associations": [{"to": {"id": contact_id}, "types": [
                    {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 202}]}],
            },
        )
        return CrmRecord(id=contact_id, status=props["hs_lead_status"],
                         url=f"https://app.hubspot.com/contacts/_/record/0-1/{contact_id}")


class MockCrm:
    mode = "mock"

    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict[str, Any]:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    async def lookup(self, email: str, phone: str) -> CrmRecord | None:
        rec = self._load().get(phone)
        return CrmRecord(id=rec["id"], status=rec["status"]) if rec else None

    async def sync(self, lead: dict[str, Any], disposition: str, note: str) -> CrmRecord:
        db = self._load()
        rec = db.get(lead["phone"]) or {"id": f"mock-{len(db) + 1}", "notes": []}
        rec.update(name=lead["name"], status=LEAD_STATUS.get(disposition, "IN_PROGRESS"))
        rec["notes"].append({"ts": datetime.now(UTC).isoformat(), "body": note})
        db[lead["phone"]] = rec
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(db, indent=2))
        return CrmRecord(id=rec["id"], status=rec["status"], url=f"file://{self.path.resolve()}")
