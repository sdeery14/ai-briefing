"""``doctor``'s host checks and its check of the current export (issue 2.3; ADR-008,
RFC §8.3 rule 1, §9.2).

Filesystem permissions are injected where a check asks about them, so the cases read the
same on every platform. Nothing here uses the network or a real key.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ai_briefing.briefings import acceptance
from ai_briefing.briefings.acceptance import accept
from ai_briefing.runtime import cli, doctor

NOW = datetime(2026, 11, 19, 11, 15, tzinfo=UTC)
FAKE_KEY = "sk-ant-test-0000-not-a-real-key"
SOURCE_WORDS = "A sentence that came from a source."


def briefing(**changes: Any) -> dict[str, Any]:
    content: dict[str, Any] = {
        "schema_version": "daily_briefing.v1",
        "briefing_id": "b-2026-11-19-1",
        "local_date": "2026-11-19",
        "timezone": "UTC",
        "generated_at": "2026-11-19T11:15:00Z",
        "status": "ready",
        "degraded_reasons": [],
        "stories": [
            {
                "item_id": "i1",
                "story_id": "s-1",
                "decision_id": "d-1",
                "class": "practical",
                "confidence": "moderate",
                "headline": "A made-up development",
                "summary": SOURCE_WORDS,
                "why_it_matters": "A made-up reason.",
                "independent_source_count": 1,
                "evidence": [
                    {
                        "title": "A made-up page",
                        "url": "https://example.org/a",
                        "source_name": "Example Lab",
                        "source_role": "primary",
                    }
                ],
            }
        ],
        "watchlist": [],
    }
    content.update(changes)
    return content


def as_bytes(content: dict[str, Any]) -> bytes:
    return json.dumps(content).encode()


EMPTY = briefing(status="empty", stories=[])


# --- the consumer's rule ----------------------------------------------------------------------


def test_a_valid_briefing_for_today_is_rendered() -> None:
    verdict = accept(as_bytes(briefing()), NOW)
    assert (verdict.outcome, verdict.reason, verdict.render) == ("render", "accepted", True)
    degraded = briefing(status="degraded", degraded_reasons=["budget"])
    assert accept(as_bytes(degraded), NOW).render is True


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (None, acceptance.MISSING),
        (b"{not json", acceptance.NOT_JSON),
        (b"\xff\xfe\x00", acceptance.NOT_JSON),
        (b"[]", acceptance.INVALID),
        (as_bytes(briefing(status="published")), acceptance.INVALID),
        (as_bytes(briefing(extra="field")), acceptance.INVALID),
        (as_bytes(briefing(local_date="2026-02-31")), acceptance.INVALID),
        (as_bytes(briefing(timezone="Nowhere/Invented")), acceptance.INVALID),
        (as_bytes(briefing(local_date="2026-11-18")), acceptance.STALE),
        (as_bytes(briefing(local_date="2026-11-20")), acceptance.FUTURE),
        (as_bytes(EMPTY), acceptance.EMPTY),
        (b" " * (acceptance.MAX_BYTES + 1), acceptance.TOO_LARGE),
    ],
)
def test_anything_else_is_left_out_and_the_reason_is_named(data: bytes | None, reason: str) -> None:
    verdict = accept(data, NOW)
    assert (verdict.outcome, verdict.reason, verdict.render) == ("omit", reason, False)


def test_a_file_nested_too_deeply_to_parse_is_invalid_and_not_a_crash() -> None:
    depth = 100_000
    nested = b"[" * depth + b"]" * depth
    assert len(nested) < acceptance.MAX_BYTES
    verdict = accept(nested, NOW)
    assert (verdict.outcome, verdict.reason) == ("omit", acceptance.INVALID)


def test_a_link_that_is_not_http_makes_the_file_invalid() -> None:
    content = briefing()
    content["stories"][0]["evidence"][0]["url"] = "javascript:alert(1)"
    assert accept(as_bytes(content), NOW).reason == acceptance.INVALID


def test_today_is_judged_in_the_briefings_own_time_zone() -> None:
    # 03:00 UTC on the 20th is still the evening of the 19th in New York.
    in_new_york = as_bytes(briefing(timezone="America/New_York"))
    assert accept(in_new_york, datetime(2026, 11, 20, 3, 0, tzinfo=UTC)).render is True
    assert accept(in_new_york, datetime(2026, 11, 20, 6, 0, tzinfo=UTC)).reason == "stale"
    # And 23:30 UTC on the 18th is already the 19th in Tokyo.
    in_tokyo = as_bytes(briefing(timezone="Asia/Tokyo"))
    assert accept(in_tokyo, datetime(2026, 11, 18, 23, 30, tzinfo=UTC)).render is True


def test_a_verdict_never_quotes_the_file() -> None:
    wrong = briefing()
    wrong["stories"][0]["class"] = SOURCE_WORDS  # not an allowed class
    verdict = accept(as_bytes(wrong), NOW)
    assert verdict.reason == acceptance.INVALID
    assert SOURCE_WORDS not in verdict.detail


# --- the export check -------------------------------------------------------------------------


def exported(directory: Path, data: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "latest.json").write_bytes(data)
    return directory


@pytest.mark.parametrize(
    ("data", "status", "reason"),
    [
        (as_bytes(briefing()), doctor.OK, "accepted"),
        (as_bytes(EMPTY), doctor.OK, "empty"),
        (None, doctor.WARN, "missing"),
        (as_bytes(briefing(local_date="2026-11-18")), doctor.WARN, "stale"),
        (b'{"schema_version": "daily_briefing.v1", "stor', doctor.FAIL, "not_json"),
        (as_bytes(briefing(status="published")), doctor.FAIL, "invalid"),
        (as_bytes(briefing(local_date="2026-11-20")), doctor.FAIL, "future"),
    ],
)
def test_doctor_says_what_a_consumer_would_do_with_the_export(
    tmp_path: Path, data: bytes | None, status: str, reason: str
) -> None:
    directory = tmp_path / "export"
    if data is not None:
        exported(directory, data)
    check = doctor.check_export(directory, NOW)
    assert (check.name, check.status) == ("export", status)
    assert check.detail.startswith(f"{reason}: ")
    shown = "a consumer shows it" in check.detail
    assert shown is (reason == "accepted")
    assert SOURCE_WORDS not in check.detail


def test_yesterdays_export_is_reported_as_stale_the_next_morning(tmp_path: Path) -> None:
    directory = exported(tmp_path / "export", as_bytes(briefing()))
    assert doctor.check_export(directory, NOW).status == doctor.OK
    check = doctor.check_export(directory, NOW + timedelta(days=1))
    assert check.status == doctor.WARN
    assert "is for 2026-11-19, and today is 2026-11-20" in check.detail


def test_an_oversized_export_is_refused_without_reading_all_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = exported(tmp_path / "export", b" " * (acceptance.MAX_BYTES * 3))
    asked: list[int] = []
    real_open = open

    def watching(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(path, mode, *args, **kwargs)
        if not str(path).endswith("latest.json"):
            return handle

        def read(size: int = -1) -> Any:
            asked.append(size)
            return handle.read(size)

        return _Reading(handle, read)

    monkeypatch.setattr("builtins.open", watching)
    check = doctor.check_export(directory, NOW)
    assert check.status == doctor.FAIL
    assert check.detail.startswith("too_large: ")
    assert asked == [acceptance.MAX_BYTES + 1]


class _Reading:
    """A file whose ``read`` is watched; everything else is the file's own."""

    def __init__(self, handle: Any, read: Any) -> None:
        self._handle, self.read = handle, read

    def __enter__(self) -> _Reading:
        return self

    def __exit__(self, *exc: object) -> None:
        self._handle.close()


