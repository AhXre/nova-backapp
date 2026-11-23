from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True, slots=True)
class SettingsChange:
    assistant_name: str
    voice: str
    quiet_hours: dict[str, str] | None
    timezone: str
    origin: str


@dataclass(frozen=True, slots=True)
class SettingsView:
    id: UUID
    user_id: UUID
    assistant_name: str
    voice: str
    quiet_hours: dict[str, str] | None
    timezone: str
    origin: str
    version: int
    updated_at: datetime
    deleted_at: datetime | None
