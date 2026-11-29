"""durable conversation turns

Revision ID: 0005_turns
Revises: 0004_reminder_series_id
Create Date: 2026-11-29

Turns are immutable aggregates keyed by the client-generated ``turn_id``. Their
change_log row is emitted by the application layer, so this migration only adds
the durable table and its lookup indexes. Downgrade drops the turn rows; no other
table depends on them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_turns"
down_revision: str | None = "0004_reminder_series_id"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID_TYPE = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "turns",
        sa.Column("id", UUID_TYPE, nullable=False),
        sa.Column("user_id", UUID_TYPE, nullable=False),
        sa.Column("device_id", UUID_TYPE, nullable=False),
        sa.Column("user_text", sa.String(2000), nullable=False),
        sa.Column("intent", sa.String(100), nullable=False),
        sa.Column("response_text", sa.String(4000), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_turns_user_id", "turns", ["user_id"])
    op.create_index("ix_turns_device_id", "turns", ["device_id"])
    op.create_index("ix_turns_created_at", "turns", ["created_at"])
    op.create_index("ix_turns_user_created", "turns", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_turns_user_created", table_name="turns")
    op.drop_index("ix_turns_created_at", table_name="turns")
    op.drop_index("ix_turns_device_id", table_name="turns")
    op.drop_index("ix_turns_user_id", table_name="turns")
    op.drop_table("turns")
