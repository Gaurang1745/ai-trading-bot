"""
Comprehensive v2 test suite covering:
  - PaperBroker hardening (MCX LIMIT fill regression, CNC SL/target auto-execution,
    reserved cash, order cancel/expiry, real days_held)
  - GuardrailEngine hardening (LTP deviation, SL=entry, R:R floor, 0.5% risk budget,
    duplicate working orders, same-session average-down, binary events, flat & nested
    risk_config overrides + expiry, MODIFY trail-gap floor, dry_run_order)
  - PlaybookManager (bounded 12-rule CRUD, char cap, expiry pruning, validated overrides)
  - QuotaGuard (`agy usage --json` parsing, <25%/<10%/exhausted/auth alerts, dedup)
  - AgyAgentRunner (`stream-json` parsing, tool trajectory capture)
  - TradingMCPServer (live Streamable HTTP endpoint, Bearer auth, tools/list & tools/call)
"""

import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.agents.agy_runner import (
    AgyAgentRun,
    AgyAgentRunner,
    parse_claude_stream_json_events,
    parse_stream_json_events,
)
from src.agents.quota_guard import QuotaStatus
from src.agents.playbook import PlaybookManager
from src.agents.quota_guard import QuotaGuard
from src.database.db import Database
from src.database.migrations import initialize_paper_cash, run_migrations
from src.mcp.trading_server import TradingMCPServer, TradingToolbox
from src.trading.execution_engine import ExecutionEngine
from src.trading.guardrails import GuardrailEngine
from src.trading.paper_broker import PaperBroker
from src.trading.portfolio_state import PortfolioStateManager

BOT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def tmp_env():
    """Spin up an isolated DB, mock Dhan client, PaperBroker, PortfolioState, and Guardrails."""
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()
    tmp_dir = tempfile.mkdtemp(prefix="v2_test_")

    db = Database(tmp_db.name)
    run_migrations(db)
    initialize_paper_cash(db, 1_000_000)

    config = {
        "experiment": {
            "start_date": (date.today() - timedelta(days=5)).isoformat(),
            "duration_days": 180,
            "starting_capital": 1_000_000,
        },
        "trading": {
            "mode": "PAPER",
            "max_position_pct": 0.20,
            "max_sector_pct": 0.35,
            "max_deployed_pct": 0.80,
            "min_cash_buffer_pct": 0.20,
            "min_stock_price": 10,
            "max_cnc_hold_days": 15,
            "unwind_phase_days": 5,
            "no_new_mis_after": "14:30",
        },
        "risk": {
            "daily_loss_limit_pct": 0.075,
            "default_sl_pct": 0.02,
            "min_sl_pct": 0.005,
            "max_sl_pct": 0.05,
            "min_confidence": 0.50,
            "min_risk_reward": 1.5,
            "max_risk_per_trade_pct": 0.005,
            "max_ltp_deviation_pct": 0.05,
            "min_trail_gap_pct": 0.01,
            "event_trade_max_pct": 0.05,
            "event_trade_min_confidence": 0.70,
        },
        "etfs": {"approved": ["NIFTYBEES", "GOLDBEES"]},
    }

    prices = {
        "NSE:MCX": {"last_price": 3193.0},
        "NSE:RELIANCE": {"last_price": 2500.0},
        "NSE:TCS": {"last_price": 4000.0},
    }
    data_client = MagicMock()
    data_client.get_ltp.side_effect = lambda keys: {k: prices[k] for k in keys if k in prices}

    portfolio = PortfolioStateManager(data_client=data_client, db=db, config=config)
    portfolio._last_quotes.update(prices)

    risk_cfg_path = os.path.join(tmp_dir, "risk_config.yaml")
    playbook_path = os.path.join(tmp_dir, "playbook.yaml")
    guardrails = GuardrailEngine(
        config=config,
        portfolio_state=portfolio,
        db=db,
        risk_override_path=risk_cfg_path,
    )
    guardrails.set_sector_map({"RELIANCE": "Energy", "TCS": "IT", "MCX": "Financials"})

    broker = PaperBroker(db=db, data_client=data_client, config=config)
    execution = ExecutionEngine(db=db, config=config, paper_broker=broker)
    pb_mgr = PlaybookManager(playbook_path=playbook_path, risk_config_path=risk_cfg_path)

    yield {
        "db": db,
        "config": config,
        "prices": prices,
        "data_client": data_client,
        "portfolio": portfolio,
        "guardrails": guardrails,
        "broker": broker,
        "execution": execution,
        "playbook": pb_mgr,
        "tmp_dir": tmp_dir,
        "risk_cfg_path": risk_cfg_path,
    }

    db.close()
    os.unlink(tmp_db.name)


# ─── 1. PAPER BROKER HARDENING ───


