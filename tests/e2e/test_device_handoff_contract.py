import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime
from uuid import UUID, uuid4

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import FakeLimiter, FakePush, FakeUnitOfWork

from nova.bootstrap import Container
from nova.domain.reminder.fire_ids import canonical_fire_id
from nova.infrastructure.events.redis_event_bus import EVENT_CHANNEL_PREFIX, RedisEventPublisher
from nova.interface.http.app import create_app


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
        json={"code": code.json()["code"], "name": "Nova Pi", "app_version": "1.0.0"},
    )
    assert paired.status_code == 200
    return {"Authorization": f"Bearer {paired.json()['access_token']}"}


def _published_events(container: Container, event_type: str) -> list[dict[str, object]]:
    return [
        payload
        for channel, message in container.redis.published
        if channel == f"{EVENT_CHANNEL_PREFIX}:all"
        if (payload := json.loads(message)).get("event_type") == event_type
    ]


@pytest.mark.asyncio
async def test_device_created_reminder_is_idempotent(
    client: AsyncClient,
    container: Container,
    uow: FakeUnitOfWork,
) -> None:
    user = await _login(client, "create-idempotent@example.com")
    device = await _pair(client, user)
    container.redis.published.clear()
    changes_before = len(uow.changes.items)

    reminder_id = str(uuid4())
    payload = {
        "id": reminder_id,
        "content": "llamar al dentista",
        "due_at": "2026-11-29T23:00:00+00:00",
        "recurrence": None,
        "origin": "device",
    }
    first = await client.post("/api/v1/reminders", headers=device, json=payload)
    assert first.status_code == 201
    created = first.json()
    assert created["id"] == reminder_id
    assert created["origin"] == "device"
    assert created["version"] == 1
    assert len(_published_events(container, "reminder.created")) == 1
    assert len(uow.changes.items) == changes_before + 1

    retry = await client.post("/api/v1/reminders", headers=device, json=payload)
    assert retry.status_code == 200
    assert retry.json() == created
    assert len(_published_events(container, "reminder.created")) == 1
    assert len(uow.changes.items) == changes_before + 1


@pytest.mark.asyncio
async def test_device_created_reminder_conflicts_and_payload_validation(
    client: AsyncClient,
    uow: FakeUnitOfWork,
) -> None:
    owner = await _login(client, "create-owner@example.com")
    other = await _login(client, "create-other@example.com")
    reminder_id = str(uuid4())
    payload = {
        "id": reminder_id,
        "content": "llamar al dentista",
        "due_at": "2026-11-29T23:00:00+00:00",
        "origin": "device",
    }
    created = await client.post("/api/v1/reminders", headers=owner, json=payload)
    assert created.status_code == 201
    changes_before = len(uow.changes.items)

    foreign = await client.post("/api/v1/reminders", headers=other, json=payload)
    assert foreign.status_code == 409
    assert "dentista" not in foreign.text

    for field, value in (
        ("content", "otro recordatorio"),
        ("due_at", "2026-11-30T23:00:00+00:00"),
        ("recurrence", "FREQ=DAILY"),
        ("origin", "mobile"),
    ):
        mismatched = await client.post(
            "/api/v1/reminders", headers=owner, json={**payload, field: value}
        )
        assert mismatched.status_code == 409

    missing_id = await client.post(
        "/api/v1/reminders",
        headers=owner,
        json={key: value for key, value in payload.items() if key != "id"},
    )
    assert missing_id.status_code == 422
    assert len(uow.changes.items) == changes_before

    mobile = await client.post(
        "/api/v1/reminders",
        headers=owner,
        json={"content": "sin id", "due_at": "2026-11-29T23:00:00+00:00"},
    )
    assert mobile.status_code == 201
    assert UUID(mobile.json()["id"]) != UUID(reminder_id)


