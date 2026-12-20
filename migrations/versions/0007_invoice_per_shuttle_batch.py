"""invoice per shuttle batch

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-20 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Invoices follow finished shuttle batches instead of months, so new ones have no
    # period. The monthly invoices keep theirs.
    op.alter_column("invoices", "period", existing_type=sa.String(length=7), nullable=True)
    op.add_column(
        "shuttle_batches", sa.Column("invoiced_at", sa.DateTime(timezone=True), nullable=True)
    )
    # Batches finished until now were left to the monthly invoices: only a batch finished
    # from now on posts one. A batch is finished once a later-starting one is in use.
    op.execute(
        """
        UPDATE shuttle_batches AS batch SET invoiced_at = now()
        WHERE batch.opened_at IS NOT NULL AND EXISTS (
            SELECT 1 FROM shuttle_batches AS later
            WHERE later.opened_at IS NOT NULL AND later.starts_at > batch.starts_at
        )
        """
    )


def downgrade() -> None:
    op.drop_column("shuttle_batches", "invoiced_at")
    # The old schema holds one invoice per month, named by the month it was posted in.
    # A month with two invoices can't go back: the unique period refuses it.
    op.execute(
        "UPDATE invoices SET period = to_char(created_at AT TIME ZONE 'Asia/Singapore', "
        "'YYYY-MM') WHERE period IS NULL"
    )
    op.alter_column("invoices", "period", existing_type=sa.String(length=7), nullable=False)