class TestPaperBrokerV2:
    def test_mcx_limit_buy_fills_at_inside_ltp_not_inflated_limit(self, tmp_env):
        """Regression for Experiment 1 Day-15 MCX blowout: BUY LIMIT 8400 @ LTP 3193 fills at 3193."""
        broker = tmp_env["broker"]
        res = broker.execute_order({
            "symbol": "MCX",
            "exchange": "NSE",
            "transaction_type": "BUY",
            "order_type": "LIMIT",
            "quantity": 6,
            "price": 8400.0,
            "product": "CNC",
            "stop_loss": 3100.0,
            "target": 3400.0,
        })
        assert res["status"] == "COMPLETE"
        assert res["fill_price"] == 3193.0

    def test_open_limit_reserves_cash_and_cancel_releases_it(self, tmp_env):
        broker = tmp_env["broker"]
        portfolio = tmp_env["portfolio"]
        # LTP is 2500, LIMIT 2400 stays OPEN and reserves 2400 * 10 = 24,000
        res = broker.execute_order({
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "transaction_type": "BUY",
            "order_type": "LIMIT",
            "quantity": 10,
            "price": 2400.0,
            "product": "CNC",
        })
        assert res["status"] == "OPEN"
        assert portfolio.get_reserved_cash() == 24000.0
        assert portfolio.get_available_cash() == 1_000_000 - 24000.0

        cancel_res = broker.cancel_order(res["order_id"], reason="stale")
        assert cancel_res["status"] == "CANCELLED"
        assert portfolio.get_reserved_cash() == 0.0
        assert portfolio.get_available_cash() == 1_000_000.0

    def test_cnc_sl_auto_executes_and_closes_holding(self, tmp_env):
        broker = tmp_env["broker"]
        db = tmp_env["db"]

        # Buy 20 RELIANCE @ 2500 with SL=2450, target=2650
        broker.execute_order({
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "transaction_type": "BUY",
            "order_type": "LIMIT",
            "quantity": 20,
            "price": 2500.0,
            "product": "CNC",
            "stop_loss": 2450.0,
            "target": 2650.0,
        })
        assert db.fetchone("SELECT * FROM paper_holdings WHERE symbol='RELIANCE'") is not None

        # Simulate candle breaching SL (low 2440 <= 2450, open 2460)
        mock_md = MagicMock()
        mock_md.fetch_recent_candle.return_value = {
            "open": 2460.0, "high": 2470.0, "low": 2440.0, "close": 2445.0, "volume": 1000,
        }
        broker.market_data = mock_md

        from src.trading.paper_broker import calculate_zerodha_charges
        buy_chg = calculate_zerodha_charges(20 * 2500.0, "CNC", "BUY", "NSE")["total"]
        sell_chg = calculate_zerodha_charges(20 * 2450.0, "CNC", "SELL", "NSE")["total"]

        events = broker.check_holding_sl_targets()
        assert len(events) == 1
        assert events[0]["event"] == "CNC_SL_HIT"
        assert events[0]["exit_price"] == 2450.0
        assert events[0]["pnl"] == round(-1000.0 - buy_chg - sell_chg, 2)
        assert db.fetchone("SELECT * FROM paper_holdings WHERE symbol='RELIANCE'") is None

    def test_cnc_target_auto_executes(self, tmp_env):
        from src.trading.paper_broker import calculate_zerodha_charges
        broker = tmp_env["broker"]
        broker.execute_order({
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "transaction_type": "BUY",
            "order_type": "LIMIT",
            "quantity": 10,
            "price": 2500.0,
            "product": "CNC",
            "stop_loss": 2450.0,
            "target": 2600.0,
        })
        mock_md = MagicMock()
        mock_md.fetch_recent_candle.return_value = {
            "open": 2550.0, "high": 2610.0, "low": 2540.0, "close": 2605.0, "volume": 1000,
        }
        broker.market_data = mock_md

        buy_chg = calculate_zerodha_charges(10 * 2500.0, "CNC", "BUY", "NSE")["total"]
        sell_chg = calculate_zerodha_charges(10 * 2600.0, "CNC", "SELL", "NSE")["total"]
        events = broker.check_holding_sl_targets()
        assert len(events) == 1
        assert events[0]["event"] == "CNC_TARGET_HIT"
        assert events[0]["pnl"] == round(1000.0 - buy_chg - sell_chg, 2)

    def test_days_held_calculated_from_entry_date(self, tmp_env):
        db = tmp_env["db"]
        portfolio = tmp_env["portfolio"]
        past_date = (date.today() - timedelta(days=7)).isoformat()
        db.execute(
            "INSERT INTO paper_holdings (symbol, exchange, quantity, avg_price, stop_loss, target, entry_date) "
            "VALUES ('RELIANCE', 'NSE', 10, 2500, 2450, 2650, ?)",
            (past_date,),
        )
        holdings = portfolio.get_holdings()
        assert len(holdings) == 1
        assert holdings[0]["days_held"] >= 4
        assert holdings[0]["stop_loss"] == 2450
        assert holdings[0]["target"] == 2650


# ─── 2. GUARDRAILS HARDENING ───


