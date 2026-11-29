from nova.domain.device.device import Device
from nova.domain.identity.pairing_code import PairingCode
from nova.domain.identity.refresh_token import RefreshToken
from nova.domain.identity.user import User
from nova.domain.reminder.fire import ReminderFire
from nova.domain.reminder.reminder import Reminder, ReminderOrigin, ReminderStatus
from nova.domain.reminder.value_objects import DueAt, RecurrenceRule, ReminderContent
from nova.domain.settings.settings import Settings, SettingsOrigin
from nova.domain.settings.value_objects import QuietHours, Timezone
from nova.domain.shared.ids import (
    ChangeId,
    DeviceId,
    FireId,
    PairingCodeId,
    RefreshTokenId,
    ReminderId,
    SettingsId,
    TurnId,
    UserId,
)
from nova.domain.sync.change import Change
from nova.domain.turn.turn import Turn
from nova.domain.turn.value_objects import CreatedAt, Intent, ResponseText, UserText
from nova.infrastructure.persistence.sqlalchemy.models import (
    ChangeModel,
    DeviceModel,
    PairingCodeModel,
    RefreshTokenModel,
    ReminderFireModel,
    ReminderModel,
    SettingsModel,
    TurnModel,
    UserModel,
)


def user_from_model(row: UserModel) -> User:
    return User(
        id=UserId(row.id),
        email=row.email,
        password_hash=row.password_hash,
        created_at=row.created_at,
        is_active=row.is_active,
    )


def refresh_token_from_model(row: RefreshTokenModel) -> RefreshToken:
    return RefreshToken(
        id=RefreshTokenId(row.id),
        user_id=UserId(row.user_id),
        token_hash=row.token_hash,
        expires_at=row.expires_at,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
    )


def pairing_code_from_model(row: PairingCodeModel) -> PairingCode:
    return PairingCode(
        id=PairingCodeId(row.id),
        user_id=UserId(row.user_id) if row.user_id is not None else None,
        code_hash=row.code_hash,
        expires_at=row.expires_at,
        created_at=row.created_at,
        consumed_at=row.consumed_at,
        device_id=DeviceId(row.device_id) if row.device_id else None,
    )


def device_from_model(row: DeviceModel) -> Device:
    return Device(
        id=DeviceId(row.id),
        user_id=UserId(row.user_id),
        name=row.name,
        paired_at=row.paired_at,
        last_state=row.last_state,
        last_seen_at=row.last_seen_at,
        app_version=row.app_version,
        fcm_token=row.fcm_token,
        revoked_at=row.revoked_at,
    )


def reminder_from_model(row: ReminderModel) -> Reminder:
    return Reminder(
        id=ReminderId(row.id),
        user_id=UserId(row.user_id),
        content=ReminderContent(row.content),
        due_at=DueAt(row.due_at),
        recurrence=RecurrenceRule(row.recurrence),
        status=ReminderStatus(row.status),
        origin=ReminderOrigin(row.origin),
        version=row.version,
        created_at=row.created_at,
        updated_at=row.updated_at,
        deleted_at=row.deleted_at,
        series_id=row.series_id,
    )


def settings_from_model(row: SettingsModel) -> Settings:
    quiet = row.quiet_hours
    return Settings(
        id=SettingsId(row.id),
        user_id=UserId(row.user_id),
        assistant_name=row.assistant_name,
        voice=row.voice,
        quiet_hours=QuietHours(quiet["start"], quiet["end"]) if quiet is not None else None,
        timezone=Timezone(row.timezone),
        origin=SettingsOrigin(row.origin),
        version=row.version,
        updated_at=row.updated_at,
        deleted_at=row.deleted_at,
    )


def fire_from_model(row: ReminderFireModel) -> ReminderFire:
    return ReminderFire(
        id=FireId(row.id),
        reminder_id=ReminderId(row.reminder_id),
        user_id=UserId(row.user_id),
        fired_at=row.fired_at,
        due_at=row.due_at,
    )


def turn_from_model(row: TurnModel) -> Turn:
    return Turn(
        id=TurnId(row.id),
        user_id=UserId(row.user_id),
        device_id=DeviceId(row.device_id),
        user_text=UserText(row.user_text),
        intent=Intent(row.intent),
        response_text=ResponseText(row.response_text),
        created_at=CreatedAt(row.created_at),
    )


def change_from_model(row: ChangeModel) -> Change:
    return Change(
        id=ChangeId(row.id),
        user_id=UserId(row.user_id),
        aggregate_type=row.aggregate_type,
        aggregate_id=row.aggregate_id,
        version=row.version,
        payload=dict(row.payload),
        occurred_at=row.occurred_at,
    )
