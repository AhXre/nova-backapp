"""device handoff: unassigned pairing codes and original fire due date

Revision ID: 0003_device_handoff
Revises: 0002_settings
Create Date: 2026-11-28

Downgrade is deliberately destructive: ``reminder_fires.due_at`` keeps the
original due date of a fired occurrence after a snooze; dropping the column
does not rewrite ``reminders.due_at``. Unclaimed pairing codes are display-only,
ephemeral rows and are invalidated on downgrade so ``user_id`` can be non-null.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_device_handoff"
down_revision: str | None = "0002_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID_TYPE = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    # A device can display a pairing code before any user claims it.
    op.alter_column(
        "pairing_codes",
        "user_id",
        existing_type=UUID_TYPE,
        nullable=True,
        existing_nullable=False,
    )
    # Keep the due date of the occurrence that was fired, even after a snooze.
    op.add_column("reminder_fires", sa.Column("due_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    # Destructive by design: the original due date is lost; see module docstring.
    op.drop_column("reminder_fires", "due_at")
    # Unassigned codes are transient QR/display codes with no owner; invalidating
    # them is the only way to restore the pre-handoff NOT NULL constraint.
    op.execute("DELETE FROM pairing_codes WHERE user_id IS NULL")
    op.alter_column(
        "pairing_codes",
        "user_id",
        existing_type=UUID_TYPE,
        nullable=False,
        existing_nullable=True,
    )
