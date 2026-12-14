"""Tests for Experiment 2B (Pure Intraday 5x), SharedMarketCache, and Intraday Analytics."""

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest
import yaml

BOT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BOT_ROOT)

from src.data.shared_market_cache import SharedMarketCache
from src.data.indicators import IndicatorEngine
from src.trading.guardrails import GuardrailEngine
from src.notifications.email_notifier import create_email_notifier

IST = timezone(timedelta(hours=5, minutes=30))


class TestSharedMarketCache:
    def test_quotes_and_intraday_candles_shared_across_instances(self, tmp_path):
        db_file = str(tmp_path / "shared_cache.db")
        c1 = SharedMarketCache(db_file, quote_ttl_sec=30.0, intraday_ttl_sec=60.0)
        c2 = SharedMarketCache(db_file, quote_ttl_sec=30.0, intraday_ttl_sec=60.0)

        # Instance 1 writes quotes -> Instance 2 reads immediately with zero Dhan API calls
        c1.put_quotes(
            {"NSE:AXISBANK": {"last_price": 1463.0, "ohlc": {"open": 1450, "high": 1470, "low": 1445, "close": 1455}, "volume": 120000}},
            has_ohlc=True,
        )
        got = c2.get_quotes(["NSE:AXISBANK", "NSE:MISSING"], require_ohlc=True)
        assert "NSE:AXISBANK" in got
        assert "NSE:MISSING" not in got
        assert got["NSE:AXISBANK"]["last_price"] == 1463.0

        # LTP update preserves existing OHLC fields
        c2.put_quotes({"NSE:AXISBANK": {"last_price": 1465.5}}, has_ohlc=False)
        got2 = c1.get_quotes(["NSE:AXISBANK"], require_ohlc=True)
        assert got2["NSE:AXISBANK"]["last_price"] == 1465.5
        assert got2["NSE:AXISBANK"]["ohlc"]["open"] == 1450

        # Intraday candles shared across instances
        t0 = datetime(2026, 12, 15, 9, 15, tzinfo=IST)
        candles = [
            {"date": t0 + timedelta(minutes=5 * i), "open": 100 + i, "high": 102 + i, "low": 99 + i, "close": 101 + i, "volume": 50000}
            for i in range(6)
        ]
        c1.put_intraday_candles("5900", 5, candles, trade_date="2026-12-15")
        loaded = c2.get_intraday_candles("5900", 5, trade_date="2026-12-15")
        assert loaded is not None and len(loaded) == 6
        assert loaded[-1]["close"] == 106.0

        # Index prev close shared for whole trading day
        c1.put_index_prev_close("NSE:NIFTY 50", 25931.5, trade_date="2026-12-15")
        assert c2.get_index_prev_close("NSE:NIFTY 50", trade_date="2026-12-15") == 25931.5


class TestIntradayAnalytics:
    def test_vwap_bands_orb_cpr_5m_15m_and_tod_rvol(self):
        eng = IndicatorEngine()
        # 30 five-minute bars (09:15 to 11:40 IST) in an intraday uptrend
        t0 = datetime(2026, 12, 15, 9, 15, tzinfo=IST)
        rows = []
        for i in range(30):
            base = 1000.0 + i * 1.5
            rows.append({
                "date": t0 + timedelta(minutes=5 * i),
                "open": base,
                "high": base + 2.0,
                "low": base - 1.0,
                "close": base + 1.2,
                "volume": 100000 + i * 2000,
            })
        intra_df = pd.DataFrame(rows)
        daily_df = pd.DataFrame([
            {"date": "2026-12-14", "open": 985.0, "high": 1005.0, "low": 980.0, "close": 998.0, "volume": 5000000}
        ])

        ltp = 1046.0
        res = eng.compute_intraday_analytics(intra_df, daily_df=daily_df, ltp=ltp, avg_daily_vol=5000000)

        assert res["prev_day"] == {"pdh": 1005.0, "pdl": 980.0, "pdc": 998.0}
        assert "pivot" in res["pivots_cpr"] and "cpr_tc" in res["pivots_cpr"] and "r1" in res["pivots_cpr"]
        assert res["vwap_bands"]["vwap"] > 1000.0
        assert res["vwap_bands"]["upper_1sd"] > res["vwap_bands"]["vwap"] > res["vwap_bands"]["lower_1sd"]
        assert res["opening_range"]["pos_vs_or15"] == "above_orh"
        assert res["opening_range"]["pos_vs_or30"] == "above_orh"
        assert res["session"]["bars_5m"] == 30
        assert res["tod_rvol"] > 1.0
        assert "ema_9" in res["indicators_5m"] and "rsi_14" in res["indicators_5m"] and "atr_14" in res["indicators_5m"]
        assert "ema_9" in res["indicators_15m"] and len(res["candles_15m"]) == 8