class TestGuardrailsV2:
    def test_blocks_ltp_deviation_over_5_pct(self, tmp_env):
        gr = tmp_env["guardrails"]
        res = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "MCX",
            "exchange": "NSE", "product": "CNC", "order_type": "LIMIT",
            "quantity": 5, "price": 8400.0, "stop_loss": 8200.0, "target": 8800.0,
            "confidence": 0.75,
        }, bypass_market_hours=True)
        assert not res.is_valid
        assert any("deviates" in e for e in res.errors)

    def test_blocks_sl_equal_entry_and_bad_rr_and_risk_budget(self, tmp_env):
        gr = tmp_env["guardrails"]
        # SL == entry (NAVINFLUOR regression)
        r1 = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "RELIANCE",
            "exchange": "NSE", "product": "CNC", "order_type": "LIMIT",
            "quantity": 20, "price": 2500.0, "stop_loss": 2500.0, "target": 2700.0,
            "confidence": 0.70,
        }, bypass_market_hours=True)
        assert not r1.is_valid
        assert any("strictly below entry" in e for e in r1.errors)

        # R:R < 1.5 (BAJFINANCE regression: risk=50, reward=50 -> 1:1.0)
        r2 = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "RELIANCE",
            "exchange": "NSE", "product": "CNC", "order_type": "LIMIT",
            "quantity": 20, "price": 2500.0, "stop_loss": 2450.0, "target": 2550.0,
            "confidence": 0.70,
        }, bypass_market_hours=True)
        assert not r2.is_valid
        assert any("Risk-reward" in e for e in r2.errors)

        # Per-position risk budget > 0.5%: 18% size (72 sh * 2500 = 180k) * 4% SL = 0.72% > 0.5%
        r3 = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "RELIANCE",
            "exchange": "NSE", "product": "CNC", "order_type": "LIMIT",
            "quantity": 72, "price": 2500.0, "stop_loss": 2400.0, "target": 2700.0,
            "confidence": 0.75,
        }, bypass_market_hours=True)
        assert not r3.is_valid
        assert any("risk budget" in e.lower() for e in r3.errors)

    def test_blocks_same_day_binary_event(self, tmp_env):
        db = tmp_env["db"]
        gr = tmp_env["guardrails"]
        db.execute(
            "INSERT INTO upcoming_events (symbol, event_type, event_date, details, source) "
            "VALUES ('MCX', 'CONCALL', ?, 'Q4 earnings call 4 PM IST', 'premarket_analyst')",
            (date.today().isoformat(),),
        )
        res = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "MCX",
            "exchange": "NSE", "product": "CNC", "order_type": "LIMIT",
            "quantity": 10, "price": 3193.0, "stop_loss": 3100.0, "target": 3400.0,
            "confidence": 0.80,
        }, bypass_market_hours=True)
        assert not res.is_valid
        assert any("Same-session binary event" in e for e in res.errors)

    def test_accepts_both_flat_and_nested_risk_overrides_and_respects_expiry(self, tmp_env):
        gr = tmp_env["guardrails"]
        path = tmp_env["risk_cfg_path"]

        # Flat keys (what Risk Monitor wrote in Exp 1) MUST now take effect!
        with open(path, "w") as f:
            yaml.safe_dump({
                "expires_at": (date.today() + timedelta(days=2)).isoformat(),
                "overrides": {"min_confidence": 0.65, "max_position_pct": 0.12},
            }, f)
        gr._override_mtime = 0.0
        eff = gr.get_effective_limits()["effective"]
        assert eff["min_confidence"] == 0.65
        assert eff["max_position_pct"] == 0.12

        # Expired override must revert to base
        with open(path, "w") as f:
            yaml.safe_dump({
                "expires_at": (date.today() - timedelta(days=1)).isoformat(),
                "overrides": {"min_confidence": 0.75},
            }, f)
        gr._override_mtime = 0.0
        eff2 = gr.get_effective_limits()["effective"]
        assert eff2["min_confidence"] == 0.50

    def test_modify_enforces_trail_gap_floor_and_noop(self, tmp_env):
        broker = tmp_env["broker"]
        gr = tmp_env["guardrails"]
        broker.execute_order({
            "symbol": "RELIANCE", "exchange": "NSE", "transaction_type": "BUY",
            "order_type": "LIMIT", "quantity": 10, "price": 2500.0,
            "product": "CNC", "stop_loss": 2440.0, "target": 2650.0,
        })
        # LTP is 2500; 1% trail-gap floor -> max allowed SL is 2475
        r_tight = gr.validate_order({
            "action": "MODIFY", "symbol": "RELIANCE", "exchange": "NSE",
            "new_stop_loss": 2495.0,
        })
        assert not r_tight.is_valid
        assert any("trail-gap floor" in e for e in r_tight.errors)

        # No-op modify blocked
        r_noop = gr.validate_order({
            "action": "MODIFY", "symbol": "RELIANCE", "exchange": "NSE",
            "new_stop_loss": 2440.0, "new_target": 2650.0,
        })
        assert not r_noop.is_valid
        assert any("No-op" in e for e in r_noop.errors)

    def test_dry_run_order_returns_full_metrics(self, tmp_env):
        gr = tmp_env["guardrails"]
        dr = gr.dry_run_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "RELIANCE",
            "exchange": "NSE", "product": "CNC", "order_type": "LIMIT",
            "quantity": 20, "price": 2500.0, "stop_loss": 2450.0, "target": 2600.0,
            "confidence": 0.72,
        }, bypass_market_hours=True)
        assert dr["is_valid"] is True
        assert dr["metrics"]["position_pct"] == 5.0
        assert dr["metrics"]["sl_pct"] == 2.0
        assert dr["metrics"]["rr_ratio"] == 2.0
        assert dr["metrics"]["risk_budget_pct"] == 0.1

    def test_exit_action_covers_mis_short_and_portfolio_values_mis(self, tmp_env):
        from src.mcp.trading_server import TradingToolbox
        from src.trading.execution_engine import ExecutionEngine

        broker = tmp_env["broker"]
        ps = tmp_env["portfolio"]
        gr = tmp_env["guardrails"]
        db = tmp_env["db"]
        tmp_env["data_client"].get_ltp.side_effect = None
        tmp_env["data_client"].get_ltp.return_value = {"NSE:KPITTECH": {"last_price": 560.0}}

        # Open a 100-share MIS short via apply_fill
        broker.apply_fill("KPITTECH", "NSE", "SELL", 100, 562.0, "MIS", brokerage=20, stop_loss=574.0, target=540.0)
        # Equity must reflect short liability: 10L + (56200 - 20) - 56000 = 10,00,180
        assert ps.total_value() == 1000180.0

        # Resolve EXIT via TradingToolbox -> must map to BUY (buy-to-cover) and close position cleanly!
        tb = TradingToolbox(
            config=tmp_env["config"],
            db=db,
            portfolio_state=ps,
            guardrails=gr,
            execution_engine=tmp_env["execution"],
            paper_broker=broker,
            playbook_manager=tmp_env["playbook"],
            data_client=tmp_env["data_client"],
            project_root=BOT_ROOT,
        )
        assert tb._resolve_tx_type("EXIT", "KPITTECH", "MIS") == "BUY"
        # Mock clock to 14:38 IST (after 14:30 no_new_mis_after -> proves closing BUY isn't blocked!)
        from unittest.mock import patch as _patch
        from datetime import datetime as _dt
        with _patch("src.trading.guardrails.datetime") as mock_dt:
            mock_dt.now.return_value = _dt(2026, 12, 11, 14, 38, 0)
            mock_dt.strptime = _dt.strptime
            # Dry run EXIT must validate cleanly as a closing BUY
            dr = tb.simulate_order(action="EXIT", symbol="KPITTECH", quantity=100, product="MIS", order_type="MARKET")
            assert dr["is_valid"] is True
            # Execute EXIT -> flattens short to 0 (no doubling to -200!)
            res = tb.place_order(action="EXIT", symbol="KPITTECH", quantity=100, product="MIS", order_type="MARKET", reasoning="Pre-15:00 square-off")
            assert res["executed"] is True
        assert db.fetchone("SELECT * FROM paper_positions WHERE symbol = 'KPITTECH'") is None
        # Final cash = 10,00,000 + (562 - 560)*100 - 40 brokerage = 10,00,160 (approx fill_price with slippage)
        final_cash = db.fetchone("SELECT balance FROM paper_cash WHERE id = 1")["balance"]
        assert 999500.0 < final_cash < 1000500.0
        # Deduplication check: covering via place_order writes ONE BUY row with pnl (no synthetic CLOSE qty=0 row)
        kp_trades = db.fetchall("SELECT * FROM trades WHERE symbol = 'KPITTECH'")
        assert len(kp_trades) == 1
        assert kp_trades[0]["transaction_type"] == "BUY"
        assert kp_trades[0]["quantity"] == 100
        assert kp_trades[0]["pnl"] is not None

    def test_mis_short_never_inflates_cash_and_cnc_gross_cap_enforced(self, tmp_env):
        # Day-2 PNB + SUNPHARMA regression: MIS short must block 20% margin (never credit short proceeds to cash),
        # and gross CNC deployment must never breach max_deployed_pct even while MIS positions are open.
        broker = tmp_env["broker"]
        ps = tmp_env["portfolio"]
        gr = tmp_env["guardrails"]
        db = tmp_env["db"]
        gr._max_deployed_pct = 0.90
        gr._min_cash_buffer_pct = 0.10
        gr._max_risk_per_trade_pct = 0.01
        gr.set_sector_map({"TCS": "IT", "PNB": "PSU_Bank", "SUNPHARMA": "Pharma"})
        tmp_env["data_client"].get_ltp.side_effect = None
        tmp_env["data_client"].get_ltp.return_value = {
            "NSE:TCS": {"last_price": 4000.0},
            "NSE:PNB": {"last_price": 144.43},
            "NSE:SUNPHARMA": {"last_price": 1982.0},
        }
        ps._last_quotes["NSE:TCS"] = {"last_price": 4000.0}
        ps._last_quotes["NSE:PNB"] = {"last_price": 144.43}
        ps._last_quotes["NSE:SUNPHARMA"] = {"last_price": 1982.0}

        # Start with 88.5% CNC deployed (221.25 -> 221 sh TCS @ 4000 = 8,84,000), cash = 1,16,000
        broker.apply_fill("TCS", "NSE", "BUY", 221, 4000.0, "CNC", brokerage=0)
        assert round(ps.get_available_cash(), 2) == 116000.0

        # Open 650-sh PNB MIS short @ 144.43 (notional 93,879.50 -> 5x margin = 18,775.90 + 20 brok)
        broker.apply_fill("PNB", "NSE", "SELL", 650, 144.43, "MIS", brokerage=20)
        cash_after_short = ps.get_available_cash()
        assert cash_after_short < 116000.0  # margin blocked, NOT inflated to 2,09,859!
        assert round(cash_after_short, 2) == round(116000.0 - (93879.50 / 5.0) - 20.0, 2)
        assert round(ps.total_value(), 2) == 999980.0  # exact equity = 10L - 20 brokerage

        # Trying to buy 52 SUNPHARMA CNC (1,03,064) must be BLOCKED by both cash buffer and 90% gross CNC cap!
        res = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "SUNPHARMA",
            "exchange": "NSE", "product": "CNC", "order_type": "MARKET",
            "quantity": 52, "stop_loss": 1925.0, "target": 2115.0, "confidence": 0.73,
        }, bypass_market_hours=True)
        assert res.is_valid is False
        assert any("cash buffer" in e.lower() for e in res.errors)
        assert any("gross cnc deployment" in e.lower() for e in res.errors)

    def test_mis_5x_leverage_allows_sized_intraday_while_capping_risk_and_gross(self, tmp_env):
        broker = tmp_env["broker"]
        ps = tmp_env["portfolio"]
        gr = tmp_env["guardrails"]
        gr._max_deployed_pct = 0.90
        gr._min_cash_buffer_pct = 0.10
        gr._max_risk_per_trade_pct = 0.01
        gr._mis_leverage = 5.0
        gr._max_mis_position_pct = 0.30
        gr._max_mis_gross_pct = 0.60
        gr._min_mis_cash_buffer_pct = 0.02
        gr.set_sector_map({"TCS": "IT", "RELIANCE": "Energy"})
        tmp_env["data_client"].get_ltp.side_effect = None
        tmp_env["data_client"].get_ltp.return_value = {
            "NSE:TCS": {"last_price": 4000.0},
            "NSE:RELIANCE": {"last_price": 2500.0},
        }
        ps._last_quotes["NSE:TCS"] = {"last_price": 4000.0}
        ps._last_quotes["NSE:RELIANCE"] = {"last_price": 2500.0}

        # Deploy 90% in CNC (9,00,000), leaving exact 10% (1,00,000) cash buffer
        broker.apply_fill("TCS", "NSE", "BUY", 225, 4000.0, "CNC", brokerage=0)
        assert ps.get_available_cash() == 100000.0

        # A 25% MIS intraday breakout (100 sh RELIANCE @ 2500 = 2.5L notional) needs only 50k (5x) margin
        # and with 1.0% SL (2475) risks only 0.25% equity -> MUST PASS!
        dr = gr.dry_run_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "RELIANCE",
            "exchange": "NSE", "product": "MIS", "order_type": "LIMIT",
            "quantity": 100, "price": 2500.0, "stop_loss": 2475.0, "target": 2560.0, "confidence": 0.72,
        }, bypass_market_hours=True)
        assert dr["is_valid"] is True, f"5x MIS order wrongly blocked: {dr['errors']}"
        assert dr["metrics"]["mis_leverage"] == 5.0
        assert dr["metrics"]["margin_required"] == 50000.0
        assert dr["metrics"]["cash_after"] == 50000.0

        # Same 25% MIS notional with a sloppy 5% SL -> 1.25% equity risk > 1.0% cap -> MUST BLOCK!
        res_wide = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "RELIANCE",
            "exchange": "NSE", "product": "MIS", "order_type": "LIMIT",
            "quantity": 100, "price": 2500.0, "stop_loss": 2375.0, "target": 2750.0, "confidence": 0.72,
        }, bypass_market_hours=True)
        assert res_wide.is_valid is False
        assert any("risk budget" in e.lower() for e in res_wide.errors)

        # Single MIS trade > 30% notional (140 sh = 3.5L) -> MUST BLOCK!
        res_big = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "RELIANCE",
            "exchange": "NSE", "product": "MIS", "order_type": "LIMIT",
            "quantity": 140, "price": 2500.0, "stop_loss": 2475.0, "target": 2560.0, "confidence": 0.72,
        }, bypass_market_hours=True)
        assert res_big.is_valid is False
        assert any("exceeds 30%" in e for e in res_big.errors)

    def test_short_cover_buy_never_blocked_by_cash_or_sector_cap(self, tmp_env):
        broker = tmp_env["broker"]
        gr = tmp_env["guardrails"]
        db = tmp_env["db"]
        gr.set_sector_map({"KPITTECH": "IT", "TCS": "IT"})
        tmp_env["data_client"].get_ltp.side_effect = None
        tmp_env["data_client"].get_ltp.return_value = {
            "NSE:KPITTECH": {"last_price": 560.0},
            "NSE:TCS": {"last_price": 4000.0},
        }
        # Open 100-sh IT MIS short + heavy CNC holdings leaving cash right at the buffer floor
        broker.apply_fill("KPITTECH", "NSE", "SELL", 100, 560.0, "MIS", brokerage=20)
        broker.apply_fill("TCS", "NSE", "BUY", 85, 4000.0, "CNC", brokerage=0)  # 34% IT
        db.execute("UPDATE paper_cash SET balance = 210000 WHERE id = 1")  # near 20% buffer

        # Covering KPITTECH short with BUY must NOT be blocked by cash buffer, deployed cap, or IT sector cap
        res = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "KPITTECH",
            "exchange": "NSE", "product": "MIS", "order_type": "MARKET", "quantity": 100,
        }, bypass_market_hours=True)
        assert res.is_valid is True, f"Short cover wrongly blocked: {res.errors}"

    def test_ex_date_warns_only_while_earnings_blocks_and_mis_trail_gap(self, tmp_env):
        gr = tmp_env["guardrails"]
        db = tmp_env["db"]
        broker = tmp_env["broker"]
        today = date.today().isoformat()

        # Same-day EX_DATE -> warning only, order allowed
        db.execute(
            "INSERT INTO upcoming_events (symbol, event_type, event_date, details, source) "
            "VALUES ('RELIANCE', 'EX_DATE', ?, 'Interim dividend Rs 5', 'test')",
            (today,),
        )
        res_ex = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "RELIANCE",
            "exchange": "NSE", "product": "CNC", "order_type": "LIMIT",
            "quantity": 20, "price": 2500.0, "stop_loss": 2450.0, "target": 2600.0,
            "confidence": 0.65,
        }, bypass_market_hours=True)
        assert res_ex.is_valid is True, res_ex.errors
        assert any("EX_DATE" in w for w in res_ex.warnings)

        # MIS position allows 0.5% trail gap (e.g. SL 2486 on LTP 2500 = 0.56% gap)
        broker.apply_fill("RELIANCE", "NSE", "BUY", 10, 2450.0, "MIS", stop_loss=2420.0, target=2550.0)
        res_mis_mod = gr.validate_order({
            "action": "MODIFY", "symbol": "RELIANCE", "exchange": "NSE",
            "new_stop_loss": 2486.0,
        })
        assert res_mis_mod.is_valid is True, res_mis_mod.errors


