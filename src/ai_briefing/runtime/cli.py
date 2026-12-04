"""The ``ai-briefing`` command.

Subcommands are added by the issues that implement them (RFC §3.5). So far there are
``db upgrade``, ``sources list``, ``collect``, ``process``, ``briefing generate``,
``run``, ``doctor`` and ``budget status``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from ai_briefing import __version__

if TYPE_CHECKING:
    from ai_briefing.sources.fetcher import Fetcher

DESCRIPTION = (
    "Evidence-first briefings on developments in AI, machine learning, data science and "
    "software engineering."
)
TIMEZONE_ENV = "AI_BRIEFING_TIMEZONE"
# Set to 1 to have `run` also make the baseline digest (issue 2.9). Off by default.
BASELINE_ENV = "AI_BRIEFING_BASELINE"
# The directory feedback events are read from (RFC §8.4). `run` reads it when it is set.
FEEDBACK_ENV = "AI_BRIEFING_FEEDBACK_DIR"
TIMEZONE_HELP = "IANA time zone of the briefing's day (default: $AI_BRIEFING_TIMEZONE, else UTC)"
DATABASE_HELP = (
    "path to the database file (default: $AI_BRIEFING_DATABASE, else data/ai_briefing.sqlite3)"
)


def current_time() -> datetime:
    """The time, for every command. One place, so a test can set it."""
    return datetime.now(UTC)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-briefing", description=DESCRIPTION)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="command")

    db = commands.add_parser("db", help="manage the database")
    db_commands = db.add_subparsers(dest="db_command", metavar="action", required=True)
    upgrade = db_commands.add_parser("upgrade", help="apply migrations")
    upgrade.add_argument("--database", help=DATABASE_HELP)

    sources = commands.add_parser("sources", help="show the source catalogue")
    source_commands = sources.add_subparsers(
        dest="sources_command", metavar="action", required=True
    )
    source_commands.add_parser("list", help="list every source and what may be kept from it")

    collect = commands.add_parser("collect", help="fetch new items from the enabled sources")
    collect.add_argument("--source", help="collect from this source only (its id)")
    collect.add_argument("--database", help=DATABASE_HELP)

    process = commands.add_parser(
        "process", help="screen, fetch, assess, verify and decide the collected items"
    )
    process.add_argument("--date", help="the local date to process (default: today)")
    process.add_argument("--timezone", help=TIMEZONE_HELP)
    process.add_argument("--database", help=DATABASE_HELP)
    process.add_argument(
        "--replay",
        metavar="DIR",
        help="answer model calls from recorded responses in DIR; uses no API key",
    )

    briefing = commands.add_parser("briefing", help="compose and show briefings")
    briefing_commands = briefing.add_subparsers(
        dest="briefing_command", metavar="action", required=True
    )
    generate = briefing_commands.add_parser("generate", help="compose and store a day's briefing")
    generate.add_argument("--date", help="the local date of the briefing (default: today)")
    generate.add_argument("--timezone", help=TIMEZONE_HELP)
    generate.add_argument("--database", help=DATABASE_HELP)
    generate.add_argument(
        "--format", choices=("markdown", "json"), default="markdown", help="what to print"
    )

    export = briefing_commands.add_parser(
        "export", help="write a day's stored briefing to the export directory"
    )
    export.add_argument("--date", help="the local date of the briefing (default: today)")
    export.add_argument("--timezone", help=TIMEZONE_HELP)
    export.add_argument("--database", help=DATABASE_HELP)
    export.add_argument(
        "--output-dir",
        metavar="DIR",
        help="where to write (default: AI_BRIEFING_EXPORT_DIR, else export/ beside the database)",
    )

    baseline = commands.add_parser(
        "baseline", help="the single-prompt digest the briefing is compared with"
    )
    baseline_commands = baseline.add_subparsers(
        dest="baseline_command", metavar="action", required=True
    )
    digest = baseline_commands.add_parser(
        "generate", help="generate and store a day's baseline digest (one model call)"
    )
    digest.add_argument("--date", help="the local date of the digest (default: today)")
    digest.add_argument("--timezone", help=TIMEZONE_HELP)
    digest.add_argument("--database", help=DATABASE_HELP)
    digest.add_argument(
        "--replay",
        metavar="DIR",
        help="answer the model call from recorded responses in DIR; uses no API key",
    )

    compare = commands.add_parser(
        "compare",
        help="show a day's briefing and baseline unlabelled, and record which you prefer",
    )
    compare.add_argument("--date", help="the local date to compare (default: today)")
    compare.add_argument("--timezone", help=TIMEZONE_HELP)
    compare.add_argument("--database", help=DATABASE_HELP)
    compare.add_argument(
        "--again",
        action="store_true",
        help="record another preference for a day that already has one",
    )

    retention = commands.add_parser("retention", help="apply the retention policy")
    retention_commands = retention.add_subparsers(
        dest="retention_command", metavar="action", required=True
    )
    purge = retention_commands.add_parser(
        "purge", help="remove article text and model requests that are past their retention"
    )
    purge.add_argument("--database", help=DATABASE_HELP)

    feedback = commands.add_parser("feedback", help="store what a reader said about a briefing")
    feedback_commands = feedback.add_subparsers(
        dest="feedback_command", metavar="action", required=True
    )
    ingest = feedback_commands.add_parser(
        "ingest", help="read new feedback event files from the feedback directory"
    )
    ingest.add_argument(
        "--from",
        dest="directory",
        metavar="DIR",
        help=f"the feedback directory (default: {FEEDBACK_ENV})",
    )
    ingest.add_argument("--database", help=DATABASE_HELP)
    add = feedback_commands.add_parser("add", help="record one piece of feedback yourself")
    add.add_argument("--briefing", required=True, metavar="ID", help="the briefing's briefing_id")
    add.add_argument("--item", metavar="ID", help="the item_id of a story or watch item")
    add.add_argument(
        "--kind",
        required=True,
        choices=("useful", "not_useful", "overhyped", "missed", "note"),
        help="useful, not_useful and overhyped need --item; missed and note need --note",
    )
    add.add_argument("--note", metavar="TEXT", help="your own words, up to 2000 characters")
    add.add_argument("--database", help=DATABASE_HELP)

    backup = commands.add_parser(
        "backup", help="write a consistent snapshot of the database, or check one"
    )
    backup.add_argument("--to", metavar="DIR", help="the directory to write the snapshot into")
    backup.add_argument(
        "--keep-days",
        metavar="N",
        type=int,
        default=14,
        help="how long this snapshot may be kept (default: 14). Text whose retention ends "
        "within that time is left out of it. Every snapshot is removed on its own expiry",
    )
    backup.add_argument("--database", help=DATABASE_HELP)
    backup_commands = backup.add_subparsers(dest="backup_command", metavar="action")
    verify = backup_commands.add_parser(
        "verify", help="check that a snapshot is whole and at this version's schema"
    )
    verify.add_argument("file", metavar="FILE", help="the snapshot to check")

    run = commands.add_parser(
        "run",
        help="run the day's jobs in order: collect, process, compose and export the "
        f"briefing, purge; with {BASELINE_ENV}=1, also the baseline digest",
    )
    run.add_argument("--date", help="the local date to run for (default: today)")
    run.add_argument("--timezone", help=TIMEZONE_HELP)
    run.add_argument("--database", help=DATABASE_HELP)
    run.add_argument(
        "--replay",
        metavar="DIR",
        help="answer model calls from recorded responses in DIR; uses no API key",
    )

    doctor = commands.add_parser(
        "doctor", help="check the host, the database, sources, runs, budget and the export"
    )
    doctor.add_argument("--database", help=DATABASE_HELP)
    doctor.add_argument("--json", action="store_true", help="print the results as one JSON object")

    budget = commands.add_parser("budget", help="show model spend")
    budget_commands = budget.add_subparsers(dest="budget_command", metavar="action", required=True)
    status = budget_commands.add_parser("status", help="spend this month against the cap, by task")
    status.add_argument("--database", help=DATABASE_HELP)
    status.add_argument("--format", choices=("text", "json"), default="text", help="what to print")
    return parser


def _fail(error: Exception) -> int:
    sys.stderr.write(f"ai-briefing: {error}\n")
    return 1


def _db_upgrade(database: str | None) -> int:
    # Imported here so that `--help` and `--version` open no database library.
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.lock import LockHeld, job_lock

    path = storage.database_path(database)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with job_lock(path):
            engine = storage.create_database_engine(path)
            try:
                before = storage.current_revision(engine)
                storage.upgrade(engine)
                after = storage.current_revision(engine)
            finally:
                engine.dispose()
    except (LockHeld, storage.StorageError) as error:
        return _fail(error)
    if before == after:
        sys.stdout.write(f"{path}: already at {after}\n")
    else:
        sys.stdout.write(f"{path}: upgraded from {before or 'empty'} to {after}\n")
    return 0


def _sources_list() -> int:
    from ai_briefing.sources.catalogue import CatalogueError, load_catalogue

    try:
        catalogue = load_catalogue()
    except CatalogueError as error:
        return _fail(error)
    width = max(len(source.id) for source in catalogue)
    for source in catalogue:
        state = "enabled " if source.enabled else "disabled"
        sys.stdout.write(
            f"{source.id.ljust(width)}  {state}  {source.mode.value:<13}  "
            f"model sees: {source.model_submission.value}\n"
        )
    return 0


def make_fetcher() -> Fetcher:
    """The fetcher used against real sources: the real transport and resolver, under the
    default network policy."""
    from ai_briefing.sources.fetcher import Fetcher
    from ai_briefing.sources.network import SystemResolver
    from ai_briefing.sources.transport import HttpTransport

    return Fetcher(
        transport=HttpTransport(),
        resolver=SystemResolver(),
        user_agent=f"ai-briefing/{__version__}",
    )


def _report_source_failure(source_id: str, why: str) -> None:
    sys.stderr.write(f"ai-briefing: {source_id} was not collected: {why}\n")


def _collect(database: str | None, only: str | None) -> int:
    from ai_briefing.sources.catalogue import CatalogueError, config_directory, load_catalogue
    from ai_briefing.sources.collect import collect
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.lock import LockHeld, job_lock

    path = storage.database_path(database)
    try:
        catalogue = load_catalogue()
        configuration = (config_directory() / "sources.yaml").read_bytes()
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        with job_lock(path):
            engine = storage.create_database_engine(path)
            try:
                if storage.current_revision(engine) != storage.head_revision():
                    raise storage.StorageError(
                        f"{path} is not at the current schema; run `ai-briefing db upgrade`"
                    )
                outcome = collect(
                    engine,
                    catalogue,
                    make_fetcher(),
                    application_version=__version__,
                    configuration_hash=hashlib.sha256(configuration).hexdigest(),
                    only=only,
                    on_failure=_report_source_failure,
                    clock=current_time,
                )
            finally:
                engine.dispose()
    except (CatalogueError, LockHeld, storage.StorageError, ValueError) as error:
        return _fail(error)
    sys.stdout.write(json.dumps(dict(outcome.counts), sort_keys=True) + "\n")
    return 0


def _day(date_text: str | None, timezone_text: str | None) -> tuple[date, str]:
    """The local date and time zone a command is for."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    timezone = timezone_text or os.environ.get(TIMEZONE_ENV) or "UTC"
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError(f"unknown time zone {timezone!r}") from error
    if date_text is None:
        return current_time().astimezone(zone).date(), timezone
    try:
        return date.fromisoformat(date_text), timezone
    except ValueError as error:
        raise ValueError(f"not a date (YYYY-MM-DD): {date_text!r}") from error


