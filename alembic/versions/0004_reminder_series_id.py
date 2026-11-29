"""reminder series identifier

Revision ID: 0004_reminder_series_id
Revises: 0003_device_handoff
Create Date: 2026-11-28

Each occurrence of a recurring reminder is an independent aggregate; all
occurrences of the same series share a nullable ``series_id``. Downgrade drops
that grouping information but keeps the reminder rows intact.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_reminder_series_id"
down_revision: str | None = "0003_device_handoff"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID_TYPE = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.add_column("reminders", sa.Column("series_id", UUID_TYPE, nullable=True))
    op.create_index("ix_reminders_series_id", "reminders", ["series_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_reminders_series_id", table_name="reminders")
    op.drop_column("reminders", "series_id")
