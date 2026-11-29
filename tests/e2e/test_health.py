from dataclasses import replace

import pytest
from httpx import ASGITransport, AsyncClient
from tests.conftest import FakeRedis

from nova.bootstrap import Container
from nova.interface.http.app import create_app


class _FakeSession:
    """Async session stand-in that records statements and can simulate a Postgres outage."""

    def __init__(self, *, fail: bool) -> None:
        self.fail = fail
        self.statements: list[str] = []

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def execute(self, statement: object) -> None:
        self.statements.append(str(statement))
        if self.fail:
            raise RuntimeError("postgres unavailable")


class _FakeSessionFactory:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sessions: list[_FakeSession] = []

    def __call__(self) -> _FakeSession:
        session = _FakeSession(fail=self.fail)
        self.sessions.append(session)
        return session


class _FakeDatabase:
    def __init__(self, session_factory: _FakeSessionFactory) -> None:
        self.session_factory = session_factory


class _PingingRedis(FakeRedis):
    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail
        self.pings = 0

    async def ping(self) -> bool:
        self.pings += 1
        if self.fail:
            raise RuntimeError("redis unavailable")
        return await super().ping()


def _build_client(
    container: Container,
    *,
    postgres_down: bool = False,
    redis_down: bool = False,
) -> tuple[AsyncClient, _FakeSessionFactory, _PingingRedis]:
    """Build an app client with injectable Postgres/Redis failures, no real services."""
    session_factory = _FakeSessionFactory(fail=postgres_down)
    fake_redis = _PingingRedis(fail=redis_down)
    ready_container = replace(
        container,
        database=_FakeDatabase(session_factory),  # type: ignore[arg-type]
        redis=fake_redis,  # type: ignore[arg-type]
    )
    app = create_app(settings=ready_container.settings, container=ready_container)
    app.state.container = ready_container
    http = AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")
    return http, session_factory, fake_redis


@pytest.mark.asyncio
async def test_health_returns_ok_with_service_name(container: Container) -> None:
    http, sessions, redis = _build_client(container)
    async with http:
        response = await http.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": container.settings.app_name}
    assert sessions.sessions == []
    assert redis.pings == 0


@pytest.mark.asyncio
async def test_ready_returns_ready_when_postgres_and_redis_respond(container: Container) -> None:
    http, sessions, redis = _build_client(container)
    async with http:
        response = await http.get("/api/v1/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "service": container.settings.app_name}
    assert len(sessions.sessions) == 1
    assert sessions.sessions[0].statements == ["SELECT 1"]
    assert redis.pings == 1


@pytest.mark.parametrize(
    ("postgres_down", "redis_down"),
    [
        (True, False),
        (False, True),
        (True, True),
    ],
    ids=["postgres-down", "redis-down", "both-down"],
)
@pytest.mark.asyncio
async def test_ready_returns_503_when_a_dependency_is_unavailable(
    container: Container,
    postgres_down: bool,
    redis_down: bool,
) -> None:
    http, _, _ = _build_client(container, postgres_down=postgres_down, redis_down=redis_down)
    async with http:
        response = await http.get("/api/v1/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "dependency unavailable"}
