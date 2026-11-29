import json
from datetime import UTC, datetime
from enum import Enum
from uuid import uuid4

import pytest
from tests.conftest import FakeRedis

from nova.application.events import event_payload, json_safe
from nova.domain.reminder.events import ReminderCreated
from nova.domain.settings.events import SettingsUpdated
from nova.domain.turn.events import TurnCreated
from nova.infrastructure.events.redis_event_bus import RedisEventPublisher, serialize_event
from nova.interface.websocket.hub import is_wss_event


class _SampleEnum(Enum):
    VALUE = "value"


def test_event_payload_is_json_safe() -> None:
    event = SettingsUpdated(
        settings_id=uuid4(),
        user_id=uuid4(),
        assistant_name="Nova",
        voice="es-ES-piper",
        quiet_hours={"start": "22:00", "end": "07:00"},
        timezone="America/Mexico_City",
        origin="mobile",
        version=2,
        updated_at=datetime.now(UTC),
    )

    payload = event_payload(event)
    decoded = json.loads(json.dumps(payload))

    assert decoded["event_type"] == "settings.updated"
    assert decoded["event_id"] == str(event.event_id)
    assert decoded["aggregate_id"] == str(event.settings_id)
    assert decoded["settings_id"] == str(event.settings_id)
    assert decoded["user_id"] == str(event.user_id)
    assert decoded["occurred_at"] == event.occurred_at.isoformat()
    assert decoded["updated_at"] == event.updated_at.isoformat()
    assert decoded["quiet_hours"] == {"start": "22:00", "end": "07:00"}
    assert decoded["version"] == 2
    assert json.loads(serialize_event(event)) == decoded


def test_turn_events_stay_internal_and_other_events_still_reach_wss() -> None:
    turn_event = TurnCreated(
        turn_id=uuid4(),
        user_id=uuid4(),
        device_id=uuid4(),
        user_text="A las 7",
        intent="crear_recordatorio",
        response_text="Listo",
        created_at=datetime.now(UTC),
    )
    reminder_event = ReminderCreated(reminder_id=uuid4(), user_id=uuid4())
    assert is_wss_event(serialize_event(turn_event)) is False
    assert is_wss_event(serialize_event(reminder_event)) is True
    assert is_wss_event("not json") is False


def test_json_safe_normalizes_enum_and_nested_collections() -> None:
    identifier = uuid4()
    now = datetime.now(UTC)

    assert json_safe({"items": [_SampleEnum.VALUE, identifier, now]}) == {
        "items": ["value", str(identifier), now.isoformat()]
    }


@pytest.mark.asyncio
async def test_publisher_sends_user_and_global_channels() -> None:
    redis = FakeRedis()
    publisher = RedisEventPublisher(redis)  # type: ignore[arg-type]
    user_id = uuid4()
    event = ReminderCreated(
        reminder_id=uuid4(),
        user_id=user_id,
    )
    await publisher.publish(event)
    assert [channel for channel, _ in redis.published] == [
        f"nova:events:{user_id}",
        "nova:events:all",
    ]
    payload = json.loads(redis.published[0][1])
    assert payload["event_type"] == "reminder.created"
    assert payload["occurred_at"] == event.occurred_at.isoformat()
