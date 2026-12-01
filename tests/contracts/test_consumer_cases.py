"""The consumer cases published for ``daily_briefing.v1`` (issue 2.5; RFC §8.3, ADR-006).

``daily_briefing_v1_consumer/cases.json`` says, for an export file at a moment, whether a consumer shows
the briefing and why not. Three statements of that rule must agree on every case: the
cases file, the application's own :func:`ai_briefing.briefings.acceptance.accept`, and
the standalone reference consumer published beside the fixtures.

The reference renderer is also checked for the two things a consumer must never get
wrong: text is escaped, and only plain web addresses become links.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from ai_briefing.briefings import acceptance

from . import reference_consumer

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = Path(__file__).parent
EXAMPLES = CONTRACTS / "daily_briefing_v1"
GUIDE = REPO_ROOT / "docs" / "integration" / "home-assistant-consumer.md"
SCHEMA: dict[str, Any] = json.loads(
    (REPO_ROOT / "schemas" / "daily_briefing.v1.schema.json").read_text(encoding="utf-8")
)
MANIFEST: dict[str, Any] = json.loads((EXAMPLES / "manifest.json").read_text(encoding="utf-8"))
PUBLISHED: dict[str, Any] = json.loads(
    (CONTRACTS / "daily_briefing_v1_consumer" / "cases.json").read_text(encoding="utf-8")
)
REASONS = {
    acceptance.ACCEPTED,
    acceptance.MISSING,
    acceptance.TOO_LARGE,
    acceptance.NOT_JSON,
    acceptance.INVALID,
    acceptance.STALE,
    acceptance.FUTURE,
    acceptance.EMPTY,
}


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def contents(file: str | None) -> bytes | None:
    return None if file is None else (CONTRACTS / file).read_bytes()


def every_case() -> list[tuple[str, str | None, str, str, str]]:
    """The named cases, then every example document at the default moment."""
    cases = [
        (c["name"], c["file"], c["now"], c["outcome"], c["reason"]) for c in PUBLISHED["cases"]
    ]
    at = PUBLISHED["default_now"]
    for entry in MANIFEST["valid"]:
        status = json.loads((EXAMPLES / entry["file"]).read_text(encoding="utf-8"))["status"]
        expected = ("omit", "empty") if status == "empty" else ("render", "accepted")
        cases.append((entry["file"], f"daily_briefing_v1/{entry['file']}", at, *expected))
    for entry in MANIFEST["invalid"]:
        file = f"daily_briefing_v1/{entry['file']}"
        cases.append((entry["file"], file, at, "omit", "invalid"))
    return cases


CASES = every_case()


def test_the_cases_file_is_well_formed() -> None:
    names = [case["name"] for case in PUBLISHED["cases"]]
    assert len(names) == len(set(names))
    for case in PUBLISHED["cases"]:
        assert set(case) == {"name", "file", "now", "outcome", "reason"}
        assert case["outcome"] in ("render", "omit")
        assert case["reason"] in REASONS
        assert (case["outcome"] == "render") == (case["reason"] == "accepted")
        assert moment(case["now"]).tzinfo is not None
        assert case["file"] is None or (CONTRACTS / case["file"]).is_file()
    # Every reason a file on disk can produce has a named case. `too_large` is made in
    # a test instead of being stored as a megabyte of fixture.
    assert {case["reason"] for case in PUBLISHED["cases"]} == REASONS - {acceptance.TOO_LARGE}


@pytest.mark.parametrize(("name", "file", "now", "outcome", "reason"), CASES)
def test_the_application_and_the_reference_consumer_agree_with_every_case(
    name: str, file: str | None, now: str, outcome: str, reason: str
) -> None:
    data, at = contents(file), moment(now)
    verdict = acceptance.accept(data, at)
    assert (verdict.outcome, verdict.reason) == (outcome, reason), name
    assert reference_consumer.decide(data, at, SCHEMA) == (outcome, reason), name


def test_an_oversized_file_is_left_out_by_both() -> None:
    data = b" " * (acceptance.MAX_BYTES + 1)
    at = moment(PUBLISHED["default_now"])
    assert acceptance.accept(data, at).reason == acceptance.TOO_LARGE
    assert reference_consumer.decide(data, at, SCHEMA) == ("omit", "too_large")
    assert reference_consumer.MAX_BYTES == acceptance.MAX_BYTES


def test_a_file_nested_too_deeply_is_left_out_by_both() -> None:
    data = b"[" * 100_000 + b"]" * 100_000
    at = moment(PUBLISHED["default_now"])
    assert acceptance.accept(data, at).reason == acceptance.INVALID
    assert reference_consumer.decide(data, at, SCHEMA) == ("omit", "invalid")


def test_the_reference_consumer_does_not_depend_on_this_package() -> None:
    source = Path(reference_consumer.__file__).read_text(encoding="utf-8")
    imported = re.findall(r"^(?:from|import) (\S+)", source, flags=re.MULTILINE)
    assert "ai_briefing" not in " ".join(imported)
    assert {name.split(".")[0] for name in imported} <= {
        "__future__",
        "json",
        "re",
        "datetime",
        "html",
        "typing",
        "zoneinfo",
        "jsonschema",
    }


# --- rendering --------------------------------------------------------------------------------


class Page(HTMLParser):
    """What a browser or mail client would make of the fragment."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []
        self.links: list[str] = []
        self.attributes: set[str] = set()
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        self.attributes.update(name for name, _ in attrs)
        self.links += [value or "" for name, value in attrs if name == "href"]

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def page(file: str) -> tuple[Page, dict[str, Any]]:
    content = json.loads((EXAMPLES / file).read_text(encoding="utf-8"))
    parsed = Page()
    parsed.feed(reference_consumer.render_html(content))
    return parsed, content