def _configuration_hash() -> str:
    """A hash of the configuration files a run was made under."""
    from ai_briefing.sources.catalogue import config_directory

    digest = hashlib.sha256()
    for name in ("sources.yaml", "models.yaml"):
        digest.update((config_directory() / name).read_bytes())
    return digest.hexdigest()


def _process(
    database: str | None, date_text: str | None, timezone_text: str | None, replay: str | None
) -> int:
    from pathlib import Path

    from ai_briefing.domain.enums import ModelTask
    from ai_briefing.editorial.process import Settings, process
    from ai_briefing.llm.backends import AnthropicBackend, Backend, ReplayBackend
    from ai_briefing.llm.client import ModelClient
    from ai_briefing.llm.config import ModelsConfigError, load_models_config
    from ai_briefing.llm.credentials import MissingApiKey, load_api_key
    from ai_briefing.sources.catalogue import CatalogueError, load_catalogue
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.lock import LockHeld, job_lock

    path = storage.database_path(database)
    try:
        day, _timezone = _day(date_text, timezone_text)
        catalogue = load_catalogue()
        config = load_models_config()
        backend: Backend
        if replay is not None:
            backend = ReplayBackend(Path(replay))
        else:
            key = load_api_key(config.provider.api_key_env)
            backend = AnthropicBackend(key, api_version=config.provider.api_version)
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        with job_lock(path):
            engine = storage.create_database_engine(path)
            try:
                if storage.current_revision(engine) != storage.head_revision():
                    raise storage.StorageError(
                        f"{path} is not at the current schema; run `ai-briefing db upgrade`"
                    )
                counts = process(
                    engine,
                    catalogue,
                    ModelClient(engine=engine, config=config, backend=backend, clock=current_time),
                    make_fetcher(),
                    config.for_task(ModelTask.ASSESSMENT)[0],
                    Settings(
                        application_version=__version__,
                        configuration_hash=_configuration_hash(),
                        day=day.isoformat(),
                    ),
                    clock=current_time,
                )
            finally:
                engine.dispose()
    except (
        CatalogueError,
        ModelsConfigError,
        MissingApiKey,
        LockHeld,
        storage.StorageError,
        ValueError,
        OSError,
    ) as error:
        return _fail(error)
    sys.stdout.write(json.dumps({k: dict(v) for k, v in counts.items()}, sort_keys=True) + "\n")
    return 0