# ─── 3. PLAYBOOK MANAGER ───


class TestPlaybookManager:
    def test_hard_cap_and_crud_and_expiry(self, tmp_env):
        pb = tmp_env["playbook"]
        for i in range(1, 13):
            res = pb.mutate_playbook("add", f"R{i:02d}", f"Concise rule {i}", evidence="test")
            assert res["ok"] is True

        # 13th rule rejected by hard cap
        cap_res = pb.mutate_playbook("add", "R13", "Should fail over cap")
        assert cap_res["ok"] is False
        assert "hard cap" in cap_res["error"]

        # Over-long rule rejected
        long_res = pb.mutate_playbook("update", "R01", "x" * 300)
        assert long_res["ok"] is False

        # Retire then add succeeds
        assert pb.mutate_playbook("retire", "R12", retire_reason="obsolete")["ok"] is True
        assert pb.mutate_playbook("add", "R13", "Replacement rule")["ok"] is True

    def test_validated_risk_override_writer(self, tmp_env):
        pb = tmp_env["playbook"]
        bad = pb.update_risk_overrides({"unknown_knob": 0.5}, reason="test")
        assert bad["ok"] is False

        good = pb.update_risk_overrides(
            {"min_confidence": 0.60, "max_position_pct": 0.15},
            reason="elevated vol",
            expires_after_days=2,
        )
        assert good["ok"] is True
        assert good["overrides"]["risk"]["min_confidence"] == 0.60
        assert good["overrides"]["trading"]["max_position_pct"] == 0.15


