from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from tests.conftest import FakePush, FakeUnitOfWork

from nova.application.errors import ConflictError, NotFoundError
from nova.application.events import event_payload
from nova.application.reminder.dto import (
    CreateReminderCommand,
    SnoozeReminderCommand,
    UpdateReminderCommand,
)
from nova.application.reminder.use_cases import (
    CreateReminder,
    DeleteReminder,
    FireReminder,
    GetReminder,
    ListReminders,
    ReportReminderFire,
    SnoozeReminder,
    UpdateReminder,
)
from nova.application.sync.use_cases import GetChanges
from nova.bootstrap import Container
from nova.domain.device.device import Device
from nova.domain.reminder.events import ReminderFired, ReminderUpdated
from nova.domain.reminder.fire_ids import canonical_fire_id
from nova.domain.reminder.reminder import ReminderOrigin, ReminderStatus
from nova.domain.shared.ids import DeviceId, UserId


@pytest.mark.asyncio
async def test_reminder_lifecycle_and_sync_events(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    user_id = uuid4()
    now = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    create = CreateReminder(uow, container.clock, container.publisher)
    created = await create.execute(
        CreateReminderCommand(
            user_id=user_id, content="Llamar al dentista", due_at=now + timedelta(hours=1)
        )
    )
    assert created.created is True
    assert created.reminder.version == 1
    assert await ListReminders(uow).execute(user_id) == [created.reminder]

    updated = await UpdateReminder(uow, container.clock, container.publisher).execute(
        UpdateReminderCommand(
            user_id=user_id,
            reminder_id=created.reminder.id,
            content="Llamar al dentista",
            due_at=now + timedelta(hours=2),
            expected_version=1,
        )
    )
    assert updated.version == 2

    await DeleteReminder(uow, container.clock, container.publisher).execute(
        user_id, created.reminder.id
    )
    with pytest.raises(NotFoundError):
        await GetReminder(uow).execute(user_id, created.reminder.id)
    assert len(uow.changes.items) == 3
    assert [change.aggregate_type for change in uow.changes.items] == ["reminder"] * 3


@pytest.mark.asyncio
async def test_fire_is_deduplicated_and_pushes_once(
    uow: FakeUnitOfWork,
    container: Container,
    push: FakePush,
) -> None:
    user_id = uuid4()
    device_id = uuid4()

    device = Device.pair(
        DeviceId(device_id),
        UserId(user_id),
        "Nova Pi",
        container.clock.now(),
    )
    device.update_push_token("fcm-token")
    await uow.devices.add(device)

    created = await CreateReminder(uow, container.clock, container.publisher).execute(
        CreateReminderCommand(
            user_id=user_id, content="Tomar medicina", due_at=container.clock.now()
        )
    )
    fire_id = uuid4()
    fire = FireReminder(uow, container.clock, container.publisher, push)
    await fire.execute(created.reminder.id, fire_id)
    await fire.execute(created.reminder.id, fire_id)
    assert len(uow.fires.items) == 1
    assert len(push.calls) == 1
    assert push.calls[0][0] == ["fcm-token"]


@pytest.mark.asyncio
async def test_create_with_client_id_is_idempotent_and_scoped_to_owner(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    user_id = uuid4()
    other_user_id = uuid4()
    reminder_id = uuid4()
    due_at = container.clock.now() + timedelta(hours=1)
    create = CreateReminder(uow, container.clock, container.publisher)
    command = CreateReminderCommand(
        user_id=user_id,
        reminder_id=reminder_id,
        content="Llamar al dentista",
        due_at=due_at,
        origin=ReminderOrigin.DEVICE,
    )

    first = await create.execute(command)
    assert first.created is True
    assert first.reminder.id == reminder_id
    assert first.reminder.origin == ReminderOrigin.DEVICE
    assert len(uow.changes.items) == 1

    retry = await create.execute(command)
    assert retry.created is False
    assert retry.reminder == first.reminder
    assert retry.reminder.version == 1
    assert len(uow.changes.items) == 1
    assert [event.event_type for event in container.publisher.events] == ["reminder.created"]

    with pytest.raises(ConflictError):
        await create.execute(replace(command, user_id=other_user_id))
    for mismatched in (
        replace(command, content="Otro texto"),
        replace(command, due_at=due_at + timedelta(minutes=1)),
        replace(command, recurrence="FREQ=DAILY"),
        replace(command, origin=ReminderOrigin.MOBILE),
    ):
        with pytest.raises(ConflictError):
            await create.execute(mismatched)
    assert len(uow.changes.items) == 1
    assert len(container.publisher.events) == 1


@pytest.mark.asyncio
async def test_report_fire_retries_without_mutating_and_keeps_original_due_at(
    uow: FakeUnitOfWork,
    container: Container,
    push: FakePush,
) -> None:
    user_id = uuid4()
    device = Device.pair(DeviceId(uuid4()), UserId(user_id), "Nova Pi", container.clock.now())
    device.update_push_token("fcm-token")
    await uow.devices.add(device)
    due_at = container.clock.now() + timedelta(hours=1)
    created = await CreateReminder(uow, container.clock, container.publisher).execute(
        CreateReminderCommand(user_id=user_id, content="Tomar medicina", due_at=due_at)
    )
    reminder_id = created.reminder.id
    fire_id = canonical_fire_id(reminder_id, due_at, created.reminder.version)
    fire = FireReminder(uow, container.clock, container.publisher, push)
    report = ReportReminderFire(uow, container.publisher, fire)

    await report.execute(user_id, reminder_id, fire_id, container.clock.now())
    fired = uow.reminders.items[reminder_id]
    assert fired.version == 2
    assert fired.status == ReminderStatus.FIRED
    assert len(push.calls) == 1
    assert [event.event_type for event in container.publisher.events] == [
        "reminder.created",
        "reminder.fired",
    ]
    assert uow.fires.items[fire_id].due_at == due_at

    changes_after_fire = len(uow.changes.items)
    snoozed = await SnoozeReminder(uow, container.clock, container.publisher).execute(
        SnoozeReminderCommand(
            user_id=user_id,
            reminder_id=reminder_id,
            snooze_until=due_at + timedelta(hours=2),
        )
    )
    assert snoozed.version == 3
    container.publisher.events.clear()

    await report.execute(user_id, reminder_id, fire_id, container.clock.now())
    assert len(container.publisher.events) == 1
    republished = container.publisher.events[0]
    assert republished.event_type == "reminder.fired"
    assert republished.fire_id == fire_id
    assert republished.due_at == due_at
    assert uow.reminders.items[reminder_id].version == 3
    assert len(uow.changes.items) == changes_after_fire + 1
    assert len(push.calls) == 1

    with pytest.raises(ConflictError):
        await report.execute(user_id, reminder_id, uuid4(), container.clock.now())
    with pytest.raises(NotFoundError):
        await report.execute(uuid4(), reminder_id, fire_id, container.clock.now())


@pytest.mark.asyncio
async def test_series_id_survives_idempotent_create_and_conflicts_on_change(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    user_id = uuid4()
    reminder_id = uuid4()
    series_id = uuid4()
    command = CreateReminderCommand(
        user_id=user_id,
        reminder_id=reminder_id,
        content="Llamar al dentista",
        due_at=container.clock.now() + timedelta(hours=1),
        origin=ReminderOrigin.DEVICE,
        series_id=series_id,
    )
    create = CreateReminder(uow, container.clock, container.publisher)

    first = await create.execute(command)
    assert first.created is True
    assert first.reminder.series_id == series_id
    retry = await create.execute(command)
    assert retry.created is False
    assert retry.reminder == first.reminder
    assert retry.reminder.series_id == series_id
    assert len(container.publisher.events) == 1
    assert container.publisher.events[0].series_id == series_id
    assert uow.changes.items[0].payload["series_id"] == str(series_id)

    for mismatched in (replace(command, series_id=uuid4()), replace(command, series_id=None)):
        with pytest.raises(ConflictError):
            await create.execute(mismatched)
    assert len(uow.changes.items) == 1
    assert len(container.publisher.events) == 1


@pytest.mark.asyncio
async def test_series_id_reaches_update_fire_events_and_sync_payloads(
    uow: FakeUnitOfWork,
    container: Container,
    push: FakePush,
) -> None:
    user_id = uuid4()
    series_id = uuid4()
    created = await CreateReminder(uow, container.clock, container.publisher).execute(
        CreateReminderCommand(
            user_id=user_id,
            content="Tomar medicina",
            due_at=container.clock.now() + timedelta(hours=1),
            series_id=series_id,
        )
    )
    reminder_id = created.reminder.id
    container.publisher.events.clear()

    updated = await UpdateReminder(uow, container.clock, container.publisher).execute(
        UpdateReminderCommand(
            user_id=user_id,
            reminder_id=reminder_id,
            content="Tomar medicina",
            due_at=container.clock.now() + timedelta(hours=2),
            expected_version=1,
        )
    )
    assert updated.series_id == series_id
    update_event = container.publisher.events[-1]
    assert isinstance(update_event, ReminderUpdated)
    assert update_event.series_id == series_id

    fire = FireReminder(uow, container.clock, container.publisher, push)
    await fire.execute(reminder_id, uuid4())
    fired_event = container.publisher.events[-1]
    assert isinstance(fired_event, ReminderFired)
    assert fired_event.series_id == series_id
    assert event_payload(fired_event)["series_id"] == str(series_id)

    changes = (await GetChanges(uow).execute(user_id, 0)).changes
    reminder_changes = [change for change in changes if change.aggregate_type == "reminder"]
    assert len(reminder_changes) == 3
    assert {change.payload["series_id"] for change in reminder_changes} == {str(series_id)}


@pytest.mark.asyncio
async def test_sync_exposes_null_series_id_for_legacy_reminder_changes(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    user_id = uuid4()
    await CreateReminder(uow, container.clock, container.publisher).execute(
        CreateReminderCommand(
            user_id=user_id,
            content="Sin serie",
            due_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
        )
    )
    stored = uow.changes.items[0].payload
    assert stored["series_id"] is None
    stored.pop("series_id")

    changes = (await GetChanges(uow).execute(user_id, 0)).changes
    assert changes[0].payload["series_id"] is None
