"""Model usage records with immutable price snapshots.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-04
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def _table_names() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _index_names(table: str) -> set[str]:
    return {
        index["name"]
        for index in sa.inspect(op.get_bind()).get_indexes(table)
    }


def upgrade() -> None:
    # The historical 0001 migration uses current Base.metadata.create_all, so a
    # fresh database may already contain this table before 0012 runs. Keep both
    # paths correct: create only when absent, then ensure the two indexes.
    if "model_usage_records" not in _table_names():
        op.create_table(
            "model_usage_records",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "conversation_id",
                sa.Integer(),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "agent_run_id",
                sa.Integer(),
                sa.ForeignKey("agent_runs.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("provider", sa.String(length=32), nullable=False),
            sa.Column("model", sa.String(length=128), nullable=False),
            sa.Column("purpose", sa.String(length=32), nullable=False),
            sa.Column("input_tokens", sa.Integer(), nullable=True),
            sa.Column("output_tokens", sa.Integer(), nullable=True),
            sa.Column("latency_ms", sa.Float(), nullable=True),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column(
                "usage_missing",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("unit_input_micros_per_1k", sa.Integer(), nullable=True),
            sa.Column("unit_output_micros_per_1k", sa.Integer(), nullable=True),
            sa.Column("cost_micros", sa.BigInteger(), nullable=True),
            sa.Column("price_version", sa.String(length=32), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
        )
    indexes = _index_names("model_usage_records")
    if "ix_model_usage_records_conversation_created" not in indexes:
        op.create_index(
            "ix_model_usage_records_conversation_created",
            "model_usage_records",
            ["conversation_id", "created_at"],
        )
    if "ix_model_usage_records_created_at" not in indexes:
        op.create_index(
            "ix_model_usage_records_created_at",
            "model_usage_records",
            ["created_at"],
        )


def downgrade() -> None:
    if "model_usage_records" not in _table_names():
        return
    indexes = _index_names("model_usage_records")
    if "ix_model_usage_records_created_at" in indexes:
        op.drop_index(
            "ix_model_usage_records_created_at",
            table_name="model_usage_records",
        )
    if "ix_model_usage_records_conversation_created" in indexes:
        op.drop_index(
            "ix_model_usage_records_conversation_created",
            table_name="model_usage_records",
        )
    op.drop_table("model_usage_records")