# ─── 4. QUOTA GUARD & STREAM-JSON PARSER ───


class TestQuotaGuardAndRunner:
    def test_quota_warning_alerts_and_deduplicates(self, tmp_env):
        email = MagicMock()
        tg = MagicMock()
        qg = QuotaGuard(
            config={"agy": {"quota_warning_pct": 25.0, "quota_critical_pct": 10.0}},
            db=tmp_env["db"],
            notifier=tg,
            email_notifier=email,
        )
        sample = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 0.70, "reset_time": "2026-12-09T17:00:00Z"},
                            {"window": "weekly", "remaining_fraction": 0.21, "reset_time": "2026-12-14T10:00:00Z"},
                        ],
                    }]
                },
            },
        })
        st = qg.parse_usage_output(sample)
        assert st.alert_level == "WARNING"
        assert st.weekly_pct == 21.0
        assert st.five_hour_pct == 70.0
        qg._save_snapshot(st)
        qg._handle_alerts(st)
        qg._handle_alerts(st)  # second time in same reset window -> deduplicated!

        assert email.send_email.call_count == 1
        assert tg.send_error_alert.call_count == 1
        row = tmp_env["db"].fetchone("SELECT * FROM quota_snapshots ORDER BY id DESC LIMIT 1")
        assert row["weekly_pct"] == 21.0

    def test_parse_stream_json_events(self):
        lines = [
            json.dumps({"event": "init", "conversation_id": "conv-123"}),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_index": 1, "state": "DONE", "step_type": "tool",
                    "tool_name": "mcp_trading-mcp_get_stock_pack", "duration_seconds": 0.4,
                    "tool_info": {"name": "mcp_trading-mcp_get_stock_pack", "parameters": {"symbol": "RELIANCE"}, "output": "{\"ltp\": 2500}"},
                },
            }),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "conv-123",
                    "status": "SUCCESS",
                    "response": "{\"market_bias\":\"BULLISH\"}",
                    "structured_output": {"market_bias": "BULLISH"},
                    "duration_seconds": 4.2,
                    "usage": {"input_tokens": 1200, "output_tokens": 300, "thinking_tokens": 200, "cache_read_tokens": 800, "total_tokens": 1500},
                },
            }),
        ]
        parsed = parse_stream_json_events(lines)
        assert parsed["status"] == "SUCCESS"
        assert parsed["conversation_id"] == "conv-123"
        assert parsed["tool_calls_count"] == 1
        assert parsed["structured_output"]["market_bias"] == "BULLISH"
        assert parsed["usage"]["cache_read_tokens"] == 800

    def test_parse_claude_stream_json_events(self):
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "claude-sess-42"}),
            json.dumps({
                "type": "assistant",
                "session_id": "claude-sess-42",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_01",
                            "name": "mcp__trading-mcp__get_stock_pack",
                            "input": {"symbol": "RELIANCE"},
                        }
                    ]
                },
            }),
            json.dumps({
                "type": "user",
                "session_id": "claude-sess-42",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_01",
                            "content": [{"type": "text", "text": "{\"ltp\": 1324.9}"}],
                        }
                    ]
                },
            }),
            json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": "claude-sess-42",
                "duration_ms": 5400,
                "result": "{\"market_bias\": \"BULLISH\"}",
                "structured_output": {"market_bias": "BULLISH"},
                "usage": {
                    "input_tokens": 500,
                    "cache_creation_input_tokens": 200,
                    "cache_read_input_tokens": 3500,
                    "output_tokens": 250,
                },
                "modelUsage": {"claude-opus-4-6": {"inputTokens": 500}},
            }),
        ]
        parsed = parse_claude_stream_json_events(lines)
        assert parsed["status"] == "SUCCESS"
        assert parsed["conversation_id"] == "claude-sess-42"
        assert parsed["model"] == "claude-opus-4-6"
        assert parsed["tool_calls_count"] == 1
        assert parsed["steps"][0]["tool_name"] == "mcp__trading-mcp__get_stock_pack"
        assert "1324.9" in parsed["steps"][0]["output_preview"]
        assert parsed["structured_output"]["market_bias"] == "BULLISH"
        assert parsed["usage"]["cache_read_tokens"] == 3500
        assert parsed["usage"]["input_tokens"] == 700
        assert parsed["duration_seconds"] == 5.4

    def test_gemini_used_until_fully_exhausted(self, tmp_env, tmp_path):
        qg = QuotaGuard(config={"agy": {}}, db=tmp_env["db"])

        def usage(weekly_frac):
            return json.dumps({
                "status": "SUCCESS",
                "command": {"name": "usage", "data": {"groups": [{
                    "name": "Gemini Models",
                    "buckets": [
                        {"window": "5h", "remaining_fraction": 1.0, "reset_time": "x"},
                        {"window": "weekly", "remaining_fraction": weekly_frac, "reset_time": "y"},
                    ],
                }]}},
            })

        low = qg.parse_usage_output(usage(0.0077))
        assert low.alert_level == "CRITICAL" and not low.is_exhausted
        empty = qg.parse_usage_output(usage(0.0))
        assert empty.is_exhausted

        mock_qg = MagicMock()
        runner = AgyAgentRunner(
            config={"claude_fallback": {"enabled": True}, "logging": {"log_dir": str(tmp_path)}},
            project_root=str(tmp_path),
            quota_guard=mock_qg,
        )
        mock_qg.get_last_status.return_value = low
        assert runner.should_prefer_claude_fallback()[0] is False
        mock_qg.get_last_status.return_value = empty
        assert runner.should_prefer_claude_fallback()[0] is True

    def test_dual_provider_failover_and_recovery(self, tmp_env, tmp_path):
        from datetime import datetime as _dt

        qg = MagicMock()
        # Start with Ultra at 0.77% -> triggers pre-flight failover to Claude
        qg.get_last_status.return_value = QuotaStatus(
            group_name="Gemini Models", five_hour_pct=100.0, weekly_pct=0.8, alert_level="EXHAUSTED", auth_ok=True
        )
        cfg = {
            "agy": {"default_model": "gemini-4-neon-high", "quota_failover_pct": 2.0},
            "claude_fallback": {
                "enabled": True,
                "default_model": "sonnet",
                "models": {"portfolio-manager": "opus"},
            },
            "logging": {"log_dir": str(tmp_path / "logs")},
        }
        runner = AgyAgentRunner(config=cfg, db=tmp_env["db"], project_root=str(tmp_path), quota_guard=qg)

        claude_calls = []
        agy_calls = []

        def fake_claude(agent_name, prompt, **kwargs):
            claude_calls.append((agent_name, kwargs.get("resume_session_id")))
            return AgyAgentRun(
                agent_name=agent_name,
                model="claude-opus-4-6",
                provider="claude",
                started_at=_dt.now(),
                finished_at=_dt.now(),
                status="SUCCESS",
                conversation_id="claude-sess-99",
                response='{"market_bias":"NEUTRAL"}',
            )

        def fake_agy(agent_name, prompt, **kwargs):
            agy_calls.append(agent_name)
            return AgyAgentRun(
                agent_name=agent_name,
                model="gemini-4-neon-high",
                provider="agy",
                started_at=_dt.now(),
                finished_at=_dt.now(),
                status="SUCCESS",
                conversation_id="agy-conv-1",
                response='{"market_bias":"BULLISH"}',
            )

        runner._run_claude_once = fake_claude
        runner._run_agy_once = fake_agy

        # 1. Pre-flight failover routes straight to Claude without wasting an agy call
        r1 = runner.run_agent("portfolio-manager", "hello")
        assert r1.provider == "claude"
        assert r1.status == "SUCCESS"
        assert len(agy_calls) == 0 and len(claude_calls) == 1

        # 2. Persistent session preserves --resume across consecutive Claude failover turns
        sess = runner.create_persistent_session("portfolio-manager")
        s1 = sess.ask("turn 1")
        s2 = sess.ask("turn 2")
        assert s1.provider == "claude" and s2.provider == "claude"
        assert claude_calls[-2][1] is None
        assert claude_calls[-1][1] == "claude-sess-99"
        sess.close()
        assert sess._claude_session_id == ""

        # 3. Once Gemini quota recovers to 100%, automatically returns to agy!
        qg.get_last_status.return_value = QuotaStatus(
            group_name="Gemini Models", five_hour_pct=100.0, weekly_pct=100.0, alert_level="OK", auth_ok=True
        )
        r2 = runner.run_agent("portfolio-manager", "back on neon")
        assert r2.provider == "agy"
        assert len(agy_calls) == 1

        # 4. Reactive failover if agy unexpectedly fails mid-run
        def failing_agy(agent_name, prompt, **kwargs):
            return AgyAgentRun(
                agent_name=agent_name,
                model="gemini-4-neon-high",
                provider="agy",
                started_at=_dt.now(),
                finished_at=_dt.now(),
                status="EXHAUSTED",
                error_message="5h quota exhausted",
            )
        runner._run_agy_once = failing_agy
        r3 = runner.run_agent("portfolio-manager", "reactive failover")
        assert r3.provider == "claude"
        assert r3.status == "SUCCESS"


