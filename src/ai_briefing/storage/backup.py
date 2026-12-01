"""Consistent snapshots of the database, and proof that one can be restored (ADR-002,
ADR-008).

A snapshot is made with SQLite's online backup, which copies a consistent view of the
database while it is in WAL mode and while readers are connected. The caller holds the
job lock, so no job is writing. The copy goes to a temporary name in the destination
directory and is renamed into place only after it has been checked, so the directory
never holds a snapshot that is partial or does not open.

**A snapshot follows the same retention as the database (ADR-010).** A copy made today
and kept for two weeks would otherwise hold article text for two weeks after the
database had purged it. So a snapshot has a stated lifetime, and it is written without
any article text or model request whose retention ends inside that lifetime: the
retention purge is applied to the copy as it will stand on its last day. The copy is
then rebuilt, so the removed text is not left in unused pages of the file.

The day a snapshot expires is fixed when it is made and is part of its file name. A
snapshot is removed once that day has come, whatever lifetime a later run is given: a
longer setting never extends a snapshot that was written for a shorter one. Whoever
copies a snapshot elsewhere must delete that copy by the date in its name.

A snapshot is one ordinary file: it is switched out of WAL mode before it is closed, so
there is no ``-wal`` or ``-shm`` file to copy with it, and it can be read from a
read-only directory. What it does hold is still private data;
``docs/operations/backup-and-restore.md`` says how to protect it.

Restoring is deliberately not a command: nothing here ever writes to the live database.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from ai_briefing.domain.records import Source
from ai_briefing.storage import database as storage
from ai_briefing.storage.retention import purge_now

PREFIX = "ai_briefing-"
SUFFIX = ".sqlite3"
STAMP = "%Y%m%dT%H%M%SZ"
# Only files with exactly this shape were written by this command, and only they are
# ever removed by it. The name says when the snapshot was taken and when it expires.
SNAPSHOT_NAME = re.compile(r"ai_briefing-(\d{8}T\d{6}Z)-until-(\d{8}T\d{6}Z)\.sqlite3")
# The working files of a snapshot being made: the raw copy, the rebuilt file, and
# SQLite's own companions to either. The raw copy holds text the finished snapshot will
# not, so one left behind by a run that was killed must not stay.
WORKING_NAME = re.compile(
    r"\.ai_briefing-\d{8}T\d{6}Z-until-\d{8}T\d{6}Z\.sqlite3\.\d+(\.copy)?\.tmp"
    r"(-journal|-wal|-shm)?"
)
# Expired snapshots are removed by the next run, which is at most about a day later.
# Text that would expire in that gap is left out as well.
GRACE = timedelta(days=1)
_CHUNK = 1 << 20


class BackupError(RuntimeError):
    """The snapshot was not made, or a snapshot is not usable."""


@dataclass(frozen=True)
class Snapshot:
    path: Path
    size: int
    sha256: str
    revision: str | None
    # What was left out because its retention ends within the snapshot's lifetime.
    withheld: Mapping[str, int] = field(default_factory=dict, compare=False)


def snapshot_name(now: datetime, keep_for: timedelta) -> str:
    taken, expires = now.astimezone(UTC), (now + keep_for).astimezone(UTC)
    return f"{PREFIX}{taken.strftime(STAMP)}-until-{expires.strftime(STAMP)}{SUFFIX}"


def expires_at(name: str) -> datetime | None:
    """When a snapshot expires, from its name; ``None`` if the name is not one of ours."""
    match = SNAPSHOT_NAME.fullmatch(name)
    if match is None:
        return None
    try:
        datetime.strptime(match.group(1), STAMP)
        return datetime.strptime(match.group(2), STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None


@contextmanager
def _read_only(path: Path) -> Iterator[sqlite3.Connection]:
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as error:
        raise BackupError(f"{path} cannot be opened: {type(error).__name__}") from error
    with closing(connection):
        yield connection


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def verify(path: Path, expected_revision: str | None) -> Snapshot:
    """Check that a snapshot is a whole database at the expected schema revision.

    Opens the file read-only and never changes it. Raises :class:`BackupError` if it is
    missing, damaged, not a database, or at another revision.
    """
    if not path.is_file():
        raise BackupError(f"{path} does not exist")
    try:
        with _read_only(path) as connection:
            problems = [row[0] for row in connection.execute("PRAGMA integrity_check")]
            if problems != ["ok"]:
                raise BackupError(f"{path} is damaged: {len(problems)} problem(s) found")
            try:
                rows = connection.execute("SELECT version_num FROM alembic_version").fetchall()
            except sqlite3.Error as error:
                raise BackupError(f"{path} is not an AI Briefing database") from error
    except sqlite3.Error as error:
        # A truncated or foreign file fails here, on the first read.
        raise BackupError(f"{path} is not a readable database: {type(error).__name__}") from error
    revision = rows[0][0] if len(rows) == 1 else None
    if revision != expected_revision:
        raise BackupError(
            f"{path} is at schema revision {revision or 'none'}, "
            f"and this version expects {expected_revision or 'none'}"
        )
    return Snapshot(path=path, size=path.stat().st_size, sha256=_digest(path), revision=revision)


def _withhold(
    copy: Path, rebuilt: Path, catalogue: Sequence[Source], last_day: datetime
) -> dict[str, int]:
    """Apply the retention purge to the copy as it will stand on its last day, then
    write it out again as ``rebuilt``, so nothing removed survives in unused pages."""
    engine = storage.create_database_engine(copy)
    try:
        with engine.begin() as connection:
            counts = purge_now(connection, catalogue, last_day)
    finally:
        engine.dispose()
    with closing(sqlite3.connect(copy, isolation_level=None)) as connection:
        # One file, readable anywhere: no write-ahead log to carry with it.
        connection.execute("PRAGMA journal_mode = DELETE")
        # Written straight to its place beside the copy: no temporary directory is used.
        connection.execute("VACUUM INTO ?", (str(rebuilt),))
    return {
        "bodies_withheld": counts["bodies_purged"],
        "requests_withheld": counts["requests_purged"],
    }


def snapshot(
    database: Path,
    directory: Path,
    catalogue: Sequence[Source],
    *,
    now: datetime,
    keep_for: timedelta,
    expected_revision: str | None,
) -> Snapshot:
    """Write a checked snapshot of ``database`` into ``directory`` and return it.

    ``keep_for`` is how long the snapshot may exist, here or anywhere it is copied; its
    expiry goes into its name. Text whose retention ends before then, or within the day
    it can take for an expired snapshot to be removed, is left out. The caller holds the
    job lock. If anything fails, no file is left behind and :class:`BackupError` is
    raised.
    """
    if keep_for < timedelta(days=1):
        raise BackupError("a snapshot is kept for at least one day")
    if not database.is_file():
        raise BackupError(f"{database} does not exist")
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise BackupError(f"{directory} cannot be created: {type(error).__name__}") from error
    if directory.resolve() == database.resolve().parent:
        raise BackupError("the snapshot directory must not be the database's own directory")
    target = directory / snapshot_name(now, keep_for)
    copied = directory / f".{target.name}.{os.getpid()}.copy.tmp"
    temporary = directory / f".{target.name}.{os.getpid()}.tmp"
    try:
        with _read_only(database) as source, closing(sqlite3.connect(copied)) as copy:
            source.backup(copy)
        withheld = _withhold(copied, temporary, catalogue, now + keep_for + GRACE)
        with open(temporary, "r+b") as handle:
            os.fsync(handle.fileno())
        verify(temporary, expected_revision)
        os.replace(temporary, target)
    except (sqlite3.Error, SQLAlchemyError, OSError) as error:
        raise BackupError(f"the snapshot was not made: {type(error).__name__}") from error
    finally:
        for working in (copied, temporary):
            for suffix in ("", "-journal", "-wal", "-shm"):
                Path(f"{working}{suffix}").unlink(missing_ok=True)
    checked = verify(target, expected_revision)
    return Snapshot(checked.path, checked.size, checked.sha256, checked.revision, withheld)


def prune(directory: Path, now: datetime) -> list[Path]:
    """Remove the snapshots this command wrote whose own expiry has come, and return the
    ones removed. Each snapshot is judged by the expiry in its name, never by the
    lifetime of the run doing the removing. Any other file is left alone."""
    removed: list[Path] = []
    if not directory.is_dir():
        return removed
    for path in sorted(directory.iterdir()):
        expires = expires_at(path.name)
        if expires is not None and path.is_file() and now >= expires:
            path.unlink()
            removed.append(path)
    return removed


def clear_abandoned(directory: Path) -> list[Path]:
    """Remove working files left by a snapshot that was interrupted, and return them.

    A run that is killed cannot tidy up after itself, and its raw copy holds text that
    was still to be left out. The caller holds the job lock, so no snapshot of this
    database is being made now and every working file found is abandoned. Use one
    snapshot directory per database.
    """
    removed: list[Path] = []
    if not directory.is_dir():
        return removed
    for path in sorted(directory.iterdir()):
        if WORKING_NAME.fullmatch(path.name) and path.is_file():
            path.unlink()
            removed.append(path)
    return removed
