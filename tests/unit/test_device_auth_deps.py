from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from tests.conftest import FakePublisher, FakeUnitOfWork, FixedClock

from nova.application.identity.use_cases import (
    IssuePairingCode,
    PairDevice,
    RegisterUser,
    RevokeDevice,
)
from nova.bootstrap import Container
from nova.infrastructure.security.jwt_service import JwtTokenService
from nova.interface.api.v1.deps import (
    current_device,
    refresh_device_identity,
    websocket_identity,
)


def _credentials(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


async def _paired_device(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> tuple[UUID, UUID, str]:
    user_id = await RegisterUser(uow, container.hasher, container.clock).execute(
        "device@example.com", "password123"
    )
    code = await IssuePairingCode(uow, container.tokens, container.clock).execute(user_id)
    paired = await PairDevice(uow, container.tokens, container.clock, publisher).execute(
        user_id, code.code, "Nova Pi"
    )
    return user_id, paired.device_id, paired.access_token


@pytest.mark.asyncio
async def test_current_device_checks_identity_and_revocation(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, device_id, token = await _paired_device(uow, container, publisher)
    assert await current_device(_credentials(token), uow, container) == (user_id, device_id)

    await RevokeDevice(uow, container.clock, publisher).execute(user_id, device_id)
    with pytest.raises(HTTPException) as exc:
        await current_device(_credentials(token), uow, container)
    assert exc.value.status_code == 401
    assert exc.value.detail == "pairing required"


@pytest.mark.asyncio
async def test_websocket_identity_rejects_revoked_device(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, device_id, token = await _paired_device(uow, container, publisher)
    assert await websocket_identity(container, f"bearer, {token}", uow) == user_id

    await RevokeDevice(uow, container.clock, publisher).execute(user_id, device_id)
    with pytest.raises(HTTPException) as exc:
        await websocket_identity(container, f"bearer, {token}", uow)
    assert exc.value.status_code == 401
    assert exc.value.detail == "pairing required"


@pytest.mark.asyncio
async def test_expired_device_token_refresh_only(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, device_id, _ = await _paired_device(uow, container, publisher)
    stale_clock = FixedClock(datetime.now(UTC) - timedelta(days=31))
    stale_tokens = JwtTokenService(container.settings, stale_clock)
    expired_token = stale_tokens.issue_device_token(str(user_id), str(device_id))

    with pytest.raises(HTTPException) as exc:
        await current_device(_credentials(expired_token), uow, container)
    assert exc.value.status_code == 401

    assert await refresh_device_identity(_credentials(expired_token), uow, container) == (
        user_id,
        device_id,
    )


@pytest.mark.asyncio
async def test_revoked_device_cannot_refresh(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, device_id, token = await _paired_device(uow, container, publisher)
    await RevokeDevice(uow, container.clock, publisher).execute(user_id, device_id)
    with pytest.raises(HTTPException) as exc:
        await refresh_device_identity(_credentials(token), uow, container)
    assert exc.value.status_code == 401
    assert exc.value.detail == "pairing required"