@pytest.mark.asyncio
async def test_settings_accepts_paired_device_but_not_put_or_revoked_device(
    client: AsyncClient,
    uow: FakeUnitOfWork,
) -> None:
    user = await _login(client, "settings-device@example.com")
    device = await _pair(client, user)
    device_id = next(iter(uow.devices.items))

    response = await client.get("/api/v1/settings", headers=device)
    assert response.status_code == 200
    settings = response.json()
    assert set(settings) == {
        "id",
        "user_id",
        "assistant_name",
        "voice",
        "quiet_hours",
        "timezone",
        "origin",
        "version",
        "updated_at",
        "deleted_at",
    }
    assert settings["timezone"] == "America/Mexico_City"
    assert settings["voice"] == "es-ES-piper"

    response = await client.get("/api/v1/settings", headers=user)
    assert response.status_code == 200
    assert response.json() == settings

    put_payload = {
        "assistant_name": "Nova",
        "voice": "es-ES-piper",
        "quiet_hours": None,
        "timezone": "America/Mexico_City",
        "origin": "device",
    }
    denied = await client.put("/api/v1/settings", headers=device, json=put_payload)
    assert denied.status_code == 401

    revoked = await client.delete(f"/api/v1/devices/{device_id}", headers=user)
    assert revoked.status_code == 204
    assert (await client.get("/api/v1/settings", headers=device)).status_code == 401
    invalid = await client.get("/api/v1/settings", headers={"Authorization": "Bearer invalid"})
    assert invalid.status_code == 401


@pytest.mark.asyncio
async def test_report_fire_republishes_on_retry_without_second_mutation_or_push(
    client: AsyncClient,
    container: Container,
    push: FakePush,
    uow: FakeUnitOfWork,
) -> None:
    user = await _login(client, "fires@example.com")
    device = await _pair(client, user)
    device_id = next(iter(uow.devices.items))
    token = await client.patch(
        "/api/v1/devices/me/push-token", headers=device, json={"token": "fcm-token"}
    )
    assert token.status_code == 204

    created = await client.post(
        "/api/v1/reminders",
        headers=user,
        json={"content": "Tomar medicina", "due_at": "2026-11-29T12:00:00+00:00"},
    )
    assert created.status_code == 201
    reminder = created.json()
    due_at = datetime.fromisoformat(reminder["due_at"])
    fire_id = str(canonical_fire_id(UUID(reminder["id"]), due_at, reminder["version"]))
    fired_at = container.clock.now().isoformat()
    container.redis.published.clear()
    changes_before = len(uow.changes.items)

    report = await client.post(
        f"/api/v1/reminders/{reminder['id']}/fires",
        headers=device,
        json={"fire_id": fire_id, "fired_at": fired_at},
    )
    assert report.status_code == 204
    assert report.content == b""
    fired = (await client.get(f"/api/v1/reminders/{reminder['id']}", headers=user)).json()
    assert fired["status"] == "fired"
    assert fired["version"] == 2
    assert len(push.calls) == 1
    assert len(_published_events(container, "reminder.fired")) == 1
    assert len(uow.changes.items) == changes_before + 1

    retry = await client.post(
        f"/api/v1/reminders/{reminder['id']}/fires",
        headers=device,
        json={"fire_id": fire_id, "fired_at": fired_at},
    )
    assert retry.status_code == 204
    assert (await client.get(f"/api/v1/reminders/{reminder['id']}", headers=user)).json() == fired
    assert len(push.calls) == 1
    assert len(uow.changes.items) == changes_before + 1
    events = _published_events(container, "reminder.fired")
    assert len(events) == 2
    assert {event["fire_id"] for event in events} == {fire_id}
    assert {event["due_at"] for event in events} == {due_at.isoformat()}
    assert device_id in uow.devices.items


