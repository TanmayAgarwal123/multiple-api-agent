"""SQLite persistence: leads, calls, call events and the do-not-call list."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, Column
from sqlmodel import Field, Session, SQLModel, create_engine, select


def utcnow() -> datetime:
    return datetime.now(UTC)


class CallStatus(StrEnum):
    BLOCKED = "blocked"
    DIALING = "dialing"
    IN_PROGRESS = "in_progress"
    PROCESSING = "processing"  # call over, post-call pipeline running
    COMPLETED = "completed"
    FAILED = "failed"  # no-answer, busy, error


class Lead(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    phone: str
    email: str = ""
    address: str = ""
    state: str = ""
    timezone: str = ""
    consent: bool = True
    source: str = "web form"
    notes: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class Call(SQLModel, table=True):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12], primary_key=True)
    lead_id: int = Field(foreign_key="lead.id")
    mode: str = "phone"  # phone | browser
    status: CallStatus = CallStatus.DIALING
    block_reason: str = ""
    compliance: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    twilio_sid: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    ended_at: datetime | None = None
    disposition: str = ""
    recording_path: str = ""
    transcript: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    facts: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    summary: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    delivery: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))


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
    global _engine
    path.parent.mkdir(parents=True, exist_ok=True)
    _engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(_engine)


@contextmanager
def session_scope() -> Iterator[Session]:
    if _engine is None:
        raise RuntimeError("init_db() has not been called")
    with Session(_engine, expire_on_commit=False) as session:
        yield session


def dnc_phones() -> set[str]:
    with session_scope() as s:
        return {e.phone for e in s.exec(select(DncEntry))}


def add_dnc(phone: str, reason: str) -> None:
    with session_scope() as s:
        if s.get(DncEntry, phone) is None:
            s.add(DncEntry(phone=phone, reason=reason))
            s.commit()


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
