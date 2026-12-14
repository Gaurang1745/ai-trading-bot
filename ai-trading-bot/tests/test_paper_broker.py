"""Tests for PaperBroker."""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
import tempfile
from unittest.mock import MagicMock, patch
from src.database.db import Database
from src.database.migrations import run_migrations, initialize_paper_cash
from src.trading.paper_broker import PaperBroker, generate_paper_order_id


@pytest.fixture
def db():
    """Create a temporary database with migrations."""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    database = Database(tmp.name)
    run_migrations(database)
    initialize_paper_cash(database, 100000)
    yield database
    database.close()
    os.unlink(tmp.name)


@pytest.fixture
def mock_data_client():
    """Create a mock data client."""
    client = MagicMock()
    client.get_ltp.return_value = {"NSE:RELIANCE": {"last_price": 2500.0}}
    return client


@pytest.fixture
def broker(db, mock_data_client):
    """Create a PaperBroker instance."""
    return PaperBroker(db=db, data_client=mock_data_client)


class TestGeneratePaperOrderId:
    def test_format(self):
        oid = generate_paper_order_id()
        assert oid.startswith("PAPER_")
        assert len(oid) > 20

    def test_unique(self):
        ids = {generate_paper_order_id() for _ in range(100)}
        assert len(ids) == 100


class TestExecuteOrder:
    def test_market_buy_fills_immediately(self, broker):
        result = broker.execute_order({
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "transaction_type": "BUY",
            "order_type": "MARKET",
            "quantity": 5,
            "price": 0,
            "product": "CNC",
        })
        assert result["status"] == "COMPLETE"
        assert result["fill_price"] is not None
        assert result["order_id"].startswith("PAPER_")

    def test_limit_buy_pending(self, broker):
        # LTP is 2500, limit at 2400 should not fill
        result = broker.execute_order({
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "transaction_type": "BUY",
            "order_type": "LIMIT",
            "quantity": 5,
            "price": 2400,
            "product": "CNC",
        })
        assert result["status"] == "OPEN"

    def test_limit_buy_fills_at_ltp(self, broker):
        # LTP is 2500, limit at 2600 should fill at inside market LTP (2500), not 2600
        result = broker.execute_order({
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "transaction_type": "BUY",
            "order_type": "LIMIT",
            "quantity": 5,
            "price": 2600,
            "product": "CNC",
        })
        assert result["status"] == "COMPLETE"
        assert result["fill_price"] == 2500.0

    def test_sl_order_registered(self, broker):
        result = broker.execute_order({
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "transaction_type": "SELL",
            "order_type": "SL",
            "quantity": 5,
            "price": 2400,
            "product": "CNC",
            "stop_loss": 2400,
        })
        assert result["status"] == "TRIGGER PENDING"

    def test_rejected_when_no_ltp(self, broker):
        broker.data_client.get_ltp.return_value = {"NSE:TCS": {"last_price": 0}}
        result = broker.execute_order({
            "symbol": "TCS",
            "exchange": "NSE",
            "transaction_type": "BUY",
            "order_type": "MARKET",
            "quantity": 5,
            "product": "CNC",
        })
        assert result["status"] == "REJECTED"


class TestUpdateHoldings:
    def test_buy_new_holding(self, broker, db):
        broker.update_holdings("RELIANCE", "NSE", "BUY", 10, 2500.0)
        row = db.fetchone("SELECT * FROM paper_holdings WHERE symbol = 'RELIANCE'")
        assert row["quantity"] == 10
        assert row["avg_price"] == 2500.0

    def test_buy_average_up(self, broker, db):
        broker.update_holdings("RELIANCE", "NSE", "BUY", 10, 2500.0)
        broker.update_holdings("RELIANCE", "NSE", "BUY", 10, 2600.0)
        row = db.fetchone("SELECT * FROM paper_holdings WHERE symbol = 'RELIANCE'")
        assert row["quantity"] == 20
        assert row["avg_price"] == 2550.0

    def test_sell_partial(self, broker, db):
        broker.update_holdings("RELIANCE", "NSE", "BUY", 10, 2500.0)
        broker.update_holdings("RELIANCE", "NSE", "SELL", 5, 2600.0)
        row = db.fetchone("SELECT * FROM paper_holdings WHERE symbol = 'RELIANCE'")
        assert row["quantity"] == 5

    def test_sell_full_deletes(self, broker, db):
        broker.update_holdings("RELIANCE", "NSE", "BUY", 10, 2500.0)
        broker.update_holdings("RELIANCE", "NSE", "SELL", 10, 2600.0)
        row = db.fetchone("SELECT * FROM paper_holdings WHERE symbol = 'RELIANCE'")
        assert row is None


