"""The baseline digest as an optional stage of the day's run (issue 2.9; RFC §1.1, §7.3).

Off unless asked for. When on, one command makes both arms of the blind comparison, and
nothing that happens to the baseline changes the briefing, the export or the run's result.
"""

from __future__ import annotations

import io
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine

from ai_briefing.briefings import baseline
from ai_briefing.llm.backends import BackendError, ModelRequest, ModelResponse
from ai_briefing.llm.client import ModelClient
from ai_briefing.llm.config import ModelsConfig
from ai_briefing.llm.pricing import Usage
from ai_briefing.runtime import cli
from ai_briefing.runtime.daily import STAGES, STAGES_WITH_BASELINE, DayResult, run_day
from ai_briefing.runtime.logs import JsonLog

from .conftest import (
    CATALOGUE,
    HASH,
    MODEL_ID,
    NOW,
    RECORDED,
    FakeTransport,
    ScriptedBackend,
    make_fetcher,
    scripted,
)
from .test_daily_run import cli_day, export_files, exports, row_counts  # noqa: F401
from .test_first_briefing import table

DAY = date(2026, 11, 19)


def day(
    engine: Engine,
    config: ModelsConfig,
    backend: Any = None,
    *,
    with_baseline: bool = True,
    now: datetime = NOW,
) -> tuple[DayResult, list[dict[str, Any]]]:
    stream = io.StringIO()
    result = run_day(
        engine,
        CATALOGUE,
        ModelClient(
            engine=engine, config=config, backend=backend or ScriptedBackend(), clock=lambda: now
        ),
        make_fetcher(FakeTransport()),
        model_id=MODEL_ID,
        local_date=DAY,
        timezone="UTC",
        application_version="0.0.0",
        configuration_hash=HASH,
        export_to=exports(engine),
        log=JsonLog(stream, clock=lambda: now),
        with_baseline=with_baseline,
        clock=lambda: now,
    )
    return result, [json.loads(line) for line in stream.getvalue().splitlines()]


def briefings(engine: Engine, variant: str) -> list[dict[str, Any]]:
    return [b for b in table(engine, "briefings") if b["variant"] == variant]


def baseline_calls(engine: Engine) -> list[str]:
    return [c["status"] for c in table(engine, "llm_calls") if c["purpose"] == "baseline_digest"]


def no_baseline_answer(request: ModelRequest) -> ModelResponse:
    """The model answers everything except the baseline digest."""
    if '"documents"' in request.user:
        raise BackendError("APIConnectionError", "the provider call failed")
    return scripted(request)


# --- On -----------------------------------------------------------------------------------------


def test_the_stage_order_puts_the_baseline_after_the_export_and_before_the_purge() -> None:
    assert STAGES_WITH_BASELINE == (
        "collect",
        "screen",
        "fetch-bodies",
        "assess",
        "briefing",
        "export",
        "baseline",
        "purge",
    )
    assert tuple(s for s in STAGES_WITH_BASELINE if s != "baseline") == STAGES


def test_with_the_setting_on_one_run_stores_one_briefing_and_one_baseline(
    engine: Engine, config: ModelsConfig
) -> None:
    result, lines = day(engine, config)
    assert result.ok is True
    assert list(result.stages) == list(STAGES_WITH_BASELINE)
    assert result.stages["baseline"] == {"stored": 1}
    assert len(briefings(engine, "pipeline")) == 1
    (digest,) = briefings(engine, "baseline")
    assert json.loads(digest["content"])["status"] == "ready"
    assert baseline_calls(engine) == ["succeeded"]
    started = [line["stage"] for line in lines if line["event"] == "stage.start"]
    assert started == list(STAGES_WITH_BASELINE)
    # The run's result is the pipeline's briefing, never the baseline.
    assert (result.briefing_id, result.briefing_status) == ("b-2026-11-19-1", "ready")


def test_a_second_run_adds_nothing(engine: Engine, config: ModelsConfig) -> None:
    backend = ScriptedBackend()
    day(engine, config, backend)
    rows, asked, files = row_counts(engine), len(backend.requests), export_files(engine)
    again, _ = day(engine, config, backend, now=NOW + timedelta(minutes=15))
    assert again.ok is True
    assert again.skipped == list(STAGES_WITH_BASELINE)
    assert again.stages["baseline"] == {"stored": 0}
    assert row_counts(engine) == rows
    assert len(backend.requests) == asked  # no second call for the baseline or anything else
    assert export_files(engine) == files
    assert len(briefings(engine, "baseline")) == 1


def test_the_baseline_is_made_after_the_export_is_written(
    engine: Engine, config: ModelsConfig
) -> None:
    seen: list[bool] = []

    def watching(request: ModelRequest) -> ModelResponse:
        if '"documents"' in request.user:
            seen.append((exports(engine) / "latest.json").is_file())
        return scripted(request)

    day(engine, config, ScriptedBackend(watching))
    assert seen == [True]