def _briefing_generate(
    database: str | None, date_text: str | None, timezone_text: str | None, output: str
) -> int:
    from ai_briefing.briefings.compose import BriefingError
    from ai_briefing.briefings.render import to_markdown
    from ai_briefing.runtime.daily import compose_job
    from ai_briefing.sources.catalogue import CatalogueError, load_catalogue
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.lock import LockHeld, job_lock

    path = storage.database_path(database)
    try:
        day, timezone = _day(date_text, timezone_text)
        catalogue = load_catalogue()
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        with job_lock(path):
            engine = storage.create_database_engine(path)
            try:
                if storage.current_revision(engine) != storage.head_revision():
                    raise storage.StorageError(
                        f"{path} is not at the current schema; run `ai-briefing db upgrade`"
                    )
                composed = compose_job(
                    engine,
                    catalogue,
                    local_date=day,
                    timezone=timezone,
                    application_version=__version__,
                    configuration_hash=_configuration_hash(),
                    clock=current_time,
                )
            finally:
                engine.dispose()
    except (
        BriefingError,
        CatalogueError,
        LockHeld,
        storage.StorageError,
        ValueError,
        OSError,
    ) as error:
        return _fail(error)
    content = composed.briefing.document()
    if output == "json":
        sys.stdout.write(json.dumps(content, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(to_markdown(content))
    return 0


def _briefing_export(
    database: str | None, date_text: str | None, timezone_text: str | None, output: str | None
) -> int:
    """Write the day's latest stored briefing. Composes nothing and calls no model."""
    from ai_briefing.briefings.compose import latest_briefing
    from ai_briefing.briefings.export import ExportError, export, export_directory
    from ai_briefing.domain.enums import BriefingVariant
    from ai_briefing.storage import database as storage

    path = storage.database_path(database)
    try:
        day, _timezone = _day(date_text, timezone_text)
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        engine = storage.create_database_engine(path)
        try:
            if storage.current_revision(engine) != storage.head_revision():
                raise storage.StorageError(
                    f"{path} is not at the current schema; run `ai-briefing db upgrade`"
                )
            with engine.connect() as connection:
                briefing = latest_briefing(connection, day, BriefingVariant.PIPELINE)
        finally:
            engine.dispose()
        if briefing is None:
            raise ExportError(
                f"there is no briefing for {day.isoformat()}; "
                "run `ai-briefing briefing generate` first"
            )
        written = export(briefing.document(), export_directory(output, path))
    except (ExportError, storage.StorageError, ValueError, OSError) as error:
        return _fail(error)
    sys.stdout.write(f"{written.latest}\n{written.archived}\n")
    return 0


def _baseline_generate(
    database: str | None, date_text: str | None, timezone_text: str | None, replay: str | None
) -> int:
    from pathlib import Path

    from ai_briefing.briefings.baseline import generate
    from ai_briefing.llm.backends import AnthropicBackend, Backend, ReplayBackend
    from ai_briefing.llm.client import ModelClient
    from ai_briefing.llm.config import ModelsConfigError, load_models_config
    from ai_briefing.llm.credentials import MissingApiKey, load_api_key
    from ai_briefing.sources.catalogue import CatalogueError, load_catalogue
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.lock import LockHeld, job_lock

    path = storage.database_path(database)
    try:
        day, timezone = _day(date_text, timezone_text)
        catalogue = load_catalogue()
        config = load_models_config()
        backend: Backend
        if replay is not None:
            backend = ReplayBackend(Path(replay))
        else:
            key = load_api_key(config.provider.api_key_env)
            backend = AnthropicBackend(key, api_version=config.provider.api_version)
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        with job_lock(path):
            engine = storage.create_database_engine(path)
            try:
                if storage.current_revision(engine) != storage.head_revision():
                    raise storage.StorageError(
                        f"{path} is not at the current schema; run `ai-briefing db upgrade`"
                    )
                generated = generate(
                    engine,
                    catalogue,
                    ModelClient(engine=engine, config=config, backend=backend, clock=current_time),
                    local_date=day,
                    timezone=timezone,
                    application_version=__version__,
                    configuration_hash=_configuration_hash(),
                    clock=current_time,
                )
            finally:
                engine.dispose()
    except (
        CatalogueError,
        ModelsConfigError,
        MissingApiKey,
        LockHeld,
        storage.StorageError,
        ValueError,
        OSError,
    ) as error:
        return _fail(error)
    # The digest itself is not printed: reading it here would spoil the blind comparison.
    summary: dict[str, object] = {"day": day.isoformat(), "created": generated.created}
    if generated.briefing is None:
        summary["stored"] = False
        summary["reason"] = generated.reason
        sys.stdout.write(json.dumps(summary, sort_keys=True) + "\n")
        return 2
    content = generated.briefing.document()
    summary["stored"] = True
    summary["status"] = generated.briefing.status.value
    summary["input"] = content.get("input")
    sys.stdout.write(json.dumps(summary, sort_keys=True) + "\n")
    return 0


def _compare(
    database: str | None, date_text: str | None, timezone_text: str | None, again: bool
) -> int:
    from ai_briefing.evaluation.comparison import ComparisonError, compare
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.lock import LockHeld, job_lock

    def show(text: str) -> None:
        sys.stdout.write(text + "\n" + "=" * 72 + "\n\n")

    def ask(question: str) -> str:
        sys.stdout.write(question)
        sys.stdout.flush()
        return sys.stdin.readline()

    path = storage.database_path(database)
    try:
        day, _timezone = _day(date_text, timezone_text)
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        engine = storage.create_database_engine(path)
        try:
            if storage.current_revision(engine) != storage.head_revision():
                raise storage.StorageError(
                    f"{path} is not at the current schema; run `ai-briefing db upgrade`"
                )
            judgment = compare(
                engine,
                local_date=day,
                show=show,
                ask=ask,
                again=again,
                # The lock is held for the one write, not while you read.
                writing=lambda: job_lock(path),
                clock=current_time,
            )
        finally:
            engine.dispose()
    except (ComparisonError, LockHeld, storage.StorageError, ValueError, OSError) as error:
        return _fail(error)
    # Which was which is stored, and is not shown: knowing it would colour later days.
    sys.stdout.write(
        f"Recorded your preference for {day.isoformat()} (judgement {judgment.sequence}).\n"
    )
    return 0


def _retention_purge(database: str | None) -> int:
    from ai_briefing.sources.catalogue import CatalogueError, load_catalogue
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.lock import LockHeld, job_lock
    from ai_briefing.storage.retention import purge

    path = storage.database_path(database)
    try:
        catalogue = load_catalogue()
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        with job_lock(path):
            engine = storage.create_database_engine(path)
            try:
                if storage.current_revision(engine) != storage.head_revision():
                    raise storage.StorageError(
                        f"{path} is not at the current schema; run `ai-briefing db upgrade`"
                    )
                outcome = purge(
                    engine,
                    catalogue,
                    day=current_time().date().isoformat(),
                    application_version=__version__,
                    configuration_hash=_configuration_hash(),
                    run_again=True,
                    clock=current_time,
                )
            finally:
                engine.dispose()
    except (CatalogueError, LockHeld, storage.StorageError, ValueError, OSError) as error:
        return _fail(error)
    sys.stdout.write(json.dumps(dict(outcome.counts), sort_keys=True) + "\n")
    return 0


def _feedback_ingest(database: str | None, directory: str | None) -> int:
    from pathlib import Path

    from ai_briefing.feedback.ingest import ingest
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.lock import LockHeld, job_lock

    path = storage.database_path(database)
    chosen = directory or os.environ.get(FEEDBACK_ENV, "").strip()
    rejected: list[tuple[str, str]] = []
    try:
        if not chosen:
            raise ValueError(f"no feedback directory: give --from or set {FEEDBACK_ENV}")
        if not Path(chosen).is_dir():
            raise ValueError(f"{chosen} is not a directory")
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        with job_lock(path):
            engine = storage.create_database_engine(path)
            try:
                if storage.current_revision(engine) != storage.head_revision():
                    raise storage.StorageError(
                        f"{path} is not at the current schema; run `ai-briefing db upgrade`"
                    )
                outcome = ingest(
                    engine,
                    Path(chosen),
                    day=current_time().date().isoformat(),
                    application_version=__version__,
                    configuration_hash=_configuration_hash(),
                    on_rejected=lambda name, reason: rejected.append((name, reason)),
                    clock=current_time,
                )
            finally:
                engine.dispose()
    except (LockHeld, storage.StorageError, ValueError, OSError) as error:
        return _fail(error)
    for name, reason in rejected:
        # The name is whatever was put in the directory, so it is shown as data.
        sys.stderr.write(f"ai-briefing: rejected {name!r}: {reason}\n")
    sys.stdout.write(json.dumps(dict(outcome.counts), sort_keys=True) + "\n")
    return 0


def _feedback_add(
    database: str | None, briefing: str, item: str | None, kind: str, note: str | None
) -> int:
    """Record feedback typed by the reader, through the checks a feedback file gets."""
    import uuid

    from ai_briefing.domain.enums import FeedbackSource
    from ai_briefing.feedback.ingest import SCHEMA_VERSION, Rejected, accept, validated
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.lock import LockHeld, job_lock

    path = storage.database_path(database)
    now = current_time()
    document: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "event_id": f"cli-{uuid.uuid4().hex}",
        "briefing_id": briefing,
        "kind": kind,
        "recorded_at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if item is not None:
        document["item_id"] = item
    if note is not None:
        document["note"] = note
    try:
        checked = validated(document)
        if isinstance(checked, Rejected):
            raise ValueError(
                "not valid feedback: useful, not_useful and overhyped need --item; missed "
                "and note need --note; a note is at most 2000 characters"
            )
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        with job_lock(path):
            engine = storage.create_database_engine(path)
            try:
                if storage.current_revision(engine) != storage.head_revision():
                    raise storage.StorageError(
                        f"{path} is not at the current schema; run `ai-briefing db upgrade`"
                    )
                with engine.begin() as connection:
                    outcome = accept(connection, checked, source=FeedbackSource.CLI, now=now)
            finally:
                engine.dispose()
        if isinstance(outcome, Rejected) or outcome is None:
            why = {
                "unknown_briefing": f"no briefing {briefing!r} is stored",
                "unknown_item": f"briefing {briefing!r} has no item {item!r}",
            }
            reason = outcome.reason if isinstance(outcome, Rejected) else "already stored"
            raise ValueError(why.get(reason, reason))
    except (LockHeld, storage.StorageError, ValueError, OSError) as error:
        return _fail(error)
    sys.stdout.write(
        json.dumps({"event_id": outcome.event_id, "kind": kind, "stored": True}, sort_keys=True)
        + "\n"
    )
    return 0


def _backup(database: str | None, directory: str | None, keep_days: int) -> int:
    """Write a checked snapshot. The live database is only read."""
    from datetime import timedelta
    from pathlib import Path

    from ai_briefing.sources.catalogue import CatalogueError, load_catalogue
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.backup import BackupError, clear_abandoned, prune, snapshot
    from ai_briefing.storage.lock import LockHeld, job_lock

    path = storage.database_path(database)
    try:
        if not directory:
            raise BackupError("say where to write the snapshot with --to DIR")
        if keep_days < 1:
            raise BackupError("--keep-days must be at least 1")
        if not path.is_file():
            raise BackupError(f"{path} does not exist")
        if Path(directory).resolve() == path.resolve().parent:
            raise BackupError("the snapshot directory must not be the database's own directory")
        catalogue = load_catalogue()
        keep_for, now = timedelta(days=keep_days), current_time()
        # Under the job lock, so no job is part-way through writing.
        with job_lock(path):
            # First, and whether or not a new snapshot can be made: a full disk must not
            # stop expired snapshots, or an interrupted run's working copy, being removed.
            removed = prune(Path(directory), now)
            abandoned = clear_abandoned(Path(directory))
            made = snapshot(
                path,
                Path(directory),
                catalogue,
                now=now,
                keep_for=keep_for,
                expected_revision=storage.head_revision(),
            )
    except (BackupError, CatalogueError, LockHeld, storage.StorageError, OSError) as error:
        return _fail(error)
    summary = {
        "snapshot": str(made.path),
        "bytes": made.size,
        "sha256": made.sha256,
        "revision": made.revision,
        "keep_days": keep_days,
        "withheld": dict(made.withheld),
        "removed": [removed_path.name for removed_path in removed],
        "abandoned_removed": len(abandoned),
    }
    sys.stdout.write(json.dumps(summary, sort_keys=True) + "\n")
    return 0


def _backup_verify(file: str) -> int:
    from pathlib import Path

    from ai_briefing.storage import database as storage
    from ai_briefing.storage.backup import BackupError, verify

    try:
        found = verify(Path(file), storage.head_revision())
    except (BackupError, storage.StorageError, OSError) as error:
        return _fail(error)
    summary = {
        "snapshot": str(found.path),
        "bytes": found.size,
        "sha256": found.sha256,
        "revision": found.revision,
        "ok": True,
    }
    sys.stdout.write(json.dumps(summary, sort_keys=True) + "\n")
    return 0


def _baseline_wanted(environ: Mapping[str, str]) -> bool:
    """Whether the setting asks for the baseline. Anything unclear is "no", said once:
    a mistyped setting must not cost the morning its briefing."""
    value = environ.get(BASELINE_ENV, "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value not in ("", "0", "false", "no", "off"):
        sys.stderr.write(f"ai-briefing: {BASELINE_ENV} is not 1 or 0; no baseline is made\n")
    return False


def _run_day(
    database: str | None, date_text: str | None, timezone_text: str | None, replay: str | None
) -> int:
    from pathlib import Path

    from ai_briefing.briefings.export import export_directory
    from ai_briefing.domain.enums import ModelTask
    from ai_briefing.llm.backends import AnthropicBackend, Backend, ReplayBackend
    from ai_briefing.llm.client import ModelClient
    from ai_briefing.llm.config import ModelsConfigError, load_models_config
    from ai_briefing.llm.credentials import MissingApiKey, load_api_key
    from ai_briefing.runtime.daily import run_day
    from ai_briefing.runtime.logs import JsonLog
    from ai_briefing.sources.catalogue import CatalogueError, load_catalogue
    from ai_briefing.storage import database as storage
    from ai_briefing.storage.lock import LockHeld, job_lock

    path = storage.database_path(database)
    try:
        day, timezone = _day(date_text, timezone_text)
        with_baseline = _baseline_wanted(os.environ)
        feedback_directory = os.environ.get(FEEDBACK_ENV, "").strip()
        catalogue = load_catalogue()
        config = load_models_config()
        backend: Backend
        if replay is not None:
            backend = ReplayBackend(Path(replay))
        else:
            key = load_api_key(config.provider.api_key_env)
            backend = AnthropicBackend(key, api_version=config.provider.api_version)
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        with job_lock(path):
            engine = storage.create_database_engine(path)
            try:
                if storage.current_revision(engine) != storage.head_revision():
                    raise storage.StorageError(
                        f"{path} is not at the current schema; run `ai-briefing db upgrade`"
                    )
                result = run_day(
                    engine,
                    catalogue,
                    ModelClient(engine=engine, config=config, backend=backend, clock=current_time),
                    make_fetcher(),
                    model_id=config.for_task(ModelTask.ASSESSMENT)[0],
                    local_date=day,
                    timezone=timezone,
                    application_version=__version__,
                    configuration_hash=_configuration_hash(),
                    export_to=export_directory(None, path),
                    log=JsonLog(clock=current_time),
                    with_baseline=with_baseline,
                    feedback_from=Path(feedback_directory) if feedback_directory else None,
                    clock=current_time,
                )
            finally:
                engine.dispose()
    except (
        CatalogueError,
        ModelsConfigError,
        MissingApiKey,
        LockHeld,
        storage.StorageError,
        ValueError,
        OSError,
    ) as error:
        return _fail(error)
    summary = {
        "day": result.day,
        "ok": result.ok,
        "failed": result.failed,
        "already_run": result.skipped,
        "briefing_id": result.briefing_id,
        "briefing_status": result.briefing_status,
        "stages": {name: dict(counts) for name, counts in result.stages.items()},
    }
    sys.stdout.write(json.dumps(summary, sort_keys=True) + "\n")
    # A stage that failed is reported in the exit status, so a scheduler notices.
    return 0 if result.ok else 2


def _doctor(database: str | None, as_json: bool = False) -> int:
    from ai_briefing.briefings.export import export_directory
    from ai_briefing.llm.config import ModelsConfigError, load_models_config
    from ai_briefing.runtime import doctor
    from ai_briefing.sources.catalogue import CatalogueError, load_catalogue
    from ai_briefing.storage import database as storage

    path = storage.database_path(database)
    now = current_time()
    checks: list[doctor.Check] = []
    try:
        catalogue = load_catalogue()
        enabled = sum(1 for source in catalogue if source.enabled)
        checks.append(
            doctor.Check("catalogue", doctor.OK, f"{enabled} of {len(catalogue)} sources enabled")
        )
    except CatalogueError as error:
        catalogue = ()
        checks.append(doctor.Check("catalogue", doctor.FAIL, str(error)[:200]))
    try:
        config = load_models_config()
        checks.append(doctor.Check("models", doctor.OK, f"{len(config.models)} models configured"))
    except ModelsConfigError as error:
        config = None
        checks.append(doctor.Check("models", doctor.FAIL, str(error)[:200]))
    if config is not None:
        checks.append(doctor.check_api_key(config.provider.api_key_env))
    checks.append(doctor.check_timezone(os.environ))
    database_check, usable = doctor.check_database(path)
    checks.append(database_check)
    checks.append(doctor.check_data_directory(path))
    checks.append(doctor.check_disk(path))
    exports = export_directory(None, path)
    checks.append(doctor.check_export_directory(exports))
    feedback = doctor.check_feedback_directory(os.environ)
    if feedback is not None:
        checks.append(feedback)
    checks.append(doctor.check_export(exports, now))
    if usable:
        engine = storage.create_database_engine(path)
        try:
            checks += doctor.check_sources(engine, catalogue, now)
            checks += doctor.check_last_runs(engine)
            if config is not None:
                checks.append(doctor.check_budget(engine, config.budget, now))
        finally:
            engine.dispose()
    sys.stdout.write(doctor.render_json(checks) if as_json else doctor.render(checks))
    return 1 if doctor.worst(checks) == doctor.FAIL else 0


def _budget_status(database: str | None, output: str) -> int:
    from ai_briefing.llm.budget import current_spend, spend_by_task
    from ai_briefing.llm.config import ModelsConfigError, load_models_config
    from ai_briefing.storage import database as storage

    path = storage.database_path(database)
    now = current_time()
    try:
        config = load_models_config()
        if not path.is_file():
            raise storage.StorageError(f"{path} does not exist; run `ai-briefing db upgrade` first")
        engine = storage.create_database_engine(path)
        try:
            spend = current_spend(engine, config.budget, now)
            tasks = spend_by_task(engine, now)
        finally:
            engine.dispose()
    except (ModelsConfigError, storage.StorageError, OSError) as error:
        return _fail(error)
    currency = config.budget.currency
    if output == "json":
        document = {
            "currency": currency,
            "month": now.strftime("%Y-%m"),
            "month_to_date": str(spend.month_to_date),
            "monthly_limit": str(spend.monthly_limit),
            "left_this_month": str(spend.left_this_month),
            "today": str(spend.today),
            "daily_allowance": str(spend.daily_allowance),
            "tasks": [
                {
                    "task": t.task,
                    "calls": t.calls,
                    "cost": str(t.cost),
                    "tokens_in": t.tokens_in,
                    "tokens_out": t.tokens_out,
                }
                for t in tasks
            ],
        }
        sys.stdout.write(json.dumps(document, indent=2, sort_keys=True) + "\n")
        return 0
    lines = [
        f"Month {now:%Y-%m}: {spend.month_to_date:.4f} of {spend.monthly_limit:.2f} {currency} "
        f"spent, "
        f"{spend.left_this_month:.4f} left",
        f"Today:        {spend.today:.4f} of {spend.daily_allowance:.4f} {currency} allowed",
        "",
        f"{'task':<22}{'calls':>7}{'tokens in':>12}{'tokens out':>12}{'cost':>12}",
    ]
    for t in tasks:
        lines.append(f"{t.task:<22}{t.calls:>7}{t.tokens_in:>12}{t.tokens_out:>12}{t.cost:>12.4f}")
    if not tasks:
        lines.append("(no model calls recorded this month)")
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command. ``--help`` and ``--version`` exit through argparse with status 0."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "db" and args.db_command == "upgrade":
        return _db_upgrade(args.database)
    if args.command == "sources" and args.sources_command == "list":
        return _sources_list()
    if args.command == "collect":
        return _collect(args.database, args.source)
    if args.command == "process":
        return _process(args.database, args.date, args.timezone, args.replay)
    if args.command == "briefing" and args.briefing_command == "generate":
        return _briefing_generate(args.database, args.date, args.timezone, args.format)
    if args.command == "briefing" and args.briefing_command == "export":
        return _briefing_export(args.database, args.date, args.timezone, args.output_dir)
    if args.command == "baseline" and args.baseline_command == "generate":
        return _baseline_generate(args.database, args.date, args.timezone, args.replay)
    if args.command == "compare":
        return _compare(args.database, args.date, args.timezone, args.again)
    if args.command == "retention" and args.retention_command == "purge":
        return _retention_purge(args.database)
    if args.command == "feedback" and args.feedback_command == "ingest":
        return _feedback_ingest(args.database, args.directory)
    if args.command == "feedback" and args.feedback_command == "add":
        return _feedback_add(args.database, args.briefing, args.item, args.kind, args.note)
    if args.command == "backup" and args.backup_command == "verify":
        return _backup_verify(args.file)
    if args.command == "backup":
        return _backup(args.database, args.to, args.keep_days)
    if args.command == "run":
        return _run_day(args.database, args.date, args.timezone, args.replay)
    if args.command == "doctor":
        return _doctor(args.database, args.json)
    if args.command == "budget" and args.budget_command == "status":
        return _budget_status(args.database, args.format)
    # No command given: show what the command is.
    parser.print_help()
    return 0