class TestUpdatePositions:
    def test_open_long_position(self, broker, db):
        broker.update_positions("RELIANCE", "NSE", "BUY", 5, 2500.0, 2450.0, 2575.0)
        row = db.fetchone(
            "SELECT * FROM paper_positions WHERE symbol = 'RELIANCE'"
        )
        assert row["quantity"] == 5
        assert row["side"] == "BUY"
        assert row["stop_loss"] == 2450.0
        assert row["target"] == 2575.0

    def test_close_position_returns_pnl(self, broker, db):
        broker.update_positions("RELIANCE", "NSE", "BUY", 5, 2500.0)
        pnl = broker.update_positions("RELIANCE", "NSE", "SELL", 5, 2600.0)
        assert pnl == 500.0  # (2600 - 2500) * 5

        # Position should be deleted
        row = db.fetchone(
            "SELECT * FROM paper_positions WHERE symbol = 'RELIANCE'"
        )
        assert row is None

    def test_open_short_position(self, broker, db):
        broker.update_positions("RELIANCE", "NSE", "SELL", 5, 2500.0)
        row = db.fetchone(
            "SELECT * FROM paper_positions WHERE symbol = 'RELIANCE'"
        )
        assert row["quantity"] == -5
        assert row["side"] == "SELL"


class TestClosePosition:
    def test_close_long_position(self, broker, db):
        from src.trading.paper_broker import calculate_zerodha_charges

        db.execute(
            "INSERT INTO paper_positions "
            "(symbol, exchange, product, quantity, entry_price, side, entry_timestamp) "
            "VALUES (?, ?, 'MIS', ?, ?, ?, ?)",
            ("RELIANCE", "NSE", 5, 2500.0, "BUY", "2026-03-01 10:00:00"),
        )
        initial_cash = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]

        broker.close_position("RELIANCE", 2600.0, "Target hit")

        # Position should be deleted
        row = db.fetchone(
            "SELECT * FROM paper_positions WHERE symbol = 'RELIANCE'"
        )
        assert row is None

        # Under 5x MIS leverage + Zerodha charges, closing releases 20% entry margin + gross P&L - exit charges
        entry_chg = calculate_zerodha_charges(2500.0 * 5, "MIS", "BUY", "NSE")["total"]
        exit_chg = calculate_zerodha_charges(2600.0 * 5, "MIS", "SELL", "NSE")["total"]
        final_cash = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        expected = round(initial_cash + (2500.0 * 5 / 5.0) + (2600.0 - 2500.0) * 5 - exit_chg, 2)
        assert round(final_cash, 2) == expected

        # Logs ONE clean SELL closing row with net-of-charges P&L (no synthetic CLOSE qty=0 row)
        trade_rows = db.fetchall("SELECT * FROM trades WHERE symbol = 'RELIANCE'")
        assert len(trade_rows) == 1
        assert trade_rows[0]["transaction_type"] == "SELL"
        assert trade_rows[0]["quantity"] == 5
        assert trade_rows[0]["fill_price"] == 2600.0
        assert trade_rows[0]["pnl"] == round(500.0 - entry_chg - exit_chg, 2)

    def test_close_short_position(self, broker, db):
        from src.trading.paper_broker import calculate_zerodha_charges

        # Full short round-trip under 5x MIS margin + Zerodha charges:
        # entry BLOCKS 20% margin + entry charges (never inflates cash!)
        initial_cash = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        entry_chg = calculate_zerodha_charges(2500.0 * 5, "MIS", "SELL", "NSE")["total"]
        exit_chg = calculate_zerodha_charges(2400.0 * 5, "MIS", "BUY", "NSE")["total"]
        broker.apply_fill("RELIANCE", "NSE", "SELL", 5, 2500.0, "MIS", brokerage=None)
        mid_cash = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        assert round(mid_cash, 2) == round(initial_cash - (2500.0 * 5 / 5.0 + entry_chg), 2)

        # Target hit (short) at 2400 -> net cash change == exact net P&L (500 - entry_chg - exit_chg)
        ev = broker.close_position("RELIANCE", 2400.0, "Target hit (short)")

        row = db.fetchone(
            "SELECT * FROM paper_positions WHERE symbol = 'RELIANCE'"
        )
        assert row is None
        final_cash = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        expected_net = round(500.0 - entry_chg - exit_chg, 2)
        assert round(final_cash - initial_cash, 2) == expected_net
        assert ev["pnl"] == expected_net

    def test_close_short_position_at_loss_debits_cash(self, broker, db):
        from src.trading.paper_broker import calculate_zerodha_charges

        # JSWINFRA regression: short SL loss must reduce cash by exact net loss (gross + entry + exit charges)
        initial_cash = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        entry_chg = calculate_zerodha_charges(321.29 * 180, "MIS", "SELL", "NSE")["total"]
        exit_chg = calculate_zerodha_charges(329.90 * 180, "MIS", "BUY", "NSE")["total"]
        broker.apply_fill("JSWINFRA", "NSE", "SELL", 180, 321.29, "MIS", brokerage=None)
        ev = broker.close_position("JSWINFRA", 329.90, "SL triggered (short)")
        final_cash = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        expected_net = round((321.29 - 329.90) * 180 - entry_chg - exit_chg, 2)
        assert round(final_cash - initial_cash, 2) == expected_net
        assert ev["pnl"] == expected_net

    def test_zerodha_cnc_and_mis_charge_schedule_and_reconciliation(self, broker, db):
        from src.trading.paper_broker import calculate_zerodha_charges, estimate_roundtrip_charges

        # Verify Rs 2,00,000 MIS round-trip charges (Rs 20/leg cap + 0.025% sell STT + exch + SEBI + stamp + 18% GST)
        mis_buy = calculate_zerodha_charges(200000.0, "MIS", "BUY", "NSE")
        mis_sell = calculate_zerodha_charges(200000.0, "MIS", "SELL", "NSE")
        assert mis_buy["brokerage"] == 20.0
        assert mis_buy["stt"] == 0.0
        assert mis_sell["brokerage"] == 20.0
        assert mis_sell["stt"] == 50.0  # 0.025% of 2L
        assert 110.0 < estimate_roundtrip_charges(200000.0, "MIS", "NSE") < 125.0

        # Verify Rs 1,00,000 CNC round-trip charges (0 brok + 0.1% STT both ways + 0.015% buy stamp + 13.50+GST DP)
        cnc_buy = calculate_zerodha_charges(100000.0, "CNC", "BUY", "NSE")
        cnc_sell = calculate_zerodha_charges(100000.0, "CNC", "SELL", "NSE")
        assert cnc_buy["brokerage"] == 0.0 and cnc_sell["brokerage"] == 0.0
        assert cnc_buy["stt"] == 100.0 and cnc_sell["stt"] == 100.0
        assert cnc_buy["stamp_duty"] == 15.0 and cnc_sell["stamp_duty"] == 0.0
        assert cnc_sell["dp"] == 13.5
        assert 230.0 < estimate_roundtrip_charges(100000.0, "CNC", "NSE") < 245.0

        # Full CNC buy -> sell cash change must equal exact net realized P&L to the paisa
        initial_cash = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        broker.apply_fill("INFY", "NSE", "BUY", 10, 1500.0, "CNC", brokerage=None)
        net_pnl = broker.apply_fill("INFY", "NSE", "SELL", 10, 1600.0, "CNC", brokerage=None, record_pnl=False)
        final_cash = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        assert round(final_cash - initial_cash, 2) == net_pnl
        assert net_pnl < 1000.0  # strictly less than Rs 1,000 gross after STT + DP + stamp + GST

    def test_update_positions_weighted_avg_on_short_scale_in(self, broker, db):
        # KPITTECH regression: scaling into a short must weighted-average entry_price
        broker.update_positions("KPITTECH", "NSE", "SELL", 100, 562.92)
        broker.update_positions("KPITTECH", "NSE", "SELL", 100, 558.62)
        row = db.fetchone("SELECT * FROM paper_positions WHERE symbol = 'KPITTECH'")
        assert row["quantity"] == -200
        assert row["entry_price"] == 560.77
        pnl = broker.update_positions("KPITTECH", "NSE", "BUY", 200, 560.13)
        assert pnl == 128.0  # (560.77 - 560.13) * 200, NOT +558!


