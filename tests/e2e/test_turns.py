import json
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import FakeUnitOfWork

from nova.bootstrap import Container
from nova.infrastructure.events.redis_event_bus import EVENT_CHANNEL_PREFIX, RedisEventPublisher
from nova.interface.http.app import create_app

TURN_PATH = "/api/v1/turns"


@pytest.fixture
async def client(container: Container, uow: FakeUnitOfWork) -> AsyncIterator[AsyncClient]:
    object.__setattr__(container, "uow", lambda: uow)
    object.__setattr__(container, "publisher", RedisEventPublisher(container.redis))
    app = create_app(settings=container.settings, container=container)
    app.state.container = container
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
        yield http


async def _login(client: AsyncClient, email: str) -> dict[str, str]:
    registered = await client.post(
        "/api/v1/auth/register", json={"email": email, "password": "password123"}
    )
    assert registered.status_code == 201
    logged = await client.post(
        "/api/v1/auth/login", json={"email": email, "password": "password123"}
    )
    assert logged.status_code == 200
    return {"Authorization": f"Bearer {logged.json()['access_token']}"}


async def _pair(client: AsyncClient, user_headers: dict[str, str]) -> dict[str, str]:
    code = await client.post("/api/v1/auth/pairing-code", headers=user_headers)
    assert code.status_code == 200
    paired = await client.post(
        "/api/v1/auth/pair",
        headers=user_headers,
        json={"code": code.json()["code"], "name": "Nova Pi"},
    )
    assert paired.status_code == 200
    return {"Authorization": f"Bearer {paired.json()['access_token']}"}


def _payload(device_id: UUID, turn_id: UUID | None = None) -> dict[str, object]:
    return {
        "id": str(turn_id or uuid4()),
        "device_id": str(device_id),
        "user_text": "A las 7",
        "intent": "crear_recordatorio",
        "response_text": "Listo, mañana a las 7 de la mañana",
        "created_at": "2026-11-29T10:15:00-06:00",
    }


def _published_turn_events(container: Container) -> list[dict[str, object]]:
    return [
        payload
        for channel, message in container.redis.published
        if channel == f"{EVENT_CHANNEL_PREFIX}:all"
        if (payload := json.loads(message)).get("event_type") == "turn.created"
    ]


@pytest.mark.asyncio
async def test_device_turn_is_idempotent_and_delivered_by_sync(
    client: AsyncClient,
    container: Container,
    uow: FakeUnitOfWork,
) -> None:
    user = await _login(client, "turn-device@example.com")
    device = await _pair(client, user)
    device_id = next(iter(uow.devices.items))
    user_id = next(iter(uow.devices.items.values())).user_id
    turn_id = uuid4()
    payload = _payload(device_id, turn_id)
    container.redis.published.clear()
    changes_before = len(uow.changes.items)

    first = await client.post(TURN_PATH, headers=device, json=payload)
    assert first.status_code == 201
    created = first.json()
    assert created == {
        "id": str(turn_id),
        "user_id": str(user_id),
        "device_id": str(device_id),
        "user_text": "A las 7",
        "intent": "crear_recordatorio",
        "response_text": "Listo, mañana a las 7 de la mañana",
        "created_at": "2026-11-29T16:15:00Z",
    }
    assert len(_published_turn_events(container)) == 1
    assert len(uow.changes.items) == changes_before + 1

    change = uow.changes.items[-1]
    assert change.aggregate_type == "turn"
    assert change.aggregate_id == turn_id
    assert change.payload["id"] == str(turn_id)
    assert change.payload["user_id"] == str(user_id)
    assert change.payload["device_id"] == str(device_id)
    assert change.payload["user_text"] == "A las 7"
    assert change.payload["intent"] == "crear_recordatorio"
    assert change.payload["response_text"] == "Listo, mañana a las 7 de la mañana"
    assert change.payload["created_at"] == "2026-11-29T16:15:00+00:00"

    retry = await client.post(TURN_PATH, headers=device, json=payload)
    assert retry.status_code == 200
    assert retry.json() == created
    assert len(_published_turn_events(container)) == 1
    assert len(uow.changes.items) == changes_before + 1

    sync = await client.get("/api/v1/sync?since=0", headers=device)
    assert sync.status_code == 200
    turn_changes = [item for item in sync.json()["changes"] if item["aggregate_type"] == "turn"]
    assert len(turn_changes) == 1
    assert turn_changes[0]["aggregate_id"] == str(turn_id)
    assert turn_changes[0]["payload"] == change.payload

    assert (await client.get(TURN_PATH, headers=device)).status_code == 405
    paths = (await client.get("/openapi.json")).json()["paths"]
    assert set(paths[TURN_PATH]) == {"post"}


