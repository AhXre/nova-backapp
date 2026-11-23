from datetime import UTC, datetime
from uuid import UUID

import pytest
from tests.conftest import FakePublisher, FakeUnitOfWork

from nova.application.errors import ConflictError
from nova.application.settings.dto import SettingsChange
from nova.application.settings.use_cases import GetSettings, ReplaceSettings
from nova.application.sync.use_cases import GetChanges
from nova.bootstrap import Container
from nova.domain.settings.events import SettingsUpdated
from nova.domain.settings.settings import Settings, SettingsOrigin
from nova.domain.settings.value_objects import QuietHours, Timezone
from nova.domain.shared.errors import ValidationError
from nova.domain.shared.ids import UserId

USER_ID = UUID(int=101)


def _change(**overrides: object) -> SettingsChange:
    values: dict[str, object] = {
        "assistant_name": "Nova",
        "voice": "es-ES-piper",
        "quiet_hours": {"start": "22:00", "end": "07:00"},
        "timezone": "America/Mexico_City",
        "origin": "mobile",
    }
    values.update(overrides)
    return SettingsChange(
        assistant_name=str(values["assistant_name"]),
        voice=str(values["voice"]),
        quiet_hours=values["quiet_hours"],  # type: ignore[arg-type]
        timezone=str(values["timezone"]),
        origin=str(values["origin"]),
    )


def test_default_settings_and_value_objects() -> None:
    settings = Settings.defaults(UserId(USER_ID), datetime.now(UTC))
    assert settings.assistant_name == "Nova"
    assert settings.voice == "es-ES-piper"
    assert settings.quiet_hours is None
    assert settings.timezone.value == "America/Mexico_City"
    assert settings.origin is SettingsOrigin.DEVICE
    assert settings.version == 1

    quiet_hours = QuietHours("22:00", "07:00")
    assert quiet_hours.as_dict() == {"start": "22:00", "end": "07:00"}
    assert Timezone("Europe/Madrid").value == "Europe/Madrid"
    with pytest.raises(ValidationError, match="invalid timezone"):
        Timezone("Mars/Olympus")
    with pytest.raises(ValidationError, match="HH:MM"):
        QuietHours("25:00", "07:00")


@pytest.mark.asyncio
async def test_get_settings_lazily_creates_defaults(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    get = GetSettings(uow, container.clock, publisher)
    result = await get.execute(USER_ID)
    assert result.assistant_name == "Nova"
    assert result.version == 1
    assert await uow.settings.get(UserId(USER_ID)) is not None

    assert len(publisher.events) == 1
    event = publisher.events[0]
    assert isinstance(event, SettingsUpdated)
    assert event.event_type == "settings.updated"
    assert event.assistant_name == "Nova"
    assert event.voice == "es-ES-piper"
    assert event.origin == "device"
    assert event.version == 1

    changes = (await GetChanges(uow).execute(USER_ID, 0)).changes
    assert len(changes) == 1
    assert changes[0].aggregate_type == "settings"
    assert changes[0].payload["event_type"] == "settings.updated"
    assert changes[0].payload["version"] == 1

    again = await get.execute(USER_ID)
    assert again.id == result.id
    assert len(publisher.events) == 1


@pytest.mark.asyncio
async def test_replace_settings_bumps_version_and_records_full_event(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    get = GetSettings(uow, container.clock, publisher)
    await get.execute(USER_ID)
    publisher.events.clear()
    replace = ReplaceSettings(uow, container.clock, publisher)

    result = await replace.execute(
        USER_ID,
        _change(assistant_name="Nova cocina", origin="desktop"),
        expected_version=1,
    )
    assert result.version == 2
    assert result.origin == "desktop"
    assert result.quiet_hours == {"start": "22:00", "end": "07:00"}
    assert (await get.execute(USER_ID)).assistant_name == "Nova cocina"

    assert len(publisher.events) == 1
    event = publisher.events[0]
    assert isinstance(event, SettingsUpdated)
    assert event.event_type == "settings.updated"
    assert event.origin == "desktop"
    assert event.version == 2
    assert event.quiet_hours == {"start": "22:00", "end": "07:00"}

    changes = (await GetChanges(uow).execute(USER_ID, 0)).changes
    assert len(changes) == 2
    update = changes[-1]
    assert update.aggregate_type == "settings"
    assert update.payload["event_type"] == "settings.updated"
    assert update.payload["assistant_name"] == "Nova cocina"
    assert update.payload["origin"] == "desktop"


@pytest.mark.asyncio
async def test_replace_settings_rejects_stale_version(
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    replace = ReplaceSettings(uow, container.clock, publisher)
    with pytest.raises(ConflictError, match="stale"):
        await replace.execute(USER_ID, _change(), expected_version=99)
    assert await uow.settings.get(UserId(USER_ID)) is None
    assert publisher.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"timezone": "Mars/Olympus"}, "invalid timezone"),
        ({"quiet_hours": {"start": "22:99", "end": "07:00"}}, "HH:MM"),
        ({"origin": "web"}, "invalid settings origin"),
    ],
)
async def test_invalid_settings_leave_previous_record_unchanged(
    overrides: dict[str, object],
    message: str,
    uow: FakeUnitOfWork,
    container: Container,
    publisher: FakePublisher,
) -> None:
    replace = ReplaceSettings(uow, container.clock, publisher)
    original = await replace.execute(USER_ID, _change(assistant_name="Original"))
    with pytest.raises(ValidationError, match=message):
        await replace.execute(USER_ID, _change(**overrides))

    current = await GetSettings(uow, container.clock, publisher).execute(USER_ID)
    assert current.assistant_name == "Original"
    assert current.version == original.version
    assert current.timezone == original.timezone
    assert current.quiet_hours == original.quiet_hours
    assert len(publisher.events) == 1
