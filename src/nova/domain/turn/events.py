from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from nova.domain.shared.events import DomainEvent


@dataclass(frozen=True, slots=True)
class TurnCreated(DomainEvent):
    turn_id: UUID
    user_id: UUID
    device_id: UUID
    user_text: str
    intent: str
    response_text: str
    created_at: datetime
    # The outbox and /sync payload use "id" (the same field name as the Turn DTO),
    # while event consumers can keep using the aggregate-specific "turn_id".
    id: UUID = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", self.turn_id)

    @property
    def event_type(self) -> str:
        return "turn.created"

    @property
    def aggregate_id(self) -> UUID:
        return self.turn_id
