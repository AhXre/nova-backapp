from nova.application.errors import ConflictError
from nova.application.events import record_events
from nova.application.ports.events import EventPublisher
from nova.application.ports.uow import UnitOfWork
from nova.application.turn.dto import RecordTurnCommand, RecordTurnResult, TurnView
from nova.domain.shared.ids import DeviceId, TurnId, UserId, as_uuid
from nova.domain.turn.turn import Turn
from nova.domain.turn.value_objects import CreatedAt, Intent, ResponseText, UserText


def to_view(turn: Turn) -> TurnView:
    return TurnView(
        id=as_uuid(turn.id),
        user_id=as_uuid(turn.user_id),
        device_id=as_uuid(turn.device_id),
        user_text=turn.user_text.value,
        intent=turn.intent.value,
        response_text=turn.response_text.value,
        created_at=turn.created_at.value,
    )


class RecordTurn:
    """Idempotently record a conversation turn; the id is supplied by the device."""

    def __init__(self, uow: UnitOfWork, publisher: EventPublisher) -> None:
        self._uow = uow
        self._publisher = publisher

    async def execute(self, command: RecordTurnCommand) -> RecordTurnResult:
        user_id = UserId(command.user_id)
        device_id = DeviceId(command.device_id)
        turn_id = TurnId(command.turn_id)
        user_text = UserText(command.user_text)
        intent = Intent(command.intent)
        response_text = ResponseText(command.response_text)
        created_at = CreatedAt(command.created_at)

        device = await self._uow.devices.get(device_id)
        if device is None or device.user_id != user_id:
            raise ConflictError("device does not belong to the authenticated user")

        existing = await self._uow.turns.get_by_id(turn_id)
        if existing is not None:
            if existing.user_id != user_id:
                raise ConflictError("turn id already exists")
            if (
                existing.device_id != device_id
                or existing.user_text != user_text
                or existing.intent != intent
                or existing.response_text != response_text
                or existing.created_at != created_at
            ):
                raise ConflictError("turn id already exists with different payload")
            return RecordTurnResult(turn=to_view(existing), created=False)

        turn = Turn.create(
            turn_id=turn_id,
            user_id=user_id,
            device_id=device_id,
            user_text=user_text,
            intent=intent,
            response_text=response_text,
            created_at=created_at,
        )
        await self._uow.turns.add(turn)
        events = turn.pull_events()
        await record_events(self._uow, events)
        await self._uow.commit()
        await self._publisher.publish_many(events)
        return RecordTurnResult(turn=to_view(turn), created=True)
