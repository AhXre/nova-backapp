from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from nova.domain.reminder.reminder import Reminder, ReminderOrigin
from nova.domain.reminder.value_objects import DueAt, RecurrenceRule, ReminderContent
from nova.domain.shared.ids import ReminderId, UserId, as_uuid
from nova.infrastructure.persistence.sqlalchemy.mappers import reminder_from_model
from nova.infrastructure.persistence.sqlalchemy.models import ReminderModel
from nova.infrastructure.persistence.sqlalchemy.repositories import SqlAlchemyReminderRepository


def _reminder(series_id: UUID | None) -> Reminder:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    return Reminder.create(
        reminder_id=ReminderId(uuid4()),
        user_id=UserId(uuid4()),
        content=ReminderContent("Tomar medicina"),
        due_at=DueAt(now),
        recurrence=RecurrenceRule("FREQ=DAILY"),
        origin=ReminderOrigin.DEVICE,
        now=now,
        series_id=series_id,
    )


@pytest.mark.parametrize("series_id", [None, uuid4()])
def test_series_id_round_trips_through_reminder_table(series_id: UUID | None) -> None:
    reminder = _reminder(series_id)
    engine = create_engine("sqlite://")
    ReminderModel.__table__.create(engine)

    with Session(engine) as session:
        session.add(SqlAlchemyReminderRepository._to_model(reminder))
        session.commit()
        row = session.get(ReminderModel, as_uuid(reminder.id))
        # SQLite drops tzinfo on DateTime(timezone=True); Postgres keeps it.
        row.due_at = row.due_at.replace(tzinfo=UTC)
        restored = reminder_from_model(row)

    assert restored.id == reminder.id
    assert restored.content.value == reminder.content.value
    assert restored.series_id == series_id


class _SessionStub:
    def __init__(self, row: ReminderModel) -> None:
        self.row = row

    async def get(self, model: object, key: object) -> ReminderModel | None:
        return self.row


@pytest.mark.asyncio
async def test_save_persists_a_new_series_id_on_an_existing_reminder() -> None:
    reminder = _reminder(None)
    row = SqlAlchemyReminderRepository._to_model(reminder)
    repository = SqlAlchemyReminderRepository(_SessionStub(row))  # type: ignore[arg-type]
    series_id = uuid4()
    reminder.series_id = series_id

    await repository.save(reminder)

    assert row.series_id == series_id
