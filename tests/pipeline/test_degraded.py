"""What an unattended morning produces when the budget or the provider gives out
(issue 2.6; RFC §7.2, §7.3; ADR-008 storage 4 and 5; ADR-009).

One test, at least, for each row of RFC §7.3's table, checking the stored briefing, its
status and reasons, and the file a consumer reads. Then the shedding order, and what a
re-run after a provider failure does and does not add.
"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine

from ai_briefing.briefings import baseline
from ai_briefing.briefings.acceptance import accept
from ai_briefing.briefings.compose import (
    BUDGET_REASON,
    MONTHLY_REASON,
    PROVIDER_REASON,
    UNASSESSED_MARK,
)
from ai_briefing.domain.enums import ModelTask
from ai_briefing.editorial.process import PROVIDER_GIVE_UP
from ai_briefing.llm.backends import BackendError, ModelRequest, ModelResponse
from ai_briefing.llm.budget import DAILY, MONTHLY, SHED, month_to_date, shed_for
from ai_briefing.llm.client import ModelClient
from ai_briefing.llm.config import ModelsConfig
from ai_briefing.llm.pricing import Usage
from ai_briefing.storage import queries, schema

from .conftest import CATALOGUE, HASH, HOSTILE_TITLE, NOW, ScriptedBackend, scripted
from .test_daily_run import (  # noqa: F401 - cli_day is a fixture
    cli_day,
    day,
    export_files,
    exports,
    row_counts,
    stored_briefing,
)
from .test_first_briefing import VALIDATOR, table

LATER = NOW + timedelta(minutes=15)  # the next timer of the morning window
MUCH_LATER = NOW + timedelta(minutes=30)


def budget(config: ModelsConfig, **changes: Any) -> ModelsConfig:
    return config.model_copy(update={"budget": config.budget.model_copy(update=changes)})


def calls(engine: Engine) -> list[tuple[str, str, str | None]]:
    """Every recorded call in order: its task, what came of it, and the kind of error."""
    return [(c["purpose"], c["status"], c["error_class"]) for c in table(engine, "llm_calls")]


def exported(engine: Engine) -> dict[str, Any]:
    """The file a consumer reads, checked against the contract and the acceptance rule."""
    data = (exports(engine) / "latest.json").read_bytes()
    content: dict[str, Any] = json.loads(data)
    assert list(VALIDATOR.iter_errors(content)) == []
    assert accept(data, NOW).reason in ("accepted", "empty")
    return content


def sent(backend: ScriptedBackend) -> int:
    return len(backend.requests)


def never_sent(engine: Engine) -> int:
    return sum(1 for _task, status, _error in calls(engine) if status == "budget_refused")


def down(_request: ModelRequest) -> ModelResponse:
    raise BackendError("APIConnectionError", "the provider call failed")


def down_after(answered: int) -> Any:
    """The provider answers this many assessment requests and then stops answering."""
    seen = {"assessments": 0}

    def answer(request: ModelRequest) -> ModelResponse:
        if "observations" in request.user:
            seen["assessments"] += 1
            if seen["assessments"] > answered:
                return down(request)
        return scripted(request)

    return answer


# --- Row 1: the day's allowance runs out --------------------------------------------------------


def test_when_the_days_allowance_runs_out_the_briefing_is_built_from_what_was_assessed(
    engine: Engine, config: ModelsConfig
) -> None:
    tight = budget(config, daily_allowance=Decimal("0.0028"))
    backend = ScriptedBackend()
    result, _ = day(engine, tight, backend)
    assert result.ok is True  # a spent budget is a result, not a failed stage
    assert 0 < result.stages["assess"]["assessed"] < 7
    stored = stored_briefing(engine)
    assert stored["status"] == "degraded"
    assert stored["degraded_reasons"] == [BUDGET_REASON]
    assert stored["stories"] or stored["watchlist"]
    # Only what was assessed is in it: nothing is marked unassessed on an ordinary day.
    assert UNASSESSED_MARK not in json.dumps(stored)
    assert exported(engine) == stored
    assert ("assessment", "budget_refused", DAILY) in calls(engine)
    # Refused calls are on record and were never sent; the rest were sent, each once.
    assert sent(backend) == len(calls(engine)) - never_sent(engine)
    assert month_to_date(engine, NOW) <= Decimal("0.0028")


# --- Row 2: the monthly cap is reached ----------------------------------------------------------


def monthly(config: ModelsConfig, cap: str) -> ModelsConfig:
    # A day's allowance above the cap, so the cap is what refuses.
    return budget(config, monthly_limit=Decimal(cap), daily_allowance=Decimal(1))


def test_at_the_monthly_cap_the_briefing_lists_unassessed_headlines_from_primary_sources(
    engine: Engine, config: ModelsConfig
) -> None:
    capped = monthly(config, "0.0001")
    backend = ScriptedBackend()
    result, _ = day(engine, capped, backend)
    assert result.ok is True
    assert sent(backend) == 0  # the cap refused the first call; nothing left the machine
    assert calls(engine)[0] == ("screening", "budget_refused", MONTHLY)
    stored = stored_briefing(engine)
    assert stored["status"] == "degraded"
    assert stored["degraded_reasons"] == [MONTHLY_REASON]
    assert stored["stories"] == []
    assert "concept_note" not in stored
    documents = {d["id"]: d for d in table(engine, "source_documents")}
    primary = {i for i, d in documents.items() if d["source_id"] == "papers"}
    assert len(stored["watchlist"]) == len(primary) == 6
    for item in stored["watchlist"]:
        # A marked title and a link, and nothing that says it was judged.
        assert set(item) == {"item_id", "headline", "url"}
        document = documents[int(item["item_id"].removeprefix("u"))]
        assert document["id"] in primary  # never a vendor's or a community source's
        assert item["headline"] == (UNASSESSED_MARK + document["title"])[:200]
        assert item["url"] == document["canonical_url"]  # the stored document's own link
    assert exported(engine) == stored
    assert month_to_date(engine, NOW) <= Decimal("0.0001")
    # No item of the briefing claims a decision: an unassessed headline has none.
    assert table(engine, "briefing_items") == []
    assert table(engine, "editorial_assessments") == []


def test_at_the_cap_assessed_stories_come_first_and_are_not_listed_again_as_unassessed(
    engine: Engine, config: ModelsConfig
) -> None:
    capped = monthly(config, "0.0028")  # room for screening and some assessments
    backend = ScriptedBackend()
    result, _ = day(engine, capped, backend)
    assert 0 < result.stages["assess"]["assessed"] < 7
    assert ("assessment", "budget_refused", MONTHLY) in calls(engine)
    stored = stored_briefing(engine)
    assert stored["status"] == "degraded"
    assert stored["degraded_reasons"] == [MONTHLY_REASON]
    marked = [w for w in stored["watchlist"] if w["headline"].startswith(UNASSESSED_MARK)]
    judged = [w for w in stored["watchlist"] if not w["headline"].startswith(UNASSESSED_MARK)]
    assert marked
    assert stored["watchlist"] == judged + marked  # judged watch items first
    assessed_documents = {
        row["document_id"]
        for row in table(engine, "story_documents")
        if row["story_id"] in {a["story_id"] for a in table(engine, "editorial_assessments")}
    }
    rejected = {
        d["document_id"] for d in table(engine, "screening_decisions") if d["outcome"] == "rejected"
    }
    listed = {int(w["item_id"].removeprefix("u")) for w in marked}
    assert not listed & assessed_documents  # nothing judged is also shown as unjudged
    assert not listed & rejected  # and nothing screening turned away
    for story in stored["stories"]:
        assert not story["headline"].startswith(UNASSESSED_MARK)
    assert exported(engine) == stored
    assert month_to_date(engine, NOW) <= Decimal("0.0028")
    assert sent(backend) == len(calls(engine)) - never_sent(engine)


def test_an_unassessed_headline_is_source_text_and_a_consumer_shows_it_as_text(
    engine: Engine, config: ModelsConfig
) -> None:
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "contracts" / "reference_consumer.py"
    spec = importlib.util.spec_from_file_location("reference_consumer", path)
    assert spec is not None
    assert spec.loader is not None
    consumer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(consumer)
    render_html = consumer.render_html

    day(engine, monthly(config, "0.0001"))
    stored = stored_briefing(engine)
    html = render_html(stored)
    assert html.count("Unassessed: ") == 6
    assert MONTHLY_REASON.split(".")[0] in html
    # A title is whatever the source wrote. Markup in one is shown, not obeyed.
    stored["watchlist"][0]["headline"] = UNASSESSED_MARK + HOSTILE_TITLE
    assert list(VALIDATOR.iter_errors(stored)) == []
    html = render_html(stored)
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_unassessed_headlines_stop_at_the_watchlist_limit_and_skip_repeated_titles() -> None:
    from datetime import date

    from ai_briefing.briefings.compose import build
    from ai_briefing.domain.records import SourceDocument

    def document(number: int, title: str, url: str | None = None) -> SourceDocument:
        return SourceDocument.model_validate(
            {
                "id": number,
                "source_id": "papers",
                "external_id": f"p-{number}",
                "canonical_url": url or f"https://papers.example.org/p-{number}",
                "title": title,
                "source_role": "primary",
                "first_seen_at": NOW,
            }
        )

    documents = [
        document(n, f"A wholly different subject number {n} " + "x" * n) for n in range(1, 15)
    ]
    documents.insert(1, document(50, documents[0].title))  # the same headline twice
    content, items = build(
        [],
        local_date=date(2026, 11, 19),
        timezone="UTC",
        generated_at=NOW,
        version=1,
        degraded_reasons=[MONTHLY_REASON],
        unassessed=documents,
    )
    assert items == []
    assert content["status"] == "degraded"
    ids = [w["item_id"] for w in content["watchlist"]]
    assert len(ids) == 10  # the contract's limit
    assert "u50" not in ids
    assert list(VALIDATOR.iter_errors(content)) == []
    # A very long title is cut to the contract's length, mark included.
    long = build(
        [],
        local_date=date(2026, 11, 19),
        timezone="UTC",
        generated_at=NOW,
        version=1,
        degraded_reasons=[MONTHLY_REASON],
        unassessed=[document(1, "T" * 290)],
    )[0]
    assert len(long["watchlist"][0]["headline"]) == 200
    assert long["watchlist"][0]["headline"].startswith(UNASSESSED_MARK)
    assert list(VALIDATOR.iter_errors(long)) == []


def test_at_the_cap_with_no_primary_headline_the_briefing_is_empty_and_says_why(
    engine: Engine, config: ModelsConfig
) -> None:
    from ai_briefing.briefings.compose import compose

    # The cap refuses a call on a day when nothing was collected to list.
    client = ModelClient(
        engine=engine,
        config=monthly(config, "0.0001"),
        backend=ScriptedBackend(),
        clock=lambda: NOW,
    )
    with engine.begin() as connection:
        job = connection.execute(
            schema.job_runs.insert()
            .values(
                job="screen",
                idempotency_key="screen:2026-11-19",
                started_at=NOW,
                ended_at=NOW,
                status="succeeded",
                counts="{}",
                application_version="0.0.0",
                configuration_hash=HASH,
            )
            .returning(schema.job_runs.c.id)
        ).scalar_one()
    from ai_briefing.editorial.contracts import ScreeningOutput

    refused = client.call(
        task=ModelTask.SCREENING,
        job_run_id=job,
        prompt_id="screening",
        system="s",
        user="{}",
        output_type=ScreeningOutput,
        max_output_tokens=100,
    )
    assert refused.call.error_class == MONTHLY
    from datetime import date

    with engine.begin() as connection:
        composed = compose(
            connection,
            CATALOGUE,
            local_date=date(2026, 11, 19),
            timezone="UTC",
            configuration_hash=HASH,
            now=NOW,
        )
    content = composed.briefing.document()
    assert content["status"] == "empty"
    assert content["degraded_reasons"] == [MONTHLY_REASON]
    assert list(VALIDATOR.iter_errors(content)) == []


# --- Row 3: the provider is unavailable ---------------------------------------------------------


def test_with_the_provider_down_the_run_completes_and_a_later_run_picks_up_where_it_stopped(
    engine: Engine, config: ModelsConfig
) -> None:
    first, _ = day(engine, config, ScriptedBackend(down))
    assert first.ok is True  # the provider being down fails no stage
    assert calls(engine) == [("screening", "failed", "APIConnectionError")]
    stored = stored_briefing(engine)
    assert (stored["briefing_id"], stored["status"]) == ("b-2026-11-19-1", "empty")
    assert stored["degraded_reasons"] == [PROVIDER_REASON]
    assert exported(engine) == stored

    # The next timer of the morning, with the provider back.
    backend = ScriptedBackend()
    second, _ = day(engine, config, backend, now=LATER)
    assert second.ok is True
    # Screening and assessment ran again; collection had finished and did not.
    assert "collect" in second.skipped
    assert "screen" not in second.skipped
    assert "assess" not in second.skipped
    assert second.stages["screen"]["screened"] == 9
    assert second.stages["assess"]["assessed"] == 7
    stored = stored_briefing(engine)
    assert (stored["briefing_id"], stored["status"]) == ("b-2026-11-19-2", "ready")
    assert stored["degraded_reasons"] == []
    assert exported(engine) == stored
    # One briefing version per attempt, and one record of each job for the day.
    assert [b["version"] for b in table(engine, "briefings")] == [1, 2]
    keys = [j["idempotency_key"] for j in table(engine, "job_runs")]
    assert len(keys) == len(set(keys))
    assert len(table(engine, "screening_decisions")) == 9
    assert len(table(engine, "editorial_assessments")) == 7

    # A third run finds the day complete: no stage runs, no call, no row, no new version.
    rows, files, asked = row_counts(engine), export_files(engine), sent(backend)
    third, _ = day(engine, config, backend, now=MUCH_LATER)
    assert {"screen", "assess"} <= set(third.skipped)
    assert row_counts(engine) == rows
    assert export_files(engine) == files
    assert sent(backend) == asked


def test_a_provider_that_fails_part_way_gives_a_degraded_briefing_from_what_was_assessed(
    engine: Engine, config: ModelsConfig
) -> None:
    first, _ = day(engine, config, ScriptedBackend(down_after(3)))
    assert first.ok is True
    assert first.stages["assess"]["assessed"] == 3
    failed = [c for c in calls(engine) if c[1] == "failed"]
    # It stops asking after a few failures in a row, and leaves the rest for the next run.
    assert failed == [("assessment", "failed", "APIConnectionError")] * PROVIDER_GIVE_UP
    stored = stored_briefing(engine)
    assert stored["status"] == "degraded"
    assert stored["degraded_reasons"] == [PROVIDER_REASON]
    assert stored["stories"] or stored["watchlist"]  # composed from the existing assessments
    assert UNASSESSED_MARK not in json.dumps(stored)
    assert exported(engine) == stored
    first_ids = [a["id"] for a in table(engine, "editorial_assessments")]

    backend = ScriptedBackend()
    second, _ = day(engine, config, backend, now=LATER)
    assert "screen" in second.skipped  # screening had finished
    assert "assess" not in second.skipped
    assert second.stages["assess"]["assessed"] == 4  # only the stories still unassessed
    assessments = table(engine, "editorial_assessments")
    assert [a["id"] for a in assessments][:3] == first_ids  # the first three are untouched
    assert len({a["story_id"] for a in assessments}) == len(assessments) == 7
    # No request was sent twice, and no story that had an assessment was sent again.
    packets = [r.user for r in backend.requests if "observations" in r.user]
    assert len(packets) == len(set(packets))
    titles = {d["id"]: d["title"] for d in table(engine, "source_documents")}
    already = {
        titles[row["document_id"]]
        for row in table(engine, "story_documents")
        if row["story_id"] in {a["story_id"] for a in assessments[:3]}
    }
    assert not [packet for packet in packets for title in already if json.dumps(title) in packet]
    stored = stored_briefing(engine)
    assert (stored["briefing_id"], stored["status"]) == ("b-2026-11-19-2", "ready")
    assert stored["degraded_reasons"] == []
    assert exported(engine) == stored


def test_a_provider_still_down_on_the_next_run_stores_no_second_version_and_tries_again(
    engine: Engine, config: ModelsConfig
) -> None:
    day(engine, config, ScriptedBackend(down))
    second, _ = day(engine, config, ScriptedBackend(down), now=LATER)
    assert "screen" not in second.skipped  # it tried again
    assert [c[1] for c in calls(engine)] == ["failed", "failed"]  # every failed call on record
    # The briefing would say the same thing, so no new version is stored.
    assert [b["version"] for b in table(engine, "briefings")] == [1]
    assert stored_briefing(engine)["degraded_reasons"] == [PROVIDER_REASON]
    day(engine, config, now=MUCH_LATER)
    assert stored_briefing(engine)["status"] == "ready"
    assert [b["version"] for b in table(engine, "briefings")] == [1, 2]


def test_an_answer_that_could_not_be_used_is_not_the_provider_being_down(
    engine: Engine, config: ModelsConfig
) -> None:
    def unusable(request: ModelRequest) -> ModelResponse:
        if "observations" in request.user and "sound paper" in request.user:
            return ModelResponse('{"not": "the shape"}', "end_turn", Usage(input_tokens=400))
        return scripted(request)

    day(engine, config, ScriptedBackend(unusable))
    assert ("assessment", "failed", "InvalidOutput") in calls(engine)
    stored = stored_briefing(engine)
    assert PROVIDER_REASON not in stored["degraded_reasons"]
    # Asking the same question again the same morning would get the same answer.
    second, _ = day(engine, config, now=LATER)
    assert {"screen", "assess"} <= set(second.skipped)


def test_which_failures_are_the_providers() -> None:
    assert queries.OUTPUT_ERRORS == ("InvalidOutput", "OutputTruncated")


# --- Row 4: nothing eligible --------------------------------------------------------------------


def test_a_day_with_nothing_eligible_is_empty_with_no_reason_and_is_still_exported(
    engine: Engine, config: ModelsConfig
) -> None:
    def nothing_relevant(request: ModelRequest) -> ModelResponse:
        payload = json.loads(request.user)
        answer = {
            "results": [
                {"id": item["id"], "relevance": 0, "reason": "Not relevant."}
                for item in payload["items"]
            ]
        }
        return ModelResponse(json.dumps(answer), "end_turn", Usage(input_tokens=400))

    result, _ = day(engine, config, ScriptedBackend(nothing_relevant))
    assert result.ok is True
    assert result.briefing_status == "empty"
    stored = stored_briefing(engine)
    assert (stored["status"], stored["degraded_reasons"]) == ("empty", [])
    assert (stored["stories"], stored["watchlist"]) == ([], [])
    content = exported(engine)
    assert content == stored
    # A consumer leaves the section out.
    assert accept((exports(engine) / "latest.json").read_bytes(), NOW).render is False


# --- The shedding order -------------------------------------------------------------------------


def test_the_configured_order_is_the_rfcs(config: ModelsConfig) -> None:
    assert config.budget.shed_order == (
        "experimental_judges",
        "baseline_digest",
        "escalated_assessment",
        "concept_note",
        "assessment",
        "screening",
    )


def test_under_a_budget_for_part_of_the_day_the_optional_calls_are_shed_first(
    engine: Engine, config: ModelsConfig
) -> None:
    tight = budget(config, daily_allowance=Decimal("0.0028"))
    backend = ScriptedBackend()
    day(engine, tight, backend)
    made = calls(engine)
    tasks = [task for task, _status, _error in made]
    # Screening first and in full, then assessments until the allowance refused one.
    assert tasks[0] == "screening"
    assert made[0][1] == "succeeded"
    assessments = [c for c in made if c[0] == "assessment"]
    assert [status for _t, status, _e in assessments[:-1]] == ["succeeded"] * (len(assessments) - 1)
    assert assessments[-1] == ("assessment", "budget_refused", DAILY)
    # The concept note is shed: asked for after an assessment was refused, it is refused
    # too, and never sent, though it is small enough that it would have fitted.
    assert made[-1] == ("concept_note", "budget_refused", SHED)
    assert not [r for r in backend.requests if '"stories"' in r.user]
    # So is the baseline, even under a budget with room for it.
    generated = baseline.generate(
        engine,
        CATALOGUE,
        ModelClient(engine=engine, config=config, backend=backend, clock=lambda: NOW),
        local_date=LATER.date(),
        timezone="UTC",
        application_version="0.0.0",
        configuration_hash=HASH,
        clock=lambda: NOW,
    )
    assert generated.briefing is None
    assert calls(engine)[-1] == ("baseline_digest", "budget_refused", SHED)
    assert not [r for r in backend.requests if '"documents"' in r.user]
    assert sent(backend) == len(calls(engine)) - never_sent(engine)
    assert month_to_date(engine, NOW) <= Decimal("0.0028")
    # Going without the optional calls is not, itself, a reason the briefing is degraded.
    assert stored_briefing(engine)["degraded_reasons"] == [BUDGET_REASON]


def test_the_most_relevant_stories_are_the_ones_assessed_before_the_budget_runs_out(
    engine: Engine, config: ModelsConfig
) -> None:
    def rated(request: ModelRequest) -> ModelResponse:
        payload = json.loads(request.user)
        if "items" not in payload:
            return scripted(request)
        answer = {
            "results": [
                {
                    "id": item["id"],
                    "relevance": 4 if "sound paper" in item["title"] else 2,
                    "reason": "Rated.",
                }
                for item in payload["items"]
            ]
        }
        text = json.dumps(answer)
        return ModelResponse(text, "end_turn", scripted(request).usage)

    tight = budget(config, daily_allowance=Decimal("0.0028"))
    day(engine, tight, ScriptedBackend(rated))
    assessed = {a["story_id"] for a in table(engine, "editorial_assessments")}
    assert 0 < len(assessed) < 7
    documents = {d["id"]: d["title"] for d in table(engine, "source_documents")}
    titles = {
        documents[row["document_id"]]
        for row in table(engine, "story_documents")
        if row["story_id"] in assessed
    }
    assert "A sound paper on retrieval" in titles  # the highest rated was not the one shed


@pytest.mark.parametrize(
    ("refused", "task", "shed"),
    [
        ("assessment", "concept_note", True),
        ("assessment", "baseline_digest", True),
        ("assessment", "escalated_assessment", True),
        ("screening", "assessment", True),
        ("concept_note", "baseline_digest", True),
        # A refusal never sheds its own kind, or a kind that is kept longer.
        ("assessment", "assessment", False),
        ("assessment", "screening", False),
        ("concept_note", "assessment", False),
        ("baseline_digest", "concept_note", False),
        ("baseline_digest", "screening", False),
    ],
)
def test_a_refusal_sheds_every_kind_of_call_that_is_shed_before_it(
    engine: Engine, config: ModelsConfig, refused: str, task: str, shed: bool
) -> None:
    record(engine, refused, "budget_refused", DAILY)
    assert shed_for(engine, config.budget, task, NOW) == (refused if shed else None)


def test_only_a_budget_refusal_made_today_sheds(engine: Engine, config: ModelsConfig) -> None:
    record(engine, "assessment", "failed", "APIConnectionError")
    record(engine, "assessment", "refused", None)
    assert shed_for(engine, config.budget, "concept_note", NOW) is None
    record(engine, "assessment", "budget_refused", DAILY, at=NOW - timedelta(days=1))
    assert shed_for(engine, config.budget, "concept_note", NOW) is None
    # A kind of call the order does not name is never shed by it.
    record(engine, "assessment", "budget_refused", DAILY)
    assert shed_for(engine, config.budget, "something_else", NOW) is None
    assert shed_for(engine, config.budget, "concept_note", NOW) == "assessment"


def record(engine: Engine, purpose: str, status: str, error: str | None, *, at: Any = NOW) -> None:
    tables = schema
    with engine.begin() as connection:
        job = connection.execute(
            tables.job_runs.insert()
            .values(
                job="test",
                idempotency_key=f"test:{purpose}:{status}:{at.isoformat()}",
                started_at=at,
                ended_at=at,
                status="succeeded",
                counts="{}",
                application_version="0.0.0",
                configuration_hash=HASH,
            )
            .returning(schema.job_runs.c.id)
        ).scalar_one()
        connection.execute(
            tables.llm_calls.insert().values(
                job_run_id=job,
                purpose=purpose,
                prompt_id="p",
                prompt_hash="0" * 64,
                provider="anthropic",
                model_id="claude-haiku-5-5",
                tokens_in=0,
                tokens_out=0,
                estimated_cost_usd=Decimal(0),
                price_table_version="t",
                status=status,
                error_class=error,
                retries=0,
                created_at=at,
            )
        )


# --- The command --------------------------------------------------------------------------------


def test_the_run_command_with_no_recorded_answers_reports_an_empty_day_and_can_be_run_again(
    cli_day: list[str],  # noqa: F811 - the fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_briefing.runtime import cli

    from .conftest import RECORDED

    cli.main(["db", "upgrade", *cli_day])
    capsys.readouterr()
    empty = tmp_path / "no-recordings"
    empty.mkdir()
    # Every call fails as an unreachable provider would: a result, exit 0, and a reason.
    assert cli.main(["run", "--replay", str(empty), *cli_day]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["briefing_status"] == "empty"
    # The same command at the next timer, with the answers there, finishes the day.
    monkeypatch.setattr(cli, "current_time", lambda: LATER)
    assert cli.main(["run", "--replay", str(RECORDED), *cli_day]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["briefing_status"] == "ready"
    assert "screen" not in second["already_run"]
    assert second["stages"]["assess"]["assessed"] == 7
