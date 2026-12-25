"""SQLite persistence: leads, calls, call events and the do-not-call list.

Datetime columns accept aware datetimes only and read back as aware UTC.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, Column, ColumnElement, Connection, and_, case, func, inspect, or_
from sqlmodel import Field, Session, SQLModel, col, create_engine, select, update

# Injectable time source returning aware UTC. Gate decisions use app.state.s.clock, never datetime.now.
Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(UTC)


class CallStatus(StrEnum):
    BLOCKED = "blocked"
    DIALING = "dialing"
    IN_PROGRESS = "in_progress"
    PROCESSING = "processing"  # call over, post-call pipeline running
    COMPLETED = "completed"
    FAILED = "failed"  # provider error or incomplete delivery
    NO_ANSWER = "no_answer"  # placed but never answered


# SQLAlchemy stores enum NAMES (upper case), so raw SQL must use these, not the values.
IN_FLIGHT = (CallStatus.DIALING, CallStatus.IN_PROGRESS)
IN_FLIGHT_INDEX = "uq_call_in_flight"
MAX_CALL_S = 600  # the time limit given to the phone provider
# After this long since the dial (ringing included) a phone line is free even if its end was never reported.
LEG_LIMIT = timedelta(seconds=MAX_CALL_S + 120)


class CallOutcome(StrEnum):
    """Values of Call.outcome (a plain string column; "" while the call is unfinished)."""

    ANSWERED = "answered"
    NO_ANSWER = "no_answer"
    BUSY = "busy"
    FAILED = "failed"
    VOICEMAIL = "voicemail"
    NO_CONVERSATION = "no_conversation"
    INTERRUPTED = "interrupted"
    BLOCKED = "blocked"


class Lead(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    phone: str
    email: str = ""
    address: str = ""
    state: str = ""
    other_states: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # states later forms gave instead
    timezone: str = ""
    timezone_verified: bool = False  # only a verified timezone narrows a split-timezone state to one zone
    consent: bool = True  # legacy flag; the gate uses ConsentRecord
    source: str = "web form"
    notes: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class Call(SQLModel, table=True):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12], primary_key=True)
    lead_id: int = Field(foreign_key="lead.id")
    phone: str = ""  # number dialed, copied from the lead when the row is created
    mode: str = "phone"  # phone | browser | simulated
    status: CallStatus = CallStatus.DIALING
    outcome: str = ""  # a CallOutcome value
    block_reason: str = ""
    compliance: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    twilio_sid: str = ""
    campaign_item_id: int | None = None
    dialed_at: datetime | None = None  # set just before place_call; this is what the attempt cap counts
    created_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    ended_at: datetime | None = None  # the agent's part is over; a transferred lead may still be on the line
    leg_ended_at: datetime | None = None  # the phone provider reported the end of the lead's leg
    disposition: str = ""
    recording_path: str = ""
    transcript: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    facts: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    summary: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    delivery: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    cost: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))  # see costs.py; None: nothing paid for


class Event(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    call_id: str = Field(index=True)
    ts: datetime = Field(default_factory=utcnow)
    kind: str
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))


class DncEntry(SQLModel, table=True):
    phone: str = Field(primary_key=True)
    reason: str = ""
    created_at: datetime = Field(default_factory=utcnow)


_engine = None


def init_db(path: Path) -> None:
    """Open the database, creating or upgrading it. Safe to run on every start."""
    global _engine
    # Imported for their tables, so create_all sees every model.
    from leadagent import audit, campaign, consent, registry  # noqa: F401

    path.parent.mkdir(parents=True, exist_ok=True)
    # The timeout is how long a writer waits for another writer's lock.
    _engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False, "timeout": 30})
    SQLModel.metadata.create_all(_engine)
    with _engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")  # makes the DDL below one transaction
        _add_missing_columns(conn)
        # Two stale in-flight rows for one phone would make the unique index fail, so clear them first.
        indexes = {ix["name"] for ix in inspect(conn).get_indexes("call")}
        if IN_FLIGHT_INDEX not in indexes:
            _interrupt_in_flight(conn)
            names = ", ".join(f"'{s.name}'" for s in IN_FLIGHT)
            conn.exec_driver_sql(f"CREATE UNIQUE INDEX {IN_FLIGHT_INDEX} ON call (phone) WHERE status IN ({names})")
        audit.ensure_triggers(conn)


def _add_missing_columns(conn: Connection) -> None:
    """create_all never alters existing tables, so add new model columns (and their indexes) here."""
    inspector = inspect(conn)
    added: set[str] = set()
    for table in SQLModel.metadata.sorted_tables:
        have = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in have:
                continue
            kind = column.type.compile(conn.dialect)
            conn.exec_driver_sql(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {kind}')
            if column.default is not None and column.default.is_scalar:
                conn.execute(table.update().values({column.name: column.default.arg}))
            added.add(f"{table.name}.{column.name}")
        for index in table.indexes:
            index.create(conn, checkfirst=True)
    if "call.phone" in added:
        phone = select(Lead.phone).where(col(Lead.id) == col(Call.lead_id)).scalar_subquery()
        conn.execute(update(Call).values(phone=func.coalesce(phone, "")))
    if "call.dialed_at" in added:  # count calls placed before the upgrade towards the attempt cap
        placed = (col(Call.mode) == "phone") & (col(Call.twilio_sid) != "")
        conn.execute(update(Call).where(placed).values(dialed_at=col(Call.created_at)))


def _interrupt_in_flight(conn: Connection | Session) -> int:
    stale = col(Call.status).in_(IN_FLIGHT)
    known = func.coalesce(Call.outcome, "")  # a voicemail stays a voicemail
    outcome = case((known == "", CallOutcome.INTERRUPTED.value), else_=known)
    values = {"status": CallStatus.PROCESSING, "outcome": outcome}
    return conn.execute(update(Call).where(stale).values(values)).rowcount


def interrupt_in_flight() -> int:
    """Startup only: mark calls a previous process left in flight as PROCESSING / interrupted.

    CallService.recover() then finishes every PROCESSING row. ended_at is still None on rows whose
    transcript has to be rebuilt from events.
    """
    with write_session() as s:
        return _interrupt_in_flight(s)


@contextmanager
def session_scope() -> Iterator[Session]:
    if _engine is None:
        raise RuntimeError("init_db() has not been called")
    with Session(_engine, expire_on_commit=False) as session:
        yield session


@contextmanager
def write_session() -> Iterator[Session]:
    """A session that takes SQLite's write lock up front; commits on success, rolls back on error.

    Use it for read-then-write work that must not interleave with another writer. Do not open a
    second writing session inside the block: it would wait for this one until the timeout.
    """
    with session_scope() as s:
        s.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield s
        s.commit()


def dnc_phones() -> set[str]:
    with session_scope() as s:
        return {e.phone for e in s.exec(select(DncEntry))}


def update_call(call_id: str, **fields: Any) -> Call:
    with session_scope() as s:
        call = s.get(Call, call_id)
        if call is None:
            raise KeyError(call_id)
        for k, v in fields.items():
            setattr(call, k, v)
        s.add(call)
        s.commit()
        s.refresh(call)
        return call


def get_call(call_id: str) -> Call | None:
    with session_scope() as s:
        return s.get(Call, call_id)


def get_lead(lead_id: int) -> Lead | None:
    with session_scope() as s:
        return s.get(Lead, lead_id)


def attempts_since(phone: str, since: datetime) -> int:
    """Phone calls dialed to this number strictly after `since`, across all leads and campaigns."""
    with session_scope() as s:
        query = select(func.count()).select_from(Call)
        dialed = query.where(Call.phone == phone, Call.mode == "phone", col(Call.dialed_at) > since)
        return s.exec(dialed).one()


def on_the_line(now: datetime) -> ColumnElement[bool]:
    """Condition for calls that occupy the lead's phone: in flight, or handed over to a person and not ended."""
    transfer = func.json_extract(Call.facts, "$.transfer.status")
    handed_over = and_(Call.mode == "phone", transfer.in_(("dialing", "connected")), col(Call.leg_ended_at).is_(None),
                       col(Call.dialed_at) > now - LEG_LIMIT)
    return or_(col(Call.status).in_(IN_FLIGHT), handed_over)


def in_flight(phone: str, now: datetime | None = None) -> bool:
    with session_scope() as s:
        return s.exec(select(Call.id).where(Call.phone == phone, on_the_line(now or utcnow()))).first() is not None
