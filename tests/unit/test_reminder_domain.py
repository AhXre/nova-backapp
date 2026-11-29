from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from nova.domain.reminder.events import (
    ReminderCreated,
    ReminderDeleted,
    ReminderFired,
    ReminderUpdated,
)
from nova.domain.reminder.reminder import Reminder, ReminderOrigin, ReminderStatus
from nova.domain.reminder.value_objects import DueAt, RecurrenceRule, ReminderContent
from nova.domain.shared.errors import InvalidTransition, ValidationError
from nova.domain.shared.ids import FireId, UserId, new_fire_id, new_reminder_id


def make_reminder(now: datetime, series_id: UUID | None = None) -> Reminder:
    return Reminder.create(
        reminder_id=new_reminder_id(),
        user_id=UserId(uuid4()),
        content=ReminderContent("Llamar al dentista"),
        due_at=DueAt(now + timedelta(hours=1)),
        recurrence=RecurrenceRule(),
        origin=ReminderOrigin.MOBILE,
        now=now,
        series_id=series_id,
    )


def test_create_emits_domain_event(now: datetime) -> None:
    reminder = make_reminder(now)
    events = reminder.pull_events()
    assert len(events) == 1
    assert isinstance(events[0], ReminderCreated)
    assert events[0].event_type == "reminder.created"
    assert reminder.pull_events() == []


def test_series_id_is_shared_by_all_reminder_events(now: datetime) -> None:
    series_id = uuid4()
    reminder = make_reminder(now, series_id)
    created = reminder.pull_events()[0]
    assert isinstance(created, ReminderCreated)
    assert created.series_id == series_id

    reminder.update(
        ReminderContent("Llamar al dentista"),
        DueAt(now + timedelta(hours=2)),
        RecurrenceRule(),
        now,
    )
    updated = reminder.pull_events()[0]
    assert isinstance(updated, ReminderUpdated)
    assert reminder.series_id == series_id
    assert updated.series_id == series_id

    reminder.mark_fired(new_fire_id(), now)
    fired = reminder.pull_events()[0]
    assert isinstance(fired, ReminderFired)
    assert fired.series_id == series_id

    reminder.snooze(DueAt(now + timedelta(hours=3)), now + timedelta(seconds=1))
    assert reminder.pull_events()[0].series_id == series_id

    reminder.mark_done(now + timedelta(seconds=2))
    assert reminder.pull_events()[0].series_id == series_id

    reminder.soft_delete(now + timedelta(seconds=3))
    deleted = reminder.pull_events()[0]
    assert isinstance(deleted, ReminderDeleted)
    assert deleted.series_id == series_id


def test_update_with_null_series_id_keeps_current_series(now: datetime) -> None:
    series_id = uuid4()
    reminder = make_reminder(now, series_id)
    reminder.pull_events()
    reminder.update(
        ReminderContent("Llamar al dentista"),
        DueAt(now + timedelta(hours=2)),
        RecurrenceRule(),
        now,
        series_id=None,
    )
    assert reminder.series_id == series_id
    assert reminder.pull_events()[0].series_id == series_id


def test_update_can_move_a_reminder_to_another_series(now: datetime) -> None:
    reminder = make_reminder(now)
    reminder.pull_events()
    series_id = uuid4()
    reminder.update(
        ReminderContent("Llamar al dentista"),
        DueAt(now + timedelta(hours=2)),
        RecurrenceRule(),
        now,
        series_id=series_id,
    )
    assert reminder.series_id == series_id
    assert reminder.pull_events()[0].series_id == series_id


def test_non_recurring_reminder_events_have_null_series_id(now: datetime) -> None:
    reminder = make_reminder(now)
    assert reminder.series_id is None
    assert reminder.pull_events()[0].series_id is None

    reminder.soft_delete(now)
    assert reminder.pull_events()[0].series_id is None


def test_content_and_timezone_invariants(now: datetime) -> None:
    with pytest.raises(ValidationError):
        ReminderContent("   ")
    with pytest.raises(ValidationError):
        DueAt(datetime(2026, 1, 1))


def test_update_increments_version(now: datetime) -> None:
    reminder = make_reminder(now)
    reminder.pull_events()
    reminder.update(
        ReminderContent("Llamar al dentista"),
        DueAt(now + timedelta(hours=2)),
        RecurrenceRule(),
        now,
    )
    assert reminder.version == 2
    assert reminder.due_at.value == now + timedelta(hours=2)


def test_fire_is_idempotent_by_state(now: datetime) -> None:
    reminder = make_reminder(now)
    reminder.pull_events()
    fire_id = new_fire_id()
    reminder.mark_fired(fire_id, now)
    assert isinstance(reminder.pull_events()[0], ReminderFired)
    with pytest.raises(InvalidTransition):
        reminder.mark_fired(FireId(uuid4()), now)


def test_delete_is_a_tombstone(now: datetime) -> None:
    reminder = make_reminder(now)
    reminder.pull_events()
    reminder.soft_delete(now)
    assert reminder.deleted_at == now
    assert reminder.status == ReminderStatus.PENDING
    with pytest.raises(InvalidTransition):
        reminder.soft_delete(now)


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
