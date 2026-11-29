from uuid import UUID

from fastapi import APIRouter, Depends, Header

from nova.application.errors import ApplicationError
from nova.application.ports.uow import UnitOfWork
from nova.application.settings.dto import SettingsChange
from nova.bootstrap import Container
from nova.interface.api.v1.deps import current_principal, current_user_id, get_container, get_uow
from nova.interface.api.v1.schemas import SettingsResponse, SettingsUpdateRequest

router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("", response_model=SettingsResponse)
async def get_settings(
    user_id: UUID = Depends(current_principal),
    uow: UnitOfWork = Depends(get_uow),
    container: Container = Depends(get_container),
) -> SettingsResponse:
    result = await container.settings_use_cases(uow).get.execute(user_id)
    return SettingsResponse.model_validate(result)


@router.put("", response_model=SettingsResponse)
async def replace_settings(
    payload: SettingsUpdateRequest,
    if_match: str | None = Header(default=None, alias="If-Match"),
    user_id: UUID = Depends(current_user_id),
    uow: UnitOfWork = Depends(get_uow),
    container: Container = Depends(get_container),
) -> SettingsResponse:
    expected_version: int | None = None
    if if_match is not None:
        try:
            expected_version = int(if_match.strip().strip('"'))
        except ValueError as exc:
            raise ApplicationError("invalid If-Match header") from exc
    quiet_hours = payload.quiet_hours.model_dump() if payload.quiet_hours is not None else None
    result = await container.settings_use_cases(uow).replace.execute(
        user_id,
        SettingsChange(
            assistant_name=payload.assistant_name,
            voice=payload.voice,
            quiet_hours=quiet_hours,
            timezone=payload.timezone,
            origin=payload.origin,
        ),
        expected_version,
    )
    return SettingsResponse.model_validate(result)
