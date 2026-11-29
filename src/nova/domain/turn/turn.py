from dataclasses import dataclass
from uuid import uuid4

from nova.domain.shared.events import AggregateRoot
from nova.domain.shared.ids import DeviceId, TurnId, UserId, as_uuid
from nova.domain.turn.events import TurnCreated
from nova.domain.turn.value_objects import CreatedAt, Intent, ResponseText, UserText


@dataclass(slots=True)
class Turn(AggregateRoot):
    id: TurnId
    user_id: UserId
    device_id: DeviceId
    user_text: UserText
    intent: Intent
    response_text: ResponseText
    created_at: CreatedAt

    def __post_init__(self) -> None:
        super(Turn, self).__init__()

    @classmethod
    def create(
        cls,
        turn_id: TurnId,
        user_id: UserId,
        device_id: DeviceId,
        user_text: UserText,
        intent: Intent,
        response_text: ResponseText,
        created_at: CreatedAt,
    ) -> "Turn":
        turn = cls(
            id=turn_id,
            user_id=user_id,
            device_id=device_id,
            user_text=user_text,
            intent=intent,
            response_text=response_text,
            created_at=created_at,
        )
        turn.raise_event(
            TurnCreated(
                event_id=uuid4(),
                occurred_at=created_at.value,
                turn_id=as_uuid(turn_id),
                user_id=as_uuid(user_id),
                device_id=as_uuid(device_id),
                user_text=user_text.value,
                intent=intent.value,
                response_text=response_text.value,
                created_at=created_at.value,
            )
        )
        return turn
