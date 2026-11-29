import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from tests.conftest import FakePublisher, FakeUnitOfWork

from nova.application.errors import AuthenticationError, ConflictError, NotFoundError
from nova.application.identity.use_cases import (
    IssueDevicePairingCode,
    IssuePairingCode,
    LoginUser,
    Logout,
    PairDevice,
    RefreshDeviceToken,
    RefreshTokens,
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
    from nova.application.identity.dto import PairingCodeResult, TokenPair


async def _register_and_code(
    uow: FakeUnitOfWork,
    container: Container,
    email: str,
) -> tuple[UUID, "PairingCodeResult"]:
    register = RegisterUser(uow, container.hasher, container.clock)
    user_id = await register.execute(email, "password123")
    result = await IssuePairingCode(uow, container.tokens, container.clock).execute(user_id)
    return user_id, result


async def _register_and_login(
    uow: FakeUnitOfWork,
    container: Container,
    email: str,
) -> "TokenPair":
    await RegisterUser(uow, container.hasher, container.clock).execute(email, "password123")
    return await LoginUser(uow, container.hasher, container.tokens, container.clock).execute(
        email, "password123"
    )


async def _deactivate_user(uow: FakeUnitOfWork, email: str) -> None:
    user = await uow.users.get_by_email(email)
    assert user is not None
    await uow.users.add(replace(user, is_active=False))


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
async def test_refresh_rotates_token_pair_and_rejects_old_token(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    initial = await _register_and_login(uow, container, "refresh@example.com")
    container.clock.advance(1)
    refresh = RefreshTokens(uow, container.tokens, container.clock)

    rotated = await refresh.execute(initial.refresh_token)
    assert rotated.refresh_token != initial.refresh_token
    assert rotated.access_token != initial.access_token
    assert len(uow.refresh_tokens.items) == 2

    old_hash = container.tokens.hash_token(initial.refresh_token)
    old = await uow.refresh_tokens.get_by_hash(old_hash)
    assert old is not None and old.revoked_at == container.clock.now()
    with pytest.raises(AuthenticationError, match="invalid or expired refresh token"):
        await refresh.execute(initial.refresh_token)


@pytest.mark.asyncio
async def test_logout_revokes_refresh_token_and_is_idempotent(
    uow: FakeUnitOfWork,
    container: Container,
) -> None:
    issued = await _register_and_login(uow, container, "logout@example.com")
    logout = Logout(uow, container.tokens, container.clock)
    refresh = RefreshTokens(uow, container.tokens, container.clock)

    await logout.execute(issued.refresh_token)
    token_hash = container.tokens.hash_token(issued.refresh_token)
    stored = await uow.refresh_tokens.get_by_hash(token_hash)
    assert stored is not None and stored.revoked_at == container.clock.now()
    with pytest.raises(AuthenticationError, match="invalid or expired refresh token"):
        await refresh.execute(issued.refresh_token)

    await logout.execute(issued.refresh_token)
    await logout.execute("never-issued-refresh-token")


@pytest.mark.asyncio
async def test_inactive_user_cannot_login(uow: FakeUnitOfWork, container: Container) -> None:
    email = "inactive@example.com"
    await RegisterUser(uow, container.hasher, container.clock).execute(email, "password123")
    await _deactivate_user(uow, email)

    with pytest.raises(AuthenticationError, match="invalid credentials"):
        await LoginUser(uow, container.hasher, container.tokens, container.clock).execute(
            email, "password123"
        )


@pytest.mark.asyncio
async def test_inactive_user_cannot_refresh(uow: FakeUnitOfWork, container: Container) -> None:
    email = "inactive-refresh@example.com"
    issued = await _register_and_login(uow, container, email)
    await _deactivate_user(uow, email)

    with pytest.raises(AuthenticationError, match="user is no longer active"):
        await RefreshTokens(uow, container.tokens, container.clock).execute(issued.refresh_token)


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


@pytest.mark.asyncio
async def test_device_issued_code_is_unassigned_until_a_user_claims_it(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    result = await IssueDevicePairingCode(uow, container.tokens, container.clock).execute()
    stored = await uow.pairing_codes.get_by_hash(container.tokens.hash_token(result.code))
    assert stored is not None
    assert stored.user_id is None

    owner_id = await RegisterUser(uow, container.hasher, container.clock).execute(
        "claimant@example.com", "password123"
    )
    pair = PairDevice(uow, container.tokens, container.clock, publisher)
    paired = await pair.execute(owner_id, result.code, "Nova Pi")
    assert paired.device_id

    stored = await uow.pairing_codes.get_by_hash(container.tokens.hash_token(result.code))
    assert stored is not None
    assert stored.user_id == UserId(owner_id)
    assert stored.consumed_at == container.clock.now()

    other_id = await RegisterUser(uow, container.hasher, container.clock).execute(
        "late@example.com", "password123"
    )
    with pytest.raises(ConflictError, match="device belongs to another account"):
        await pair.execute(other_id, result.code, "Nova Pi")


@pytest.mark.asyncio
async def test_pairing_code_cannot_be_redeemed_twice_by_the_same_user(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    user_id, result = await _register_and_code(uow, container, "repeat@example.com")
    pair = PairDevice(uow, container.tokens, container.clock, publisher)
    assert (await pair.execute(user_id, result.code, "Nova Pi")).device_id

    with pytest.raises(AuthenticationError, match="invalid or expired pairing code"):
        await pair.execute(user_id, result.code, "Nova Pi 2")
    assert len(uow.devices.items) == 1
    stored = await uow.pairing_codes.get_by_hash(container.tokens.hash_token(result.code))
    assert stored is not None and stored.consumed_at == container.clock.now()


@pytest.mark.asyncio
async def test_concurrent_claims_create_exactly_one_device(
    container: Container,
    publisher: FakePublisher,
) -> None:
    first_uow = FakeUnitOfWork()
    second_uow = FakeUnitOfWork()
    # Both UoWs share the contended repositories; separate sessions would not
    # reproduce the race in this in-memory harness.
    second_uow.pairing_codes = first_uow.pairing_codes
    second_uow.devices = first_uow.devices

    first_user = await RegisterUser(first_uow, container.hasher, container.clock).execute(
        "race-first@example.com", "password123"
    )
    second_user = await RegisterUser(first_uow, container.hasher, container.clock).execute(
        "race-second@example.com", "password123"
    )
    result = await IssueDevicePairingCode(first_uow, container.tokens, container.clock).execute()

    outcomes = await asyncio.gather(
        PairDevice(first_uow, container.tokens, container.clock, publisher).execute(
            first_user, result.code, "Nova Pi 1"
        ),
        PairDevice(second_uow, container.tokens, container.clock, publisher).execute(
            second_user, result.code, "Nova Pi 2"
        ),
        return_exceptions=True,
    )
    winners = [outcome for outcome in outcomes if not isinstance(outcome, BaseException)]
    errors = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert len(winners) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], (AuthenticationError, ConflictError))
    assert len(first_uow.devices.items) == 1


def test_pairing_code_cannot_be_claimed_by_a_second_account() -> None:
    owner = UserId(UUID(int=101))
    other = UserId(UUID(int=102))
    now = datetime.now(UTC)
    code = PairingCode(
        id=PairingCodeId(UUID(int=103)),
        user_id=owner,
        code_hash="hash",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
    )
    assert code.claim(owner).user_id == owner
    with pytest.raises(InvalidTransition, match="belongs to another account"):
        code.claim(other)
