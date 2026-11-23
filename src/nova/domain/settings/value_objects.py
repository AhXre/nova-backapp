import re
from dataclasses import dataclass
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
