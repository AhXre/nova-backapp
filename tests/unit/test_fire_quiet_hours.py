from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from tests.conftest import FakePush, FakeUnitOfWork, FixedClock

from nova.application.events import event_payload
from nova.application.reminder.dto import CreateReminderCommand
from nova.application.reminder.use_cases import CreateReminder, FireReminder
from nova.bootstrap import Container
from nova.domain.device.device import Device
from nova.domain.reminder.events import ReminderFired
from nova.domain.reminder.fire_ids import canonical_fire_id
from nova.domain.reminder.reminder import ReminderStatus
from nova.domain.settings.settings import Settings, SettingsOrigin
from nova.domain.settings.value_objects import QuietHours, Timezone
from nova.domain.shared.ids import DeviceId, UserId


async def _seed_fire(
    uow: FakeUnitOfWork,
    container: Container,
    *,
    now: datetime,
    quiet_hours: QuietHours | None,
    timezone: str,
    store_settings: bool,
) -> tuple[UUID, UUID]:
    user_id = uuid4()
    device = Device.pair(DeviceId(uuid4()), UserId(user_id), "Nova Pi", now)
    device.update_push_token("fcm-token")
    await uow.devices.add(device)

    if store_settings:
        settings = Settings.defaults(UserId(user_id), now)
        settings.replace(
            assistant_name="Nova",
            voice="es-ES-piper",
            quiet_hours=quiet_hours,
            timezone=Timezone(timezone),
            origin=SettingsOrigin.MOBILE,
            now=now,
        )
        await uow.settings.add(settings)

    clock = FixedClock(now)
    created = await CreateReminder(uow, clock, container.publisher).execute(
        CreateReminderCommand(user_id=user_id, content="Tomar medicina", due_at=now)
    )
    container.publisher.events.clear()
    fire_id = canonical_fire_id(
        created.reminder.id, created.reminder.due_at, created.reminder.version
    )
    return created.reminder.id, fire_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now", "quiet_hours", "timezone", "store_settings", "expect_push"),
    [
        # 15:30 UTC is 09:30 in America/Mexico_City.
        (
            datetime(2026, 11, 29, 15, 30, tzinfo=UTC),
            QuietHours("09:00", "11:00"),
            "America/Mexico_City",
            True,
            False,
        ),
        (
            datetime(2026, 11, 29, 15, 30, tzinfo=UTC),
            QuietHours("10:00", "11:00"),
            "America/Mexico_City",
            True,
            True,
        ),
        # 05:30 UTC is 23:30 local on the previous day (overnight window).
        (
            datetime(2026, 11, 29, 5, 30, tzinfo=UTC),
            QuietHours("22:00", "07:00"),
            "America/Mexico_City",
            True,
            False,
        ),
        # 12:00 UTC is 06:00 local, still inside the overnight window.
        (
            datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            QuietHours("22:00", "07:00"),
            "America/Mexico_City",
            True,
            False,
        ),
        (
            datetime(2026, 11, 29, 18, 0, tzinfo=UTC),
            QuietHours("22:00", "07:00"),
            "America/Mexico_City",
            True,
            True,
        ),
        # 13:30 UTC is 08:30 EST in winter and 09:30 EDT in summer.
        (
            datetime(2026, 1, 15, 13, 30, tzinfo=UTC),
            QuietHours("09:00", "10:00"),
            "America/New_York",
            True,
            True,
        ),
        (
            datetime(2026, 7, 15, 13, 30, tzinfo=UTC),
            QuietHours("09:00", "10:00"),
            "America/New_York",
            True,
            False,
        ),
        # Missing settings or no quiet window configured: send as before.
        (datetime(2026, 11, 29, 15, 30, tzinfo=UTC), None, "America/Mexico_City", False, True),
        (datetime(2026, 11, 29, 15, 30, tzinfo=UTC), None, "America/Mexico_City", True, True),
    ],
)
async def test_quiet_hours_only_gates_push_and_preserves_fire_side_effects(
    uow: FakeUnitOfWork,
    container: Container,
    push: FakePush,
    now: datetime,
    quiet_hours: QuietHours | None,
    timezone: str,
    store_settings: bool,
    expect_push: bool,
) -> None:
    reminder_id, fire_id = await _seed_fire(
        uow,
        container,
        now=now,
        quiet_hours=quiet_hours,
        timezone=timezone,
        store_settings=store_settings,
    )

    fire = FireReminder(uow, FixedClock(now), container.publisher, push)
    await fire.execute(reminder_id, fire_id)

    assert bool(push.calls) is expect_push
    if expect_push:
        assert push.calls[0] == (
            ["fcm-token"],
            "Recordatorio",
            "Tomar medicina",
            {
                "event_type": "reminder.fired",
                "reminder_id": str(reminder_id),
                "fire_id": str(fire_id),
            },
        )

    fired = [event for event in container.publisher.events if isinstance(event, ReminderFired)]
    assert len(fired) == 1
    assert fired[0].fire_id == fire_id
    assert event_payload(fired[0])["event_type"] == "reminder.fired"
    assert len(uow.changes.items) == 2
    assert uow.changes.items[-1].payload["event_type"] == "reminder.fired"

    reminder = uow.reminders.items[reminder_id]
    assert reminder.version == 2
    assert reminder.status is ReminderStatus.FIRED
    assert len(uow.fires.items) == 1
    assert uow.fires.items[fire_id].fired_at == now
