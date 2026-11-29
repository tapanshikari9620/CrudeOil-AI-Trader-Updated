from datetime import datetime, timezone
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from database.db_connection import Base
from database.models import PaperTrade, PaperTradeDailyQuota, VerifiedInstrument
from paper_trading.paper_execution_engine import (
    DailyTradeLimitExceeded,
    MarketSessionClosed,
    PaperExecutionEngine,
)


@pytest.fixture
def factory():
    db = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(db)
    with db.begin() as connection:
        connection.execute(text(
            "INSERT INTO paper_emergency_stop_state (id, enabled, reason, updated_at) "
            "VALUES (1, 0, '', CURRENT_TIMESTAMP)"
        ))
    sf = sessionmaker(bind=db, autoflush=False, autocommit=False, expire_on_commit=False)
    yield sf
    db.dispose()


def add_contract(sf, key):
    with sf.begin() as session:
        session.add(VerifiedInstrument(
            instrument_key=key, trading_symbol=key.split("|")[-1],
            exchange="MCX", segment="MCX_FO", instrument_type="CE",
            expiry="2099-12-31", strike_price=7000.0, lot_size=10,
            tick_size=0.1, contract_status="ACTIVE",
        ))


def entry(sf, engine, idx, stamp):
    key = f"MCX_FO|TEST{idx}CE"
    add_contract(sf, key)
    return engine.open_long_option(
        key, 10, 10.0, 10.1, 0.1, 8.0, 12.0, stamp, option_type="CE"
    )


def test_sixth_entry_rejected_and_quota_persists_after_restart(factory):
    engine = PaperExecutionEngine(session_factory=factory, max_trades_per_day=5)
    stamp = datetime(2026, 1, 2, 9, 15, tzinfo=timezone.utc)  # 14:45 IST
    for i in range(5):
        trade_id = entry(factory, engine, i, stamp)
        engine.close_trade(trade_id, 10.0, 10.1, 0.1, timestamp=stamp)
    restarted = PaperExecutionEngine(session_factory=factory, max_trades_per_day=5)
    with pytest.raises(DailyTradeLimitExceeded):
        entry(factory, restarted, 5, stamp)
    with factory() as session:
        quota = session.get(PaperTradeDailyQuota, "2026-01-02")
        assert quota.trade_count == 5
        assert session.scalar(select(PaperTrade).where(PaperTrade.status == "OPEN")) is None


def test_quota_day_key_uses_ist_date_across_utc_midnight(factory):
    engine = PaperExecutionEngine(session_factory=factory)
    stamp = datetime(2026, 1, 1, 18, 45, tzinfo=timezone.utc)  # 2026-01-02 00:15 IST
    with factory.begin() as session:
        engine._reserve_daily_quota(session, stamp)
    with factory() as session:
        assert session.get(PaperTradeDailyQuota, "2026-01-02").trade_count == 1


def test_entry_cutoff_is_exclusive_at_2355_ist(factory):
    engine = PaperExecutionEngine(session_factory=factory)
    add_contract(factory, "MCX_FO|LATECE")
    stamp = datetime.fromisoformat("2026-01-02T23:55:00+05:30")
    with pytest.raises(MarketSessionClosed):
        engine.open_long_option(
            "MCX_FO|LATECE", 10, 10.0, 10.1, 0.1, 8.0, 12.0,
            stamp, option_type="CE"
        )


def test_entry_at_2354_ist_is_allowed(factory):
    engine = PaperExecutionEngine(session_factory=factory)
    stamp = datetime.fromisoformat("2026-01-02T23:54:00+05:30")
    entry(factory, engine, 1, stamp)


def test_quota_reservation_rolls_back_if_fill_fails(factory):
    class BrokenBroker:
        def market_fill(self, *args, **kwargs):
            raise RuntimeError("simulated local fill failure")
    engine = PaperExecutionEngine(broker=BrokenBroker(), session_factory=factory)
    stamp = datetime.fromisoformat("2026-01-02T10:00:00+05:30")
    add_contract(factory, "MCX_FO|BROKENCE")
    with pytest.raises(RuntimeError, match="simulated local fill failure"):
        engine.open_long_option(
            "MCX_FO|BROKENCE", 10, 10.0, 10.1, 0.1, 8.0, 12.0,
            stamp, option_type="CE"
        )
    with factory() as session:
        assert session.get(PaperTradeDailyQuota, "2026-01-02") is None
        assert session.scalar(select(PaperTrade)) is None


def test_daily_quota_migration_backfills_ist_days_idempotently(tmp_path):
    from database.db_connection import _migrate_paper_trade_daily_quotas

    db = create_engine(f"sqlite:///{(tmp_path / 'migration.sqlite').as_posix()}")
    Base.metadata.create_all(db)
    with db.begin() as connection:
        connection.execute(
            PaperTrade.__table__.insert(),
            [
                {
                    "instrument_key": "MCX_FO|OLD1", "side": "BUY", "quantity": 10,
                    "status": "CLOSED", "opened_at": datetime(2026, 1, 1, 18, 45),
                },
                {
                    "instrument_key": "MCX_FO|OLD2", "side": "BUY", "quantity": 10,
                    "status": "CLOSED", "opened_at": datetime(2026, 1, 1, 19, 0),
                },
            ],
        )
    _migrate_paper_trade_daily_quotas(db)
    _migrate_paper_trade_daily_quotas(db)
    from sqlalchemy.orm import Session
    with Session(db) as session:
        quota = session.get(PaperTradeDailyQuota, "2026-01-02")
        assert quota.trade_count == 2
        assert session.scalar(select(PaperTrade.id).where(PaperTrade.status == "CLOSED")) is not None
    db.dispose()


def test_concurrent_quota_reservations_never_exceed_limit(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock

    db = create_engine(
        f"sqlite:///{(tmp_path / 'concurrent.sqlite').as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    Base.metadata.create_all(db)
    sf = sessionmaker(bind=db, autoflush=False, autocommit=False)
    engine = PaperExecutionEngine(session_factory=sf, max_trades_per_day=5)
    stamp = datetime.fromisoformat("2026-01-02T10:00:00+05:30")
    lock = Lock()
    outcomes = []

    def reserve(_):
        try:
            with sf.begin() as session:
                engine._reserve_daily_quota(session, stamp)
            result = "reserved"
        except DailyTradeLimitExceeded:
            result = "rejected"
        with lock:
            outcomes.append(result)

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(reserve, range(10)))
    assert outcomes.count("reserved") == 5
    assert outcomes.count("rejected") == 5
    with sf() as session:
        assert session.get(PaperTradeDailyQuota, "2026-01-02").trade_count == 5
    db.dispose()


def test_settings_default_mcx_close_time_is_2355(monkeypatch):
    from config.settings import Settings
    monkeypatch.delenv("MCX_MARKET_CLOSE_TIME", raising=False)
    cfg = Settings()
    assert cfg.mcx_market_open_time == "09:00"
    assert cfg.mcx_market_close_time == "23:55"
    cfg.validate()


def test_settings_rejects_invalid_market_session_order():
    from config.settings import Settings
    cfg = Settings(mcx_market_open_time="23:55", mcx_market_close_time="09:00")
    with pytest.raises(ValueError, match="open time must be earlier"):
        cfg.validate()