class TestUpdateCash:
    def test_buy_debits(self, broker, db):
        initial = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        broker.update_cash("BUY", 10000, 20)
        final = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        assert final == initial - 10020

    def test_sell_credits(self, broker, db):
        initial = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        broker.update_cash("SELL", 10000, 20)
        final = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        assert final == initial + 9980


class TestCancelPendingMISOrders:
    def test_cancels_open_mis_orders(self, broker, db):
        db.execute(
            "INSERT INTO paper_orders "
            "(order_id, symbol, exchange, transaction_type, quantity, product, "
            "order_type, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ORD1", "RELIANCE", "NSE", "BUY", 5, "MIS", "LIMIT", "OPEN"),
        )
        db.execute(
            "INSERT INTO paper_orders "
            "(order_id, symbol, exchange, transaction_type, quantity, product, "
            "order_type, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ORD2", "TCS", "NSE", "BUY", 3, "CNC", "LIMIT", "OPEN"),
        )

        broker.cancel_pending_mis_orders()

        mis_order = db.fetchone("SELECT status FROM paper_orders WHERE order_id = 'ORD1'")
        cnc_order = db.fetchone("SELECT status FROM paper_orders WHERE order_id = 'ORD2'")
        assert mis_order["status"] == "CANCELLED"
        assert cnc_order["status"] == "OPEN"  # CNC not cancelled


