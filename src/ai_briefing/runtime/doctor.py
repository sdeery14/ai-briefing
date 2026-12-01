"""``ai-briefing doctor``: is the system in a state to run? (RFC §3.5)

Each check reports ``ok``, ``warn`` or ``fail`` with one line of detail. Nothing here
changes anything, makes a network request or a model call, or prints a secret or any
source or model text.

The host checks say whether a machine is fit to run the daily jobs (ADR-008): the
directories it writes and reads, the time zone, and that an API key can be found. The
export check applies the consumer's own rule (RFC §8.3) to the current export file.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Engine, select

from ai_briefing.briefings import acceptance
from ai_briefing.briefings.export import LATEST
from ai_briefing.domain.records import Source
from ai_briefing.llm.budget import current_spend
from ai_briefing.llm.config import Budget
from ai_briefing.llm.credentials import MissingApiKey, load_api_key
from ai_briefing.storage import database, schema

OK, WARN, FAIL = "ok", "warn", "fail"
MIN_FREE_BYTES = 1_000_000_000
FAILURES_BEFORE_WARNING = 3
STALE_AFTER = timedelta(hours=36)
TIMEZONE_ENV = "AI_BRIEFING_TIMEZONE"
FEEDBACK_ENV = "AI_BRIEFING_FEEDBACK_DIR"

Access = Callable[[Path, int], bool]


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str


def check_database(path: Path) -> tuple[Check, bool]:
    """Whether the database exists and is at the current schema."""
    if not path.is_file():
        return Check(
            "database", FAIL, f"{path} does not exist; run `ai-briefing db upgrade`"
        ), False
    engine = database.create_database_engine(path)
    try:
        current, head = database.current_revision(engine), database.head_revision()
    except Exception as error:
        return Check("database", FAIL, f"cannot be read: {type(error).__name__}"), False
    finally:
        engine.dispose()
    if current != head:
        detail = f"at {current or 'no revision'}, expected {head}; run `ai-briefing db upgrade`"
        return Check("database", FAIL, detail), False
    return Check("database", OK, f"{path} at {head}"), True


def check_disk(path: Path, free: Callable[[Path], int] | None = None) -> Check:
    folder = path.parent if path.parent.exists() else Path.cwd()
    available = free(folder) if free else shutil.disk_usage(folder).free
    gigabytes = available / 1_000_000_000
    status = OK if available >= MIN_FREE_BYTES else WARN
    return Check("disk", status, f"{gigabytes:.1f} GB free at {folder}")


def _can(path: Path, mode: int, access: Access | None) -> bool:
    return access(path, mode) if access else os.access(path, mode)


def check_data_directory(database_file: Path, access: Access | None = None) -> Check:
    """The directory holding the database: the jobs write the database, its journal and
    the job lock there."""
    folder = database_file.parent
    if not folder.is_dir():
        return Check("data directory", FAIL, f"{folder} does not exist")
    if not _can(folder, os.W_OK | os.X_OK, access):
        return Check("data directory", FAIL, f"{folder} cannot be written")
    return Check("data directory", OK, f"{folder} can be written")


def check_export_directory(directory: Path, access: Access | None = None) -> Check:
    """Where the briefing is exported. It is created by the first export, so a directory
    that does not exist yet is fine if the one above it can be written."""
    name = "export directory"
    if directory.exists():
        if not directory.is_dir():
            return Check(name, FAIL, f"{directory} is not a directory")
        if not _can(directory, os.W_OK | os.X_OK, access):
            return Check(name, FAIL, f"{directory} cannot be written")
        return Check(name, OK, f"{directory} can be written")
    above = next((parent for parent in directory.parents if parent.exists()), None)
    if above is None or not above.is_dir() or not _can(above, os.W_OK | os.X_OK, access):
        return Check(name, FAIL, f"{directory} does not exist and cannot be created")
    return Check(name, OK, f"{directory} will be created by the first export")


def check_feedback_directory(
    environ: Mapping[str, str], access: Access | None = None
) -> Check | None:
    """The directory feedback is read from, when one is configured. This application
    only reads it (ADR-008)."""
    configured = environ.get(FEEDBACK_ENV, "").strip()
    if not configured:
        return None
    directory = Path(configured)
    name = "feedback directory"
    if not directory.is_dir():
        return Check(name, FAIL, f"{directory} does not exist")
    if not _can(directory, os.R_OK | os.X_OK, access):
        return Check(name, FAIL, f"{directory} cannot be read")
    return Check(name, OK, f"{directory} can be read")


def check_timezone(environ: Mapping[str, str]) -> Check:
    """The time zone the briefing's day is counted in."""
    configured = environ.get(TIMEZONE_ENV, "").strip()
    if not configured:
        return Check("time zone", WARN, f"{TIMEZONE_ENV} is not set; days are counted in UTC")
    try:
        ZoneInfo(configured)
    except (ZoneInfoNotFoundError, ValueError):
        return Check("time zone", FAIL, f"{TIMEZONE_ENV} names an unknown time zone")
    return Check("time zone", OK, configured)


