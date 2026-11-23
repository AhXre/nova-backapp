from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from tests.conftest import FakePublisher, FakeUnitOfWork

from nova.application.errors import AuthenticationError, ConflictError, NotFoundError
from nova.application.identity.use_cases import (
    IssuePairingCode,
    LoginUser,
    PairDevice,
    RefreshDeviceToken,
    RegisterUser,
    RenameDevice,
    RevokeDevice,
)
from nova.bootstrap import Container
from nova.domain.device.device import Device
from nova.domain.device.events import DeviceUpdated
from nova.domain.identity.pairing_code import PairingCode
from nova.domain.shared.errors import InvalidTransition
from nova.domain.shared.ids import DeviceId, PairingCodeId, UserId

if TYPE_CHECKING:
    from nova.application.identity.dto import PairingCodeResult


async def _register_and_code(
    uow: FakeUnitOfWork,
    container: Container,
    email: str,
) -> tuple[UUID, "PairingCodeResult"]:
    register = RegisterUser(uow, container.hasher, container.clock)
    user_id = await register.execute(email, "password123")
    result = await IssuePairingCode(uow, container.tokens, container.clock).execute(user_id)
    return user_id, result


@pytest.mark.asyncio
async def test_register_rejects_duplicate_email(uow: FakeUnitOfWork, container: Container) -> None:
    use_case = RegisterUser(uow, container.hasher, container.clock)
    await use_case.execute("user@example.com", "password123")
    with pytest.raises(ConflictError):
        await use_case.execute("USER@example.com", "password123")


