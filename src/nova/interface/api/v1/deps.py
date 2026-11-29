from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from nova.application.errors import RateLimitError
from nova.application.ports.security import TokenClaims
from nova.application.ports.uow import UnitOfWork
from nova.bootstrap import Container
from nova.domain.shared.ids import DeviceId, UserId, as_uuid

bearer_scheme = HTTPBearer(auto_error=False)


def get_container(request: Request) -> Container:
    container: Container | None = getattr(request.app.state, "container", None)
    if container is None:
        raise RuntimeError("container is not configured")
    return container


async def get_uow(
    container: Container = Depends(get_container),
) -> AsyncIterator[UnitOfWork]:
    async with container.uow() as uow:
        yield uow


async def enforce_rate_limit(
    request: Request,
    container: Container = Depends(get_container),
) -> None:
    client = request.client.host if request.client else "unknown"
    key = f"ratelimit:{request.url.path}:{client}"
    allowed = await container.rate_limiter.allow(key, container.settings.rate_limit_per_minute, 60)
    if not allowed:
        raise RateLimitError("too many requests")


def _decode_device_claims(
    container: Container,
    token: str,
    *,
    verify_exp: bool = True,
) -> TokenClaims:
    try:
        return container.tokens.decode(
            token,
            container.settings.jwt_device_audience,
            verify_exp=verify_exp,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token"
        ) from exc


async def _resolve_device_identity(claims: TokenClaims, uow: UnitOfWork) -> tuple[UUID, UUID]:
    raw_device_id = claims.get("device_id")
    if raw_device_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="device token required"
        )
    try:
        user_id = UUID(claims.subject)
        device_id = UUID(str(raw_device_id))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token"
        ) from exc
    device = await uow.devices.get(DeviceId(device_id))
    if device is None or device.revoked_at is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="pairing required")
    if UserId(user_id) != device.user_id or as_uuid(device.id) != device_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid device token")
    return user_id, device_id


async def current_user_id(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    container: Container = Depends(get_container),
) -> UUID:
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing bearer token")
    try:
        claims = container.tokens.decode(
            credentials.credentials, container.settings.jwt_user_audience
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token"
        ) from exc
    return UUID(claims.subject)


async def current_device(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    uow: UnitOfWork = Depends(get_uow),
    container: Container = Depends(get_container),
) -> tuple[UUID, UUID]:
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing bearer token")
    claims = _decode_device_claims(container, credentials.credentials)
    return await _resolve_device_identity(claims, uow)


async def refresh_device_identity(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    uow: UnitOfWork = Depends(get_uow),
    container: Container = Depends(get_container),
) -> tuple[UUID, UUID]:
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing bearer token")
    claims = _decode_device_claims(container, credentials.credentials, verify_exp=False)
    return await _resolve_device_identity(claims, uow)


async def current_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    uow: UnitOfWork = Depends(get_uow),
    container: Container = Depends(get_container),
) -> UUID:
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing bearer token")
    try:
        claims = container.tokens.decode(
            credentials.credentials, container.settings.jwt_user_audience
        )
        return UUID(claims.subject)
    except Exception:
        pass
    try:
        device_claims = _decode_device_claims(container, credentials.credentials)
        user_id, _ = await _resolve_device_identity(device_claims, uow)
        return user_id
    except HTTPException as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token"
        ) from exc


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated caller, preserving which kind of JWT carried the identity."""

    user_id: UUID
    device_id: UUID | None = None
    is_device: bool = False


async def current_principal_identity(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    uow: UnitOfWork = Depends(get_uow),
    container: Container = Depends(get_container),
) -> Principal:
    """Resolve a user or device JWT, reusing the existing identity checks."""
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing bearer token")
    try:
        claims = container.tokens.decode(
            credentials.credentials, container.settings.jwt_user_audience
        )
        return Principal(user_id=UUID(claims.subject))
    except Exception:
        pass
    device_claims = _decode_device_claims(container, credentials.credentials)
    user_id, device_id = await _resolve_device_identity(device_claims, uow)
    return Principal(user_id=user_id, device_id=device_id, is_device=True)


async def websocket_identity(
    container: Container,
    protocols: str | None,
    uow: UnitOfWork,
) -> UUID:
    parts = [part.strip() for part in (protocols or "").split(",")]
    if len(parts) < 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="bearer subprotocol required"
        )
    claims = _decode_device_claims(container, parts[1])
    user_id, _ = await _resolve_device_identity(claims, uow)
    return user_id


def pagination_params(limit: int = 100, offset: int = 0) -> tuple[int, int]:
    return max(1, min(limit, 500)), max(0, offset)