def test_a_deeply_nested_export_is_reported_and_doctor_does_not_crash(tmp_path: Path) -> None:
    directory = exported(tmp_path / "export", b"[" * 100_000 + b"]" * 100_000)
    check = doctor.check_export(directory, NOW)
    assert check.status == doctor.FAIL
    assert check.detail.startswith("invalid: ")


def test_an_export_that_cannot_be_read_fails(tmp_path: Path) -> None:
    (tmp_path / "export" / "latest.json").mkdir(parents=True)  # a directory, not a file
    check = doctor.check_export(tmp_path / "export", NOW)
    assert check.status == doctor.FAIL


# --- directories ------------------------------------------------------------------------------


def allow(_path: Path, _mode: int) -> bool:
    return True


def refuse(_path: Path, _mode: int) -> bool:
    return False


def test_the_data_directory_must_exist_and_be_writable(tmp_path: Path) -> None:
    database = tmp_path / "data" / "briefing.sqlite3"
    missing = doctor.check_data_directory(database, allow)
    assert (missing.status, "does not exist" in missing.detail) == (doctor.FAIL, True)
    database.parent.mkdir()
    assert doctor.check_data_directory(database, allow).status == doctor.OK
    locked = doctor.check_data_directory(database, refuse)
    assert (locked.status, "cannot be written" in locked.detail) == (doctor.FAIL, True)
    assert doctor.check_data_directory(database).status == doctor.OK  # the real answer