# --- Off ----------------------------------------------------------------------------------------


def test_with_the_setting_off_the_day_is_exactly_as_before(
    engine: Engine, config: ModelsConfig, tmp_path: Path
) -> None:
    backend = ScriptedBackend()
    result, lines = day(engine, config, backend, with_baseline=False)
    assert list(result.stages) == list(STAGES)
    assert briefings(engine, "baseline") == []
    assert baseline_calls(engine) == []
    assert [j for j in table(engine, "job_runs") if j["job"] == "baseline"] == []
    assert not [r for r in backend.requests if '"documents"' in r.user]
    assert "baseline" not in json.dumps(lines)


def test_the_briefing_and_the_export_are_the_same_with_and_without_the_baseline(
    engine: Engine, config: ModelsConfig
) -> None:
    day(engine, config, with_baseline=False)
    before = export_files(engine)
    (stored,) = briefings(engine, "pipeline")
    # The same day, now with the baseline: it is added, and nothing else moves.
    result, _ = day(engine, config, now=NOW + timedelta(minutes=15))
    assert result.stages["baseline"] == {"stored": 1}
    assert export_files(engine) == before
    assert briefings(engine, "pipeline") == [stored]


# --- When the baseline cannot be made -----------------------------------------------------------


def test_a_failing_baseline_call_leaves_the_briefing_the_export_and_the_result_in_place(
    engine: Engine, config: ModelsConfig
) -> None:
    result, lines = day(engine, config, ScriptedBackend(no_baseline_answer))
    assert result.ok is True
    assert result.failed == {}
    assert result.stages["baseline"] == {"stored": 0, "without_answer": 1}
    assert (result.briefing_id, result.briefing_status) == ("b-2026-11-19-1", "ready")
    assert len(briefings(engine, "pipeline")) == 1
    assert briefings(engine, "baseline") == []
    assert (exports(engine) / "latest.json").is_file()
    assert baseline_calls(engine) == ["failed"]  # the failed call is on record
    # The purge still ran after it, and the log says what happened without a failed stage.
    assert list(result.stages)[-1] == "purge"
    events = [line["event"] for line in lines]
    assert "baseline.not_stored" in events
    assert "stage.failed" not in events
    assert lines[-1]["ok"] is True
    # A later run the same day, with the provider back, makes it then.
    later, _ = day(engine, config, now=NOW + timedelta(minutes=15))
    assert later.stages["baseline"] == {"stored": 1}
    assert baseline_calls(engine) == ["failed", "succeeded"]
    assert len(briefings(engine, "baseline")) == 1


def test_a_refusal_by_the_model_is_recorded_and_its_explanation_is_never_logged(
    engine: Engine, config: ModelsConfig
) -> None:
    explanation = "I cannot summarise this: SECRET SOURCE TEXT quoted back by the model"

    def declining(request: ModelRequest) -> ModelResponse:
        if '"documents"' in request.user:
            return ModelResponse(
                text="", stop_reason="refusal", usage=Usage(), refusal_explanation=explanation
            )
        return scripted(request)

    result, lines = day(engine, config, ScriptedBackend(declining))
    assert result.ok is True
    assert result.stages["baseline"] == {"stored": 0, "without_answer": 1}
    assert baseline_calls(engine) == ["refused"]
    (line,) = [line for line in lines if line["event"] == "baseline.not_stored"]
    # The day and nothing else: the reason is the model's own words and stays out.
    assert set(line) == {"ts", "event", "day"}
    logged = json.dumps(lines)
    assert "SECRET SOURCE TEXT" not in logged
    assert "cannot summarise" not in logged


def test_a_baseline_refused_by_the_budget_is_recorded_and_the_day_is_unchanged(
    engine: Engine, config: ModelsConfig
) -> None:
    day(engine, config, with_baseline=False)
    files = export_files(engine)
    spent = config.model_copy(
        update={"budget": config.budget.model_copy(update={"daily_allowance": Decimal("0.0001")})}
    )
    backend = ScriptedBackend()
    result, _ = day(engine, spent, backend, now=NOW + timedelta(minutes=15))
    assert result.ok is True
    assert result.stages["baseline"] == {"stored": 0, "without_answer": 1}
    assert baseline_calls(engine) == ["budget_refused"]
    assert not [r for r in backend.requests if '"documents"' in r.user]  # nothing was sent
    assert export_files(engine) == files


