from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from nova.domain.shared.ids import DeviceId, TurnId, UserId
from nova.domain.turn.turn import Turn
from nova.domain.turn.value_objects import CreatedAt, Intent, ResponseText, UserText
from nova.infrastructure.persistence.sqlalchemy.mappers import turn_from_model
from nova.infrastructure.persistence.sqlalchemy.models import TurnModel
from nova.infrastructure.persistence.sqlalchemy.repositories import SqlAlchemyTurnRepository


def _turn() -> Turn:
    return Turn.create(
        turn_id=TurnId(uuid4()),
        user_id=UserId(uuid4()),
        device_id=DeviceId(uuid4()),
        user_text=UserText("A las 7"),
        intent=Intent("crear_recordatorio"),
        response_text=ResponseText("Listo, mañana a las 7"),
        created_at=CreatedAt(datetime(2026, 11, 29, 10, 15, tzinfo=timezone(timedelta(hours=-6)))),
    )


def test_turn_row_round_trips_through_turn_table() -> None:
    turn = _turn()
    engine = create_engine("sqlite://")
    TurnModel.__table__.create(engine)

    with Session(engine) as session:
        session.add(SqlAlchemyTurnRepository._to_model(turn))
        session.commit()
        row = session.get(TurnModel, turn.id)
        assert row is not None
        # SQLite drops tzinfo on DateTime(timezone=True); Postgres keeps it.
        row.created_at = row.created_at.replace(tzinfo=UTC)
        restored = turn_from_model(row)

    assert restored.id == turn.id
    assert restored.user_id == turn.user_id
    assert restored.device_id == turn.device_id
    assert restored.user_text == turn.user_text
    assert restored.intent == turn.intent
    assert restored.response_text == turn.response_text
    assert restored.created_at.value == turn.created_at.value
    assert {column["name"] for column in inspect(engine).get_columns("turns")} == {
        "id",
        "user_id",
        "device_id",
        "user_text",
        "intent",
        "response_text",
        "created_at",
    }


def test_turn_migration_is_the_next_head_after_series_id() -> None:
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    scripts = ScriptDirectory.from_config(config)

    assert scripts.get_current_head() == "0005_turns"
    assert scripts.get_revision("0005_turns").down_revision == "0004_reminder_series_id"
