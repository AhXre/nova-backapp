from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
from enum import Enum
from uuid import UUID

from nova.application.ports.uow import UnitOfWork
from nova.domain.shared.events import DomainEvent


def json_safe(value: object) -> object:
    """Convert values that JSON serializers (e.g. JSONB columns) cannot handle."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return value


def event_payload(event: DomainEvent) -> dict[str, object]:
    payload: dict[str, object] = {key: json_safe(value) for key, value in asdict(event).items()}
    payload["event_type"] = event.event_type
    payload["aggregate_id"] = str(event.aggregate_id)
    return payload


async def record_events(uow: UnitOfWork, events: Sequence[DomainEvent]) -> None:
    for event in events:
        await uow.changes.append(event, event_payload(event))
