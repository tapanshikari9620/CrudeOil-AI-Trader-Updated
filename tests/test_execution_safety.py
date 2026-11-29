
def test_execution_engine_kill_switch_blocks_direct_entry_before_database_access():
    import pytest
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from paper_trading.paper_execution_engine import PaperExecutionEngine
    from risk_management.emergency_shutdown import EmergencyStopActive, KillSwitch

    class MustNotOpenSession:
        def begin(self):
            pytest.fail("Database transaction started despite emergency stop")

    switch = KillSwitch()
    switch.trip("manual safety test")

    engine = PaperExecutionEngine(
        session_factory=MustNotOpenSession(),
        kill_switch=switch,
    )

    # Use a deterministic timestamp inside the MCX trading session.
    valid_market_timestamp = datetime(
        2026, 1, 5, 12, 0,
        tzinfo=ZoneInfo("Asia/Kolkata"),
    )

    with pytest.raises(EmergencyStopActive, match="manual safety test"):
        engine.open_long_option(
            instrument_key="MCX_FO|TEST",
            quantity=1,
            bid=10.0,
            ask=10.1,
            tick_size=0.1,
            stop_loss=8.0,
            target=14.0,
            timestamp=valid_market_timestamp,
            option_type="CE",
        )
