from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from nova.application.events import event_payload
from nova.domain.shared.errors import ValidationError
from nova.domain.shared.ids import DeviceId, TurnId, UserId
from nova.domain.turn.events import TurnCreated
from nova.domain.turn.turn import Turn
from nova.domain.turn.value_objects import CreatedAt, Intent, ResponseText, UserText


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 11, 29, 10, 15, tzinfo=timezone(timedelta(hours=-6)))


def _turn(now: datetime) -> Turn:
    return Turn.create(
        turn_id=TurnId(uuid4()),
        user_id=UserId(uuid4()),
        device_id=DeviceId(uuid4()),
        user_text=UserText("  A las 7  "),
        intent=Intent(" crear_recordatorio "),
        response_text=ResponseText(" Listo, mañana a las 7 "),
        created_at=CreatedAt(now),
    )


def test_created_at_normalizes_to_utc(now: datetime) -> None:
    turn = _turn(now)
    assert turn.created_at.value == datetime(2026, 11, 29, 16, 15, tzinfo=UTC)
    assert turn.created_at.value.utcoffset() == timedelta(0)


def test_create_emits_turn_created_event(now: datetime) -> None:
    turn = _turn(now)
    events = turn.pull_events()
    assert len(events) == 1
    event = events[0]
    assert isinstance(event, TurnCreated)
    assert event.event_type == "turn.created"
    assert event.aggregate_id == turn.id
    assert event.turn_id == event.id == turn.id
    assert event.device_id == turn.device_id
    assert event.user_id == turn.user_id
    assert event.user_text == "A las 7"
    assert event.intent == "crear_recordatorio"
    assert event.response_text == "Listo, mañana a las 7"
    assert event.created_at == turn.created_at.value
    assert event.occurred_at == turn.created_at.value
    assert turn.pull_events() == []


def test_event_payload_carries_the_outbox_fields(now: datetime) -> None:
    event = _turn(now).pull_events()[0]
    payload = event_payload(event)
    assert payload["id"] == str(event.id)
    assert payload["turn_id"] == str(event.turn_id)
    assert payload["aggregate_id"] == str(event.aggregate_id)
    assert payload["user_id"] == str(event.user_id)
    assert payload["device_id"] == str(event.device_id)
    assert payload["user_text"] == "A las 7"
    assert payload["intent"] == "crear_recordatorio"
    assert payload["response_text"] == "Listo, mañana a las 7"
    assert payload["created_at"] == "2026-11-29T16:15:00+00:00"


def test_text_value_objects_trim_and_enforce_lengths() -> None:
    assert UserText("  hola  ").value == "hola"
    assert Intent("  cancelar ").value == "cancelar"
    assert ResponseText("  adiós ").value == "adiós"
    assert len(UserText("a" * 2000).value) == 2000
    assert len(Intent("a" * 100).value) == 100
    assert len(ResponseText("a" * 4000).value) == 4000

    for factory, value in (
        (UserText, "   "),
        (UserText, "a" * 2001),
        (Intent, ""),
        (Intent, "a" * 101),
        (ResponseText, "  "),
        (ResponseText, "a" * 4001),
    ):
        with pytest.raises(ValidationError):
            factory(value)


def test_created_at_rejects_naive_datetimes() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        CreatedAt(datetime(2026, 11, 29, 10, 15))
    assert CreatedAt(datetime(2026, 11, 29, 10, 15, tzinfo=UTC)).value.tzinfo is UTC
