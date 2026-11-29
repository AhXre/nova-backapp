import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from nova.domain.shared.errors import ValidationError

_TIME_OF_DAY = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DEFAULT_TIMEZONE = "America/Mexico_City"


@dataclass(frozen=True, slots=True)
class Timezone:
    value: str

    def __post_init__(self) -> None:
        candidate = self.value.strip()
        try:
            ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
            raise ValidationError("invalid timezone") from exc
        object.__setattr__(self, "value", candidate)

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class QuietHours:
    start: str
    end: str

    def __post_init__(self) -> None:
        start = self.start.strip()
        end = self.end.strip()
        if not _TIME_OF_DAY.fullmatch(start) or not _TIME_OF_DAY.fullmatch(end):
            raise ValidationError("quiet hours must use HH:MM in 24-hour time")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    def as_dict(self) -> dict[str, str]:
        return {"start": self.start, "end": self.end}

    @staticmethod
    def _minutes(time_of_day: str) -> int:
        hour, minute = time_of_day.split(":")
        return int(hour) * 60 + int(minute)

    def contains(self, now: datetime, timezone: Timezone) -> bool:
        """Return whether ``now`` falls inside this window in the user's timezone.

        ``now`` must be an aware, UTC-normalized datetime; conversion to the user's
        local wall clock is delegated to :class:`zoneinfo.ZoneInfo` so DST shifts and
        overnight windows are handled without fixed offsets. A window with equal
        start and end times is empty.
        """
        local = now.astimezone(ZoneInfo(timezone.value))
        current = local.hour * 60 + local.minute
        start = self._minutes(self.start)
        end = self._minutes(self.end)
        if start <= end:
            return start <= current < end
        return current >= start or current < end
