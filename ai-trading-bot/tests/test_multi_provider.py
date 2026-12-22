"""
Tests for multi-provider agent execution (Gemini agy, Claude Opus 5.6 Max,
OpenAI Codex GPT-6.3 Astra Max), Codex JSONL parsing, Codex MCP config writing,
strict single-provider isolation, $0 subscription pricing, and 6-experiment config integrity.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import yaml

from src.agents.agy_runner import (
    AgyAgentRun,
    AgyAgentRunner,
    parse_claude_stream_json_events,
    parse_codex_jsonl_events,
)
from src.ai.llm_logger import LLMInteractionLogger
from src.database.db import Database
from src.database.migrations import run_migrations
from src.mcp.trading_server import TradingMCPServer, TradingToolbox


class TestCodexParserAndRunner:
    def test_parse_codex_jsonl_events_full_trajectory(self):
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "thr-001"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({
                "type": "item.completed",
                "item": {
                    "id": "i1",
                    "type": "mcp_tool_call",
                    "server": "trading-mcp",
                    "tool": "get_portfolio_state",
                    "arguments": {},
                    "result": {"content": [{"type": "text", "text": '{"cash": 1000000}'}]},
                    "error": None,
                    "status": "completed",
                },
            }),
            json.dumps({
                "type": "item.completed",
                "item": {
                    "id": "i2",
                    "type": "web_search",
                    "query": "NSE Axis Bank news today",
                    "status": "completed",
                },
            }),
            json.dumps({
                "type": "item.completed",
                "item": {
                    "id": "i3",
                    "type": "agent_message",
                    "text": '{"market_bias": "BULLISH", "actions_taken": ["HOLD"]}',
                },
            }),
            json.dumps({
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 25000,
                    "cached_input_tokens": 18000,
                    "output_tokens": 450,
                    "reasoning_output_tokens": 300,
                },
            }),
        ]
        parsed = parse_codex_jsonl_events(lines)
        assert parsed["status"] == "SUCCESS"
        assert parsed["conversation_id"] == "thr-001"
        assert parsed["tool_calls_count"] == 2
        assert parsed["steps"][0]["tool_name"] == "mcp_trading-mcp_get_portfolio_state"
        assert parsed["steps"][1]["tool_name"] == "web_search"
        assert parsed["usage"]["input_tokens"] == 25000
        assert parsed["usage"]["cache_read_tokens"] == 18000
        assert parsed["usage"]["output_tokens"] == 450
        assert parsed["usage"]["thinking_tokens"] == 300
        assert "BULLISH" in parsed["response"]

    def test_parse_codex_jsonl_events_turn_failed(self):
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "thr-err"}),
            json.dumps({"type": "turn.failed", "error": {"message": "Rate limit exceeded"}}),
        ]
        parsed = parse_codex_jsonl_events(lines)
        assert parsed["status"] == "ERROR"
        assert "Rate limit" in (parsed["error"] or "")

    def test_parse_claude_thinking_tokens(self):
        lines = [
            json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": "cs-1",
                "result": '{"ok": true}',
                "duration_ms": 2100,
                "modelUsage": {"claude-opus-5-6": {}},
                "usage": {
                    "input_tokens": 100,
                    "cache_creation_input_tokens": 500,
                    "cache_read_input_tokens": 4000,
                    "output_tokens": 250,
                    "output_tokens_details": {"thinking_tokens": 180},
                },
            }),
        ]
        parsed = parse_claude_stream_json_events(lines)
        assert parsed["status"] == "SUCCESS"
        assert parsed["model"] == "claude-opus-5-6"
        assert parsed["usage"]["thinking_tokens"] == 180

    def test_strict_single_provider_claude_and_codex_routing(self, tmp_path):
        db = Database(str(tmp_path / "bot.db"))
        run_migrations(db)

        # 1. Strict Claude primary: never touches agy or codex, preserves --resume across PM turns
        claude_cfg = {
            "agent_runner": {"provider": "claude"},
            "claude": {"default_model": "claude-opus-5-6", "effort": "max"},
            "claude_fallback": {"enabled": True},  # Must be ignored when primary_provider != agy
            "logging": {"log_dir": str(tmp_path / "logs_c")},
        }
        email_mock = MagicMock()
        c_runner = AgyAgentRunner(config=claude_cfg, db=db, email_notifier=email_mock, project_root=str(tmp_path))
        assert c_runner.primary_provider == "claude"
        assert c_runner.claude_fallback_enabled is False

        claude_calls = []

        def fake_claude(agent_name, prompt, **kwargs):
            claude_calls.append((agent_name, kwargs.get("resume_session_id")))
            return AgyAgentRun(
                agent_name=agent_name,
                model="claude-opus-5-6",
                provider="claude",
                started_at=datetime.now(),
                finished_at=datetime.now(),
                status="SUCCESS",
                conversation_id="claude-sess-1",
                response='{"market_bias": "NEUTRAL"}',
            )

        c_runner._run_claude_once = fake_claude
        c_runner._run_agy_once = MagicMock(side_effect=AssertionError("agy must not run"))
        sess = c_runner.create_persistent_session("portfolio-manager")
        r1 = sess.ask("turn 1")
        r2 = sess.ask("turn 2")
        assert r1.provider == "claude" and r2.provider == "claude"
        assert claude_calls == [("portfolio-manager", None), ("portfolio-manager", "claude-sess-1")]

        # 2. Strict Codex primary: preserves `codex exec resume <thread_id>`, notifies once on EXHAUSTED
        codex_cfg = {
            "agent_runner": {"provider": "codex"},
            "codex": {"default_model": "gpt-6.3-astra", "reasoning_effort": "max"},
            "logging": {"log_dir": str(tmp_path / "logs_x")},
        }
        x_email = MagicMock()
        x_runner = AgyAgentRunner(config=codex_cfg, db=db, email_notifier=x_email, project_root=str(tmp_path))
        assert x_runner.primary_provider == "codex"
        assert x_runner.claude_fallback_enabled is False

        codex_calls = []

        def fake_codex(agent_name, prompt, **kwargs):
            codex_calls.append((agent_name, kwargs.get("resume_session_id")))
            return AgyAgentRun(
                agent_name=agent_name,
                model="gpt-6.3-astra",
                provider="codex",
                started_at=datetime.now(),
                finished_at=datetime.now(),
                status="SUCCESS",
                conversation_id="thr-astra-1",
                response='{"market_bias": "BULLISH"}',
            )

        x_runner._run_codex_once = fake_codex
        xsess = x_runner.create_persistent_session("portfolio-manager")
        xr1 = xsess.ask("turn 1")
        xr2 = xsess.ask("turn 2")
        assert xr1.provider == "codex" and xr2.provider == "codex"
        assert codex_calls == [("portfolio-manager", None), ("portfolio-manager", "thr-astra-1")]

        # On EXHAUSTED, strict Codex does NOT fall back to Claude; emails once cleanly
        x_runner._run_codex_once = lambda *a, **k: AgyAgentRun(
            agent_name="risk-critic",
            model="gpt-6.3-astra",
            provider="codex",
            started_at=datetime.now(),
            finished_at=datetime.now(),
            status="EXHAUSTED",
            error_message="429 usage limit reached",
        )
        xr_ex = x_runner.run_agent("risk-critic", "audit")
        assert xr_ex.status == "EXHAUSTED" and xr_ex.provider == "codex"
        x_email.send_email.assert_called_once()
        assert "CODEX" in x_email.send_email.call_args[0][0]
        db.close()

    def test_codex_mcp_config_written_and_disabled_tools(self, tmp_path):
        db = Database(str(tmp_path / "bot.db"))
        run_migrations(db)
        tb = TradingToolbox(config={}, db=db, project_root=str(tmp_path))
        srv = TradingMCPServer(tb, host="127.0.0.1", port=8769, auth_token="secret-tok-123")
        srv.write_mcp_config(str(tmp_path))

        meta = json.loads((tmp_path / ".codex" / "mcp_meta.json").read_text())
        assert meta["url"] == "http://127.0.0.1:8769/mcp"
        assert meta["auth_token"] == "secret-tok-123"
        toml_txt = (tmp_path / ".codex" / "config.toml").read_text()
        assert 'url = "http://127.0.0.1:8769/mcp"' in toml_txt
        assert 'bearer_token_env_var = "TRADING_MCP_TOKEN"' in toml_txt

        pm_denied = AgyAgentRunner._codex_disabled_mcp_tools("portfolio-manager")
        assert "update_playbook" in pm_denied and "place_order" not in pm_denied
        sr_denied = AgyAgentRunner._codex_disabled_mcp_tools("strategy-reviewer")
        assert "place_order" in sr_denied and "update_playbook" not in sr_denied
        db.close()

    def test_subscription_pricing_opus_5_6_and_astra_6_3_zero_cost(self, tmp_path, caplog):
        db = Database(str(tmp_path / "bot.db"))
        run_migrations(db)
        ll = LLMInteractionLogger(db, {"logging": {"log_dir": str(tmp_path / "logs")}})
        with caplog.at_level(logging.WARNING):
            for model in ("claude-opus-5-6", "claude-sonnet-5-6", "gpt-6.3-astra"):
                c = ll.compute_cost(model, 500_000, 50_000, 200_000)
                assert c["total_cost_usd"] == 0.0
        assert "Unknown model for pricing" not in caplog.text
        db.close()

    def test_all_nine_experiment_configs_fully_isolated_and_collision_free(self):
        root = Path(__file__).resolve().parent.parent
        cfg_files = [
            "config/config.yaml",
            "config/config_intraday.yaml",
            "config/config_claude_swing.yaml",
            "config/config_claude_intraday.yaml",
            "config/config_codex_swing.yaml",
            "config/config_codex_intraday.yaml",
            "config/config_gemini_yolo.yaml",
            "config/config_claude_yolo.yaml",
            "config/config_codex_yolo.yaml",
        ]
        seen_ids, seen_ports, seen_dbs, seen_logs, seen_playbooks, seen_outputs = (
            set(), set(), set(), set(), set(), set(),
        )
        for rel in cfg_files:
            p = root / rel
            assert p.exists(), f"Missing config {rel}"
            cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
            eid = cfg["experiment"]["id"]
            port = int(cfg["mcp"]["port"])
            db_path = cfg["database"]["path"]
            log_dir = cfg["logging"]["log_dir"]
            paths = cfg.get("paths", {}) or {}
            pb = paths.get("playbook", "config/playbook.yaml")
            out_dir = paths.get("outputs_dir", "src/agents/outputs")

            assert eid not in seen_ids, f"Duplicate experiment id: {eid}"
            assert port not in seen_ports and port != 8770, f"Port collision or 8770 conflict: {port}"
            assert db_path not in seen_dbs, f"DB collision: {db_path}"
            assert log_dir not in seen_logs, f"Log dir collision: {log_dir}"
            assert pb not in seen_playbooks, f"Playbook collision: {pb}"
            assert out_dir not in seen_outputs, f"Outputs dir collision: {out_dir}"
            assert cfg["data"]["local_reader_only"] is True
            assert cfg["data"]["owns_dhan_token_refresh"] is False
            assert cfg["data"]["refresh_daily_cache_at_eod"] is False

            seen_ids.add(eid)
            seen_ports.add(port)
            seen_dbs.add(db_path)
            seen_logs.add(log_dir)
            seen_playbooks.add(pb)
            seen_outputs.add(out_dir)

            # Verify new Claude, Codex, and YOLO experiments are strictly single-provider with clean playbooks
            if eid.startswith(("claude_", "codex_")) or eid.endswith("_yolo"):
                assert cfg["claude_fallback"]["enabled"] is False
                pb_file = root / pb
                assert pb_file.exists()
                pb_data = yaml.safe_load(pb_file.read_text(encoding="utf-8"))
                assert pb_data["rules"] == []
                rc_file = root / paths["risk_config"]
                assert rc_file.exists()

    def test_yolo_guardrails_allow_full_5x_concentrated_mis_and_block_cnc_or_overmargin(self, tmp_path):
        from datetime import date as _date
        from src.trading.guardrails import GuardrailEngine

        root = Path(__file__).resolve().parent.parent
        cfg = yaml.safe_load((root / "config/config_gemini_yolo.yaml").read_text(encoding="utf-8"))
        db = Database(str(tmp_path / "yolo.db"))
        run_migrations(db)
        # Seed a same-day EARNINGS event to prove skip_event_gate=True ignores it!
        db.execute(
            "INSERT INTO upcoming_events (symbol, event_type, event_date, details, source, updated_at) "
            "VALUES ('RELIANCE', 'EARNINGS', ?, 'Q3 results today', 'test', '2026-12-23 08:00:00')",
            (_date.today().isoformat(),),
        )

        ps = MagicMock()
        ps.total_value.return_value = 1_000_000.0
        ps.get_available_cash.return_value = 1_000_000.0
        ps.get_holdings_qty.return_value = 0
        ps.get_holdings.return_value = []
        ps.get_positions.return_value = []
        ps.get_working_orders.return_value = []
        # Even at -90% intraday drawdown, YOLO daily loss circuit breaker is disabled!
        ps.get_daily_pnl.return_value = {"realized": -900_000.0, "unrealized": 0.0}
        # Even with same-session losing buy (average-down), YOLO allows it!
        ps.get_same_session_buy.return_value = {"fill_price": 1300.0}
        ps._last_quotes = {"NSE:RELIANCE": {"last_price": 1250.0}}

        ge = GuardrailEngine(config=cfg, portfolio_state=ps, db=db, risk_override_path=str(tmp_path / "rc.yaml"))
        ge.set_sector_map({"RELIANCE": "Energy"})

        # 1. Massive 450% single-stock 5x MIS bet (₹45L notional = ₹9L margin), low confidence 0.1,
        #    0.5:1 R:R, same-day earnings, average-down, -90% drawdown -> MUST PASS!
        res = ge.validate_order({
            "action": "BUY",
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "product": "MIS",
            "order_type": "MARKET",
            "quantity": 3600,  # 3600 * 1250 = ₹45,00,000 (450% notional, ₹9L margin <= ₹9.95L)
            "stop_loss": 1200.0,   # 4% SL
            "target": 1275.0,      # 2% target (0.5:1 R:R)
            "confidence": 0.10,
        }, bypass_market_hours=True)
        assert res.is_valid, f"YOLO MIS order unexpectedly blocked: {res.errors}"

        # 2. CNC order MUST still be blocked on MIS-only YOLO desk!
        res_cnc = ge.validate_order({
            "action": "BUY",
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "product": "CNC",
            "order_type": "MARKET",
            "quantity": 10,
            "stop_loss": 1200.0,
            "target": 1350.0,
            "confidence": 0.90,
        }, bypass_market_hours=True)
        assert not res_cnc.is_valid and any("CNC" in e for e in res_cnc.errors)

        # 3. Exceeding real 5x SEBI margin (>₹50L notional on ₹10L cash) MUST still be blocked!
        res_over = ge.validate_order({
            "action": "BUY",
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "product": "MIS",
            "order_type": "MARKET",
            "quantity": 4100,  # ₹51.25L > 5x ₹10L
            "stop_loss": 1200.0,
            "target": 1350.0,
            "confidence": 0.90,
        }, bypass_market_hours=True)
        assert not res_over.is_valid

        # 4. Widening SL on MODIFY is allowed in YOLO mode!
        ps.get_positions.return_value = [{
            "symbol": "RELIANCE", "side": "BUY", "entry": 1250.0,
            "stop_loss": 1220.0, "target": 1320.0, "ltp": 1245.0, "quantity": 100,
        }]
        res_mod = ge.validate_order({
            "action": "MODIFY",
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "new_stop_loss": 1190.0,  # wider than 1220
        }, bypass_market_hours=True)
        assert res_mod.is_valid, f"YOLO SL widen unexpectedly blocked: {res_mod.errors}"
        db.close()