# ─── 5. LIVE MCP SERVER HTTP INTEGRATION ───


class TestTradingMCPServerHTTP:
    def test_mcp_http_auth_and_tool_calls(self, tmp_env):
        tb = TradingToolbox(
            config=tmp_env["config"],
            db=tmp_env["db"],
            portfolio_state=tmp_env["portfolio"],
            guardrails=tmp_env["guardrails"],
            execution_engine=tmp_env["execution"],
            paper_broker=tmp_env["broker"],
            playbook_manager=tmp_env["playbook"],
            data_client=tmp_env["data_client"],
            project_root=BOT_ROOT,
        )
        srv = TradingMCPServer(tb, host="127.0.0.1", port=18771)
        srv.start()
        try:
            # Unauthorized returns 401
            with pytest.raises(urllib.error.HTTPError) as exc:
                req = urllib.request.Request(srv.url, data=b"{}", headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req)
            assert exc.value.code == 401

            # Verify tools/list exposes all 21 public trading tools (incl. place_order) and zero private '_' tools
            list_req = urllib.request.Request(
                srv.url,
                data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {srv.auth_token}",
                },
            )
            with urllib.request.urlopen(list_req) as resp:
                list_payload = json.loads(resp.read().decode())
            tool_names = {t["name"] for t in list_payload["result"]["tools"]}
            assert len(tool_names) == 21
            assert not any(n.startswith("_") for n in tool_names)
            for required_tool in (
                "get_market_overview", "scan_universe", "get_stock_pack", "resolve_symbol",
                "get_news_headlines", "get_portfolio_state", "get_thesis_journal", "update_thesis",
                "get_trade_history", "get_research_cache", "save_research_note", "save_premarket_brief",
                "get_playbook", "simulate_order", "place_order", "modify_position", "cancel_order",
                "get_session_analytics", "get_counterfactuals", "update_playbook", "update_risk_overrides",
            ):
                assert required_tool in tool_names, f"Missing MCP tool: {required_tool}"

            # Call resolve_symbol over live Streamable HTTP MCP
            call_body = json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "resolve_symbol", "arguments": {"query": "Adani Total Gas"}},
            }).encode()
            req = urllib.request.Request(
                srv.url,
                data=call_body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {srv.auth_token}",
                },
            )
            with urllib.request.urlopen(req) as resp:
                payload = json.loads(resp.read().decode())
            text_out = payload["result"]["content"][0]["text"]
            parsed = json.loads(text_out)
            assert parsed["exact"] == "ATGL"

            # Verify write_mcp_config creates BOTH .agents/mcp_config.json and .claude/mcp_config.json
            import tempfile
            with tempfile.TemporaryDirectory() as td:
                srv.write_mcp_config(td)
                agy_cfg = json.loads(open(os.path.join(td, ".agents", "mcp_config.json")).read())
                claude_cfg = json.loads(open(os.path.join(td, ".claude", "mcp_config.json")).read())
                assert agy_cfg["mcpServers"]["trading-mcp"]["serverUrl"] == srv.url
                assert claude_cfg["mcpServers"]["trading-mcp"]["type"] == "http"
                assert claude_cfg["mcpServers"]["trading-mcp"]["url"] == srv.url
                assert claude_cfg["mcpServers"]["trading-mcp"]["headers"]["Authorization"] == f"Bearer {srv.auth_token}"

            # Verify thesis auto-creation via update_thesis & playbook update via toolbox
            pb_res = tb.update_playbook("add", "R99", "Test MCP playbook rule", evidence="pytest")
            assert pb_res["ok"] is True
            assert any(r["id"] == "R99" for r in tb.get_playbook()["active_rules"])
        finally:
            srv.stop()


