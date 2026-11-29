from collections.abc import AsyncIterator
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import FakeLimiter, FakePublisher, FakeUnitOfWork

from nova.bootstrap import Container
from nova.interface.http.app import create_app


def _build_client(container: Container, uow: FakeUnitOfWork) -> AsyncClient:
    object.__setattr__(container, "uow", lambda: uow)
    app = create_app(settings=container.settings, container=container)
    app.state.container = container
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


@pytest.fixture
async def client(container: Container, uow: FakeUnitOfWork) -> AsyncIterator[AsyncClient]:
    async with _build_client(container, uow) as http:
        yield http


@pytest.mark.asyncio
async def test_auth_reminders_sync_and_openapi(
    container: Container,
    uow: FakeUnitOfWork,
) -> None:
    object.__setattr__(container, "uow", lambda: uow)
    app = create_app(settings=container.settings, container=container)
    app.state.container = container

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/v1/auth/register",
            json={"email": "user@example.com", "password": "password123"},
        )
        assert response.status_code == 201
        UUID(response.json()["user_id"])

        response = await client.post(
            "/api/v1/auth/login",
            json={"email": "user@example.com", "password": "password123"},
        )
        assert response.status_code == 200
        tokens = response.json()
        user_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        response = await client.post("/api/v1/auth/pairing-code", headers=user_headers)
        assert response.status_code == 200
        pairing_code = response.json()["code"]

        response = await client.post(
            "/api/v1/auth/pair",
            headers=user_headers,
            json={"code": pairing_code, "name": "Nova Pi", "app_version": "1.0.0"},
        )
        assert response.status_code == 200
        device_token = response.json()["access_token"]
        device_headers = {"Authorization": f"Bearer {device_token}"}

        response = await client.patch(
            "/api/v1/devices/me/push-token",
            headers=device_headers,
            json={"token": "fcm-token"},
        )
        assert response.status_code == 204

        response = await client.post(
            "/api/v1/reminders",
            headers=user_headers,
            json={
                "id": str(uuid4()),
                "content": "Recuérdame llamar al dentista",
                "due_at": "2026-11-20T17:00:00Z",
                "origin": "device",
            },
        )
        assert response.status_code == 201
        reminder = response.json()
        assert reminder["status"] == "pending"

        response = await client.get("/api/v1/reminders", headers=user_headers)
        assert response.status_code == 200
        assert [item["id"] for item in response.json()] == [reminder["id"]]

        response = await client.get("/api/v1/sync?since=0", headers=user_headers)
        assert response.status_code == 200
        sync = response.json()
        assert sync["next_cursor"] >= 1
        assert sync["changes"][0]["payload"]["event_type"] == "device.paired"

        response = await client.get("/openapi.json")
        assert response.status_code == 200
        assert "/api/v1/reminders" in response.json()["paths"]


@pytest.mark.asyncio
async def test_register_rejects_invalid_input_without_creating_account(
    client: AsyncClient,
    uow: FakeUnitOfWork,
) -> None:
    for payload in (
        {"email": "not-an-email", "password": "password123"},
        {"email": "short-password@example.com", "password": "short"},
    ):
        response = await client.post("/api/v1/auth/register", json=payload)
        assert response.status_code == 422
        assert uow.users.items == {}

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "short-password@example.com", "password": "short"},
    )
    assert login.status_code == 401


@pytest.mark.asyncio
async def test_logout_returns_204_and_revokes_refresh_token(
    client: AsyncClient,
    container: Container,
    publisher: FakePublisher,
) -> None:
    credentials = {"email": "logout@example.com", "password": "password123"}
    registered = await client.post("/api/v1/auth/register", json=credentials)
    assert registered.status_code == 201
    login = await client.post("/api/v1/auth/login", json=credentials)
    assert login.status_code == 200
    tokens = login.json()
    refresh_token = tokens["refresh_token"]
    user_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    code = await client.post("/api/v1/auth/pairing-code", headers=user_headers)
    assert code.status_code == 200
    paired = await client.post(
        "/api/v1/auth/pair",
        headers=user_headers,
        json={"code": code.json()["code"], "name": "Nova Pi", "app_version": "1.0.0"},
    )
    assert paired.status_code == 200
    device_headers = {"Authorization": f"Bearer {paired.json()['access_token']}"}
    device_id = paired.json()["device_id"]

    publisher.events.clear()
    container.redis.published.clear()

    response = await client.post("/api/v1/auth/logout", json={"refresh_token": refresh_token})
    assert response.status_code == 204
    assert response.content == b""
    assert publisher.events == []
    assert container.redis.published == []

    response = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token})
    assert response.status_code == 401
    assert response.json()["detail"] == "invalid or expired refresh token"

    renewed = await client.post("/api/v1/auth/device/refresh", headers=device_headers)
    assert renewed.status_code == 200
    assert renewed.json()["device_id"] == device_id
    assert renewed.json()["access_token"]


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/api/v1/auth/register", {"email": "limited@example.com", "password": "password123"}),
        ("/api/v1/auth/login", {"email": "limited@example.com", "password": "password123"}),
        ("/api/v1/auth/refresh", {"refresh_token": "exhausted-refresh-token"}),
    ],
)
@pytest.mark.asyncio
async def test_auth_endpoints_return_429_when_limiter_is_exhausted(
    container: Container,
    uow: FakeUnitOfWork,
    path: str,
    payload: dict[str, str],
) -> None:
    limited_container = replace(container, rate_limiter=FakeLimiter(allowed=False))
    async with _build_client(limited_container, uow) as http:
        response = await http.post(path, json=payload)

        assert response.status_code == 429
        assert response.json()["detail"] == "too many requests"
