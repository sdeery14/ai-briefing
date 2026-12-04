"""Reading feedback events and storing them (RFC §8.4, §8.5; ADR-006).

A consumer writes one ``feedback_event.v1`` file per action into the feedback directory.
This application only reads that directory. Every file is external input:

- only a regular file directly in the directory, named ``<event_id>.json``, is read; a
  symbolic link is never followed;
- at most :data:`MAX_BYTES` are read, before anything is parsed;
- the document must satisfy the schema exactly;
- the briefing, and the item if one is named, must be ones this application produced;
- an event is stored once per event ID.

A file that fails any of these is rejected with a reason, counted, and left where it is.
Nothing here modifies or deletes a file: what has been ingested is known from the
database. One bad file never stops the others.

The note is the reader's own words. It is stored as data and never sent to a model.

``ai-briefing feedback add`` stores an event through :func:`accept`, the same checks.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from sqlalchemy import Engine, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from ai_briefing.briefings.contract import contract_validator, load_schema
from ai_briefing.domain.enums import BriefingVariant, FeedbackKind, FeedbackSource
from ai_briefing.domain.records import Briefing, FeedbackEvent
from ai_briefing.storage import repositories, schema
from ai_briefing.storage.jobs import JobOutcome, run_job, utc_now

SCHEMA_VERSION = "feedback_event.v1"
SUFFIX = ".json"
MAX_BYTES = 16_384
"""The most a feedback file may hold. An event with the longest note allowed is well
under it."""
MAX_FILES = 2_000
"""The most files looked at in one run. A directory that has grown past this is the
consumer's to tidy: files this application has ingested are never needed again."""
BRIEFING_ID = re.compile(r"b-(\d{4}-\d{2}-\d{2})-([1-9]\d{0,5})")

# Why a file or an event was not stored.
SYMLINK = "symlink"
NOT_A_FILE = "not_a_file"
UNREADABLE = "unreadable"
TOO_LARGE = "too_large"
NOT_JSON = "not_json"
INVALID = "invalid"
NAME_MISMATCH = "name_mismatch"
UNKNOWN_BRIEFING = "unknown_briefing"
UNKNOWN_ITEM = "unknown_item"
NOT_STORABLE = "not_storable"
REASONS = (
    SYMLINK,
    NOT_A_FILE,
    UNREADABLE,
    TOO_LARGE,
    NOT_JSON,
    INVALID,
    NAME_MISMATCH,
    UNKNOWN_BRIEFING,
    UNKNOWN_ITEM,
    NOT_STORABLE,
)


@dataclass(frozen=True)
class Rejected:
    """An event that was not stored, and why: one of :data:`REASONS`."""

    reason: str


@cache
def _validator() -> Draft202012Validator:
    return contract_validator(load_schema(SCHEMA_VERSION))


def read(path: Path) -> bytes | Rejected:
    """A feedback file's bytes, or why it is not read. Never follows a symbolic link, and
    never reads more than one byte past the limit."""
    try:
        status = path.lstat()
        if stat.S_ISLNK(status.st_mode):
            return Rejected(SYMLINK)
        if not stat.S_ISREG(status.st_mode):
            return Rejected(NOT_A_FILE)
        # O_NOFOLLOW closes the gap between the check above and the open, where it exists.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            data = handle.read(MAX_BYTES + 1)
    except OSError:
        return Rejected(UNREADABLE)
    return Rejected(TOO_LARGE) if len(data) > MAX_BYTES else data


def parse(data: bytes) -> dict[str, Any] | Rejected:
    """The bytes as a ``feedback_event.v1`` document, or why they are not one."""
    try:
        document = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return Rejected(NOT_JSON)
    return validated(document)


def validated(document: object) -> dict[str, Any] | Rejected:
    """The document if it satisfies the schema exactly."""
    try:
        if not isinstance(document, dict) or not _validator().is_valid(document):
            return Rejected(INVALID)
    except RecursionError:
        return Rejected(INVALID)
    note = str(document.get("note", "note"))
    if not note.strip() or "\x00" in note:
        # A note of spaces says nothing. A NUL is not text, and SQLite measures a string
        # only up to one.
        return Rejected(INVALID)
    return document


