"""Written-consent records. The gate accepts nothing else as proof of consent."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict
from sqlmodel import Field, Session, SQLModel, col, select

from leadagent import audit, db
from leadagent.db import utcnow

EXPRESS_WRITTEN = "express_written"
PLACEHOLDER = "example data"  # how the consent text in examples/leads.csv starts


class ConsentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: str
    seller: str
    text: str  # exact text shown to the lead
    source_url: str
    captured_at: datetime
    ai_voice_disclosed: bool
    not_condition_of_purchase: bool
    type: str = EXPRESS_WRITTEN
    ip: str = ""
    user_agent: str = ""
    demo_fixture: bool = False  # seed data, not a real person's consent


class ConsentRecord(SQLModel, table=True):
    """Never edited, except that revoked_at and revoke_reason are set once."""

    id: int | None = Field(default=None, primary_key=True)
    lead_id: int = Field(foreign_key="lead.id", index=True)
    phone: str = Field(index=True)
    type: str = EXPRESS_WRITTEN
    text: str
    seller: str
    source_url: str
    captured_at: datetime
    ip: str = ""
    user_agent: str = ""
    ai_voice_disclosed: bool = False
    not_condition_of_purchase: bool = False
    demo_fixture: bool = False
    evidence_sha256: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    revoked_at: datetime | None = None
    revoke_reason: str = ""


def problem(rec: ConsentRecord | ConsentInput | None, phone: str, seller: str, now: datetime) -> str | None:
    """Why this record does not allow a call to `phone` for `seller`, or None if it does. Pure."""
    if rec is None:
        return "no written consent on file"
    if rec.phone != phone:
        return "the consent on file is for a different phone number"
    if rec.seller.strip().casefold() != seller.strip().casefold():
        return f"the consent on file is for another seller ('{rec.seller}')"
    if isinstance(rec, ConsentRecord) and rec.revoked_at is not None:
        return f"consent was revoked on {rec.revoked_at:%Y-%m-%d}"
    if rec.type != EXPRESS_WRITTEN:
        return f"consent type is '{rec.type}', not express written consent"
    if not rec.text.strip():
        return "the consent record has no consent text"
    if rec.text.strip().casefold().startswith(PLACEHOLDER):
        return "the consent text is example data, not something a person agreed to"
    if not rec.source_url.strip():
        return "the consent record has no source URL"
    if rec.captured_at > now:
        return "the consent capture time is in the future"
    if not rec.ai_voice_disclosed:
        return "the consent text did not disclose automated or AI-voice calls"
    if not rec.not_condition_of_purchase:
        return "the consent text did not say that consent is not a condition of purchase"
    return None


def evidence_hash(rec: ConsentRecord | ConsentInput) -> str:
    """Hash of everything captured. It is in the audit log, so a later change to the stored record shows."""
    return audit.content_hash({name: getattr(rec, name) for name in ConsentInput.model_fields})


def _opted_out_at(session: Session, phone: str) -> datetime | None:
    """The latest opt-out for this number, also when the number has been allowed again since."""
    log = audit.AuditEntry
    last = session.exec(select(log.ts).where(log.phone == phone, log.kind == audit.AuditKind.SUPPRESSED.value)
                        .order_by(col(log.seq).desc())).first()
    entry = session.get(db.DncEntry, phone)
    times = [entry.created_at] if entry else []
    return max([*times, datetime.fromisoformat(last)] if last else times, default=None)


def record(
    lead_id: int, fields: ConsentInput, *, now: datetime | None = None, session: Session | None = None
) -> ConsentRecord:
    """Store a new record, in the caller's db.write_session() if one is given.

    Incomplete consent is stored as it is and then fails the gate. Consent captured before the number's latest
    opt-out is stored as revoked. Raises KeyError for an unknown lead and
    ValueError when captured_at has no UTC offset or is in the future.
    """
    if session is None:
        with db.write_session() as s:
            return record(lead_id, fields, now=now, session=s)
    now = now or utcnow()
    if fields.captured_at.tzinfo is None:
        raise ValueError("captured_at needs a UTC offset")
    if fields.captured_at > now:
        raise ValueError("captured_at is in the future")
    if session.get(db.Lead, lead_id) is None:
        raise KeyError(lead_id)
    fields = fields.model_copy(update={"captured_at": fields.captured_at.astimezone(UTC)})  # as it is read back
    evidence = evidence_hash(fields)
    rec = ConsentRecord(lead_id=lead_id, **fields.model_dump(), evidence_sha256=evidence, created_at=now)
    session.add(rec)
    session.flush()
    data = {"consent_id": rec.id, "lead_id": lead_id, "seller": rec.seller, "evidence_sha256": evidence}
    audit.append(audit.AuditKind.CONSENT_RECORDED, phone=rec.phone, data=data, now=now, session=session)
    opted_out = _opted_out_at(session, rec.phone)
    if opted_out and rec.captured_at <= opted_out:
        rec.revoked_at, rec.revoke_reason = now, f"captured before the opt-out on {opted_out:%Y-%m-%d}"
        session.add(rec)
        audit.append(audit.AuditKind.CONSENT_REVOKED, phone=rec.phone, now=now, session=session,
                     data={"consent_id": rec.id, "reason": rec.revoke_reason})
    return rec


def latest(phone: str, seller: str, lead_id: int | None = None) -> ConsentRecord | None:
    """The newest record for this phone and seller, valid or not.

    Without one it returns the closest other record, so that problem() can say what is wrong with it.
    """
    newest = select(ConsentRecord).order_by(col(ConsentRecord.id).desc())
    with db.session_scope() as s:
        for_phone = s.exec(newest.where(ConsentRecord.phone == phone)).all()
        same_seller = (r for r in for_phone if r.seller.strip().casefold() == seller.strip().casefold())
        found = next(same_seller, None) or next(iter(for_phone), None)
        if found is None and lead_id is not None:
            found = s.exec(newest.where(ConsentRecord.lead_id == lead_id)).first()
        return found


def current(phone: str, seller: str, now: datetime) -> ConsentRecord | None:
    """The newest record for this phone and seller if it satisfies the gate, else None.

    An older valid record does not count once a newer one exists: corrections are new records.
    """
    rec = latest(phone, seller)
    return rec if problem(rec, phone, seller, now) is None else None