@pytest.mark.asyncio
async def test_user_jwt_turn_uses_own_device_and_derives_user_from_token(
    client: AsyncClient,
    uow: FakeUnitOfWork,
) -> None:
    user = await _login(client, "turn-user@example.com")
    await _pair(client, user)
    device_id = next(iter(uow.devices.items))
    payload = _payload(device_id)

    created = await client.post(TURN_PATH, headers=user, json=payload)
    assert created.status_code == 201
    assert created.json()["user_id"] == str(next(iter(uow.devices.items.values())).user_id)

    foreign = await _login(client, "turn-foreign-device@example.com")
    denied = await client.post(TURN_PATH, headers=foreign, json=payload)
    assert denied.status_code == 409
    missing = await client.post(TURN_PATH, headers=user, json=_payload(uuid4()))
    assert missing.status_code == 409
    assert len(uow.turns.items) == 1


@pytest.mark.asyncio
async def test_revoked_device_jwt_cannot_record_a_turn(
    client: AsyncClient,
    uow: FakeUnitOfWork,
) -> None:
    user = await _login(client, "turn-revoked@example.com")
    device = await _pair(client, user)
    device_id = next(iter(uow.devices.items))

    revoked = await client.delete(f"/api/v1/devices/{device_id}", headers=user)
    assert revoked.status_code == 204
    denied = await client.post(TURN_PATH, headers=device, json=_payload(device_id))
    assert denied.status_code == 401
    assert uow.turns.items == {}


@pytest.mark.asyncio
async def test_turn_conflicts_and_validation(
    client: AsyncClient,
    uow: FakeUnitOfWork,
) -> None:
    owner = await _login(client, "turn-owner@example.com")
    device = await _pair(client, owner)
    device_id = next(iter(uow.devices.items))
    payload = _payload(device_id)
    created = await client.post(TURN_PATH, headers=device, json=payload)
    assert created.status_code == 201
    changes_before = len(uow.changes.items)

    other = await _login(client, "turn-other@example.com")
    foreign = await client.post(TURN_PATH, headers=other, json=payload)
    assert foreign.status_code == 409

    wrong_device = await client.post(TURN_PATH, headers=device, json=_payload(uuid4()))
    assert wrong_device.status_code == 409

    for field, value in (
        ("user_text", "Otro texto"),
        ("intent", "cancelar"),
        ("response_text", "Otra respuesta"),
        ("created_at", "2026-11-29T16:16:00+00:00"),
    ):
        mismatched = await client.post(TURN_PATH, headers=device, json={**payload, field: value})
        assert mismatched.status_code == 409

    invalid_payloads = (
        {key: value for key, value in payload.items() if key != "id"},
        {**payload, "id": "not-a-uuid"},
        {**payload, "device_id": "not-a-uuid"},
        {**payload, "created_at": "2026-11-29T10:15:00"},
        {**payload, "user_text": ""},
    )
    for invalid in invalid_payloads:
        response = await client.post(TURN_PATH, headers=device, json=invalid)
        assert response.status_code == 422

    assert len(uow.changes.items) == changes_before
    assert len(uow.turns.items) == 1