@pytest.mark.asyncio
async def test_login_returns_tokens_for_valid_credentials(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    register = RegisterUser(uow, container.hasher, container.clock)
    await register.execute("user@example.com", "password123")
    tokens = await LoginUser(uow, container.hasher, container.tokens, container.clock).execute(
        "user@example.com", "password123"
    )
    claims = container.tokens.decode(tokens.access_token, container.settings.jwt_user_audience)
    assert claims.subject == str(claims.subject)
    assert tokens.refresh_token


@pytest.mark.asyncio
async def test_login_rejects_wrong_password(uow: FakeUnitOfWork, container: Container) -> None:
    register = RegisterUser(uow, container.hasher, container.clock)
    await register.execute("user@example.com", "password123")
    with pytest.raises(AuthenticationError):
        await LoginUser(uow, container.hasher, container.tokens, container.clock).execute(
            "user@example.com", "wrong-password"
        )


@pytest.mark.asyncio
async def test_pairing_code_is_single_use(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, result = await _register_and_code(uow, container, "user@example.com")
    pair = PairDevice(uow, container.tokens, container.clock, publisher)
    device_token = await pair.execute(user_id, result.code, "Nova Pi", "1.0.0")
    claims = container.tokens.decode(
        device_token.access_token, container.settings.jwt_device_audience
    )
    assert claims.get("device_id") == str(device_token.device_id)
    with pytest.raises(AuthenticationError):
        await pair.execute(user_id, result.code, "Nova Pi", "1.0.0")


@pytest.mark.asyncio
async def test_pair_rejects_foreign_and_consumed_codes_with_conflict(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    owner_id, result = await _register_and_code(uow, container, "owner@example.com")
    other_id = await RegisterUser(uow, container.hasher, container.clock).execute(
        "other@example.com", "password123"
    )
    pair = PairDevice(uow, container.tokens, container.clock, publisher)

    with pytest.raises(ConflictError, match="device belongs to another account"):
        await pair.execute(other_id, result.code, "Nova Pi")

    assert (await pair.execute(owner_id, result.code, "Nova Pi")).device_id
    with pytest.raises(ConflictError, match="device belongs to another account"):
        await pair.execute(other_id, result.code, "Nova Pi")


@pytest.mark.asyncio
async def test_pair_rejects_code_whose_device_belongs_to_another_user(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    caller_id, _ = await _register_and_code(uow, container, "caller@example.com")
    foreign_id = await RegisterUser(uow, container.hasher, container.clock).execute(
        "foreign@example.com", "password123"
    )
    foreign_device_id = DeviceId(UUID(int=42))
    now = container.clock.now()
    await uow.devices.add(Device.pair(foreign_device_id, UserId(foreign_id), "Foreign Pi", now))
    code = PairingCode(
        id=PairingCodeId(UUID(int=43)),
        user_id=UserId(caller_id),
        code_hash=container.tokens.hash_token("FOREIGN1"),
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        consumed_at=now,
        device_id=foreign_device_id,
    )
    await uow.pairing_codes.add(code)
    with pytest.raises(ConflictError, match="device belongs to another account"):
        await PairDevice(uow, container.tokens, container.clock, publisher).execute(
            caller_id, "FOREIGN1", "Nova Pi"
        )


@pytest.mark.asyncio
async def test_expired_pairing_code_remains_unauthorized(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, result = await _register_and_code(uow, container, "user@example.com")
    container.clock.advance(301)
    with pytest.raises(AuthenticationError, match="invalid or expired pairing code"):
        await PairDevice(uow, container.tokens, container.clock, publisher).execute(
            user_id, result.code, "Nova Pi"
        )


@pytest.mark.asyncio
async def test_refresh_device_token_succeeds_until_revocation(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, result = await _register_and_code(uow, container, "user@example.com")
    paired = await PairDevice(uow, container.tokens, container.clock, publisher).execute(
        user_id, result.code, "Nova Pi"
    )
    refresh = RefreshDeviceToken(uow, container.tokens)
    renewed = await refresh.execute(user_id, paired.device_id)
    assert renewed.device_id == paired.device_id
    assert container.tokens.decode(
        renewed.access_token, container.settings.jwt_device_audience
    ).subject == str(user_id)

    await RevokeDevice(uow, container.clock, publisher).execute(user_id, paired.device_id)
    with pytest.raises(AuthenticationError, match="pairing required"):
        await refresh.execute(user_id, paired.device_id)


@pytest.mark.asyncio
async def test_rename_device_persists_name_and_publishes_event(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, result = await _register_and_code(uow, container, "user@example.com")
    paired = await PairDevice(uow, container.tokens, container.clock, publisher).execute(
        user_id, result.code, "Nova Pi"
    )
    publisher.events.clear()

    renamed = await RenameDevice(uow, container.clock, publisher).execute(
        user_id, paired.device_id, "  Nova cocina  "
    )
    assert renamed.name == "Nova cocina"
    stored = await uow.devices.get(DeviceId(paired.device_id))
    assert stored is not None and stored.name == "Nova cocina"
    assert len(publisher.events) == 1
    event = publisher.events[0]
    assert isinstance(event, DeviceUpdated)
    assert event.event_type == "device.updated"
    assert event.name == "Nova cocina"


@pytest.mark.asyncio
async def test_rename_device_is_scoped_to_owner(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, result = await _register_and_code(uow, container, "user@example.com")
    paired = await PairDevice(uow, container.tokens, container.clock, publisher).execute(
        user_id, result.code, "Nova Pi"
    )
    other_id = UUID(int=777)
    with pytest.raises(NotFoundError):
        await RenameDevice(uow, container.clock, publisher).execute(
            other_id, paired.device_id, "Nova cocina"
        )


@pytest.mark.asyncio
async def test_renaming_revoked_device_raises_conflict(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, result = await _register_and_code(uow, container, "user@example.com")
    paired = await PairDevice(uow, container.tokens, container.clock, publisher).execute(
        user_id, result.code, "Nova Pi"
    )
    await RevokeDevice(uow, container.clock, publisher).execute(user_id, paired.device_id)

    with pytest.raises(ConflictError, match="cannot rename a revoked device"):
        await RenameDevice(uow, container.clock, publisher).execute(
            user_id, paired.device_id, "Nova cocina"
        )


def test_revoked_device_cannot_be_renamed() -> None:
    device = Device.pair(DeviceId(UUID(int=1)), UserId(UUID(int=2)), "Nova", datetime.now(UTC))
    device.revoke(datetime.now(UTC))
    with pytest.raises(InvalidTransition, match="cannot rename a revoked device"):
        device.rename("Nova cocina", datetime.now(UTC))
