"""The single opt-out path, used by calls, the dashboard, imports and the API."""

from __future__ import annotations

from datetime import datetime

from loguru import logger
from sqlmodel import Session, col, select

from leadagent import audit, campaign, consent, db
from leadagent.audit import AuditEntry, AuditKind
from leadagent.compliance import normalize_phone
from leadagent.consent import ConsentRecord


class UnsuppressRefused(Exception):
    """No written-consent record newer than the opt-out. The API maps this to 409."""


def suppress(
    phone: str, reason: str, source: str, call_id: str | None = None, *, now: datetime | None = None
) -> bool:
    """Stop all calls to a number. False if it was already suppressed.

    In one transaction: the DNC entry, revocation of every consent for the number, cancellation of its queued
    campaign items, and the audit entries. If that fails, the DNC entry is written on its own, so the opt-out
    holds, and the error is raised.
    """
    phone, now = normalize_phone(phone) or phone, now or db.utcnow()
    try:
        with db.write_session() as s:
            return _suppress(s, phone, reason, source, call_id, now)
    except Exception:
        logger.error("suppression failed; writing the do-not-call entry on its own")
        with db.write_session() as s:
            if s.get(db.DncEntry, phone) is None:
                s.add(db.DncEntry(phone=phone, reason=reason, created_at=now))
        raise


def _suppress(s: Session, phone: str, reason: str, source: str, call_id: str | None, now: datetime) -> bool:
    added = s.get(db.DncEntry, phone) is None
    if added:
        s.add(db.DncEntry(phone=phone, reason=reason, created_at=now))
    active = select(ConsentRecord).where(ConsentRecord.phone == phone, col(ConsentRecord.revoked_at).is_(None))
    revoked = s.exec(active).all()
    for rec in revoked:
        rec.revoked_at, rec.revoke_reason = now, reason
        s.add(rec)
        audit.append(AuditKind.CONSENT_REVOKED, phone=phone, call_id=call_id,
                     data={"consent_id": rec.id, "reason": reason}, now=now, session=s)
    cancelled = campaign.cancel_for_phone(s, phone)
    # A number can be on the list without an entry here: added before the log existed, or by the fallback above.
    kinds = (AuditKind.SUPPRESSED.value, AuditKind.UNSUPPRESSED.value)
    last = s.exec(select(AuditEntry.kind).where(AuditEntry.phone == phone, col(AuditEntry.kind).in_(kinds))
                  .order_by(col(AuditEntry.seq).desc())).first()
    if added or last != AuditKind.SUPPRESSED:
        audit.append(AuditKind.SUPPRESSED, phone=phone, call_id=call_id, now=now, session=s,
                     data={"reason": reason, "source": source, "consents_revoked": len(revoked),
                           "items_cancelled": cancelled})
    return added


def unsuppress(phone: str, reason: str, seller: str, *, now: datetime | None = None) -> None:
    """Allow calls again. Raises UnsuppressRefused without written consent for `seller` captured after the
    opt-out, KeyError if the number is not on the list and ValueError without a reason.
    """
    phone, now = normalize_phone(phone) or phone, now or db.utcnow()
    if not reason.strip():
        raise ValueError("a reason is required")
    with db.write_session() as s:
        entry = s.get(db.DncEntry, phone)
        if entry is None:
            raise KeyError(phone)
        newer = select(ConsentRecord).where(ConsentRecord.phone == phone,
                                            col(ConsentRecord.captured_at) > entry.created_at)
        rec = next((r for r in s.exec(newer.order_by(col(ConsentRecord.id).desc()))
                    if consent.problem(r, phone, seller, now) is None), None)
        if rec is None:
            raise UnsuppressRefused("needs a written-consent record captured after the opt-out")
        s.delete(entry)
        audit.append(AuditKind.UNSUPPRESSED, phone=phone, data={"reason": reason, "consent_id": rec.id}, now=now,
                     session=s)