class TestProductAwareTrailingSL:
    def test_cnc_vs_mis_auto_trailing_thresholds(self):
        from src.trading.sl_health_check import SLHealthCheck

        cfg = {
            "trailing_sl": {
                "enabled": True,
                "breakeven_at_pct": 0.02,
                "trail_start_pct": 0.04,
                "trail_gap_pct": 0.02,
                "cnc": {"breakeven_at_pct": 0.035, "trail_start_pct": 0.06, "trail_gap_pct": 0.03},
                "mis": {"breakeven_at_pct": 0.015, "trail_start_pct": 0.025, "trail_gap_pct": 0.012},
            }
        }
        hc = SLHealthCheck(db=None, config=cfg)

        # CNC swing at +2.1% should NOT snap to breakeven (lets winner breathe)
        assert hc._compute_trailing_sl("BUY", 100.0, 102.1, 96.0, product="CNC") is None
        # CNC swing at +3.6% snaps to breakeven
        assert hc._compute_trailing_sl("BUY", 100.0, 103.6, 96.0, product="CNC") == 100.0
        # CNC swing at +7.0% trails 3.0% behind LTP -> 107 * 0.97 = 103.79
        assert hc._compute_trailing_sl("BUY", 100.0, 107.0, 100.0, product="CNC") == 103.79

        # MIS intraday long at +1.6% snaps to breakeven
        assert hc._compute_trailing_sl("BUY", 100.0, 101.6, 99.0, product="MIS") == 100.0
        # MIS intraday short at +3.0% (entry 100 -> LTP 97) trails 1.2% above LTP -> 97 * 1.012 = 98.16
        assert hc._compute_trailing_sl("SELL", 100.0, 97.0, 101.0, product="MIS") == 98.16
