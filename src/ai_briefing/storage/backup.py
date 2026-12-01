"""Consistent snapshots of the database, and proof that one can be restored (ADR-002,
ADR-008).

A snapshot is made with SQLite's online backup, which copies a consistent view of the
database while it is in WAL mode and while readers are connected. The caller holds the
job lock, so no job is writing. The copy goes to a temporary name in the destination
directory and is renamed into place only after it has been checked, so the directory
never holds a snapshot that is partial or does not open.

A snapshot is one ordinary file: it is switched out of WAL mode before it is closed, so
there is no ``-wal`` or ``-shm`` file to copy with it, and it can be read from a
read-only directory.

A snapshot holds everything the database holds, including stored article text and model
requests that are still inside their retention. It is private data and follows the same
retention (ADR-010). ``docs/operations/backup-and-restore.md`` says how to protect it.

Restoring is deliberately not a command: nothing here ever writes to the live database.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

PREFIX = "ai_briefing-"
SUFFIX = ".sqlite3"
# Only files with exactly this shape were written by this command, and only they are
# ever removed by it.
SNAPSHOT_NAME = re.compile(r"ai_briefing-\d{8}T\d{6}Z\.sqlite3")
_CHUNK = 1 << 20


class BackupError(RuntimeError):
    """The snapshot was not made, or a snapshot is not usable."""


@dataclass(frozen=True)
class Snapshot:
    path: Path
    size: int
    sha256: str
    revision: str | None


def snapshot_name(now: datetime) -> str:
    return f"{PREFIX}{now.astimezone(UTC):%Y%m%dT%H%M%SZ}{SUFFIX}"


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


def snapshot(
    database: Path, directory: Path, now: datetime, expected_revision: str | None
) -> Snapshot:
    """Write a checked snapshot of ``database`` into ``directory`` and return it.

    The caller holds the job lock. If anything fails, no file is left behind and
    :class:`BackupError` is raised.
    """
    if not database.is_file():
        raise BackupError(f"{database} does not exist")
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise BackupError(f"{directory} cannot be created: {type(error).__name__}") from error
    if directory.resolve() == database.resolve().parent:
        raise BackupError("the snapshot directory must not be the database's own directory")
    target = directory / snapshot_name(now)
    temporary = directory / f".{target.name}.{os.getpid()}.tmp"
    try:
        with _read_only(database) as source, closing(sqlite3.connect(temporary)) as copy:
            source.backup(copy)
            # One file, readable anywhere: no write-ahead log to carry with it.
            copy.execute("PRAGMA journal_mode = DELETE")
            copy.commit()
        with open(temporary, "r+b") as handle:
            os.fsync(handle.fileno())
        verify(temporary, expected_revision)
        os.replace(temporary, target)
    except (sqlite3.Error, OSError) as error:
        raise BackupError(f"the snapshot was not made: {type(error).__name__}") from error
    finally:
        for leftover in (temporary, Path(f"{temporary}-journal"), Path(f"{temporary}-wal")):
            leftover.unlink(missing_ok=True)
    return verify(target, expected_revision)


def prune(directory: Path, keep: int) -> list[Path]:
    """Remove all but the newest ``keep`` snapshots this command wrote, and return the
    ones removed. Any other file in the directory is left alone."""
    if keep < 1:
        raise BackupError("at least one snapshot is kept")
    ours = sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and SNAPSHOT_NAME.fullmatch(path.name)
    )
    removed = ours[:-keep]
    for path in removed:
        path.unlink()
    return removed
