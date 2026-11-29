from dataclasses import dataclass
from datetime import datetime

from nova.domain.shared.errors import ValidationError
from nova.domain.shared.ids import as_utc


@dataclass(frozen=True, slots=True)
class UserText:
    value: str

    def __post_init__(self) -> None:
        value = self.value.strip()
        if not value or len(value) > 2000:
            raise ValidationError("user_text must be 1-2000 characters")
        object.__setattr__(self, "value", value)


@dataclass(frozen=True, slots=True)
class Intent:
    value: str

    def __post_init__(self) -> None:
        value = self.value.strip()
        if not value or len(value) > 100:
            raise ValidationError("intent must be 1-100 characters")
        object.__setattr__(self, "value", value)


@dataclass(frozen=True, slots=True)
class ResponseText:
    value: str

    def __post_init__(self) -> None:
        value = self.value.strip()
        if not value or len(value) > 4000:
            raise ValidationError("response_text must be 1-4000 characters")
        object.__setattr__(self, "value", value)


@dataclass(frozen=True, slots=True)
class CreatedAt:
    """Timezone-aware turn timestamp, normalized to UTC for storage and comparison."""

    value: datetime

    def __post_init__(self) -> None:
        try:
            value = as_utc(self.value)
        except ValueError as exc:
            raise ValidationError("created_at must be timezone-aware") from exc
        object.__setattr__(self, "value", value)