@pytest.mark.asyncio
async def test_report_fire_rejects_invalid_and_foreign_inputs(
    client: AsyncClient,
    container: Container,
) -> None:
    owner = await _login(client, "fires-owner@example.com")
    device = await _pair(client, owner)
    created = await client.post(
        "/api/v1/reminders",
        headers=owner,
        json={"content": "Tomar medicina", "due_at": "2026-11-29T12:00:00+00:00"},
    )
    assert created.status_code == 201
    reminder = created.json()
    due_at = datetime.fromisoformat(reminder["due_at"])
    fire_id = str(canonical_fire_id(UUID(reminder["id"]), due_at, reminder["version"]))
    path = f"/api/v1/reminders/{reminder['id']}/fires"

    for payload in (
        {"fire_id": "not-a-uuid", "fired_at": container.clock.now().isoformat()},
        {"fire_id": fire_id, "fired_at": "2026-11-29T12:00:00"},
    ):
        assert (await client.post(path, headers=device, json=payload)).status_code == 422

    mismatch = await client.post(
        path,
        headers=device,
        json={"fire_id": str(uuid4()), "fired_at": container.clock.now().isoformat()},
    )
    assert mismatch.status_code == 409

    other = await _login(client, "fires-other@example.com")
    foreign = await client.post(
        "/api/v1/reminders",
        headers=other,
        json={"content": "Privado", "due_at": "2026-11-29T12:00:00+00:00"},
    )
    assert foreign.status_code == 201
    denied = await client.post(
        f"/api/v1/reminders/{foreign.json()['id']}/fires",
        headers=device,
        json={"fire_id": uuid4().hex, "fired_at": container.clock.now().isoformat()},
    )
    assert denied.status_code == 404
    assert "Privado" not in denied.text

    no_bearer = await client.post(
        path, json={"fire_id": fire_id, "fired_at": container.clock.now().isoformat()}
    )
    assert no_bearer.status_code == 401
    user_token = await client.post(
        path,
        headers=owner,
        json={"fire_id": fire_id, "fired_at": container.clock.now().isoformat()},
    )
    assert user_token.status_code == 401


@pytest.mark.asyncio
async def test_device_issues_unassigned_pairing_code_claimable_by_one_user(
    client: AsyncClient,
    container: Container,
    uow: FakeUnitOfWork,
) -> None:
    issued = await client.post("/api/v1/auth/pairing-code/device")
    assert issued.status_code == 200
    code = issued.json()["code"]
    assert code and issued.json()["expires_at"]
    stored = next(iter(uow.pairing_codes.items.values()))
    assert stored.user_id is None

    owner = await _login(client, "pair-device-owner@example.com")
    paired = await client.post(
        "/api/v1/auth/pair",
        headers=owner,
        json={"code": code, "name": "Nova Pi"},
    )
    assert paired.status_code == 200
    device_token = paired.json()["access_token"]
    assert UUID(paired.json()["device_id"])
    assert (
        "email"
        not in container.tokens.decode(device_token, container.settings.jwt_device_audience).claims
    )
    with pytest.raises(jwt.InvalidTokenError):
        container.tokens.decode(device_token, container.settings.jwt_user_audience)

    other = await _login(client, "pair-device-other@example.com")
    second = await client.post(
        "/api/v1/auth/pair", headers=other, json={"code": code, "name": "Nova Pi 2"}
    )
    assert second.status_code == 409
    repeated = await client.post(
        "/api/v1/auth/pair", headers=owner, json={"code": code, "name": "Nova Pi again"}
    )
    assert repeated.status_code == 401
    assert len(uow.devices.items) == 1

    expired_code = (await client.post("/api/v1/auth/pairing-code/device")).json()["code"]
    container.clock.advance(301)
    expired = await client.post(
        "/api/v1/auth/pair", headers=other, json={"code": expired_code, "name": "Nova Pi 3"}
    )
    assert expired.status_code == 401

    container.clock.advance(-301)
    legacy_code = (await client.post("/api/v1/auth/pairing-code", headers=owner)).json()["code"]
    legacy = await client.post(
        "/api/v1/auth/pair", headers=owner, json={"code": legacy_code, "name": "Nova legacy"}
    )
    assert legacy.status_code == 200