def test_the_data_directory_is_asked_for_write_and_search_permission(tmp_path: Path) -> None:
    asked: list[tuple[Path, int]] = []

    def record(path: Path, mode: int) -> bool:
        asked.append((path, mode))
        return True

    doctor.check_data_directory(tmp_path / "briefing.sqlite3", record)
    assert asked == [(tmp_path, os.W_OK | os.X_OK)]


def test_the_export_directory_may_be_made_later_if_it_can_be(tmp_path: Path) -> None:
    directory = tmp_path / "out" / "export"
    later = doctor.check_export_directory(directory, allow)
    assert (later.status, "will be created" in later.detail) == (doctor.OK, True)
    never = doctor.check_export_directory(directory, refuse)
    assert (never.status, "cannot be created" in never.detail) == (doctor.FAIL, True)
    directory.mkdir(parents=True)
    assert doctor.check_export_directory(directory, allow).status == doctor.OK
    assert doctor.check_export_directory(directory, refuse).status == doctor.FAIL
    a_file = tmp_path / "file"
    a_file.write_text("x", encoding="utf-8")
    not_a_directory = doctor.check_export_directory(a_file, allow)
    assert (not_a_directory.status, "is not a directory" in not_a_directory.detail) == (
        doctor.FAIL,
        True,
    )


def test_the_feedback_directory_is_checked_only_when_one_is_configured(tmp_path: Path) -> None:
    assert doctor.check_feedback_directory({}) is None
    assert doctor.check_feedback_directory({doctor.FEEDBACK_ENV: "  "}) is None
    configured = {doctor.FEEDBACK_ENV: str(tmp_path / "feedback")}
    missing = doctor.check_feedback_directory(configured, allow)
    assert missing is not None
    assert missing.status == doctor.FAIL
    (tmp_path / "feedback").mkdir()
    present = doctor.check_feedback_directory(configured, allow)
    assert present is not None
    assert (present.status, "can be read" in present.detail) == (doctor.OK, True)
    unreadable = doctor.check_feedback_directory(configured, refuse)
    assert unreadable is not None
    assert unreadable.status == doctor.FAIL
    asked: list[int] = []

    def record(_path: Path, mode: int) -> bool:
        asked.append(mode)
        return True

    doctor.check_feedback_directory(configured, record)
    assert asked == [os.R_OK | os.X_OK]  # read only: this application never writes there


# --- time zone and key ------------------------------------------------------------------------


def test_the_time_zone_must_resolve() -> None:
    unset = doctor.check_timezone({})
    assert (unset.status, "counted in UTC" in unset.detail) == (doctor.WARN, True)
    good = doctor.check_timezone({doctor.TIMEZONE_ENV: "Europe/Dublin"})
    assert (good.status, good.detail) == (doctor.OK, "Europe/Dublin")
    for wrong in ("Nowhere/Invented", "../../etc/passwd"):
        bad = doctor.check_timezone({doctor.TIMEZONE_ENV: wrong})
        assert bad.status == doctor.FAIL


