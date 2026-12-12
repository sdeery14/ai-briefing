"""``schemas/feedback_event.v1.schema.json`` accepts and rejects the example documents as
their manifest labels them (RFC §8.4, ADR-006).

The examples are published for the consumer that writes feedback files, so each is a plain
document and its label lives in ``manifest.json`` beside them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from ai_briefing.briefings.contract import contract_validator
from ai_briefing.domain.enums import FeedbackKind
from ai_briefing.domain.records import ITEM_FEEDBACK, MAX_FEEDBACK_NOTE_CHARS, NOTED_FEEDBACK
from ai_briefing.feedback import ingest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO_ROOT / "schemas" / "feedback_event.v1.schema.json"
EXAMPLES = Path(__file__).parent / "feedback_event_v1"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


SCHEMA: dict[str, Any] = read_json(SCHEMA_PATH)
MANIFEST: dict[str, Any] = read_json(EXAMPLES / "manifest.json")
VALIDATOR = contract_validator(SCHEMA)


def failures(document: Any) -> set[tuple[str, str]]:
    """Every (location, keyword) the document breaks."""
    return {
        ("".join(f"/{part}" for part in error.absolute_path), str(error.validator))
        for error in VALIDATOR.iter_errors(document)
    }


def test_the_schema_is_itself_valid_and_closed() -> None:
    Draft202012Validator.check_schema(SCHEMA)
    assert SCHEMA["properties"]["schema_version"] == {"const": "feedback_event.v1"}
    assert SCHEMA["additionalProperties"] is False
    assert ingest.SCHEMA_VERSION == "feedback_event.v1"


def test_every_string_has_a_maximum() -> None:
    strings = [
        SCHEMA["$defs"]["identifier"],
        SCHEMA["properties"]["note"],
        SCHEMA["properties"]["recorded_at"],
    ]
    assert all(node["type"] == "string" and node["maxLength"] > 0 for node in strings)
    for name in ("event_id", "briefing_id", "item_id"):
        assert SCHEMA["properties"][name]["$ref"] == "#/$defs/identifier"


def test_the_schema_matches_the_domain() -> None:
    assert set(SCHEMA["properties"]["kind"]["enum"]) == {kind.value for kind in FeedbackKind}
    assert SCHEMA["properties"]["note"]["maxLength"] == MAX_FEEDBACK_NOTE_CHARS
    needs_note, needs_item = SCHEMA["allOf"]
    assert set(needs_note["if"]["properties"]["kind"]["enum"]) == {k.value for k in NOTED_FEEDBACK}
    assert needs_note["then"] == {"required": ["note"]}
    assert set(needs_item["if"]["properties"]["kind"]["enum"]) == {k.value for k in ITEM_FEEDBACK}
    assert needs_item["then"] == {"required": ["item_id"]}


def test_the_longest_valid_event_fits_the_file_size_limit() -> None:
    # The size limit is applied before parsing, so it must never refuse a valid event,
    # even one whose note is all four-byte characters, each escaped.
    longest = {
        "schema_version": "feedback_event.v1",
        "event_id": "e" * 64,
        "briefing_id": "b" * 64,
        "item_id": "i" * 64,
        "kind": "note",
        "note": "\U0001f600" * MAX_FEEDBACK_NOTE_CHARS,
        "recorded_at": "2026-11-19T07:42:10.123456Z",
    }
    assert failures(longest) == set()
    assert len(json.dumps(longest, indent=2, ensure_ascii=False).encode()) <= ingest.MAX_BYTES


def test_the_manifest_lists_exactly_the_example_files() -> None:
    listed = [entry["file"] for entry in MANIFEST["valid"] + MANIFEST["invalid"]]
    assert len(listed) == len(set(listed))
    on_disk = {p.relative_to(EXAMPLES).as_posix() for p in EXAMPLES.rglob("*.json")}
    assert set(listed) | {"manifest.json"} == on_disk
    assert all(entry["file"].startswith("valid/") for entry in MANIFEST["valid"])
    assert all(entry["file"].startswith("invalid/") for entry in MANIFEST["invalid"])
    assert all(entry["shows"].strip() for entry in MANIFEST["valid"])
    assert MANIFEST["schema"] == SCHEMA_PATH.relative_to(REPO_ROOT).as_posix()


@pytest.mark.parametrize("entry", MANIFEST["valid"], ids=lambda e: e["file"])
def test_a_valid_example_validates(entry: dict[str, str]) -> None:
    document = read_json(EXAMPLES / entry["file"])
    assert failures(document) == set()
    assert ingest.validated(document) == document


@pytest.mark.parametrize("entry", MANIFEST["invalid"], ids=lambda e: e["file"])
def test_an_invalid_example_fails_for_its_stated_reason_only(entry: dict[str, str]) -> None:
    # Each example isolates one rule, so a consumer can tell which rule it is testing.
    document = read_json(EXAMPLES / entry["file"])
    found = failures(document)
    if entry["keyword"] == "pattern":
        # Text that is not shaped like a time also fails the time format at the same place.
        found.discard((entry["at"], "format"))
    assert found == {(entry["at"], entry["keyword"])}
    assert ingest.validated(document) == ingest.Rejected(ingest.INVALID)


def test_the_examples_cover_every_kind() -> None:
    kinds = {read_json(EXAMPLES / e["file"])["kind"] for e in MANIFEST["valid"]}
    assert kinds == {kind.value for kind in FeedbackKind}


@pytest.mark.parametrize("document", [None, [], "text", 3, {"kind": "useful"}])
def test_anything_that_is_not_an_event_is_invalid(document: Any) -> None:
    assert ingest.validated(document) == ingest.Rejected(ingest.INVALID)


def test_a_note_of_only_spaces_is_refused() -> None:
    document = read_json(EXAMPLES / "valid" / "note_on_the_briefing.json")
    assert ingest.validated({**document, "note": "   \n "}) == ingest.Rejected(ingest.INVALID)
