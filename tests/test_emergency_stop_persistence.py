import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from risk_management.emergency_shutdown import (
    KillSwitch,
    EmergencyStopActive,
    EmergencyStopStateUnavailable,
)


@pytest.fixture
def emergency_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'emergency_test.db'}")
    factory = sessionmaker(bind=engine)

    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE paper_emergency_stop_state (
                id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL,
                reason TEXT NOT NULL,
                updated_at DATETIME
            )
        """))
        connection.execute(text("""
            INSERT INTO paper_emergency_stop_state
            (id, enabled, reason, updated_at)
            VALUES (1, 0, '', CURRENT_TIMESTAMP)
        """))

    yield factory
    engine.dispose()


def test_persistent_emergency_stop_blocks_new_entries(emergency_db):
    switch = KillSwitch(session_factory=emergency_db)
    switch.trip("safety test")

    with pytest.raises(EmergencyStopActive, match="safety test"):
        switch.require_new_trade_permitted()


def test_emergency_stop_remains_active_after_restart(emergency_db):
    first_instance = KillSwitch(session_factory=emergency_db)
    first_instance.trip("restart persistence test")

    restarted_instance = KillSwitch(session_factory=emergency_db)

    assert restarted_instance.permits_new_trade() is False

    with pytest.raises(EmergencyStopActive, match="restart persistence test"):
        restarted_instance.require_new_trade_permitted()


def test_missing_emergency_stop_row_fails_closed(emergency_db):
    with emergency_db.begin() as session:
        session.execute(
            text("DELETE FROM paper_emergency_stop_state WHERE id = 1")
        )

    switch = KillSwitch(session_factory=emergency_db)

    assert switch.permits_new_trade() is False

    with pytest.raises(EmergencyStopStateUnavailable):
        switch.require_new_trade_permitted()


def test_database_failure_fails_closed():
    class BrokenFactory:
        def __call__(self):
            raise RuntimeError("Simulated database failure")

    switch = KillSwitch(session_factory=BrokenFactory())

    assert switch.permits_new_trade() is False

    with pytest.raises(EmergencyStopStateUnavailable):
        switch.require_new_trade_permitted()