@pytest.mark.asyncio
async def test_series_id_is_exposed_by_rest_wss_and_sync(
    client: AsyncClient,
    container: Container,
) -> None:
    user = await _login(client, "series@example.com")
    device = await _pair(client, user)
    series_id = str(uuid4())
    reminder_id = str(uuid4())
    payload = {
        "id": reminder_id,
        "content": "Tomar medicina",
        "due_at": "2026-11-29T12:00:00+00:00",
        "recurrence": "FREQ=DAILY",
        "origin": "device",
        "series_id": series_id,
    }
    container.redis.published.clear()
    created = await client.post("/api/v1/reminders", headers=device, json=payload)
    assert created.status_code == 201
    assert "series_id" in created.json()
    assert created.json()["series_id"] == series_id
    created_events = _published_events(container, "reminder.created")
    assert len(created_events) == 1
    assert created_events[0]["series_id"] == series_id

    sync = await client.get("/api/v1/sync?since=0", headers=device)
    assert sync.status_code == 200
    reminder_changes = [
        change
        for change in sync.json()["changes"]
        if change["payload"]["event_type"] == "reminder.created"
    ]
    assert len(reminder_changes) == 1
    assert reminder_changes[0]["payload"]["series_id"] == series_id

    retry = await client.post("/api/v1/reminders", headers=device, json=payload)
    assert retry.status_code == 200
    assert retry.json() == created.json()

    plain = await client.post(
        "/api/v1/reminders",
        headers=device,
        json={"content": "Sin serie", "due_at": "2026-11-29T13:00:00+00:00"},
    )
    assert plain.status_code == 201
    assert plain.json()["series_id"] is None
    assert _published_events(container, "reminder.created")[-1]["series_id"] is None

    container.redis.published.clear()
    updated = await client.patch(
        f"/api/v1/reminders/{reminder_id}",
        headers=device,
        json={
            "content": "Tomar medicina",
            "due_at": payload["due_at"],
            "recurrence": payload["recurrence"],
            "expected_version": 1,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["series_id"] == series_id
    update_events = _published_events(container, "reminder.updated")
    assert len(update_events) == 1
    assert update_events[0]["series_id"] == series_id

    container.redis.published.clear()
    reminder = (await client.get(f"/api/v1/reminders/{reminder_id}", headers=device)).json()
    fire_id = str(
        canonical_fire_id(
            UUID(reminder_id),
            datetime.fromisoformat(reminder["due_at"]),
            reminder["version"],
        )
    )
    reported = await client.post(
        f"/api/v1/reminders/{reminder_id}/fires",
        headers=device,
        json={"fire_id": fire_id, "fired_at": container.clock.now().isoformat()},
    )
    assert reported.status_code == 204
    fired_events = _published_events(container, "reminder.fired")
    assert len(fired_events) == 1
    assert fired_events[0]["series_id"] == series_id

    container.redis.published.clear()
    deleted = await client.delete(f"/api/v1/reminders/{reminder_id}", headers=device)
    assert deleted.status_code == 204
    deleted_events = _published_events(container, "reminder.deleted")
    assert len(deleted_events) == 1
    assert deleted_events[0]["series_id"] == series_id

    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]
    for name in ("ReminderCreateRequest", "ReminderUpdateRequest", "ReminderResponse"):
        assert "series_id" in schemas[name]["properties"]


@pytest.mark.asyncio
async def test_openapi_exposes_new_device_paths_with_201_create_default(
    client: AsyncClient,
) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/api/v1/reminders/{reminder_id}/fires" in paths
    assert "/api/v1/auth/pairing-code/device" in paths
    assert paths["/api/v1/reminders"]["post"]["responses"]["201"]


@pytest.mark.asyncio
async def test_device_pairing_code_endpoint_enforces_rate_limit(
    container: Container,
    uow: FakeUnitOfWork,
) -> None:
    limited = replace(container, rate_limiter=FakeLimiter(allowed=False))
    object.__setattr__(limited, "uow", lambda: uow)
    app = create_app(settings=limited.settings, container=limited)
    app.state.container = limited
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
        response = await http.post("/api/v1/auth/pairing-code/device")
    assert response.status_code == 429