def check_api_key(
    variable: str, environ: Mapping[str, str] | None = None, home: Path | None = None
) -> Check:
    """Whether a key can be found. Its value is never read into the result."""
    try:
        load_api_key(variable, environ=environ, home=home)
    except MissingApiKey:
        return Check("api key", FAIL, f"{variable} is not set, here or in the env file")
    return Check("api key", OK, f"{variable} is set")


_EXPORT_STATUS = {
    acceptance.ACCEPTED: OK,
    # Nothing to report today: the consumer leaves the section out, as intended.
    acceptance.EMPTY: OK,
    # Before the day's first run there is no export, or yesterday's: the consumer sends
    # its own content only. Normal early in the day, a problem at sending time.
    acceptance.MISSING: WARN,
    acceptance.STALE: WARN,
}


def check_export(directory: Path, now: datetime) -> Check:
    """What a consumer would do with the current export file right now (RFC §8.3)."""
    path = directory / LATEST
    try:
        # One byte past the limit is enough to know the file is too large, and no more
        # than that is held in memory whatever is on disk.
        with open(path, "rb") as handle:
            data: bytes | None = handle.read(acceptance.MAX_BYTES + 1)
    except FileNotFoundError:
        data = None
    except OSError as error:
        return Check("export", FAIL, f"{path} cannot be read: {type(error).__name__}")
    verdict = acceptance.accept(data, now)
    status = _EXPORT_STATUS.get(verdict.reason, FAIL)
    shown = "a consumer shows it" if verdict.render else "a consumer leaves the briefing out"
    return Check("export", status, f"{verdict.reason}: {verdict.detail}; {shown}")


def check_sources(engine: Engine, catalogue: Sequence[Source], now: datetime) -> list[Check]:
    table = schema.sources
    with engine.connect() as connection:
        rows = {row.id: row for row in connection.execute(select(table))}
    checks: list[Check] = []
    for source in catalogue:
        if not source.enabled:
            continue
        row = rows.get(source.id)
        name = f"source {source.id}"
        if row is None or row.last_success_at is None:
            failures = row.consecutive_failures if row is not None else 0
            status = WARN if failures else OK
            detail = f"never fetched; {failures} failure(s)" if failures else "not fetched yet"
            checks.append(Check(name, status, detail))
            continue
        age = now - row.last_success_at
        due = timedelta(minutes=source.polling_interval_minutes)
        failing = row.consecutive_failures >= FAILURES_BEFORE_WARNING
        stale = age > max(due * 3, STALE_AFTER)
        detail = (
            f"last fetched {row.last_success_at:%Y-%m-%d %H:%M} UTC; "
            f"{row.consecutive_failures} consecutive failure(s)"
        )
        checks.append(Check(name, WARN if failing or stale else OK, detail))
    return checks


def check_last_runs(engine: Engine) -> list[Check]:
    """The latest attempt of each job, and whether it succeeded."""
    runs = schema.job_runs
    with engine.connect() as connection:
        # By when the attempt started, not by row: a retry of an older day reuses its
        # row, so the newest row is not always the latest attempt.
        rows = (
            connection.execute(select(runs).order_by(runs.c.started_at.desc(), runs.c.id.desc()))
            .mappings()
            .all()
        )
    newest: dict[str, dict[str, Any]] = {}
    for row in rows:
        newest.setdefault(str(row["job"]), dict(row))
    if not newest:
        return [Check("jobs", OK, "no job has run yet")]
    checks = []
    for job in sorted(newest):
        latest = newest[job]
        state = latest["status"]
        status = OK if state == "succeeded" else FAIL if state == "failed" else WARN
        when = latest["ended_at"] or latest["started_at"]
        detail = f"{state} at {when:%Y-%m-%d %H:%M} UTC"
        if state == "failed" and latest["error"]:
            # Only the kind of error: the message can quote a source or a model.
            detail += f" ({str(latest['error']).split(':', 1)[0]})"
        checks.append(Check(f"job {job}", status, detail))
    return checks


def check_budget(engine: Engine, budget: Budget, now: datetime) -> Check:
    spend = current_spend(engine, budget, now)
    detail = (
        f"{spend.month_to_date:.4f} of {spend.monthly_limit:.2f} {budget.currency} this month; "
        f"{spend.today:.4f} of {spend.daily_allowance:.4f} today"
    )
    if spend.left_this_month <= 0:
        return Check("budget", FAIL, detail + "; the monthly cap is reached")
    if spend.left_today <= 0:
        return Check("budget", WARN, detail + "; today's allowance is used")
    return Check("budget", OK, detail)


def worst(checks: Sequence[Check]) -> str:
    statuses = {check.status for check in checks}
    return FAIL if FAIL in statuses else WARN if WARN in statuses else OK


def render(checks: Sequence[Check]) -> str:
    width = max(len(check.name) for check in checks)
    lines = [f"{check.status:<4}  {check.name.ljust(width)}  {check.detail}" for check in checks]
    return "\n".join(lines) + "\n"


def render_json(checks: Sequence[Check]) -> str:
    """The same results for a program to read."""
    report = {
        "status": worst(checks),
        "checks": [
            {"name": check.name, "status": check.status, "detail": check.detail} for check in checks
        ],
    }
    return json.dumps(report, sort_keys=True) + "\n"
