from uuid import UUID

from nova.application.errors import ConflictError
from nova.application.events import record_events
from nova.application.ports.events import EventPublisher
from nova.application.ports.security import Clock
from nova.application.ports.uow import UnitOfWork
from nova.application.settings.dto import SettingsChange, SettingsView
from nova.domain.settings.settings import Settings, SettingsOrigin
from nova.domain.settings.value_objects import QuietHours, Timezone
from nova.domain.shared.errors import ValidationError
from nova.domain.shared.ids import UserId, as_uuid


def _to_view(settings: Settings) -> SettingsView:
    return SettingsView(
        id=as_uuid(settings.id),
        user_id=as_uuid(settings.user_id),
        assistant_name=settings.assistant_name,
        voice=settings.voice,
        quiet_hours=settings.quiet_hours.as_dict() if settings.quiet_hours is not None else None,
        timezone=settings.timezone.value,
        origin=settings.origin.value,
        version=settings.version,
        updated_at=settings.updated_at,
        deleted_at=settings.deleted_at,
    )


def _validated_change(
    change: SettingsChange,
) -> tuple[str, str, QuietHours | None, Timezone, SettingsOrigin]:
    quiet_hours: QuietHours | None = None
    if change.quiet_hours is not None:
        try:
            quiet_hours = QuietHours(change.quiet_hours["start"], change.quiet_hours["end"])
        except (KeyError, TypeError) as exc:
            raise ValidationError("invalid quiet hours") from exc
    timezone = Timezone(change.timezone)
    try:
        origin = SettingsOrigin(change.origin)
    except ValueError as exc:
        raise ValidationError("invalid settings origin") from exc
    return change.assistant_name, change.voice, quiet_hours, timezone, origin


class GetSettings:
    def __init__(self, uow: UnitOfWork, clock: Clock, publisher: EventPublisher) -> None:
        self._uow = uow
        self._clock = clock
        self._publisher = publisher

    async def execute(self, user_id: UUID) -> SettingsView:
        settings = await self._uow.settings.get(UserId(user_id))
        if settings is None:
            settings = Settings.defaults(UserId(user_id), self._clock.now())
            await self._uow.settings.add(settings)
            events = settings.pull_events()
            await record_events(self._uow, events)
            await self._uow.commit()
            await self._publisher.publish_many(events)
        return _to_view(settings)


class ReplaceSettings:
    def __init__(self, uow: UnitOfWork, clock: Clock, publisher: EventPublisher) -> None:
        self._uow = uow
        self._clock = clock
        self._publisher = publisher

    async def execute(
        self,
        user_id: UUID,
        change: SettingsChange,
        expected_version: int | None = None,
    ) -> SettingsView:
        settings = await self._uow.settings.get(UserId(user_id))
        is_new = settings is None
        if settings is None:
            settings = Settings.defaults(UserId(user_id), self._clock.now())
            # The replacement below is the single recorded change for a first write.
            settings.pull_events()
        if expected_version is not None and settings.version != expected_version:
            raise ConflictError("settings version is stale")
        name, voice, quiet_hours, timezone, origin = _validated_change(change)
        if is_new:
            await self._uow.settings.add(settings)
        settings.replace(
            assistant_name=name,
            voice=voice,
            quiet_hours=quiet_hours,
            timezone=timezone,
            origin=origin,
            now=self._clock.now(),
        )
        await self._uow.settings.save(settings)
        events = settings.pull_events()
        await record_events(self._uow, events)
        await self._uow.commit()
        await self._publisher.publish_many(events)
        return _to_view(settings)
