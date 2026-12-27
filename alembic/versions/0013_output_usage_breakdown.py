"""Persist stage-level usage on completed outputs.

Revision ID: 0013_output_usage_breakdown
Revises: 0012_budget_reservation_holds
"""

from alembic import op

revision = "0013_output_usage_breakdown"
down_revision = "0012_budget_reservation_holds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE ai_outputs ADD COLUMN IF NOT EXISTS "
        "usage_breakdown JSONB NOT NULL DEFAULT '{}'::jsonb"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE ai_outputs DROP COLUMN IF EXISTS usage_breakdown")
