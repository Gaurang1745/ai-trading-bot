"""
Tests for single-writer market-data-sync, 1-minute bar aggregation & NSE-aligned
resampling, pure local-reader mode, enriched quote_data perception, timeout replay
guard, failover email distinction, OAuth account fingerprinting, and pricing merge.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from src.agents.agy_runner import AgyAgentRun, AgyAgentRunner, AgyPersistentSession
from src.ai.llm_logger import LLMInteractionLogger
from src.broker.dhan_client import DhanDataClient
from src.data.data_warehouse import DataWarehouse
from src.data.indicators import IndicatorEngine
from src.data.levels import LevelCalculator
from src.data.market_data_sync import OneMinuteBarBuilder
from src.data.patterns import PatternDetector
from src.data.shared_market_cache import SharedMarketCache
from src.database.db import Database
from src.database.migrations import run_migrations
from src.mcp.trading_server import TradingToolbox

IST = timezone(timedelta(hours=5, minutes=30))


class TestSharedMarketCacheBars:
    def test_1m_bars_resample_nse_aligned_5m_15m_60m(self, tmp_path):
        cache = SharedMarketCache(str(tmp_path / "shared.db"))
        # Build 75 1-minute bars from 09:15 to 10:29 IST
        base = datetime(2026, 12, 16, 9, 15, 0, tzinfo=IST)
        rows = []
        for i in range(75):
            dt = base + timedelta(minutes=i)
            px = 1000.0 + i
            rows.append((
                "NSE:AXISBANK",
                "2026-12-16",
                int(dt.timestamp()),
                px,
                px + 2.0,
                px - 1.0,
                px + 0.5,
                1000,
                1000.0 + i * 0.5,
            ))
        assert cache.upsert_1m_bars(rows) == 75
        assert cache.has_morning_coverage("NSE:AXISBANK", "2026-12-16") is True

        bars_5m = cache.get_resampled_candles("NSE:AXISBANK", 5, "2026-12-16")
        assert len(bars_5m) == 15
        assert bars_5m[0]["date"].strftime("%H:%M") == "09:15"
        assert bars_5m[0]["open"] == 1000.0
        assert bars_5m[0]["high"] == 1006.0  # i=4 -> 1004 + 2
        assert bars_5m[0]["low"] == 999.0    # i=0 -> 1000 - 1
        assert bars_5m[0]["close"] == 1004.5
        assert bars_5m[0]["volume"] == 5000

        bars_15m = cache.get_resampled_candles("NSE:AXISBANK", 15, "2026-12-16")
        assert len(bars_15m) == 5
        assert [b["date"].strftime("%H:%M") for b in bars_15m] == ["09:15", "09:30", "09:45", "10:00", "10:15"]

        # Hourly bars MUST anchor at 09:15 IST (09:15-10:14 and 10:15-10:29), not 09:00!
        bars_60m = cache.get_resampled_candles("NSE:AXISBANK", 60, "2026-12-16")
        assert len(bars_60m) == 2
        assert [b["date"].strftime("%H:%M") for b in bars_60m] == ["09:15", "10:15"]
        assert bars_60m[0]["volume"] == 60000
        assert bars_60m[1]["volume"] == 15000

    def test_morning_coverage_false_when_started_midday(self, tmp_path):
        cache = SharedMarketCache(str(tmp_path / "shared.db"))
        dt = datetime(2026, 12, 16, 11, 0, 0, tzinfo=IST)
        cache.upsert_1m_bars([("NSE:TCS", "2026-12-16", int(dt.timestamp()), 4000, 4005, 3998, 4002, 500, 4001)])
        assert cache.has_morning_coverage("NSE:TCS", "2026-12-16") is False

    def test_prune_old_bars_and_stale_quotes_ttl_zero(self, tmp_path):
        cache = SharedMarketCache(str(tmp_path / "shared.db"))
        for day_idx in range(1, 8):
            td = f"2026-12-0{day_idx}"
            dt = datetime(2026, 12, day_idx, 9, 15, 0, tzinfo=IST)
            cache.upsert_1m_bars([("NSE:INFY", td, int(dt.timestamp()), 1500, 1510, 1495, 1505, 1000, 1502)])
        deleted = cache.prune_old_bars(keep_days=5)
        assert deleted == 2
        assert cache.get_1m_bars("NSE:INFY", "2026-12-01") == []
        assert len(cache.get_1m_bars("NSE:INFY", "2026-12-03")) == 1

        # Quote written with old timestamp still returned when ttl_sec=0 (local-reader / after-hours)
        cache.put_quotes({"NSE:INFY": {"last_price": 1520.0, "ohlc": {"open": 1500, "high": 1525, "low": 1495, "close": 1520}}})
        cache._conn().execute("UPDATE shared_quotes SET updated_at = ?", (time.time() - 7200,))
        cache._conn().commit()
        assert cache.get_quotes(["NSE:INFY"], ttl_sec=15.0) == {}
        got = cache.get_quotes(["NSE:INFY"], ttl_sec=0)
        assert got["NSE:INFY"]["last_price"] == 1520.0


class TestOneMinuteBarBuilder:
    def test_opening_minute_captures_volume_and_deltas(self):
        builder = OneMinuteBarBuilder()
        t1 = datetime(2026, 12, 16, 9, 15, 10, tzinfo=IST)
        t2 = datetime(2026, 12, 16, 9, 15, 35, tzinfo=IST)
        t3 = datetime(2026, 12, 16, 9, 16, 5, tzinfo=IST)

        r1 = builder.ingest({"NSE:RELIANCE": {"last_price": 1400.0, "volume": 50000, "average_price": 1399.5}}, now_ist=t1)
        assert r1[0][7] == 50000  # opening minute captures full opening volume

        r2 = builder.ingest({"NSE:RELIANCE": {"last_price": 1405.0, "volume": 72000, "average_price": 1401.0}}, now_ist=t2)
        assert r2[0][3] == 1400.0 and r2[0][4] == 1405.0 and r2[0][6] == 1405.0
        assert r2[0][7] == 72000  # 50000 + 22000 delta inside same 09:15 bar

        r3 = builder.ingest({"NSE:RELIANCE": {"last_price": 1403.0, "volume": 85000, "average_price": 1401.5}}, now_ist=t3)
        # Should emit finalized 09:15 bar + new 09:16 bar with 13,000 volume
        assert len(r3) == 2
        assert r3[1][7] == 13000

    def test_midday_restart_avoids_cumulative_volume_spike(self):
        builder = OneMinuteBarBuilder()
        t1 = datetime(2026, 12, 16, 11, 30, 10, tzinfo=IST)
        t2 = datetime(2026, 12, 16, 11, 30, 35, tzinfo=IST)

        r1 = builder.ingest({"NSE:HDFCBANK": {"last_price": 1700.0, "volume": 8_000_000, "average_price": 1695.0}}, now_ist=t1)
        assert r1[0][7] == 0  # seeded without dumping morning's 8M volume into 11:30 bar

        r2 = builder.ingest({"NSE:HDFCBANK": {"last_price": 1702.0, "volume": 8_015_000, "average_price": 1695.5}}, now_ist=t2)
        assert r2[0][7] == 15_000


class TestLocalReaderMode:
    def test_local_reader_zero_dhan_calls(self, tmp_path):
        cache_path = str(tmp_path / "shared.db")
        cache = SharedMarketCache(cache_path)
        cache.put_quotes({
            "NSE:AXISBANK": {
                "last_price": 1450.0,
                "ohlc": {"open": 1430.0, "high": 1460.0, "low": 1425.0, "close": 1450.0},
                "volume": 2_500_000,
                "average_price": 1444.0,
                "buy_quantity": 300_000,
                "sell_quantity": 150_000,
                "upper_circuit_limit": 1595.0,
                "lower_circuit_limit": 1305.0,
            },
            "NSE:NIFTY 50": {
                "last_price": 26100.0,
                "ohlc": {"open": 26000.0, "high": 26150.0, "low": 25980.0, "close": 26100.0},
            },
        })
        cache.put_index_prev_close("NSE:NIFTY 50", 25950.0)

        today = datetime.now(IST).date()
        base = datetime(today.year, today.month, today.day, 9, 15, 0, tzinfo=IST)
        bars = [
            ("NSE:AXISBANK", today.isoformat(), int((base + timedelta(minutes=i)).timestamp()), 1430 + i, 1432 + i, 1429 + i, 1431 + i, 10000, 1435.0)
            for i in range(15)
        ]
        cache.upsert_1m_bars(bars)

        client = DhanDataClient(
            client_id="",
            access_token="",
            shared_cache_path=cache_path,
            local_reader_only=True,
        )
        assert client.dhan is None

        q = client.get_quote(["NSE:AXISBANK"])
        assert q["NSE:AXISBANK"]["last_price"] == 1450.0
        assert q["NSE:AXISBANK"]["average_price"] == 1444.0
        assert client.get_ltp(["NSE:AXISBANK"])["NSE:AXISBANK"]["last_price"] == 1450.0
        assert client.get_index_prev_close("NSE:NIFTY 50") == 25950.0

        candles_5m = client.get_intraday_candles(5900, "5minute", symbol_key="NSE:AXISBANK")
        assert len(candles_5m) == 3
        assert candles_5m[0]["date"].strftime("%H:%M") == "09:15"

    def test_empty_remarks_detected_as_rate_limit_not_auth_error(self):
        client = DhanDataClient(client_id="", access_token="", local_reader_only=True)
        assert client._is_rate_limit_response({
            "status": "failure",
            "remarks": {"error_code": None, "error_type": None, "error_message": None},
            "data": "",
        }) is True
        assert client._is_rate_limit_response({
            "status": "failure",
            "remarks": {"error_code": "DH-906", "error_type": "Invalid_Authentication", "error_message": "Invalid Token"},
            "data": "",
        }) is False


class TestEnrichedPerception:
    def test_intraday_analytics_includes_60m_book_imbalance_and_circuits(self):
        eng = IndicatorEngine()
        base = datetime(2026, 12, 16, 9, 15, 0, tzinfo=IST)
        # 42 five-minute bars (3.5 hours: 09:15 to 12:40 -> 4 hourly candles)
        df = pd.DataFrame([
            {
                "date": base + timedelta(minutes=5 * i),
                "open": 1000.0 + i * 0.5,
                "high": 1002.0 + i * 0.5,
                "low": 999.0 + i * 0.5,
                "close": 1001.0 + i * 0.5,
                "volume": 50_000,
            }
            for i in range(42)
        ])
        daily_df = pd.DataFrame([{"date": "2026-12-15", "open": 990, "high": 1005, "low": 985, "close": 998, "volume": 3_000_000}])

        out = eng.compute_intraday_analytics(
            df,
            daily_df=daily_df,
            ltp=1021.5,
            avg_daily_vol=3_000_000,
            official_vwap=1012.4,
            buy_quantity=450_000,
            sell_quantity=225_000,
            upper_circuit=1100.0,
            lower_circuit=900.0,
            live_volume=2_600_000,
        )
        assert out["vwap_bands"]["official_vwap"] == 1012.4
        assert out["order_book_imbalance"]["buy_sell_ratio"] == 2.0
        assert out["circuit_limits"]["upper"] == 1100.0
        assert out["circuit_limits"]["dist_to_uc_pct"] > 0
        assert "indicators_30m" in out
        assert "indicators_60m" in out
        assert len(out["candles_60m"]) == 4
        assert out["candles_60m"][0]["time"] == "09:15"
        assert out["candles_60m"][1]["time"] == "10:15"
        assert out["tod_rvol"] > 1.0

    def test_market_overview_exposes_index_intraday_bars(self, tmp_path):
        db = Database(str(tmp_path / "bot.db"))
        run_migrations(db)
        cache_path = str(tmp_path / "shared.db")
        cache = SharedMarketCache(cache_path)
        base = datetime(2026, 12, 16, 9, 15, 0, tzinfo=IST)
        cache.upsert_1m_bars([
            ("NSE:NIFTY 50", "2026-12-16", int((base + timedelta(minutes=i)).timestamp()), 26000 + i, 26010 + i, 25995 + i, 26005 + i, 0, 0)
            for i in range(30)
        ])
        client = DhanDataClient(client_id="", access_token="", shared_cache_path=cache_path, local_reader_only=True)
        tb = TradingToolbox(
            config={},
            db=db,
            data_client=client,
            project_root=str(tmp_path),
            index_quotes_fn=lambda: {"NSE:NIFTY 50": {"last_price": 26034.0, "change_pct": 0.4}},
        )
        ov = tb.get_market_overview()
        assert "index_intraday" in ov
        assert "NIFTY 50" in ov["index_intraday"]
        assert len(ov["index_intraday"]["NIFTY 50"]["bars_15m"]) == 2
        db.close()


class TestRunnerHardeningAndPricing:
    def test_pricing_merges_defaults_for_claude_opus_5_5(self, tmp_path, caplog):
        db = Database(str(tmp_path / "bot.db"))
        run_migrations(db)
        # Config ONLY specifies gemini pricing — claude-opus-5-5 MUST still inherit from DEFAULT_LLM_PRICING!
        cfg = {
            "logging": {"log_dir": str(tmp_path / "logs")},
            "llm_pricing": {"gemini-4-neon": {"input_per_1m": 0.0, "output_per_1m": 0.0, "cache_read_per_1m": 0.0, "cache_create_per_1m": 0.0}},
        }
        ll = LLMInteractionLogger(db, cfg)
        with caplog.at_level(logging.WARNING):
            cost = ll.compute_cost("claude-opus-5-5", 100_000, 10_000)
        assert cost["total_cost_usd"] == 0.0
        assert "Unknown model for pricing" not in caplog.text
        db.close()

    def test_oauth_account_fingerprint_ignores_access_token_refresh(self, tmp_path):
        tok_file = tmp_path / "antigravity-oauth-token"
        tok_file.write_text(json.dumps({
            "auth_method": "oauth",
            "id_token_email": "gaurang@example.com",
            "token": {"access_token": "acc_v1", "refresh_token": "ref_same_account"},
        }))
        fp1 = AgyPersistentSession._auth_account_fingerprint(str(tok_file))

        # Access token rotates (file mtime changes!), SAME account -> fingerprint unchanged!
        time.sleep(0.02)
        tok_file.write_text(json.dumps({
            "auth_method": "oauth",
            "id_token_email": "gaurang@example.com",
            "token": {"access_token": "acc_v2_refreshed", "refresh_token": "ref_same_account"},
        }))
        fp2 = AgyPersistentSession._auth_account_fingerprint(str(tok_file))
        assert fp1 == fp2 and fp1 is not None

        # User switches to a different account -> fingerprint changes!
        tok_file.write_text(json.dumps({
            "auth_method": "oauth",
            "id_token_email": "other@example.com",
            "token": {"access_token": "acc_v3", "refresh_token": "ref_other_account"},
        }))
        fp3 = AgyPersistentSession._auth_account_fingerprint(str(tok_file))
        assert fp3 != fp1

    def test_timeout_skips_claude_replay_if_order_already_executed_and_suppresses_quota_email(self, tmp_path):
        db = Database(str(tmp_path / "bot.db"))
        run_migrations(db)
        email_mock = MagicMock()
        cfg = {
            "agy": {"default_model": "gemini-4-neon-high"},
            "claude_fallback": {"enabled": True, "default_model": "sonnet"},
            "logging": {"log_dir": str(tmp_path / "logs")},
        }
        runner = AgyAgentRunner(config=cfg, db=db, email_notifier=email_mock, project_root=str(tmp_path))

        claude_called = []

        def fake_claude(*args, **kwargs):
            claude_called.append(True)
            return AgyAgentRun(agent_name="portfolio-manager", model="claude-opus-5-5", provider="claude", started_at=datetime.now(), finished_at=datetime.now(), status="SUCCESS")

        # Case 1: Timed-out PM turn that ALREADY inserted a trade -> must NOT replay on Claude and must NOT email!
        def timeout_after_order(*args, **kwargs):
            started = datetime.now()
            db.execute(
                "INSERT INTO trades (timestamp, symbol, exchange, transaction_type, quantity, price, product, order_type, status, mode) "
                "VALUES (?, 'BANDHANBNK', 'NSE', 'SELL', 1250, 180.0, 'MIS', 'MARKET', 'COMPLETE', 'PAPER')",
                (started.strftime("%Y-%m-%d %H:%M:%S"),),
            )
            return AgyAgentRun(
                agent_name="portfolio-manager",
                model="gemini-4-neon-high",
                provider="agy",
                started_at=started,
                finished_at=datetime.now(),
                status="TIMEOUT",
                error_message="Timed out after 540s",
            )

        runner._run_agy_once = timeout_after_order
        runner._run_claude_once = fake_claude
        res = runner.run_agent("portfolio-manager", "manage book")
        assert res.status == "TIMEOUT"
        assert "skipped Claude replay" in (res.error_message or "")
        assert len(claude_called) == 0
        email_mock.send_email.assert_not_called()

        # Case 2: Single-turn TIMEOUT with NO order placed -> replays on Claude cleanly, STILL suppresses scary quota email!
        def timeout_clean(*args, **kwargs):
            return AgyAgentRun(
                agent_name="stock-researcher",
                model="gemini-4-neon-high",
                provider="agy",
                started_at=datetime.now(),
                finished_at=datetime.now(),
                status="TIMEOUT",
                error_message="Timed out after 300s",
            )

        runner._run_agy_once = timeout_clean
        res2 = runner.run_agent("stock-researcher", "research XYZ")
        assert res2.provider == "claude" and res2.status == "SUCCESS"
        assert len(claude_called) == 1
        email_mock.send_email.assert_not_called()

        # Case 3: Genuine quota EXHAUSTED -> sends quota failover email once!
        def exhausted_agy(*args, **kwargs):
            return AgyAgentRun(
                agent_name="stock-researcher",
                model="gemini-4-neon-high",
                provider="agy",
                started_at=datetime.now(),
                finished_at=datetime.now(),
                status="EXHAUSTED",
                error_message="Gemini quota exhausted",
            )

        runner._run_agy_once = exhausted_agy
        res3 = runner.run_agent("stock-researcher", "research ABC")
        assert res3.provider == "claude" and res3.status == "SUCCESS"
        email_mock.send_email.assert_called_once()
        assert "Failover Active -> Claude Code" in email_mock.send_email.call_args[0][0]
        db.close()
