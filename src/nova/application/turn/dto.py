from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True, slots=True)
class RecordTurnCommand:
    user_id: UUID
    device_id: UUID
    turn_id: UUID
    user_text: str
    intent: str
    response_text: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class TurnView:
    id: UUID
    user_id: UUID
    device_id: UUID
    user_text: str
    intent: str
    response_text: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class RecordTurnResult:
    turn: TurnView
    created: bool
