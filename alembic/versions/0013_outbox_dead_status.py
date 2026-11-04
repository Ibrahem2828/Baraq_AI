"""Add the `dead` outbox status for dead-lettered dispatch events.

Revision ID: 0013_outbox_dead_status
Revises: 0012_budget_reservation_holds

Additive only: one new label on the existing ai_dispatch_outbox_status enum, no
table or column changes, no data rewrite. The label is the ORM member NAME
(`DEAD`), which is what SQLAlchemy persists for this enum (same convention as
0012's account enum). A database built fresh from ORM metadata by
0001_initial already has it, hence IF NOT EXISTS.

Older application versions never write or read `DEAD`, so rolling this out
before the new code is safe. PostgreSQL cannot drop an enum label, so
downgrade is a deliberate no-op (an unused label is harmless).
"""

from alembic import op

revision = "0013_outbox_dead_status"
down_revision = "0012_budget_reservation_holds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Guarded: a legacy database whose outbox table predates the enum type has
    # no such type to extend (0003 only creates it alongside a missing table).
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_type WHERE typname = 'ai_dispatch_outbox_status') THEN
                ALTER TYPE ai_dispatch_outbox_status ADD VALUE IF NOT EXISTS 'DEAD';
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    pass