def test_an_error_inside_the_baseline_is_logged_by_kind_and_fails_nothing(
    engine: Engine, config: ModelsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> baseline.Generated:
        raise RuntimeError("something quoting a source: SECRET SOURCE TEXT")

    monkeypatch.setattr(baseline, "generate", broken)
    result, lines = day(engine, config)
    assert result.ok is True
    assert result.stages["baseline"] == {"stored": 0, "failed": 1}
    assert result.briefing_status == "ready"
    (line,) = [line for line in lines if line["event"] == "baseline.failed"]
    assert line["error_class"] == "RuntimeError"
    assert "SECRET SOURCE TEXT" not in json.dumps(lines)
    assert list(result.stages)[-1] == "purge"


def test_after_a_failed_stage_the_baseline_waits_for_the_run_that_mends_it(
    engine: Engine, config: ModelsConfig
) -> None:
    def broken(request: ModelRequest) -> ModelResponse:
        if "items" in request.user:
            raise RuntimeError("down")
        return scripted(request)

    backend = ScriptedBackend(broken)
    first, _ = day(engine, config, backend)
    assert first.failed == {"screen": "RuntimeError"}  # the baseline is not among them
    assert first.stages["baseline"] == {"stored": 0, "waiting_for_failed_stage": 1}
    # A day has one baseline, so it is not made from a day a stage did not finish.
    assert briefings(engine, "baseline") == []
    assert baseline_calls(engine) == []
    assert not [r for r in backend.requests if '"documents"' in r.user]
    second, _ = day(engine, config, now=NOW + timedelta(minutes=15))
    assert second.ok is True
    assert second.stages["baseline"] == {"stored": 1}
    assert len(briefings(engine, "baseline")) == 1


# --- The command --------------------------------------------------------------------------------


def run_command(
    cli_day: list[str],  # noqa: F811 - the fixture
    capsys: pytest.CaptureFixture[str],
    recordings: Path = RECORDED,
) -> tuple[int, dict[str, Any], str]:
    status = cli.main(["run", "--replay", str(recordings), *cli_day])
    captured = capsys.readouterr()
    return status, json.loads(captured.out), captured.err


@pytest.mark.parametrize("value", ["1", "true", " ON ", "yes"])
def test_the_setting_switches_the_stage_on_for_the_run_command(
    cli_day: list[str],  # noqa: F811 - the fixture
    value: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli.main(["db", "upgrade", *cli_day])
    capsys.readouterr()
    monkeypatch.setenv("AI_BRIEFING_BASELINE", value)
    status, summary, _ = run_command(cli_day, capsys)
    assert status == 0
    assert list(summary["stages"]) == sorted(STAGES_WITH_BASELINE)
    assert summary["stages"]["baseline"] == {"stored": 1}
    # The digest is not printed or logged: reading it would spoil the blind comparison.
    assert "Baseline:" not in json.dumps(summary)
    # One scheduled command a day has made both arms: the comparison can now be run.
    status, again, _ = run_command(cli_day, capsys)
    assert status == 0
    assert again["already_run"] == list(STAGES_WITH_BASELINE)
    assert again["stages"]["baseline"] == {"stored": 0}
    assert cli.main(["baseline", "generate", "--replay", str(RECORDED), *cli_day]) == 0
    assert json.loads(capsys.readouterr().out)["created"] is False


@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no"])
def test_without_the_setting_the_run_command_makes_no_baseline(
    cli_day: list[str],  # noqa: F811 - the fixture
    value: str | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli.main(["db", "upgrade", *cli_day])
    capsys.readouterr()
    if value is None:
        monkeypatch.delenv("AI_BRIEFING_BASELINE", raising=False)
    else:
        monkeypatch.setenv("AI_BRIEFING_BASELINE", value)
    status, summary, err = run_command(cli_day, capsys)
    assert status == 0
    assert list(summary["stages"]) == sorted(STAGES)
    assert "AI_BRIEFING_BASELINE" not in err


def test_an_unclear_setting_makes_no_baseline_says_so_and_does_not_stop_the_day(
    cli_day: list[str],  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli.main(["db", "upgrade", *cli_day])
    capsys.readouterr()
    monkeypatch.setenv("AI_BRIEFING_BASELINE", "sometimes")
    status, summary, err = run_command(cli_day, capsys)
    assert status == 0
    assert summary["briefing_status"] == "ready"
    assert "baseline" not in summary["stages"]
    assert "AI_BRIEFING_BASELINE is not 1 or 0; no baseline is made" in err
    assert "sometimes" not in err


def test_the_exit_status_is_what_it_would_be_without_the_baseline(
    cli_day: list[str],  # noqa: F811 - the fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli.main(["db", "upgrade", *cli_day])
    capsys.readouterr()
    # Recordings with every answer but the baseline's: that one call fails.
    partial = tmp_path / "recordings"
    partial.mkdir()
    for recording in RECORDED.iterdir():
        if "baseline" not in recording.name:
            (partial / recording.name).write_bytes(recording.read_bytes())
    monkeypatch.setenv("AI_BRIEFING_BASELINE", "1")
    status, summary, _ = run_command(cli_day, capsys, partial)
    assert status == 0
    assert (summary["ok"], summary["failed"]) == (True, {})
    assert summary["briefing_status"] == "ready"
    assert summary["stages"]["baseline"] == {"stored": 0, "without_answer": 1}
    assert summary["stages"]["export"]["exported"] == 1
