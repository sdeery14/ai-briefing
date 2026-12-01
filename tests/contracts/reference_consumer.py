"""A reference consumer of ``daily_briefing.v1``: decide, then render (RFC §8.3, ADR-006).

This file is an example for whoever writes a real consumer, such as the Home Assistant
integration that sends the morning email. It is deliberately standalone: it imports
nothing from ``ai_briefing``, only the standard library and ``jsonschema``, so it can be
read and adapted somewhere this package is not installed.

It is not imported by the application. The tests beside it check that it agrees with the
application's own statement of the rule on every published case, so the example cannot
drift from the contract.

Two functions matter:

- :func:`decide` answers whether to show the briefing at all, and why not.
- :func:`render_html` turns an accepted briefing into an HTML fragment, escaping every
  piece of text.

A consumer calls ``decide`` and, only when it says ``render``, ``render_html``. Whatever
goes wrong, including an exception from either, the consumer leaves the briefing out
and sends what it would have sent anyway.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from html import escape
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jsonschema import Draft202012Validator, FormatChecker

MAX_BYTES = 1_000_000
WEB_URL = re.compile(r'^https?://[^\s<>"]+$')

# JSON Schema does not assert `format` unless told to, and a pattern cannot tell that
# 31 February is not a date. The contract is the schema and these two checks.
FORMATS = FormatChecker(formats=())


@FORMATS.checks("date", raises=ValueError)
def _is_calendar_date(value: object) -> bool:
    if isinstance(value, str):
        date.fromisoformat(value)
    return True


@FORMATS.checks("date-time", raises=ValueError)
def _is_real_instant(value: object) -> bool:
    if isinstance(value, str):
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    return True


def decide(data: bytes | None, now: datetime, schema: dict[str, Any]) -> tuple[str, str]:
    """``("render", "accepted")``, or ``("omit", reason)``.

    ``data`` is the bytes of ``latest.json``, or ``None`` when there is no file. ``now``
    is the current time, with a time zone. ``schema`` is the parsed
    ``daily_briefing.v1.schema.json``.
    """
    if data is None:
        return "omit", "missing"
    if len(data) > MAX_BYTES:
        return "omit", "too_large"
    try:
        content = json.loads(data.decode("utf-8"))
    except ValueError:
        return "omit", "not_json"
    except RecursionError:
        return "omit", "invalid"
    validator = Draft202012Validator(schema, format_checker=FORMATS)
    if next(validator.iter_errors(content), None) is not None:
        return "omit", "invalid"
    try:
        zone = ZoneInfo(content["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        return "omit", "invalid"
    # "Today" is today where the briefing says it was written for.
    day = date.fromisoformat(content["local_date"])
    today = now.astimezone(zone).date()
    if day < today:
        return "omit", "stale"
    if day > today:
        return "omit", "future"
    if content["status"] == "empty":
        return "omit", "empty"
    return "render", "accepted"


def _link(label: str, url: str) -> str:
    """A link for a plain web address; otherwise the label alone. The schema already
    allows only http and https, and the consumer checks again before writing an href."""
    if not WEB_URL.fullmatch(url):
        return escape(label)
    return f'<a href="{escape(url, quote=True)}" rel="noopener noreferrer">{escape(label)}</a>'


def render_html(content: dict[str, Any]) -> str:
    """An accepted briefing as an HTML fragment. Every string is escaped: the text came
    from web pages and a model, so it may look like markup and must never act as it."""
    parts = ["<section>", "<h2>AI Briefing</h2>"]
    for reason in content["degraded_reasons"]:
        parts.append(f"<p><em>Note: {escape(reason)}</em></p>")
    for story in content["stories"]:
        count = int(story["independent_source_count"])
        parts += [
            f"<h3>{escape(story['headline'])}</h3>",
            f"<p><small>{escape(story['class'])}, {escape(story['confidence'])} confidence, "
            f"{count} independent source(s)</small></p>",
            f"<p>{escape(story['summary'])}</p>",
            f"<p><strong>Why it matters:</strong> {escape(story['why_it_matters'])}</p>",
            "<ul>",
        ]
        for evidence in story["evidence"]:
            parts.append(
                f"<li>{_link(evidence['title'], evidence['url'])} "
                f"({escape(evidence['source_name'])}, {escape(evidence['source_role'])})</li>"
            )
        parts.append("</ul>")
    if content["watchlist"]:
        parts += ["<h3>Worth watching</h3>", "<p>Not yet well supported.</p>", "<ul>"]
        for item in content["watchlist"]:
            parts.append(f"<li>{_link(item['headline'], item['url'])}</li>")
        parts.append("</ul>")
    note = content.get("concept_note")
    if note:
        parts += [
            f"<h3>Background: {escape(note['title'])}</h3>",
            f"<p>{escape(note['body'])}</p>",
            "<p><small>Written by a model as background. It is not a source.</small></p>",
        ]
    parts.append("</section>")
    return "\n".join(parts) + "\n"
