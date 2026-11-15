"""add live progress payload on briefings

The UI polls for what the job is doing. Without a progress column the poll only
saw pending/processing/completed, so any stage label would have been invented
client-side. The job writes the stage as it runs; the gateway of truth stays
the database row.

Revision ID: 0008_briefing_progress
Revises: 0007_own_company_scan
Create Date: 2026-11-15

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008_briefing_progress"
down_revision: Union[str, Sequence[str], None] = "0007_own_company_scan"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    json_column = sa.JSON().with_variant(
        postgresql.JSONB(astext_type=sa.Text()), "postgresql"
    )
    op.add_column("briefings", sa.Column("progress", json_column, nullable=True))


def downgrade() -> None:
    op.drop_column("briefings", "progress")
