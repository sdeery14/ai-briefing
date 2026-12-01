"""Snapshots of the database, and restoring one (issue 2.4; ADR-002, ADR-008, ADR-010).

A snapshot must be a consistent copy however busy the database is, must never be left
half-written, must restore to a database that ``doctor`` accepts, and must not hold
article text past its retention for as long as the snapshot itself is kept. Nothing here
ever writes to the database being backed up.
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

from ai_briefing.domain.records import Source
from ai_briefing.llm.config import ModelsConfig
from ai_briefing.runtime import cli
from ai_briefing.storage import backup, database, schema
from ai_briefing.storage.backup import BackupError, Snapshot
from ai_briefing.storage.lock import job_lock

from .conftest import (
    CATALOGUE,
    NOW,
    VENDOR_PAGE_TEXT,
    FakeTransport,
    ScriptedBackend,
    catalogue_yaml,
    run_day,
)

FAKE_KEY = "sk-ant-test-0000-not-a-real-key"
HEAD = database.head_revision()
DAYS = timedelta(days=1)
FORTNIGHT = 14 * DAYS
SECRET_TEXT = VENDOR_PAGE_TEXT.encode()


def snap(
    source: Path,
    directory: Path,
    *,
    now: datetime = NOW,
    keep_for: timedelta = FORTNIGHT,
    catalogue: tuple[Source, ...] = CATALOGUE,
) -> Snapshot:
    return backup.snapshot(
        source, directory, catalogue, now=now, keep_for=keep_for, expected_revision=HEAD
    )


def everything(path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table."""
    engine = database.create_database_engine(path)
    try:
        with engine.connect() as connection:
            return {
                name: [tuple(row) for row in connection.execute(select(table).order_by(text("1")))]
                for name, table in schema.metadata.tables.items()
            }
    finally:
        engine.dispose()


def restore(snapshot: Path, directory: Path) -> Path:
    """The documented restore: the snapshot copied into an empty directory under the
    database's name."""
    directory.mkdir(parents=True)
    restored = directory / "ai_briefing.sqlite3"
    shutil.copyfile(snapshot, restored)
    return restored


@pytest.fixture
def a_day(engine: Engine, config: ModelsConfig, database_file: Path) -> Path:
    """A database holding a full synthetic day. Returns its path."""
    run_day(engine, config, ScriptedBackend(), FakeTransport())
    return database_file