class TestGetCandleOrLtp:
    def test_returns_synthetic_candle_from_ltp(self, broker):
        candle = broker.get_candle_or_ltp("RELIANCE", "NSE")
        assert candle is not None
        assert candle["high"] == 2500.0
        assert candle["low"] == 2500.0

    def test_returns_none_when_no_ltp(self, broker):
        broker.data_client.get_ltp.return_value = {}
        candle = broker.get_candle_or_ltp("UNKNOWN", "NSE")
        assert candle is None

    def test_prefers_candle_over_ltp(self, broker):
        mock_md = MagicMock()
        mock_md.fetch_recent_candle.return_value = {
            "open": 2490, "high": 2520, "low": 2480, "close": 2510, "volume": 1000
        }
        broker.market_data = mock_md

        candle = broker.get_candle_or_ltp("RELIANCE", "NSE")
        assert candle["high"] == 2520
        assert candle["low"] == 2480


class TestRecordTradePnl:
    def test_records_to_trades_table(self, broker, db):
        broker.record_trade_pnl("RELIANCE", 500.0)
        row = db.fetchone(
            "SELECT * FROM trades WHERE symbol = 'RELIANCE' AND transaction_type = 'CLOSE'"
        )
        assert row is not None
        assert row["pnl"] == 500.0
        assert row["mode"] == "PAPER"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
