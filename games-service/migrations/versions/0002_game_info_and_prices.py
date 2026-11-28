"""Store info and regional prices of games, from the Steam store.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-28
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "game_info",
        sa.Column("app_id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("developers", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("genres", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("release_date", sa.Text(), nullable=True),
        sa.Column("is_free", sa.Boolean(), nullable=False),
        sa.Column("review_count", sa.Integer(), nullable=False),
        sa.Column("review_percent", sa.Integer(), nullable=True),
        sa.Column("review_label", sa.Text(), nullable=True),
        sa.Column("fetched_at", sa.TIMESTAMP(timezone=True), nullable=False),
    )
    op.create_table(
        "game_prices",
        sa.Column("app_id", sa.Integer(), primary_key=True),
        sa.Column("currency", sa.Text(), primary_key=True),
        sa.Column("final_cents", sa.BigInteger(), nullable=True),
        sa.Column("initial_cents", sa.BigInteger(), nullable=True),
        sa.Column("discount_pct", sa.Integer(), nullable=True),
        sa.Column("formatted", sa.Text(), nullable=True),
        sa.Column("fetched_at", sa.TIMESTAMP(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("game_prices")
    op.drop_table("game_info")
