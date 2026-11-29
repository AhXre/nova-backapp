import json
from collections.abc import Sequence

from redis.asyncio import Redis

from nova.application.events import event_payload
from nova.application.ports.events import EventPublisher
from nova.domain.shared.events import DomainEvent

EVENT_CHANNEL_PREFIX = "nova:events"


def serialize_event(event: DomainEvent) -> str:
    return json.dumps(event_payload(event), separators=(",", ":"))


class RedisEventPublisher(EventPublisher):
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def publish(self, event: DomainEvent) -> None:
        message = serialize_event(event)
        user_id = getattr(event, "user_id", None)
        if user_id is None:
            return
        channels = [f"{EVENT_CHANNEL_PREFIX}:{user_id}", f"{EVENT_CHANNEL_PREFIX}:all"]
        for channel in channels:
            await self._redis.publish(channel, message)

    async def publish_many(self, events: Sequence[DomainEvent]) -> None:
        for event in events:
            await self.publish(event)
