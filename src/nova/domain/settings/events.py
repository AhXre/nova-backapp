from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from nova.domain.shared.events import DomainEvent


@dataclass(frozen=True, slots=True)
class SettingsUpdated(DomainEvent):
    settings_id: UUID
    user_id: UUID
    assistant_name: str
    voice: str
    quiet_hours: dict[str, str] | None
    timezone: str
    origin: str
    version: int
    updated_at: datetime

    @property
    def event_type(self) -> str:
        return "settings.updated"

    @property
    def aggregate_id(self) -> UUID:
        return self.settings_id
