"""Whether an exported briefing is one a consumer should show (RFC §8.3 rule 1).

A consumer renders the export file only if it is present, is valid against the
``daily_briefing.v1`` contract, is for today in the time zone it states, and is not
``empty``. In every other case it leaves the briefing out and sends what it would have
sent anyway.

The rule is stated here once. ``doctor`` uses it to report on the current export, and the
contract fixtures for consumers are checked against it, so the guide, the fixtures and
this application cannot come to mean different things by "acceptable".

Nothing here reads a file or a clock: the caller passes the bytes and the time.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ai_briefing.briefings.contract import contract_validator, load_schema

RENDER, OMIT = "render", "omit"

ACCEPTED = "accepted"
MISSING = "missing"
TOO_LARGE = "too_large"
NOT_JSON = "not_json"
INVALID = "invalid"
STALE = "stale"
FUTURE = "future"
EMPTY = "empty"

CONTRACT = "daily_briefing.v1"
# A briefing is a few kilobytes. A consumer refuses a larger file before parsing it.
MAX_BYTES = 1_000_000


@dataclass(frozen=True)
class Acceptance:
    """What a consumer does with an export file, and why."""

    outcome: str
    reason: str
    detail: str

    @property
    def render(self) -> bool:
        return self.outcome == RENDER


def _omit(reason: str, detail: str) -> Acceptance:
    return Acceptance(OMIT, reason, detail)


def accept(data: bytes | None, now: datetime) -> Acceptance:
    """Apply the consumer's rule to the bytes of an export file. ``data`` is ``None`` when
    there is no file; ``now`` is an aware time."""
    if data is None:
        return _omit(MISSING, "there is no export file")
    if len(data) > MAX_BYTES:
        return _omit(TOO_LARGE, f"the file is larger than {MAX_BYTES} bytes")
    try:
        content = json.loads(data.decode("utf-8"))
    except ValueError:  # includes a file that is not UTF-8
        return _omit(NOT_JSON, "the file is not JSON")
    except RecursionError:
        return _omit(INVALID, "the file is nested too deeply to be a briefing")
    errors = sum(1 for _ in contract_validator(load_schema(CONTRACT)).iter_errors(content))
    if errors:
        # Only the count: an error message can quote the file, which holds source text.
        return _omit(INVALID, f"the file does not follow {CONTRACT} ({errors} error(s))")
    try:
        zone = ZoneInfo(content["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        return _omit(INVALID, "the file names a time zone that does not exist")
    day = date.fromisoformat(content["local_date"])
    today = now.astimezone(zone).date()
    if day < today:
        return _omit(STALE, f"the briefing is for {day}, and today is {today}")
    if day > today:
        return _omit(FUTURE, f"the briefing is for {day}, and today is {today}")
    if content["status"] == "empty":
        return _omit(EMPTY, f"the briefing for {day} is empty")
    return Acceptance(RENDER, ACCEPTED, f"{content['status']} briefing for {day}")
