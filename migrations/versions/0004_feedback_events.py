"""Feedback events: what a reader said about a briefing or one of its items (M2 issue 2.7,
ADR-006, RFC §8.4).

Append-only, like the rest of the history: an event is never updated or deleted. One row
per event ID, however often the event's file is read.

Revision ID: 0004_feedback_events
Revises: 0003_comparison_judgments
Create Date: 2026-12-03
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0004_feedback_events"
down_revision: str | None = "0003_comparison_judgments"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None

TRIGGERS: dict[str, str] = {
    "feedback_events_no_update": (
        "CREATE TRIGGER feedback_events_no_update BEFORE UPDATE ON feedback_events "
        "FOR EACH ROW BEGIN SELECT RAISE(ABORT, "
        "'feedback_events is append-only: a row is never updated'); END"
    ),
    "feedback_events_no_delete": (
        "CREATE TRIGGER feedback_events_no_delete BEFORE DELETE ON feedback_events "
        "FOR EACH ROW BEGIN SELECT RAISE(ABORT, "
        "'feedback_events is append-only: a row is never deleted'); END"
    ),
}


def upgrade() -> None:
    op.create_table(
        "feedback_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_id", sa.String(length=64), nullable=False),
        sa.Column("briefing_id", sa.Integer(), nullable=False),
        sa.Column("briefing_ref", sa.String(length=64), nullable=False),
        sa.Column("item_id", sa.String(length=64), nullable=True),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("recorded_at", sa.String(length=32), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("profile", sa.String(length=50), nullable=False),
        sa.Column("ingested_at", sa.String(length=32), nullable=False),
        sa.CheckConstraint(
            "kind IN ('useful', 'not_useful', 'overhyped', 'missed', 'note')",
            name=op.f("ck_feedback_events_kind"),
        ),
        sa.CheckConstraint(
            "source IN ('file', 'cli')",
            name=op.f("ck_feedback_events_source"),
        ),
        sa.CheckConstraint(
            "kind NOT IN ('missed', 'note') OR note IS NOT NULL",
            name=op.f("ck_feedback_events_note_when_needed"),
        ),
        sa.CheckConstraint(
            "kind NOT IN ('useful', 'not_useful', 'overhyped') OR item_id IS NOT NULL",
            name=op.f("ck_feedback_events_item_when_needed"),
        ),
        sa.CheckConstraint(
            "note IS NULL OR length(note) BETWEEN 1 AND 2000",
            name=op.f("ck_feedback_events_note_length"),
        ),
        sa.ForeignKeyConstraint(
            ["briefing_id"],
            ["briefings.id"],
            name=op.f("fk_feedback_events_briefing_id_briefings"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_feedback_events")),
        sa.UniqueConstraint("event_id", name="uq_feedback_events_event_id"),
    )
    for statement in TRIGGERS.values():
        op.execute(statement)


def downgrade() -> None:
    for name in TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS {name}")
    op.drop_table("feedback_events")
