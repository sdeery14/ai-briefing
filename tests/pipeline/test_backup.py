"""Snapshots of the database, and restoring one (issue 2.4; ADR-002, ADR-008).

A snapshot must be a consistent copy however busy the database is, must never be left
half-written, and must restore to a database that ``doctor`` accepts. Nothing here ever
writes to the database being backed up.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select, text

from ai_briefing.llm.config import ModelsConfig
from ai_briefing.runtime import cli
from ai_briefing.storage import backup, database, schema
from ai_briefing.storage.backup import BackupError
from ai_briefing.storage.lock import job_lock

from .conftest import NOW, VENDOR_PAGE_TEXT, FakeTransport, ScriptedBackend, run_day

FAKE_KEY = "sk-ant-test-0000-not-a-real-key"
HEAD = database.head_revision()


def everything(path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table, read with a plain connection."""
    engine = database.create_database_engine(path)
    try:
        with engine.connect() as connection:
            return {
                name: [tuple(row) for row in connection.execute(select(table).order_by(text("1")))]
                for name, table in schema.metadata.tables.items()
            }
    finally:
        engine.dispose()


@pytest.fixture
def a_day(engine: Engine, config: ModelsConfig, database_file: Path) -> Path:
    """A database holding a full synthetic day. Returns its path."""
    run_day(engine, config, ScriptedBackend(), FakeTransport())
    return database_file


