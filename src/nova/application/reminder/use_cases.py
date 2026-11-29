from collections.abc import Sequence
from datetime import datetime
from uuid import UUID, uuid4

from nova.application.errors import ConflictError, NotFoundError
from nova.application.events import record_events
from nova.application.ports.events import EventPublisher
from nova.application.ports.push import PushNotifier
from nova.application.ports.security import Clock
from nova.application.ports.uow import UnitOfWork
from nova.application.reminder.dto import (
    CreateReminderCommand,
    CreateReminderResult,
    ReminderView,
    SnoozeReminderCommand,
    UpdateReminderCommand,
)
from nova.domain.reminder.events import ReminderFired
from nova.domain.reminder.fire import ReminderFire
from nova.domain.reminder.fire_ids import canonical_fire_id
from nova.domain.reminder.reminder import Reminder
from nova.domain.reminder.value_objects import DueAt, RecurrenceRule, ReminderContent
from nova.domain.shared.ids import (
    FireId,
    ReminderId,
    UserId,
    as_utc,
    as_uuid,
    new_reminder_id,
)


def to_view(reminder: Reminder) -> ReminderView:
    return ReminderView(
        id=as_uuid(reminder.id),
        user_id=as_uuid(reminder.user_id),
        content=reminder.content.value,
        due_at=reminder.due_at.value,
        recurrence=reminder.recurrence.value,
        status=reminder.status,
        origin=reminder.origin,
        version=reminder.version,
        created_at=reminder.created_at,
        updated_at=reminder.updated_at,
        deleted_at=reminder.deleted_at,
        series_id=reminder.series_id,
    )


async def _publish(uow: UnitOfWork, publisher: EventPublisher, reminder: Reminder) -> None:
    events = reminder.pull_events()
    await record_events(uow, events)
    await uow.commit()
    await publisher.publish_many(events)


class CreateReminder:
    def __init__(self, uow: UnitOfWork, clock: Clock, publisher: EventPublisher) -> None:
        self._uow = uow
        self._clock = clock
        self._publisher = publisher

    async def execute(self, command: CreateReminderCommand) -> CreateReminderResult:
        now = self._clock.now()
        content = ReminderContent(command.content)
        due_at = DueAt(command.due_at)
        recurrence = RecurrenceRule(command.recurrence)
        user_id = UserId(command.user_id)

        reminder_id = (
            ReminderId(command.reminder_id)
            if command.reminder_id is not None
            else new_reminder_id()
        )
        if command.reminder_id is not None:
            existing = await self._uow.reminders.get_by_id(reminder_id)
            if existing is not None:
                if existing.user_id != user_id:
                    raise ConflictError("reminder id already exists")
                if (
                    existing.content.value != content.value
                    or existing.due_at.value != due_at.value
                    or existing.recurrence.value != recurrence.value
                    or existing.origin != command.origin
                    or existing.series_id != command.series_id
                ):
                    raise ConflictError("reminder id already exists with different payload")
                return CreateReminderResult(reminder=to_view(existing), created=False)

        reminder = Reminder.create(
            reminder_id=reminder_id,
            user_id=user_id,
            content=content,
            due_at=due_at,
            recurrence=recurrence,
            origin=command.origin,
            now=now,
            series_id=command.series_id,
        )
        await self._uow.reminders.add(reminder)
        await _publish(self._uow, self._publisher, reminder)
        return CreateReminderResult(reminder=to_view(reminder), created=True)


class GetReminder:
    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    async def execute(self, user_id: UUID, reminder_id: UUID) -> ReminderView:
        reminder = await self._uow.reminders.get(UserId(user_id), ReminderId(reminder_id))
        if reminder is None or reminder.deleted_at is not None:
            raise NotFoundError("reminder not found")
        return to_view(reminder)


