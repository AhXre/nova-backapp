from datetime import datetime
from uuid import UUID, uuid5

from nova.domain.shared.ids import as_utc

FIRE_NAMESPACE = UUID("6ba7b811-9dad-11d1-80b4-00c04fd430c8")


def canonical_fire_id(reminder_id: UUID, due_at: datetime, version: int) -> UUID:
    """Stable identifier of a reminder occurrence, shared by scheduler and device."""
    return uuid5(FIRE_NAMESPACE, f"{reminder_id}:{as_utc(due_at).isoformat()}:{version}")
