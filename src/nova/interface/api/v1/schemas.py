from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from nova.domain.reminder.reminder import ReminderOrigin, ReminderStatus


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=10, max_length=256)


class TokenResponse(ORMModel):
    access_token: str
    refresh_token: str
    token_type: str
    expires_in: int


class PairingCodeResponse(ORMModel):
    code: str
    expires_at: datetime


class PairDeviceRequest(BaseModel):
    code: str = Field(min_length=6, max_length=64)
    name: str = Field(min_length=1, max_length=100)
    app_version: str | None = Field(default=None, max_length=64)


class DeviceTokenResponse(ORMModel):
    access_token: str
    device_id: UUID


class PushTokenRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class RenameDeviceRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class DeviceStateRequest(BaseModel):
    state: str = Field(min_length=1, max_length=32)
    app_version: str | None = Field(default=None, max_length=64)


class DeviceResponse(ORMModel):
    id: UUID
    name: str
    last_state: str
    last_seen_at: datetime | None
    app_version: str | None
    paired_at: datetime
    revoked_at: datetime | None


class QuietHoursSchema(BaseModel):
    start: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


class SettingsUpdateRequest(BaseModel):
    assistant_name: str = Field(min_length=1, max_length=100)
    voice: str = Field(min_length=1, max_length=64)
    quiet_hours: QuietHoursSchema | None = None
    timezone: str = Field(min_length=1, max_length=64)
    origin: Literal["mobile", "desktop", "device"]


class SettingsResponse(ORMModel):
    id: UUID
    user_id: UUID
    assistant_name: str
    voice: str
    quiet_hours: QuietHoursSchema | None
    timezone: str
    origin: str
    version: int
    updated_at: datetime
    deleted_at: datetime | None


class ReminderCreateRequest(BaseModel):
    id: UUID | None = None
    content: str = Field(min_length=1, max_length=500)
    due_at: datetime
    recurrence: str | None = Field(default=None, max_length=255)
    origin: ReminderOrigin = ReminderOrigin.MOBILE
    series_id: UUID | None = None

    @model_validator(mode="after")
    def device_requires_id(self) -> "ReminderCreateRequest":
        if self.origin == ReminderOrigin.DEVICE and self.id is None:
            raise ValueError("id is required when origin is device")
        return self


class FireReportRequest(BaseModel):
    fire_id: UUID
    fired_at: datetime

    @field_validator("fired_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("fired_at must be timezone-aware")
        return value


class ReminderUpdateRequest(BaseModel):
    content: str = Field(min_length=1, max_length=500)
    due_at: datetime
    recurrence: str | None = Field(default=None, max_length=255)
    expected_version: int | None = Field(default=None, ge=1)
    series_id: UUID | None = None


class SnoozeRequest(BaseModel):
    snooze_until: datetime
    expected_version: int | None = Field(default=None, ge=1)


class ReminderResponse(ORMModel):
    id: UUID
    user_id: UUID
    content: str
    due_at: datetime
    recurrence: str | None
    series_id: UUID | None
    status: ReminderStatus
    origin: ReminderOrigin
    version: int
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None


class TurnCreateRequest(BaseModel):
    id: UUID
    device_id: UUID
    user_text: str = Field(min_length=1, max_length=2000)
    intent: str = Field(min_length=1, max_length=100)
    response_text: str = Field(min_length=1, max_length=4000)
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value


class TurnResponse(ORMModel):
    id: UUID
    user_id: UUID
    device_id: UUID
    user_text: str
    intent: str
    response_text: str
    created_at: datetime


class SyncChangeResponse(ORMModel):
    id: int
    aggregate_type: str
    aggregate_id: UUID
    version: int
    payload: dict[str, object]
    occurred_at: datetime


class SyncResponse(ORMModel):
    changes: list[SyncChangeResponse]
    next_cursor: int


class HealthResponse(BaseModel):
    status: str
    service: str
