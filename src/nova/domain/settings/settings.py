from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import uuid4

from nova.domain.settings.events import SettingsUpdated
from nova.domain.settings.value_objects import DEFAULT_TIMEZONE, QuietHours, Timezone
from nova.domain.shared.errors import ValidationError
from nova.domain.shared.events import AggregateRoot
from nova.domain.shared.ids import SettingsId, UserId, as_uuid, new_settings_id

DEFAULT_ASSISTANT_NAME = "Nova"
DEFAULT_VOICE = "es-ES-piper"


class SettingsOrigin(StrEnum):
    MOBILE = "mobile"
    DESKTOP = "desktop"
    DEVICE = "device"


@dataclass(slots=True)
class Settings(AggregateRoot):
    id: SettingsId
    user_id: UserId
    assistant_name: str
    voice: str
    quiet_hours: QuietHours | None
    timezone: Timezone
    origin: SettingsOrigin
    version: int
    updated_at: datetime
    deleted_at: datetime | None = None

    def __post_init__(self) -> None:
        super(Settings, self).__init__()

    @classmethod
    def defaults(cls, user_id: UserId, now: datetime) -> "Settings":
        settings = cls(
            id=new_settings_id(),
            user_id=user_id,
            assistant_name=DEFAULT_ASSISTANT_NAME,
            voice=DEFAULT_VOICE,
            quiet_hours=None,
            timezone=Timezone(DEFAULT_TIMEZONE),
            origin=SettingsOrigin.DEVICE,
            version=1,
            updated_at=now,
        )
        settings._raise_updated(now)
        return settings

    def replace(
        self,
        *,
        assistant_name: str,
        voice: str,
        quiet_hours: QuietHours | None,
        timezone: Timezone,
        origin: SettingsOrigin,
        now: datetime,
    ) -> None:
        name = assistant_name.strip()
        selected_voice = voice.strip()
        if not name:
            raise ValidationError("assistant name cannot be empty")
        if not selected_voice:
            raise ValidationError("voice cannot be empty")
        self.assistant_name = name
        self.voice = selected_voice
        self.quiet_hours = quiet_hours
        self.timezone = timezone
        self.origin = origin
        self.version += 1
        self.updated_at = now
        self._raise_updated(now)

    def _raise_updated(self, now: datetime) -> None:
        self.raise_event(
            SettingsUpdated(
                event_id=uuid4(),
                occurred_at=now,
                settings_id=as_uuid(self.id),
                user_id=as_uuid(self.user_id),
                assistant_name=self.assistant_name,
                voice=self.voice,
                quiet_hours=self.quiet_hours.as_dict() if self.quiet_hours is not None else None,
                timezone=self.timezone.value,
                origin=self.origin.value,
                version=self.version,
                updated_at=now,
            )
        )
