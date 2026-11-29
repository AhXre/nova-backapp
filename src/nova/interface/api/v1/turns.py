from fastapi import APIRouter, Depends, Response, status

from nova.application.errors import ConflictError
from nova.application.ports.uow import UnitOfWork
from nova.application.turn.dto import RecordTurnCommand
from nova.bootstrap import Container
from nova.interface.api.v1.deps import Principal, current_principal_identity, get_container, get_uow
from nova.interface.api.v1.schemas import TurnCreateRequest, TurnResponse

router = APIRouter(prefix="/turns", tags=["turns"])


@router.post("", response_model=TurnResponse, status_code=status.HTTP_201_CREATED)
async def record_turn(
    payload: TurnCreateRequest,
    response: Response,
    principal: Principal = Depends(current_principal_identity),
    uow: UnitOfWork = Depends(get_uow),
    container: Container = Depends(get_container),
) -> TurnResponse:
    if principal.is_device and principal.device_id != payload.device_id:
        raise ConflictError("device token does not match device_id")
    command = RecordTurnCommand(
        user_id=principal.user_id,
        device_id=payload.device_id,
        turn_id=payload.id,
        user_text=payload.user_text,
        intent=payload.intent,
        response_text=payload.response_text,
        created_at=payload.created_at,
    )
    result = await container.turns(uow).record.execute(command)
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return TurnResponse.model_validate(result.turn)