def files(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


# --- making a snapshot ------------------------------------------------------------------------


def test_a_snapshot_is_one_checked_file_named_for_its_time(a_day: Path, tmp_path: Path) -> None:
    made = snap(a_day, tmp_path / "backups")
    assert made.path.name == "ai_briefing-20261119T111500Z-until-20261203T111500Z.sqlite3"
    assert files(tmp_path / "backups") == [made.path.name]  # no journal, no temporary file
    assert made.size == made.path.stat().st_size > 0
    assert made.sha256 == hashlib.sha256(made.path.read_bytes()).hexdigest()
    assert made.revision == HEAD
    assert backup.expires_at(made.path.name) == NOW + FORTNIGHT


def test_a_snapshot_restores_to_the_same_content(a_day: Path, tmp_path: Path) -> None:
    before = everything(a_day)
    assert sum(len(rows) for rows in before.values()) > 50
    made = snap(a_day, tmp_path / "backups")
    # Nothing is near the end of its 90 days, so nothing was left out.
    assert made.withheld == {"bodies_withheld": 0, "requests_withheld": 0}
    restored = restore(made.path, tmp_path / "restored")
    assert everything(restored) == before
    assert SECRET_TEXT in made.path.read_bytes()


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
        made = snap(a_day, tmp_path / "backups")
    restored = restore(made.path, tmp_path / "restored")
    assert everything(restored) == everything(a_day)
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
    # Even one that leaves text out: the text is removed from the copy only.
    snap(a_day, tmp_path / "backups", now=NOW + 80 * DAYS)
    snap(a_day, tmp_path / "backups", now=NOW + 200 * DAYS)
    assert everything(a_day) == before
    with sqlite3.connect(a_day) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_a_snapshot_is_a_plain_file_that_needs_no_write_ahead_log(
    a_day: Path, tmp_path: Path
) -> None:
    made = snap(a_day, tmp_path / "backups")
    with sqlite3.connect(f"{made.path.as_uri()}?mode=ro", uri=True) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert files(tmp_path / "backups") == [made.path.name]


# --- a snapshot follows the same retention (ADR-010) ------------------------------------------


def held_text(path: Path) -> list[tuple[Any, ...]]:
    return [
        row
        for row in everything(path)["document_observations"]
        if any(isinstance(value, str) and VENDOR_PAGE_TEXT in value for value in row)
    ]


def test_text_that_would_expire_while_the_snapshot_is_kept_is_left_out(
    a_day: Path, tmp_path: Path
) -> None:
    # The vendor's text is kept 90 days. On day 80 it has 10 days left, and a snapshot
    # kept for 14 days would outlive it. So the snapshot is written without it.
    made = snap(a_day, tmp_path / "backups", now=NOW + 80 * DAYS)
    assert made.withheld["bodies_withheld"] == 1
    assert made.withheld["requests_withheld"] >= 1
    restored = restore(made.path, tmp_path / "restored")
    assert held_text(restored) == []
    # Not in a row, and not left behind in an unused page of the file either.
    assert SECRET_TEXT not in made.path.read_bytes()
    assert files(tmp_path / "backups") == [made.path.name]
    # The database itself still has it: its 90 days are not over.
    assert len(held_text(a_day)) == 1


def test_text_with_longer_left_than_the_snapshot_is_kept_in_it(a_day: Path, tmp_path: Path) -> None:
    # On day 70 the text has 20 days left: more than the snapshot's 14, and the day it
    # can take for an expired snapshot to be removed.
    made = snap(a_day, tmp_path / "backups", now=NOW + 70 * DAYS)
    assert made.withheld == {"bodies_withheld": 0, "requests_withheld": 0}
    assert len(held_text(restore(made.path, tmp_path / "restored"))) == 1
    # Kept for 30 days instead, the same snapshot would outlive the text.
    longer = snap(a_day, tmp_path / "longer", now=NOW + 70 * DAYS, keep_for=30 * DAYS)
    assert longer.withheld["bodies_withheld"] == 1
    assert SECRET_TEXT not in longer.path.read_bytes()


def test_what_is_left_out_is_only_the_text(a_day: Path, tmp_path: Path) -> None:
    made = snap(a_day, tmp_path / "backups", now=NOW + 80 * DAYS)
    live, restored = everything(a_day), everything(restore(made.path, tmp_path / "restored"))
    changed = {name for name in live if live[name] != restored[name]}
    assert changed == {"document_observations", "llm_calls"}
    # The same rows are there; hashes, evidence, assessments and briefings are untouched.
    for name in changed:
        assert [row[0] for row in live[name]] == [row[0] for row in restored[name]]
    for name in (
        "evidence_items",
        "editorial_assessments",
        "editorial_decisions",
        "source_documents",
    ):
        assert live[name] == restored[name]
        assert live[name]


def test_text_from_a_source_that_no_longer_permits_it_is_never_in_a_snapshot(
    a_day: Path, tmp_path: Path
) -> None:
    without_vendor = tuple(source for source in CATALOGUE if source.id != "vendor")
    made = snap(a_day, tmp_path / "backups", catalogue=without_vendor)
    assert made.withheld["bodies_withheld"] == 1
    assert SECRET_TEXT not in made.path.read_bytes()


def test_a_snapshot_must_be_kept_for_at_least_a_day(a_day: Path, tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="at least one day"):
        snap(a_day, tmp_path / "backups", keep_for=timedelta(hours=1))
    assert not (tmp_path / "backups").exists()


# --- failure leaves nothing behind ------------------------------------------------------------


def test_a_failed_check_leaves_no_partial_file(
    a_day: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: Path, expected: str | None) -> Snapshot:
        raise BackupError("the copy did not pass its check")

    monkeypatch.setattr(backup, "verify", refuse)
    with pytest.raises(BackupError, match="did not pass its check"):
        snap(a_day, tmp_path / "backups")
    assert files(tmp_path / "backups") == []


def test_a_disk_error_leaves_no_partial_file(
    a_day: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(_source: Path, _target: Path) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr("ai_briefing.storage.backup.os.replace", full)
    with pytest.raises(BackupError, match="not made: OSError"):
        snap(a_day, tmp_path / "backups")
    assert files(tmp_path / "backups") == []


def test_a_failure_while_leaving_text_out_leaves_no_partial_file(
    a_day: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> dict[str, int]:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(backup, "purge_now", broken)
    with pytest.raises(BackupError, match="not made: OperationalError"):
        snap(a_day, tmp_path / "backups")
    assert files(tmp_path / "backups") == []


def test_a_snapshot_is_not_written_beside_the_database(a_day: Path) -> None:
    with pytest.raises(BackupError, match="must not be the database's own directory"):
        snap(a_day, a_day.parent)
    assert not [name for name in files(a_day.parent) if name.startswith(backup.PREFIX)]


def test_there_is_nothing_to_snapshot_without_a_database(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="does not exist"):
        snap(tmp_path / "absent.sqlite3", tmp_path / "backups")
    assert not (tmp_path / "backups").exists()


# --- checking a snapshot ----------------------------------------------------------------------


def test_verify_accepts_a_good_snapshot_and_does_not_change_it(a_day: Path, tmp_path: Path) -> None:
    made = snap(a_day, tmp_path / "backups")
    before = (made.path.read_bytes(), files(made.path.parent))
    assert backup.verify(made.path, HEAD) == made
    assert (made.path.read_bytes(), files(made.path.parent)) == before


def test_verify_refuses_a_truncated_file(a_day: Path, tmp_path: Path) -> None:
    made = snap(a_day, tmp_path / "backups")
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
    made = snap(a_day, tmp_path / "backups")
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


# --- removing snapshots past their lifetime ---------------------------------------------------


def test_only_this_commands_snapshots_past_their_own_expiry_are_removed(
    a_day: Path, tmp_path: Path
) -> None:
    target = tmp_path / "backups"
    made = [snap(a_day, target, now=NOW + night * DAYS) for night in (0, 1, 10, 15)]
    ours_but_not = [
        "notes.txt",
        "ai_briefing-latest.sqlite3",
        "ai_briefing-20261119T111500Z.sqlite3",  # no expiry in its name
        "ai_briefing-20261119T111500Z-until-20261203T111500Z.sqlite3.age",
        "ai_briefing-20269999T000000Z-until-20200101T000000Z.sqlite3",  # not a time
    ]
    for name in ours_but_not:
        (target / name).write_text("someone else's file", encoding="utf-8")
    a_directory = "ai_briefing-20200101T000000Z-until-20200115T000000Z.sqlite3"
    (target / a_directory).mkdir()
    others = sorted([*ours_but_not, a_directory])
    # Kept for 14 days, they expire on nights 14, 15, 24 and 29.
    assert backup.prune(target, NOW + 13 * DAYS) == []
    assert backup.prune(target, NOW + 15 * DAYS) == [made[0].path, made[1].path]
    assert files(target) == sorted([made[2].path.name, made[3].path.name, *others])
    assert backup.prune(target, NOW + 15 * DAYS) == []
    assert backup.prune(target, NOW + 25 * DAYS) == [made[2].path]
    assert files(target) == sorted([made[3].path.name, *others])


def test_a_longer_lifetime_later_never_extends_an_earlier_snapshot(
    a_day: Path, tmp_path: Path
) -> None:
    # A snapshot written to be kept for one day left out only what expires within that
    # day. It must go after a day, however long later snapshots are kept.
    target = tmp_path / "backups"
    brief = snap(a_day, target, now=NOW + 86 * DAYS, keep_for=1 * DAYS)
    assert SECRET_TEXT in brief.path.read_bytes()  # 4 days left: more than it will exist
    assert backup.expires_at(brief.path.name) == NOW + 87 * DAYS
    longer = snap(a_day, target, now=NOW + 87 * DAYS)  # the default again
    assert backup.prune(target, NOW + 87 * DAYS) == [brief.path]
    assert files(target) == [longer.path.name]
    assert SECRET_TEXT not in longer.path.read_bytes()
    # And a shorter lifetime later does not cut short a snapshot made for a longer one.
    long_lived = snap(a_day, target / "other", now=NOW, keep_for=30 * DAYS)
    snap(a_day, target / "other", now=NOW + 20 * DAYS, keep_for=1 * DAYS)
    assert backup.prune(target / "other", NOW + 20 * DAYS) == []
    assert long_lived.path.is_file()


def test_a_snapshot_never_outlives_text_it_holds(a_day: Path, tmp_path: Path) -> None:
    """The two rules together: whatever night a snapshot is taken and however long it is
    kept, by the time the text's 90 days end, either the snapshot has been removed or it
    never held the text. The nightly run that removes it may come up to a day late."""
    text_expires = NOW + 90 * DAYS
    for keep_days in (1, 7, 14, 30):
        for night in (0, 60, 74, 75, 76, 77, 88, 89):
            target = tmp_path / f"backups-{keep_days}-{night}"
            made = snap(a_day, target, now=NOW + night * DAYS, keep_for=keep_days * DAYS)
            if SECRET_TEXT not in made.path.read_bytes():
                continue
            expires = backup.expires_at(made.path.name)
            assert expires is not None
            assert expires + backup.GRACE < text_expires, (keep_days, night)
            # The run a day after its expiry, still before the text's deadline, removes it.
            assert backup.prune(target, expires + backup.GRACE) == [made.path]


# --- the commands -----------------------------------------------------------------------------


@pytest.fixture
def host(a_day: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "sources.yaml").write_text(catalogue_yaml(), encoding="utf-8")
    real = Path(__file__).resolve().parents[2] / "config" / "models.yaml"
    (config_dir / "models.yaml").write_bytes(real.read_bytes())
    monkeypatch.setenv("AI_BRIEFING_CONFIG", str(config_dir))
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
        "keep_days": 14,
        "withheld": {"bodies_withheld": 0, "requests_withheld": 0},
        "removed": [],
        "abandoned_removed": 0,
    }


def test_expired_snapshots_are_removed_even_when_a_new_one_cannot_be_made(
    host: list[str],
    a_day: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "backups"
    expired = snap(a_day, target, now=NOW - 20 * DAYS)
    current = snap(a_day, target, now=NOW - 2 * DAYS)

    def full(*_args: Any, **_kwargs: Any) -> Snapshot:
        raise BackupError("the snapshot was not made: OSError")

    monkeypatch.setattr(backup, "snapshot", full)
    assert cli.main(["backup", "--to", str(target), *host]) == 1
    assert "was not made" in capsys.readouterr().err
    # The disk is full and no snapshot was written, and the expired one is gone all the
    # same. The one still inside its lifetime stays.
    assert files(target) == [current.path.name]
    assert not expired.path.exists()


def working_files(target: Path, pid: int = 4242) -> list[Path]:
    """What a backup killed part-way through leaves behind."""
    stem = f".ai_briefing-20261101T031500Z-until-20261115T031500Z.sqlite3.{pid}"
    names = [f"{stem}.copy.tmp", f"{stem}.copy.tmp-wal", f"{stem}.copy.tmp-shm", f"{stem}.tmp"]
    names.append(f"{stem}.tmp-journal")
    target.mkdir(parents=True, exist_ok=True)
    for name in names:
        (target / name).write_bytes(b"raw copy holding " + SECRET_TEXT)
    return [target / name for name in names]


def test_working_copies_abandoned_by_an_interrupted_backup_are_removed(
    host: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "backups"
    abandoned = working_files(target)
    not_ours = [".gitkeep", ".ai_briefing-notes.tmp", "ai_briefing-x.sqlite3.4242.copy.tmp"]
    for name in not_ours:
        (target / name).write_text("someone else's file", encoding="utf-8")
    assert cli.main(["backup", "--to", str(target), *host]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["abandoned_removed"] == len(abandoned) == 5
    assert not [path for path in abandoned if path.exists()]
    assert files(target) == sorted([Path(summary["snapshot"]).name, *not_ours])
    # Nothing in the directory holds the text the abandoned copy held past its time.
    assert summary["removed"] == []


def test_abandoned_working_copies_are_removed_even_when_a_new_snapshot_fails(
    host: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "backups"
    working_files(target)

    def full(*_args: Any, **_kwargs: Any) -> Snapshot:
        raise BackupError("the snapshot was not made: OSError")

    monkeypatch.setattr(backup, "snapshot", full)
    assert cli.main(["backup", "--to", str(target), *host]) == 1
    capsys.readouterr()
    assert files(target) == []


def test_a_snapshot_being_made_is_not_mistaken_for_an_abandoned_one(
    a_day: Path, tmp_path: Path
) -> None:
    # The finished snapshot's own name is never a working name, and clearing a directory
    # that does not exist, or holds only snapshots, removes nothing.
    assert backup.clear_abandoned(tmp_path / "absent") == []
    assert backup.prune(tmp_path / "absent", NOW) == []
    made = snap(a_day, tmp_path / "backups")
    assert backup.clear_abandoned(tmp_path / "backups") == []
    assert made.path.is_file()
    assert backup.WORKING_NAME.fullmatch(made.path.name) is None
    (tmp_path / "backups" / f".{made.path.name}.77.copy.tmp").mkdir()  # a directory
    assert backup.clear_abandoned(tmp_path / "backups") == []


def test_a_restored_snapshot_in_a_clean_directory_passes_doctor(
    host: list[str], a_day: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["backup", "--to", str(tmp_path / "backups"), *host]) == 0
    snapshot = Path(json.loads(capsys.readouterr().out)["snapshot"])
    restored = restore(snapshot, tmp_path / "clean")
    assert cli.main(["doctor", "--json", "--database", str(restored)]) == 0
    report = json.loads(capsys.readouterr().out)
    found = {check["name"]: check["status"] for check in report["checks"]}
    assert found["database"] == "ok"
    assert found["data directory"] == "ok"
    assert "fail" not in found.values()
    for job in ("collect", "screen", "assess"):
        assert found[f"job {job}"] == "ok"
    assert everything(restored) == everything(a_day)
    # The step after doctor in the documented restore: the purge runs on it.
    assert cli.main(["retention", "purge", "--database", str(restored)]) == 0


def test_the_backup_command_leaves_out_expiring_text_and_removes_old_snapshots(
    host: list[str],
    a_day: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "backups"
    summaries = []
    for night in (0, 7, 15, 85):
        at = NOW + night * DAYS
        monkeypatch.setattr(cli, "current_time", lambda at=at: at)
        assert cli.main(["backup", "--to", str(target), "--keep-days", "7", *host]) == 0
        summaries.append(json.loads(capsys.readouterr().out))
    names = [Path(summary["snapshot"]).name for summary in summaries]
    # Kept for 7 days, they expire on nights 7, 14, 22 and 92. Each run removes what has
    # expired by then.
    assert [summary["removed"] for summary in summaries] == [
        [],
        [names[0]],
        [names[1]],
        [names[2]],
    ]
    assert files(target) == [names[3]]
    assert [summary["withheld"]["bodies_withheld"] for summary in summaries] == [0, 0, 0, 1]
    assert summaries[3]["keep_days"] == 7
    assert SECRET_TEXT not in (target / names[3]).read_bytes()
    assert len(held_text(a_day)) == 1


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
        (["--to", "{backups}", "--keep-days", "0"], "--keep-days must be at least 1"),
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


def test_a_snapshot_name_says_when_it_was_taken_and_when_it_expires() -> None:
    local = datetime(2026, 11, 19, 23, 30, tzinfo=UTC).astimezone()
    name = backup.snapshot_name(local, 7 * DAYS)
    assert name == "ai_briefing-20261119T233000Z-until-20261126T233000Z.sqlite3"
    assert backup.expires_at(name) == datetime(2026, 11, 26, 23, 30, tzinfo=UTC)
    names = [backup.snapshot_name(NOW + timedelta(hours=h), FORTNIGHT) for h in (30, 0, 12)]
    assert sorted(names) == [names[1], names[2], names[0]]
    for other in (
        "notes.txt",
        "ai_briefing-latest.sqlite3",
        "ai_briefing-20261119T233000Z.sqlite3",
        "ai_briefing-20261119T233000Z-until-20269999T000000Z.sqlite3",
        "ai_briefing-20269999T000000Z-until-20261126T233000Z.sqlite3",
        "x-ai_briefing-20261119T233000Z-until-20261126T233000Z.sqlite3",
    ):
        assert backup.expires_at(other) is None