def _briefing(connection: Connection, briefing_id: str) -> Briefing | None:
    """The stored pipeline briefing with this public id, if this application made it."""
    named = BRIEFING_ID.fullmatch(briefing_id)
    if named is None:
        return None
    table = schema.briefings
    try:
        local_date = datetime.strptime(named.group(1), "%Y-%m-%d").date()
    except ValueError:
        return None
    row = (
        connection.execute(
            select(table).where(
                table.c.local_date == local_date,
                table.c.version == int(named.group(2)),
                table.c.variant == BriefingVariant.PIPELINE.value,
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    briefing = Briefing.model_validate(dict(row))
    return briefing if briefing.document().get("briefing_id") == briefing_id else None


def _item_ids(briefing: Briefing) -> set[str]:
    content = briefing.document()
    found: set[str] = set()
    for section in ("stories", "watchlist"):
        entries = content.get(section)
        for entry in entries if isinstance(entries, list) else []:
            item_id = entry.get("item_id") if isinstance(entry, Mapping) else None
            if isinstance(item_id, str):
                found.add(item_id)
    return found


def stored(connection: Connection, event_id: str) -> bool:
    table = schema.feedback_events
    return (
        connection.execute(select(table.c.id).where(table.c.event_id == event_id)).first()
        is not None
    )


def accept(
    connection: Connection, document: Mapping[str, Any], *, source: FeedbackSource, now: datetime
) -> FeedbackEvent | Rejected | None:
    """Store a schema-valid event. Returns the stored event, why it was refused, or
    ``None`` when an event with this ID is already stored."""
    event_id = str(document["event_id"])
    if stored(connection, event_id):
        return None
    briefing = _briefing(connection, str(document["briefing_id"]))
    if briefing is None or briefing.id is None:
        return Rejected(UNKNOWN_BRIEFING)
    item_id = document.get("item_id")
    if item_id is not None and item_id not in _item_ids(briefing):
        return Rejected(UNKNOWN_ITEM)
    note = document.get("note")
    return repositories.add(
        connection,
        FeedbackEvent(
            event_id=event_id,
            briefing_id=briefing.id,
            briefing_ref=str(document["briefing_id"]),
            item_id=item_id,
            kind=FeedbackKind(document["kind"]),
            note=None if note is None else str(note),
            recorded_at=datetime.fromisoformat(str(document["recorded_at"]).replace("Z", "+00:00")),
            source=source,
            ingested_at=now,
        ),
    )


def _names(directory: Path) -> list[str]:
    """The names in the directory that could be event files, in order. A name beginning
    with a dot is a consumer's file still being written and is left alone."""
    with os.scandir(directory) as entries:
        return sorted(
            entry.name
            for entry in entries
            if entry.name.endswith(SUFFIX) and not entry.name.startswith(".")
        )


def ingest(
    engine: Engine,
    directory: Path,
    *,
    day: str,
    application_version: str,
    configuration_hash: str,
    on_rejected: Callable[[str, str], None] | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> JobOutcome:
    """Read the feedback directory and store its new events, as a recorded job.

    The job has one record per day and runs every time it is asked: an event already
    stored is not stored again, so a repeat adds nothing. ``on_rejected`` is told each
    rejected file's name and reason.
    """

    def work(connection: Connection, _job_run_id: int) -> Mapping[str, int]:
        counts = {"files": 0, "stored": 0, "already_stored": 0, "rejected": 0}
        if not directory.is_dir():
            return {**counts, "directory_missing": 1}
        names = _names(directory)
        if len(names) > MAX_FILES:
            counts["over_limit"] = len(names) - MAX_FILES
        for name in names[:MAX_FILES]:
            counts["files"] += 1
            if stored(connection, name.removesuffix(SUFFIX)):
                # Known from the database, by its name alone. The file is not opened.
                counts["already_stored"] += 1
                continue
            outcome = _one(connection, directory / name, clock())
            if outcome is None:
                counts["already_stored"] += 1
            elif isinstance(outcome, Rejected):
                counts["rejected"] += 1
                key = f"rejected_{outcome.reason}"
                counts[key] = counts.get(key, 0) + 1
                if on_rejected is not None:
                    on_rejected(name, outcome.reason)
            else:
                counts["stored"] += 1
        return counts

    return run_job(
        engine,
        job="feedback",
        idempotency_key=f"feedback:{day}",
        application_version=application_version,
        configuration_hash=configuration_hash,
        work=work,
        run_again=True,
        clock=clock,
    )


def _one(connection: Connection, path: Path, now: datetime) -> FeedbackEvent | Rejected | None:
    data = read(path)
    if isinstance(data, Rejected):
        return data
    document = parse(data)
    if isinstance(document, Rejected):
        return document
    if path.name != f"{document['event_id']}{SUFFIX}":
        # The name is how an ingested file is recognised without opening it, so it must
        # be the event's own.
        return Rejected(NAME_MISMATCH)
    try:
        # Its own savepoint: an event the database or the record refuses is rejected
        # alone, and the events stored before it in this run are kept.
        with connection.begin_nested():
            return accept(connection, document, source=FeedbackSource.FILE, now=now)
    except (SQLAlchemyError, ValueError):
        return Rejected(NOT_STORABLE)