class ListReminders:
    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    async def execute(
        self,
        user_id: UUID,
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[ReminderView]:
        reminders = await self._uow.reminders.list_for_user(
            UserId(user_id), limit=limit, offset=offset
        )
        return [to_view(reminder) for reminder in reminders]


class UpdateReminder:
    def __init__(self, uow: UnitOfWork, clock: Clock, publisher: EventPublisher) -> None:
        self._uow = uow
        self._clock = clock
        self._publisher = publisher

    async def execute(self, command: UpdateReminderCommand) -> ReminderView:
        reminder = await self._uow.reminders.get(
            UserId(command.user_id), ReminderId(command.reminder_id)
        )
        if reminder is None or reminder.deleted_at is not None:
            raise NotFoundError("reminder not found")
        if command.expected_version is not None:
            reminder.assert_version(command.expected_version)
        reminder.update(
            content=ReminderContent(command.content),
            due_at=DueAt(command.due_at),
            recurrence=RecurrenceRule(command.recurrence),
            now=self._clock.now(),
            series_id=command.series_id,
        )
        await self._uow.reminders.save(reminder)
        await _publish(self._uow, self._publisher, reminder)
        return to_view(reminder)


class DeleteReminder:
    def __init__(self, uow: UnitOfWork, clock: Clock, publisher: EventPublisher) -> None:
        self._uow = uow
        self._clock = clock
        self._publisher = publisher

    async def execute(self, user_id: UUID, reminder_id: UUID) -> None:
        reminder = await self._uow.reminders.get(UserId(user_id), ReminderId(reminder_id))
        if reminder is None or reminder.deleted_at is not None:
            raise NotFoundError("reminder not found")
        reminder.soft_delete(self._clock.now())
        await self._uow.reminders.save(reminder)
        await _publish(self._uow, self._publisher, reminder)


class SnoozeReminder:
    def __init__(self, uow: UnitOfWork, clock: Clock, publisher: EventPublisher) -> None:
        self._uow = uow
        self._clock = clock
        self._publisher = publisher

    async def execute(self, command: SnoozeReminderCommand) -> ReminderView:
        reminder = await self._uow.reminders.get(
            UserId(command.user_id), ReminderId(command.reminder_id)
        )
        if reminder is None or reminder.deleted_at is not None:
            raise NotFoundError("reminder not found")
        if command.expected_version is not None:
            reminder.assert_version(command.expected_version)
        reminder.snooze(DueAt(command.snooze_until), self._clock.now())
        await self._uow.reminders.save(reminder)
        await _publish(self._uow, self._publisher, reminder)
        return to_view(reminder)


class MarkReminderDone:
    def __init__(self, uow: UnitOfWork, clock: Clock, publisher: EventPublisher) -> None:
        self._uow = uow
        self._clock = clock
        self._publisher = publisher

    async def execute(self, user_id: UUID, reminder_id: UUID) -> ReminderView:
        reminder = await self._uow.reminders.get(UserId(user_id), ReminderId(reminder_id))
        if reminder is None or reminder.deleted_at is not None:
            raise NotFoundError("reminder not found")
        reminder.mark_done(self._clock.now())
        await self._uow.reminders.save(reminder)
        await _publish(self._uow, self._publisher, reminder)
        return to_view(reminder)


class FireReminder:
    def __init__(
        self,
        uow: UnitOfWork,
        clock: Clock,
        publisher: EventPublisher,
        push: PushNotifier,
    ) -> None:
        self._uow = uow
        self._clock = clock
        self._publisher = publisher
        self._push = push

    async def _quiet_hours_apply(self, user_id: UserId, now: datetime) -> bool:
        settings = await self._uow.settings.get(user_id)
        if settings is None or settings.quiet_hours is None:
            return False
        return settings.quiet_hours.contains(now, settings.timezone)

    async def execute(
        self,
        reminder_id: UUID,
        fire_id: UUID,
        *,
        fired_at: datetime | None = None,
    ) -> None:
        fire = FireId(fire_id)
        if await self._uow.fires.has(fire):
            return
        reminder = await self._uow.reminders.get_by_id(ReminderId(reminder_id))
        if reminder is None or reminder.deleted_at is not None:
            return
        now = as_utc(fired_at) if fired_at is not None else self._clock.now()
        reminder.mark_fired(fire, now)
        added = await self._uow.fires.add(
            ReminderFire(
                id=fire,
                reminder_id=reminder.id,
                user_id=reminder.user_id,
                fired_at=now,
                due_at=reminder.due_at.value,
            )
        )
        if not added:
            await self._uow.rollback()
            return
        tokens = await self._uow.devices.list_push_tokens(reminder.user_id)
        await _publish(self._uow, self._publisher, reminder)
        if tokens and not await self._quiet_hours_apply(reminder.user_id, now):
            await self._push.send(
                tokens,
                title="Recordatorio",
                body=reminder.content.value,
                data={
                    "event_type": "reminder.fired",
                    "reminder_id": str(reminder.id),
                    "fire_id": str(fire),
                },
            )


class ReportReminderFire:
    """Accept a device-reported local firing without duplicating its side effects."""

    def __init__(
        self,
        uow: UnitOfWork,
        publisher: EventPublisher,
        fire: FireReminder,
    ) -> None:
        self._uow = uow
        self._publisher = publisher
        self._fire = fire

    async def execute(
        self,
        user_id: UUID,
        reminder_id: UUID,
        fire_id: UUID,
        fired_at: datetime,
    ) -> None:
        reminder = await self._uow.reminders.get(UserId(user_id), ReminderId(reminder_id))
        if reminder is None or reminder.deleted_at is not None:
            raise NotFoundError("reminder not found")

        fire = FireId(fire_id)
        existing = await self._uow.fires.get(fire)
        if existing is not None:
            if existing.reminder_id != reminder.id or existing.user_id != UserId(user_id):
                raise ConflictError("fire id belongs to another reminder")
            await self._publisher.publish(
                ReminderFired(
                    event_id=uuid4(),
                    occurred_at=existing.fired_at,
                    reminder_id=as_uuid(reminder.id),
                    user_id=as_uuid(reminder.user_id),
                    fire_id=fire_id,
                    due_at=existing.due_at or reminder.due_at.value,
                    series_id=reminder.series_id,
                )
            )
            return

        expected = canonical_fire_id(reminder.id, reminder.due_at.value, reminder.version)
        if fire_id != expected:
            raise ConflictError("fire_id does not match the reminder version")
        await self._fire.execute(reminder_id, fire_id, fired_at=fired_at)
