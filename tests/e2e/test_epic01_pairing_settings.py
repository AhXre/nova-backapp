from collections.abc import AsyncIterator
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import FakeUnitOfWork

from nova.bootstrap import Container
from nova.infrastructure.events.redis_event_bus import RedisEventPublisher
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
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "password123"},
    )
    assert response.status_code == 201
    response = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "password123"},
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _pair(client: AsyncClient, user_headers: dict[str, str]) -> tuple[dict[str, str], UUID]:
    code = await client.post("/api/v1/auth/pairing-code", headers=user_headers)
    assert code.status_code == 200
    response = await client.post(
        "/api/v1/auth/pair",
        headers=user_headers,
        json={"code": code.json()["code"], "name": "Nova Pi", "app_version": "1.0.0"},
    )
    assert response.status_code == 200
    return (
        {"Authorization": f"Bearer {response.json()['access_token']}"},
        UUID(response.json()["device_id"]),
    )


@pytest.mark.asyncio
async def test_pair_requires_user_bearer_and_rejects_foreign_code(client: AsyncClient) -> None:
    response = await client.post(
        "/api/v1/auth/pair",
        json={"code": "ABC12345", "name": "Nova Pi"},
    )
    assert response.status_code == 401

    owner = await _login(client, "owner@example.com")
    other = await _login(client, "other@example.com")
    code = await client.post("/api/v1/auth/pairing-code", headers=owner)
    assert code.status_code == 200
    foreign_code = code.json()["code"]

    response = await client.post(
        "/api/v1/auth/pair",
        headers=other,
        json={"code": foreign_code, "name": "Nova Pi"},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "device belongs to another account"

    response = await client.post(
        "/api/v1/auth/pair",
        headers=owner,
        json={"code": foreign_code, "name": "Nova Pi"},
    )
    assert response.status_code == 200

    response = await client.post(
        "/api/v1/auth/pair",
        headers=other,
        json={"code": foreign_code, "name": "Nova Pi"},
    )
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_device_refresh_and_immediate_revocation(client: AsyncClient) -> None:
    user = await _login(client, "device@example.com")
    device, device_id = await _pair(client, user)

    response = await client.post("/api/v1/auth/device/refresh", headers=device)
    assert response.status_code == 200
    assert UUID(response.json()["device_id"]) == device_id
    renewed = {"Authorization": f"Bearer {response.json()['access_token']}"}

    response = await client.patch(
        "/api/v1/devices/me/state",
        headers=renewed,
        json={"state": "ESCUCHA", "app_version": "1.1.0"},
    )
    assert response.status_code == 204

    response = await client.delete(f"/api/v1/devices/{device_id}", headers=user)
    assert response.status_code == 204

    response = await client.post("/api/v1/auth/device/refresh", headers=device)
    assert response.status_code == 401
    assert response.json()["detail"] == "pairing required"

    response = await client.patch(
        "/api/v1/devices/me/state", headers=device, json={"state": "ESCUCHA"}
    )
    assert response.status_code == 401
    assert response.json()["detail"] == "pairing required"


@pytest.mark.asyncio
async def test_rename_revoked_device_returns_conflict(client: AsyncClient) -> None:
    user = await _login(client, "rename-revoked@example.com")
    _, device_id = await _pair(client, user)

    response = await client.delete(f"/api/v1/devices/{device_id}", headers=user)
    assert response.status_code == 204

    response = await client.patch(
        f"/api/v1/devices/{device_id}",
        headers=user,
        json={"name": "Nova cocina"},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "cannot rename a revoked device"


@pytest.mark.asyncio
async def test_rename_persists_and_publishes_device_updated(
    client: AsyncClient,
    uow: FakeUnitOfWork,
) -> None:
    user = await _login(client, "rename@example.com")
    _, device_id = await _pair(client, user)

    response = await client.patch(
        f"/api/v1/devices/{device_id}",
        headers=user,
        json={"name": "Nova cocina"},
    )
    assert response.status_code == 200
    assert response.json()["name"] == "Nova cocina"

    response = await client.get("/api/v1/devices", headers=user)
    assert response.json()[0]["name"] == "Nova cocina"

    changes = (await client.get("/api/v1/sync?since=0", headers=user)).json()["changes"]
    assert [item["payload"]["event_type"] for item in changes] == [
        "device.paired",
        "device.updated",
    ]
    assert changes[1]["payload"]["name"] == "Nova cocina"
    assert uow.devices.items[device_id].name == "Nova cocina"


@pytest.mark.asyncio
async def test_settings_malformed_if_match_returns_bad_request(client: AsyncClient) -> None:
    user = await _login(client, "if-match@example.com")
    defaults = (await client.get("/api/v1/settings", headers=user)).json()

    response = await client.put(
        "/api/v1/settings",
        headers={**user, "If-Match": "not-a-version"},
        json={
            "assistant_name": "Nova cocina",
            "voice": "es-ES-piper",
            "quiet_hours": None,
            "timezone": "America/Mexico_City",
            "origin": "mobile",
        },
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid If-Match header"
    assert (await client.get("/api/v1/settings", headers=user)).json() == defaults


@pytest.mark.asyncio
async def test_settings_contract(client: AsyncClient, container: Container) -> None:
    user = await _login(client, "settings@example.com")

    response = await client.get("/api/v1/settings", headers=user)
    assert response.status_code == 200
    defaults = response.json()
    assert defaults["assistant_name"] == "Nova"
    assert defaults["voice"] == "es-ES-piper"
    assert defaults["quiet_hours"] is None
    assert defaults["timezone"] == "America/Mexico_City"
    assert defaults["version"] == 1

    payload = {
        "assistant_name": "Nova cocina",
        "voice": "es-ES-piper",
        "quiet_hours": {"start": "22:00", "end": "07:00"},
        "timezone": "America/Mexico_City",
        "origin": "mobile",
    }
    response = await client.put(
        "/api/v1/settings",
        headers=user,
        json=payload,
    )
    assert response.status_code == 200
    updated = response.json()
    assert updated["version"] == 2
    assert updated["origin"] == "mobile"
    assert updated["quiet_hours"] == {"start": "22:00", "end": "07:00"}
    assert (await client.get("/api/v1/settings", headers=user)).json() == updated

    response = await client.put(
        "/api/v1/settings",
        headers={**user, "If-Match": "1"},
        json=payload,
    )
    assert response.status_code == 409

    for invalid in (
        {**payload, "timezone": "Mars/Olympus"},
        {**payload, "quiet_hours": {"start": "25:00", "end": "07:00"}},
        {**payload, "origin": "web"},
    ):
        response = await client.put("/api/v1/settings", headers=user, json=invalid)
        assert response.status_code == 422
    assert (await client.get("/api/v1/settings", headers=user)).json() == updated

    changes = (await client.get("/api/v1/sync?since=0", headers=user)).json()["changes"]
    settings_changes = [item for item in changes if item["aggregate_type"] == "settings"]
    assert len(settings_changes) == 2
    assert settings_changes[0]["payload"]["event_type"] == "settings.updated"
    assert settings_changes[0]["payload"]["assistant_name"] == "Nova"
    assert settings_changes[0]["version"] == 1
    assert settings_changes[1]["payload"]["event_type"] == "settings.updated"
    assert settings_changes[1]["payload"]["assistant_name"] == "Nova cocina"
    assert settings_changes[1]["payload"]["origin"] == "mobile"
    assert settings_changes[1]["version"] == 2

    published = getattr(container.redis, "published", [])
    settings_events = [
        message for channel, message in published if channel.endswith(f":{updated['user_id']}")
    ]
    assert any(
        '"event_type":"settings.updated"' in message
        and '"version":1' in message
        and '"assistant_name":"Nova"' in message
        for message in settings_events
    )
    assert any(
        '"event_type":"settings.updated"' in message
        and '"version":2' in message
        and '"origin":"mobile"' in message
        for message in settings_events
    )

    response = await client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/api/v1/settings" in paths
    assert "/api/v1/auth/device/refresh" in paths
    assert "/api/v1/devices/{device_id}" in paths
