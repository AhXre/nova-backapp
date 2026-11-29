from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from tests.conftest import FakeUnitOfWork

from nova.application.errors import ConflictError
from nova.application.sync.use_cases import GetChanges
from nova.application.turn.dto import RecordTurnCommand
from nova.application.turn.use_cases import RecordTurn
from nova.bootstrap import Container
from nova.domain.device.device import Device
from nova.domain.shared.errors import ValidationError
from nova.domain.shared.ids import DeviceId, UserId


async def _pair(
    uow: FakeUnitOfWork,
    container: Container,
    user_id: UUID | None = None,
) -> tuple[UUID, UUID]:
    owner = UserId(user_id) if user_id is not None else UserId(uuid4())
    device_id = uuid4()
    await uow.devices.add(Device.pair(DeviceId(device_id), owner, "Nova Pi", container.clock.now()))
    return owner, device_id


def _command(user_id: UUID, device_id: UUID, created_at: datetime) -> RecordTurnCommand:
    return RecordTurnCommand(
        user_id=user_id,
        device_id=device_id,
        turn_id=uuid4(),
        user_text="A las 7",
        intent="crear_recordatorio",
        response_text="Listo, mañana a las 7",
        created_at=created_at,
    )


@pytest.mark.asyncio
async def test_record_turn_is_idempotent_and_normalizes_created_at(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    user_id, device_id = await _pair(uow, container)
    created_at = datetime(2026, 11, 29, 10, 15, tzinfo=timezone(timedelta(hours=-6)))
    command = _command(user_id, device_id, created_at)
    record = RecordTurn(uow, container.publisher)

    first = await record.execute(command)
    assert first.created is True
    assert first.turn.id == command.turn_id
    assert first.turn.user_id == user_id
    assert first.turn.device_id == device_id
    assert first.turn.user_text == "A las 7"
    assert first.turn.created_at == datetime(2026, 11, 29, 16, 15, tzinfo=UTC)
    assert len(uow.changes.items) == 1
    assert [event.event_type for event in container.publisher.events] == ["turn.created"]

    equivalent = replace(
        command,
        created_at=datetime(2026, 11, 29, 16, 15, tzinfo=UTC),
        user_text="  A las 7  ",
    )
    retry = await record.execute(equivalent)
    assert retry.created is False
    assert retry.turn == first.turn
    assert len(uow.changes.items) == 1
    assert len(container.publisher.events) == 1


@pytest.mark.asyncio
async def test_record_turn_rejects_conflicting_owner_and_payload(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    user_id, device_id = await _pair(uow, container)
    command = _command(user_id, device_id, datetime(2026, 11, 29, 16, 15, tzinfo=UTC))
    record = RecordTurn(uow, container.publisher)
    assert (await record.execute(command)).created is True

    other_user, other_device = await _pair(uow, container)
    with pytest.raises(ConflictError):
        await record.execute(replace(command, user_id=other_user, device_id=other_device))
    for mismatched in (
        replace(command, user_text="Otro texto"),
        replace(command, intent="cancelar"),
        replace(command, response_text="Otra respuesta"),
        replace(command, device_id=other_device),
        replace(command, created_at=command.created_at + timedelta(minutes=1)),
    ):
        with pytest.raises(ConflictError):
            await record.execute(mismatched)

    assert len(uow.turns.items) == 1
    assert len(uow.changes.items) == 1
    assert len(container.publisher.events) == 1


@pytest.mark.asyncio
async def test_record_turn_requires_a_device_owned_by_the_user(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    _, foreign_device = await _pair(uow, container)
    user_id = UserId(uuid4())
    command = _command(user_id, foreign_device, datetime(2026, 11, 29, 16, 15, tzinfo=UTC))
    record = RecordTurn(uow, container.publisher)

    with pytest.raises(ConflictError):
        await record.execute(command)
    with pytest.raises(ConflictError):
        await record.execute(replace(command, device_id=uuid4()))
    assert uow.turns.items == {}
    assert uow.changes.items == []


@pytest.mark.asyncio
async def test_record_turn_rejects_naive_created_at(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    user_id, device_id = await _pair(uow, container)
    command = _command(user_id, device_id, datetime(2026, 11, 29, 16, 15))
    with pytest.raises(ValidationError):
        await RecordTurn(uow, container.publisher).execute(command)


@pytest.mark.asyncio
async def test_turn_change_is_delivered_by_get_changes(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    user_id, device_id = await _pair(uow, container)
    command = _command(user_id, device_id, datetime(2026, 11, 29, 16, 15, tzinfo=UTC))
    await RecordTurn(uow, container.publisher).execute(command)

    result = await GetChanges(uow).execute(user_id, 0)
    assert len(result.changes) == 1
    change = result.changes[0]
    assert change.aggregate_type == "turn"
    assert change.aggregate_id == command.turn_id
    assert change.payload["id"] == str(command.turn_id)
    assert change.payload["device_id"] == str(device_id)
    assert change.payload["user_id"] == str(user_id)
    assert change.payload["event_type"] == "turn.created"
    assert result.next_cursor == 1
