"""National do-not-call registry snapshots, loaded from the file the seller downloads from the FTC."""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import Literal

from sqlalchemy import JSON, Column, delete, insert
from sqlmodel import Field, SQLModel, col, select, update

from leadagent import audit, db
from leadagent.db import utcnow

RegistryStatus = Literal["clear", "listed", "stale", "not_covered", "not_loaded"]

MAX_AGE_DAYS = 31
BATCH = 20_000  # rows per transaction, so that an import never blocks live calls for long
_loading = threading.Lock()  # an import deletes the numbers of every version but its own


class RegistryVersion(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    source: str = ""
    sha256: str = ""
    area_codes: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    downloaded_on: date
    loaded_at: datetime = Field(default_factory=utcnow)
    numbers: int = 0
    active: bool = False  # exactly one version is active; switching is one transaction


class RegistryNumber(SQLModel, table=True):
    version_id: int = Field(foreign_key="registryversion.id", primary_key=True)
    phone: str = Field(primary_key=True)  # E.164


def _read_numbers(path: Path, digest: hashlib._Hash) -> Iterator[str]:
    """Ten-digit numbers, one per line, as '6025550142' or '602,5550142'. Any other line rejects the file."""
    with path.open("rb") as f:
        for number, raw in enumerate(f, 1):
            digest.update(raw)
            line = raw.strip()
            if not line:
                continue
            digits = re.sub(rb"[,\s-]", b"", line)
            if not re.fullmatch(rb"[2-9]\d{9}", digits):
                raise ValueError(f"line {number} is not a ten-digit phone number")
            yield digits.decode()


def load_file(path: Path, area_codes: list[str], downloaded_on: date, *, now: datetime | None = None) -> RegistryVersion:
    """Import a registry file and make it the active version. Raises ValueError and keeps the old one if it is bad."""
    now = now or utcnow()
    codes = sorted(set(area_codes))
    if not codes or not all(re.fullmatch(r"[2-9]\d\d", c) for c in codes):
        raise ValueError("area_codes must list the three-digit area codes the file covers")
    if downloaded_on > now.date():
        raise ValueError("downloaded_on is in the future")
    with _loading:
        return _load(path, codes, downloaded_on, now)


def _load(path: Path, codes: list[str], downloaded_on: date, now: datetime) -> RegistryVersion:
    with db.write_session() as s:
        version = RegistryVersion(source=path.name, area_codes=codes, downloaded_on=downloaded_on, loaded_at=now)
        s.add(version)
        s.flush()
    digest, seen, count = hashlib.sha256(), set(), 0
    try:
        for batch in batched(_read_numbers(path, digest), BATCH):
            seen.update(n[:3] for n in batch)
            with db.write_session() as s:
                rows = [{"version_id": version.id, "phone": f"+1{n}"} for n in batch]
                count += s.connection().execute(insert(RegistryNumber).prefix_with("OR IGNORE"), rows).rowcount
        if missing := [c for c in codes if c not in seen]:
            # A real area code always has listed numbers, so this is the wrong file or the wrong list of codes.
            raise ValueError(f"the file has no numbers for area code {', '.join(missing)}")
        with db.write_session() as s:
            s.connection().execute(update(RegistryVersion).values(active=False))
            version = s.merge(version)
            version.sha256, version.numbers, version.active = digest.hexdigest(), count, True
            data = {"version_id": version.id, "sha256": version.sha256, "area_codes": codes,
                    "downloaded_on": downloaded_on, "numbers": count}
            audit.append(audit.AuditKind.REGISTRY_LOADED, data=data, now=now, session=s)
    except BaseException:
        _drop_numbers(version.id)
        with db.write_session() as s:
            s.connection().execute(delete(RegistryVersion).where(col(RegistryVersion.id) == version.id))
        raise
    with db.session_scope() as s:
        old = s.exec(select(RegistryVersion.id).where(RegistryVersion.id != version.id)).all()
    for version_id in old:
        _drop_numbers(version_id)
    return version


def _drop_numbers(version_id: int | None) -> None:
    """The version row stays as history; its numbers are not needed once it is not active."""
    with db.write_session() as s:
        s.connection().execute(delete(RegistryNumber).where(col(RegistryNumber.version_id) == version_id))


def active_version() -> RegistryVersion | None:
    with db.session_scope() as s:
        return s.exec(select(RegistryVersion).where(col(RegistryVersion.active))).first()


def status(phone: str, now: datetime) -> RegistryStatus:
    """A listed number is reported as listed even when the file is stale."""
    with db.session_scope() as s:
        version = s.exec(select(RegistryVersion).where(col(RegistryVersion.active))).first()
        if version is None:
            return "not_loaded"
        if s.get(RegistryNumber, (version.id, phone)) is not None:
            return "listed"
    if not phone.startswith("+1") or phone[2:5] not in version.area_codes:
        return "not_covered"
    return "stale" if now.date() - version.downloaded_on > timedelta(days=MAX_AGE_DAYS) else "clear"