class TestIntradayDeskConfigAndGuardrails:
    def test_intraday_config_blocks_cnc_and_allows_5x_mis_and_reentry(self):
        cfg_path = Path(BOT_ROOT) / "config" / "config_intraday.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))

        portfolio = MagicMock()
        portfolio.total_value.return_value = 1000000.0
        portfolio.get_available_cash.return_value = 1000000.0
        portfolio.get_daily_pnl.return_value = {"realized": 0.0, "unrealized": 0.0}
        portfolio.get_holdings.return_value = []
        portfolio.get_holdings_qty.return_value = 0
        portfolio.get_positions.return_value = []
        portfolio.get_working_orders.return_value = []
        portfolio.get_same_session_buy.return_value = None
        portfolio.get_recent_exit.return_value = {"timestamp": datetime.now().strftime("%Y-%m-%d 09:45:00")}
        portfolio._last_quotes = {"NSE:AXISBANK": {"last_price": 1460.0}}

        gr = GuardrailEngine(config=cfg, portfolio_state=portfolio)
        gr.set_sector_map({"AXISBANK": "Banking"})

        # 1. CNC must be blocked on Pure Intraday desk
        res_cnc = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "AXISBANK",
            "exchange": "NSE", "product": "CNC", "order_type": "LIMIT",
            "quantity": 50, "price": 1460.0, "stop_loss": 1430.0, "target": 1520.0, "confidence": 0.70,
        }, bypass_market_hours=True)
        assert res_cnc.is_valid is False
        assert any("not permitted" in e for e in res_cnc.errors)

        # 2. 40% MIS trade (Rs 4L notional, Rs 80k margin @ 5x, 1.5% SL -> 0.6% equity risk) PASSES
        # even when symbol was already exited earlier today (allow_same_session_reentry=true)!
        res_mis = gr.validate_order({
            "action": "BUY", "transaction_type": "BUY", "symbol": "AXISBANK",
            "exchange": "NSE", "product": "MIS", "order_type": "LIMIT",
            "quantity": 273, "price": 1460.0, "stop_loss": 1438.0, "target": 1495.0, "confidence": 0.60,
        }, bypass_market_hours=True)
        assert res_mis.is_valid is True, f"Intraday MIS wrongly blocked: {res_mis.errors}"

        # 3. Email notifier uses [Intraday-5x] prefix
        notifier = create_email_notifier(cfg)
        assert notifier.subject_prefix == "[Intraday-5x]"

    def test_intraday_agent_prompts_are_mode_blind_no_paper_mention(self):
        agents_dir = Path(BOT_ROOT) / "runtime" / "intraday" / ".agents" / "agents"
        md_files = list(agents_dir.glob("*/agent.md"))
        assert len(md_files) == 5
        for f in md_files:
            text = f.read_text(encoding="utf-8").lower()
            assert "paper" not in text, f"Mode leak ('paper') found in {f}"
            assert "simulat" not in text or "simulate_order" in text

    def test_warehouse_ensure_loaded_preserves_intraday_df_and_vwap(self):
        from src.data.data_warehouse import DataWarehouse, StockDataPack
        from src.data.levels import LevelCalculator
        from src.data.patterns import PatternDetector

        daily_df = pd.DataFrame([
            {"date": f"2026-12-{d:02d}", "open": 100 + d, "high": 105 + d, "low": 98 + d, "close": 103 + d, "volume": 1000000}
            for d in range(1, 15)
        ])
        t0 = datetime(2026, 12, 14, 9, 15, tzinfo=IST)
        intra_df = pd.DataFrame([
            {"date": t0 + timedelta(minutes=5 * i), "open": 115 + i * 0.5, "high": 116 + i * 0.5, "low": 114 + i * 0.5, "close": 115.5 + i * 0.5, "volume": 50000}
            for i in range(10)
        ])
        mock_md = MagicMock()
        mock_md.fetch_daily_candles.return_value = daily_df
        mock_md.fetch_intraday_candles.return_value = intra_df
        mock_md.compute_volume_stats.return_value = {"avg_volume_20d": 1000000, "volume_ratio": 1.2}

        wh = DataWarehouse(mock_md, IndicatorEngine(), LevelCalculator(), PatternDetector(), {"ai": {"daily_candles_count": 10}})
        wh._data["AXISBANK"] = StockDataPack(symbol="AXISBANK", exchange="NSE", ltp=120.0)

        wh.refresh_intraday(["AXISBANK"])
        assert wh._data["AXISBANK"].intraday_df is not None and len(wh._data["AXISBANK"].intraday_df) == 10
        assert wh._data["AXISBANK"].vwap is not None

        # Calling ensure_loaded AFTER refresh_intraday must preserve intraday_df and vwap!
        loaded = wh.ensure_loaded("AXISBANK")
        assert loaded is not None
        assert loaded.intraday_df is not None and len(loaded.intraday_df) == 10
        assert loaded.vwap is not None
        mock_md.fetch_intraday_candles.assert_called_once_with("AXISBANK", "NSE", interval="5minute")