RENDERED = [
    entry["file"]
    for entry in MANIFEST["valid"]
    if json.loads((EXAMPLES / entry["file"]).read_text(encoding="utf-8"))["status"] != "empty"
]
ALLOWED_TAGS = {"section", "h2", "h3", "p", "em", "small", "strong", "ul", "li", "a"}


@pytest.mark.parametrize("file", RENDERED)
def test_a_rendered_briefing_has_only_the_renderers_own_markup(file: str) -> None:
    parsed, _content = page(file)
    assert set(parsed.tags) <= ALLOWED_TAGS
    assert parsed.attributes <= {"href", "rel"}


@pytest.mark.parametrize("file", RENDERED)
def test_every_link_is_a_plain_web_address_from_the_briefing(file: str) -> None:
    parsed, content = page(file)
    known = {e["url"] for s in content["stories"] for e in s["evidence"]}
    known |= {item["url"] for item in content["watchlist"]}
    assert set(parsed.links) == known
    for address in parsed.links:
        assert address.startswith(("https://", "http://"))


@pytest.mark.parametrize("file", RENDERED)
def test_every_field_a_reader_needs_is_shown(file: str) -> None:
    parsed, content = page(file)
    shown = " ".join(" ".join(parsed.text).split())

    def flat(text: str) -> str:
        return " ".join(text.split())

    for story in content["stories"]:
        for field in ("headline", "summary", "why_it_matters", "class", "confidence"):
            assert flat(story[field]) in shown
        for evidence in story["evidence"]:
            assert flat(evidence["title"]) in shown
            assert flat(evidence["source_name"]) in shown
    for item in content["watchlist"]:
        assert flat(item["headline"]) in shown
    for reason in content["degraded_reasons"]:
        assert flat(reason) in shown
    if "concept_note" in content:
        assert flat(content["concept_note"]["body"]) in shown


def test_text_that_looks_like_markup_is_shown_as_text() -> None:
    parsed, content = page("valid/ready_text_with_markup.json")
    assert "script" not in parsed.tags
    assert "b" not in parsed.tags
    shown = " ".join(parsed.text)
    # The reader sees the characters, exactly as the source wrote them.
    assert content["stories"][0]["headline"] in shown
    assert "<script>" in shown
    fragment = reference_consumer.render_html(content)
    assert "<script>" not in fragment
    assert "&lt;script&gt;" in fragment


def test_an_address_that_is_not_a_web_address_never_becomes_a_link() -> None:
    content = json.loads((EXAMPLES / "valid/ready_minimal.json").read_text(encoding="utf-8"))
    hostile = 'javascript:alert(1)"><script>x</script>'
    for evidence in content["stories"][0]["evidence"]:
        evidence["url"] = hostile
    content["watchlist"] = [{"item_id": "w1", "headline": "A claim", "url": "file:///etc/passwd"}]
    parsed = Page()
    parsed.feed(reference_consumer.render_html(content))
    assert parsed.links == []
    assert "script" not in parsed.tags


def test_an_address_cannot_break_out_of_its_attribute() -> None:
    content = json.loads((EXAMPLES / "valid/ready_minimal.json").read_text(encoding="utf-8"))
    awkward = "https://example.org/a?x='onmouseover='y&z=1"
    content["stories"][0]["evidence"] = [dict(content["stories"][0]["evidence"][0], url=awkward)]
    parsed = Page()
    parsed.feed(reference_consumer.render_html(content))
    assert parsed.links == [awkward]
    assert parsed.attributes <= {"href", "rel"}


# --- the guide --------------------------------------------------------------------------------


def test_the_guide_names_every_reason_and_every_rule() -> None:
    guide = GUIDE.read_text(encoding="utf-8")
    for reason in sorted(REASONS):
        assert f"`{reason}`" in guide, reason
    for path in (
        "schemas/daily_briefing.v1.schema.json",
        "tests/contracts/daily_briefing_v1_consumer/cases.json",
        "tests/contracts/daily_briefing_v1/manifest.json",
        "tests/contracts/reference_consumer.py",
    ):
        assert path in guide
        assert (REPO_ROOT / path).is_file()
    assert str(acceptance.MAX_BYTES // 1_000_000) + " MB" in guide


def test_the_guides_relative_links_resolve() -> None:
    guide = GUIDE.read_text(encoding="utf-8")
    targets = re.findall(r"\]\((?!https?://|#)([^)#]+)(?:#[^)]*)?\)", guide)
    assert targets
    for target in targets:
        assert (GUIDE.parent / target).resolve().exists(), target


def test_the_guide_holds_nothing_private() -> None:
    guide = GUIDE.read_text(encoding="utf-8")
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", guide)  # no address
    assert "@" not in guide.replace("@sha256", "")  # no email address or handle
    assert "/home/" not in guide
    assert "C:\\" not in guide