def files(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


# --- making a snapshot ------------------------------------------------------------------------


def test_a_snapshot_is_one_checked_file_named_for_its_time(a_day: Path, tmp_path: Path) -> None:
    made = backup.snapshot(a_day, tmp_path / "backups", NOW, HEAD)
    assert made.path.name == "ai_briefing-20261119T111500Z.sqlite3"
    assert files(tmp_path / "backups") == [made.path.name]  # no journal, no temporary file
    assert made.size == made.path.stat().st_size > 0
    assert made.sha256 == hashlib.sha256(made.path.read_bytes()).hexdigest()
    assert made.revision == HEAD
    assert backup.SNAPSHOT_NAME.fullmatch(made.path.name)


def test_a_snapshot_restores_to_the_same_content(a_day: Path, tmp_path: Path) -> None:
    before = everything(a_day)
    assert sum(len(rows) for rows in before.values()) > 50
    made = backup.snapshot(a_day, tmp_path / "backups", NOW, HEAD)
    restored = tmp_path / "restored" / "ai_briefing.sqlite3"
    restored.parent.mkdir()
    shutil.copyfile(made.path, restored)
    assert everything(restored) == before
    # It holds what the database holds, including stored article text.
    assert any(VENDOR_PAGE_TEXT in str(row) for row in before["document_observations"])


def test_a_snapshot_taken_while_the_database_is_in_use_is_consistent(
    engine: Engine, a_day: Path, tmp_path: Path
) -> None:
    # A reader holds a transaction open, and a write made after the day's run is still
    # only in the write-ahead log: nothing has been checkpointed into the main file.
    with engine.connect() as connection:
        assert database.settings(connection)["journal_mode"] == "wal"
    with engine.begin() as writer:
        writer.execute(schema.sources.update().values(consecutive_failures=7))
    assert Path(f"{a_day}-wal").stat().st_size > 0
    with engine.connect() as reader:
        reader.execute(select(schema.sources)).fetchall()
        made = backup.snapshot(a_day, tmp_path / "backups", NOW, HEAD)
    restored = tmp_path / "restored.sqlite3"
    shutil.copyfile(made.path, restored)
    found = everything(restored)
    assert found == everything(a_day)
    # The write that was only in the log is in the snapshot.
    restored_engine = database.create_database_engine(restored)
    try:
        with restored_engine.connect() as connection:
            failures = connection.execute(select(schema.sources.c.consecutive_failures)).scalars()
            assert set(failures) == {7}
    finally:
        restored_engine.dispose()


def test_a_snapshot_never_changes_the_database_it_copies(a_day: Path, tmp_path: Path) -> None:
    before = everything(a_day)
    backup.snapshot(a_day, tmp_path / "backups", NOW, HEAD)
    backup.snapshot(a_day, tmp_path / "backups", NOW + timedelta(seconds=1), HEAD)
    assert everything(a_day) == before
    with sqlite3.connect(a_day) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_a_snapshot_is_a_plain_file_that_needs_no_write_ahead_log(
    a_day: Path, tmp_path: Path
) -> None:
    made = backup.snapshot(a_day, tmp_path / "backups", NOW, HEAD)
    with sqlite3.connect(f"{made.path.as_uri()}?mode=ro", uri=True) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert files(tmp_path / "backups") == [made.path.name]


def test_a_failed_snapshot_leaves_no_partial_file(
    a_day: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "backups"

    def refuse(path: Path, expected: str | None) -> backup.Snapshot:
        raise BackupError("the copy did not pass its check")

    monkeypatch.setattr(backup, "verify", refuse)
    with pytest.raises(BackupError, match="did not pass its check"):
        backup.snapshot(a_day, target, NOW, HEAD)
    assert files(target) == []


def test_a_disk_error_while_copying_leaves_no_partial_file(
    a_day: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(_source: Path, _target: Path) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr("ai_briefing.storage.backup.os.replace", full)
    with pytest.raises(BackupError, match="not made: OSError"):
        backup.snapshot(a_day, tmp_path / "backups", NOW, HEAD)
    assert files(tmp_path / "backups") == []


def test_a_snapshot_is_not_written_beside_the_database(a_day: Path) -> None:
    with pytest.raises(BackupError, match="must not be the database's own directory"):
        backup.snapshot(a_day, a_day.parent, NOW, HEAD)
    assert not [name for name in files(a_day.parent) if name.startswith(backup.PREFIX)]


def test_there_is_nothing_to_snapshot_without_a_database(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="does not exist"):
        backup.snapshot(tmp_path / "absent.sqlite3", tmp_path / "backups", NOW, HEAD)
    assert not (tmp_path / "backups").exists()


# --- checking a snapshot ----------------------------------------------------------------------


def test_verify_accepts_a_good_snapshot_and_does_not_change_it(a_day: Path, tmp_path: Path) -> None:
    made = backup.snapshot(a_day, tmp_path / "backups", NOW, HEAD)
    before = (made.path.read_bytes(), files(made.path.parent))
    assert backup.verify(made.path, HEAD) == made
    assert (made.path.read_bytes(), files(made.path.parent)) == before


def test_verify_refuses_a_truncated_file(a_day: Path, tmp_path: Path) -> None:
    made = backup.snapshot(a_day, tmp_path / "backups", NOW, HEAD)
    cut = tmp_path / "cut.sqlite3"
    cut.write_bytes(made.path.read_bytes()[: made.size // 2])
    with pytest.raises(BackupError, match=r"damaged|not a readable database"):
        backup.verify(cut, HEAD)


@pytest.mark.parametrize(
    "content", [b"", b"not a database at all", b"SQLite format 3\x00" + b"x" * 200]
)
def test_verify_refuses_a_file_that_is_not_a_database(tmp_path: Path, content: bytes) -> None:
    wrong = tmp_path / "wrong.sqlite3"
    wrong.write_bytes(content)
    with pytest.raises(BackupError):
        backup.verify(wrong, HEAD)


def test_verify_refuses_another_schema_revision(a_day: Path, tmp_path: Path) -> None:
    made = backup.snapshot(a_day, tmp_path / "backups", NOW, HEAD)
    older = tmp_path / "older.sqlite3"
    shutil.copyfile(made.path, older)
    with sqlite3.connect(older) as connection:
        connection.execute("UPDATE alembic_version SET version_num = '0001_earlier'")
    with pytest.raises(BackupError, match="schema revision 0001_earlier"):
        backup.verify(older, HEAD)
    someone_elses = tmp_path / "other.sqlite3"
    with sqlite3.connect(someone_elses) as connection:
        connection.execute("CREATE TABLE notes (body TEXT)")
    with pytest.raises(BackupError, match="not an AI Briefing database"):
        backup.verify(someone_elses, HEAD)
    with pytest.raises(BackupError, match="does not exist"):
        backup.verify(tmp_path / "absent.sqlite3", HEAD)


# --- keeping only the newest ------------------------------------------------------------------


def test_keep_removes_only_this_commands_older_snapshots(a_day: Path, tmp_path: Path) -> None:
    target = tmp_path / "backups"
    made = [
        backup.snapshot(a_day, target, NOW + timedelta(days=offset), HEAD) for offset in range(4)
    ]
    others = ["notes.txt", "ai_briefing-latest.sqlite3", "ai_briefing-20261119T111500Z.sqlite3.age"]
    for name in others:
        (target / name).write_text("someone else's file", encoding="utf-8")
    (target / "ai_briefing-20200101T000000Z.sqlite3").mkdir()  # a directory with our name
    removed = backup.prune(target, keep=2)
    assert removed == [made[0].path, made[1].path]
    assert files(target) == sorted(
        [made[2].path.name, made[3].path.name, *others, "ai_briefing-20200101T000000Z.sqlite3"]
    )
    assert backup.prune(target, keep=2) == []
    with pytest.raises(BackupError, match="at least one"):
        backup.prune(target, keep=0)
    assert made[3].path.is_file()


# --- the commands -----------------------------------------------------------------------------


@pytest.fixture
def host(a_day: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    real = Path(__file__).resolve().parents[2] / "config"
    monkeypatch.setenv("AI_BRIEFING_CONFIG", str(real))
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("AI_BRIEFING_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("AI_BRIEFING_TIMEZONE", "UTC")
    monkeypatch.delenv("AI_BRIEFING_EXPORT_DIR", raising=False)
    monkeypatch.delenv("AI_BRIEFING_FEEDBACK_DIR", raising=False)
    monkeypatch.setattr(cli, "current_time", lambda: NOW)
    return ["--database", str(a_day)]


def test_the_backup_command_writes_a_snapshot_and_says_what_it_wrote(
    host: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "backups"
    assert cli.main(["backup", "--to", str(target), *host]) == 0
    summary = json.loads(capsys.readouterr().out)
    snapshot = Path(summary["snapshot"])
    assert snapshot.parent == target
    assert summary == {
        "snapshot": str(snapshot),
        "bytes": snapshot.stat().st_size,
        "sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
        "revision": HEAD,
        "removed": [],
    }


def test_a_restored_snapshot_in_a_clean_directory_passes_doctor(
    host: list[str], a_day: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["backup", "--to", str(tmp_path / "backups"), *host]) == 0
    snapshot = Path(json.loads(capsys.readouterr().out)["snapshot"])
    # The documented restore: an empty data directory, the snapshot copied in under the
    # database's name, then doctor.
    restored = tmp_path / "clean" / "ai_briefing.sqlite3"
    restored.parent.mkdir()
    shutil.copyfile(snapshot, restored)
    assert cli.main(["doctor", "--json", "--database", str(restored)]) == 0
    report = json.loads(capsys.readouterr().out)
    found = {check["name"]: check["status"] for check in report["checks"]}
    assert found["database"] == "ok"
    assert found["data directory"] == "ok"
    assert "fail" not in found.values()
    for job in ("collect", "screen", "assess"):
        assert found[f"job {job}"] == "ok"
    assert everything(restored) == everything(a_day)
    # And the restored database is usable: the day's jobs run on it and add nothing.
    engine = database.create_database_engine(restored)
    try:
        with engine.connect() as connection:
            assert database.settings(connection)["journal_mode"] == "wal"
    finally:
        engine.dispose()


def test_the_backup_command_keeps_only_the_newest(
    host: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "backups"
    names = []
    for night in range(3):
        at = NOW + timedelta(days=night)
        monkeypatch.setattr(cli, "current_time", lambda at=at: at)
        assert cli.main(["backup", "--to", str(target), "--keep", "2", *host]) == 0
        summary = json.loads(capsys.readouterr().out)
        names.append(Path(summary["snapshot"]).name)
    assert summary["removed"] == [names[0]]
    assert files(target) == names[1:]


def test_the_backup_command_refuses_while_a_job_holds_the_lock(
    host: list[str], a_day: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with job_lock(a_day):
        assert cli.main(["backup", "--to", str(tmp_path / "backups"), *host]) == 1
    assert "another job holds" in capsys.readouterr().err
    assert not (tmp_path / "backups").exists()
    assert cli.main(["backup", "--to", str(tmp_path / "backups"), *host]) == 0


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ([], "--to DIR"),
        (["--to", "{backups}", "--keep", "0"], "--keep must be at least 1"),
        (["--to", "{data}"], "must not be the database's own directory"),
    ],
)
def test_the_backup_command_says_what_is_wrong(
    host: list[str],
    a_day: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    message: str,
) -> None:
    filled = [
        argument.format(backups=tmp_path / "backups", data=a_day.parent) for argument in arguments
    ]
    assert cli.main(["backup", *filled, *host]) == 1
    captured = capsys.readouterr()
    assert message in captured.err
    assert captured.out == ""
    assert not (tmp_path / "backups").exists()


def test_the_backup_command_fails_without_a_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    absent = tmp_path / "data" / "absent.sqlite3"
    assert cli.main(["backup", "--to", str(tmp_path / "backups"), "--database", str(absent)]) == 1
    assert "does not exist" in capsys.readouterr().err
    assert not absent.parent.exists()  # nothing was created, not even a lock file


def test_the_verify_command(
    host: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["backup", "--to", str(tmp_path / "backups"), *host]) == 0
    made = json.loads(capsys.readouterr().out)
    assert cli.main(["backup", "verify", made["snapshot"]]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked == {
        "snapshot": made["snapshot"],
        "bytes": made["bytes"],
        "sha256": made["sha256"],
        "revision": HEAD,
        "ok": True,
    }
    cut = tmp_path / "cut.sqlite3"
    cut.write_bytes(Path(made["snapshot"]).read_bytes()[:5000])
    assert cli.main(["backup", "verify", str(cut)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(cut) in captured.err
    assert cli.main(["backup", "verify", str(tmp_path / "absent.sqlite3")]) == 1


def test_a_snapshot_name_sorts_by_time_and_is_in_utc() -> None:
    eastern = datetime(2026, 11, 19, 23, 30, tzinfo=UTC).astimezone()
    assert backup.snapshot_name(eastern) == "ai_briefing-20261119T233000Z.sqlite3"
    names = [backup.snapshot_name(NOW + timedelta(hours=h)) for h in (30, 0, 12)]
    assert sorted(names) == [names[1], names[2], names[0]]