def test_the_key_is_found_or_not_and_never_shown(tmp_path: Path) -> None:
    absent = doctor.check_api_key("ANTHROPIC_API_KEY", environ={}, home=tmp_path)
    assert (absent.status, absent.detail) == (
        doctor.FAIL,
        "ANTHROPIC_API_KEY is not set, here or in the env file",
    )
    in_environment = doctor.check_api_key(
        "ANTHROPIC_API_KEY", environ={"ANTHROPIC_API_KEY": FAKE_KEY}, home=tmp_path
    )
    assert in_environment.status == doctor.OK
    env_file = tmp_path / "keys.env"
    env_file.write_text(f"ANTHROPIC_API_KEY={FAKE_KEY}\n", encoding="utf-8")
    in_file = doctor.check_api_key(
        "ANTHROPIC_API_KEY", environ={"AI_BRIEFING_ENV_FILE": str(env_file)}, home=tmp_path
    )
    assert in_file.status == doctor.OK
    for check in (absent, in_environment, in_file):
        assert FAKE_KEY not in doctor.render([check])
        assert FAKE_KEY not in doctor.render_json([check])


# --- the report -------------------------------------------------------------------------------


def test_the_json_report_carries_the_same_results() -> None:
    checks = [
        doctor.Check("disk", doctor.OK, "9.0 GB free"),
        doctor.Check("export", doctor.WARN, "missing: there is no export file"),
    ]
    report = json.loads(doctor.render_json(checks))
    assert report == {
        "status": "warn",
        "checks": [
            {"name": "disk", "status": "ok", "detail": "9.0 GB free"},
            {"name": "export", "status": "warn", "detail": "missing: there is no export file"},
        ],
    }
    assert doctor.render_json(checks).count("\n") == 1


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A prepared host: configuration, a key, a time zone and an upgraded database."""
    real = Path(__file__).resolve().parents[2] / "config"
    monkeypatch.setenv("AI_BRIEFING_CONFIG", str(real))
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("AI_BRIEFING_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("AI_BRIEFING_TIMEZONE", "UTC")
    monkeypatch.delenv("AI_BRIEFING_EXPORT_DIR", raising=False)
    monkeypatch.delenv("AI_BRIEFING_FEEDBACK_DIR", raising=False)
    monkeypatch.setattr(cli, "current_time", lambda: NOW)
    arguments = ["--database", str(tmp_path / "data" / "briefing.sqlite3")]
    assert cli.main(["db", "upgrade", *arguments]) == 0
    return arguments


def report(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    code = cli.main(["doctor", "--json", *arguments])
    found = json.loads(capsys.readouterr().out)
    return code, {check["name"]: check for check in found["checks"]} | {"": found}


def test_a_prepared_host_passes_every_host_check(
    host: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exported(tmp_path / "data" / "export", as_bytes(briefing()))
    code, found = report(host, capsys)
    assert code == 0
    for name in ("api key", "time zone", "database", "data directory", "export directory"):
        assert found[name]["status"] == "ok", name
    assert found["export"]["status"] == "ok"
    assert "feedback directory" not in found
    assert FAKE_KEY not in json.dumps(found)


def test_before_the_first_run_the_missing_export_is_a_warning(
    host: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    code, found = report(host, capsys)
    assert code == 0
    assert found["export"]["status"] == "warn"
    assert found["export"]["detail"].startswith("missing: ")
    assert found["export directory"]["status"] == "ok"
    assert found[""]["status"] == "warn"


@pytest.mark.parametrize(
    ("data", "code", "reason"),
    [
        (b"{corrupted", 1, "not_json"),
        (as_bytes(briefing(local_date="2026-11-18")), 0, "stale"),
    ],
)
def test_a_corrupted_or_yesterdays_export_is_reported_as_such(
    host: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    data: bytes,
    code: int,
    reason: str,
) -> None:
    exported(tmp_path / "data" / "export", data)
    found_code, found = report(host, capsys)
    assert found_code == code
    assert found["export"]["detail"].startswith(f"{reason}: ")


def test_a_host_without_a_key_or_with_a_bad_setting_fails(
    host: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("AI_BRIEFING_TIMEZONE", "Nowhere/Invented")
    monkeypatch.setenv("AI_BRIEFING_FEEDBACK_DIR", str(tmp_path / "no-feedback"))
    code, found = report(host, capsys)
    assert code == 1
    assert found["api key"]["status"] == "fail"
    assert found["time zone"]["status"] == "fail"
    assert found["feedback directory"]["status"] == "fail"
    assert found[""]["status"] == "fail"


def test_the_plain_report_lists_the_new_checks(
    host: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert cli.main(["doctor", *host]) == 0
    out = capsys.readouterr().out
    for line in ("ok    api key", "ok    time zone", "ok    data directory", "warn  export "):
        assert line in out
