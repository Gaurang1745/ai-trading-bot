"""
In-Process Streamable HTTP MCP Server (`trading-mcp`).

Runs inside `main.py` on `127.0.0.1:<port>/mcp` with per-boot Bearer token auth.
Shares the live DataWarehouse, rate-limited DhanDataClient, PortfolioStateManager,
GuardrailEngine, PaperBroker, ExecutionEngine, PlaybookManager, and SQLite DB.

Provides two layers:
  1. `TradingToolbox` — pure Python tool implementations (directly unit-testable).
  2. `TradingMCPServer` — wraps `TradingToolbox` in `mcp.server.mcpserver.MCPServer`
     served over Streamable HTTP via uvicorn in a background daemon thread, and
     writes `<workspace>/.agents/mcp_config.json` with per-boot Bearer auth.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import os
import secrets
import threading
import time
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Optional

import uvicorn
from mcp.server.mcpserver import MCPServer
from starlette.responses import JSONResponse

from src.agents.playbook import PlaybookManager
from src.trading.execution_engine import GuardrailLogger as GRLogger

logger = logging.getLogger(__name__)

# Core tools loaded eagerly on every agent turn; specialized tools stay lazy.
EAGER_TOOLS = {
    "get_market_overview",
    "scan_universe",
    "get_stock_pack",
    "resolve_symbol",
    "get_portfolio_state",
    "get_thesis_journal",
    "get_research_cache",
    "get_playbook",
    "simulate_order",
    "place_order",
    "modify_position",
}


class TradingToolbox:
    """
    Deterministic, mode-blind tool backend shared by the MCP server and tests.
    Every mutation passes through GuardrailEngine before touching PaperBroker.
    """

    def __init__(
        self,
        *,
        config: dict,
        db,
        warehouse=None,
        pulse_aggregator=None,
        deep_dive=None,
        portfolio_state=None,
        guardrails=None,
        execution_engine=None,
        paper_broker=None,
        instruments=None,
        news_fetcher=None,
        macro_fetcher=None,
        performance=None,
        playbook_manager: Optional[PlaybookManager] = None,
        guardrail_csv_logger=None,
        trade_csv_logger=None,
        data_client=None,
        project_root: Optional[str] = None,
        outputs_dir: Optional[str] = None,
        session_id: str = "",
        index_quotes_fn=None,
        etf_quotes_fn=None,
    ):
        self.config = config
        self.db = db
        self.warehouse = warehouse
        self.pulse_aggregator = pulse_aggregator
        self.deep_dive = deep_dive
        self.portfolio_state = portfolio_state
        self.guardrails = guardrails
        self.execution_engine = execution_engine
        self.paper_broker = paper_broker
        self.instruments = instruments
        self.news_fetcher = news_fetcher
        self.macro_fetcher = macro_fetcher
        self.performance = performance
        self.guardrail_csv_logger = guardrail_csv_logger
        self.trade_csv_logger = trade_csv_logger
        self.data_client = data_client
        self.session_id = session_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        self._index_quotes_fn = index_quotes_fn
        self._etf_quotes_fn = etf_quotes_fn

        self.project_root = project_root or os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        self.playbook_manager = playbook_manager or PlaybookManager(
            playbook_path=os.path.join(self.project_root, "config", "playbook.yaml"),
            risk_config_path=os.path.join(self.project_root, "src", "agents", "risk_config.yaml"),
        )
        self._nifty500_table: Optional[list[dict]] = None
        self._outputs_dir = outputs_dir or os.path.join(self.project_root, "src", "agents", "outputs")

    # ─── 1. MARKET OVERVIEW & UNIVERSE DISCOVERY ───

    def get_market_overview(self) -> dict:
        """Live indices, India VIX, breadth, sector heatmap, ETFs, macro, and premarket brief."""
        now = datetime.now()
        indices = self._index_quotes_fn() if callable(self._index_quotes_fn) else {}
        etf_quotes = self._etf_quotes_fn() if callable(self._etf_quotes_fn) else {}

        breadth = self.warehouse.get_market_breadth() if self.warehouse else {}
        heatmap = (
            self.pulse_aggregator.build_sector_heatmap(indices)
            if self.pulse_aggregator
            else []
        )
        etfs = (
            self.pulse_aggregator.build_etf_snapshot(etf_quotes)
            if self.pulse_aggregator
            else []
        )
        macro = self.macro_fetcher.get_macro_snapshot() if self.macro_fetcher else {}
        premarket = self._load_today_premarket_brief()

        # Compact Nifty 50 & BankNifty 15m intraday bars (0 Dhan calls — read from shared 1m bars)
        index_intraday: dict[str, dict] = {}
        if self.data_client and hasattr(self.data_client, "get_index_intraday_candles"):
            for idx_key, label in (("NSE:NIFTY 50", "NIFTY 50"), ("NSE:NIFTY BANK", "NIFTY BANK")):
                try:
                    bars = self.data_client.get_index_intraday_candles(idx_key, interval_min=15)
                    if bars:
                        hi = max(b["high"] for b in bars)
                        lo = min(b["low"] for b in bars)
                        last_c = bars[-1]["close"]
                        rng = hi - lo
                        index_intraday[label] = {
                            "session_open": round(bars[0]["open"], 2),
                            "session_high": round(hi, 2),
                            "session_low": round(lo, 2),
                            "pos_in_range_pct": round((last_c - lo) / rng * 100, 1) if rng > 0 else 50.0,
                            "bars_15m": [
                                {
                                    "t": b["date"].strftime("%H:%M") if hasattr(b["date"], "strftime") else str(b["date"])[11:16],
                                    "o": round(b["open"], 2),
                                    "h": round(b["high"], 2),
                                    "l": round(b["low"], 2),
                                    "c": round(b["close"], 2),
                                }
                                for b in bars[-8:]
                            ],
                        }
                except Exception:
                    pass

        overview = {
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S IST"),
            "indices": indices,
            "market_breadth": breadth,
            "sector_heatmap": heatmap,
            "etf_snapshot": etfs,
            "macro": macro,
            "premarket_brief": premarket,
            "upcoming_events_today": self._query_upcoming_events(days_ahead=1),
        }
        if index_intraday:
            overview["index_intraday"] = index_intraday
        return overview

    def scan_universe(
        self,
        sort_by: str = "top_gainers",
        sector: str = "",
        min_volume_ratio: float = 0.0,
        min_price: float = 0.0,
        limit: int = 20,
    ) -> dict:
        """
        Screen the ~510-stock NSE/BSE universe + ETFs on demand.
        sort_by: top_gainers | top_losers | volume_surges | near_52w_high |
                 near_52w_low | gap_up | gap_down | sector_leaders |
                 day_high_breakout | day_low_breakdown
        """
        if not self.warehouse:
            return {"error": "DataWarehouse not initialized", "stocks": []}

        limit = max(1, min(int(limit or 20), 50))
        sort_by = (sort_by or "top_gainers").lower().strip()
        sector_filter = (sector or "").strip().lower()

        if sort_by == "sector_leaders":
            by_sec = self.warehouse.get_top_movers_by_sector(3)
            if sector_filter:
                by_sec = {k: v for k, v in by_sec.items() if sector_filter in k.lower()}
            return {"sort_by": sort_by, "by_sector": by_sec}

        if sort_by == "near_52w_high":
            items = self.warehouse.get_52w_high_stocks(2.5)
        elif sort_by == "near_52w_low":
            items = self.warehouse.get_52w_low_stocks(2.5)
        elif sort_by in ("gap_up", "gap_down"):
            gaps = self.warehouse.get_gap_stocks(1.5)
            items = gaps.get(sort_by, [])
        else:
            all_q = self.warehouse.get_all_quotes()
            items = []
            for sym, q in all_q.items():
                pack = self.warehouse.get_stock_data(sym)
                ltp = q.get("ltp", 0) or 0
                if ltp <= 0:
                    continue
                if min_price and ltp < min_price:
                    continue
                sec = q.get("sector", "") or ""
                if sector_filter and sector_filter not in sec.lower():
                    continue
                vol_ratio = (pack.volume_stats.get("volume_ratio", 0) if pack else 0) or 0
                if min_volume_ratio and vol_ratio < min_volume_ratio:
                    continue
                d_high = float((pack.day_high if pack else 0) or 0)
                d_low = float((pack.day_low if pack else 0) or 0)
                d_open = float((pack.day_open if pack else 0) or 0)
                rng = d_high - d_low
                range_pos_pct = round((ltp - d_low) / rng * 100.0, 1) if rng > 0 else 50.0
                row_item = {
                    "symbol": sym,
                    "ltp": round(ltp, 2),
                    "change_pct": q.get("change_pct", 0),
                    "volume_ratio": round(vol_ratio, 2),
                    "sector": sec,
                }
                if d_high > 0 and d_low > 0:
                    row_item["day_open"] = round(d_open, 2)
                    row_item["day_high"] = round(d_high, 2)
                    row_item["day_low"] = round(d_low, 2)
                    row_item["range_pos_pct"] = range_pos_pct
                if pack:
                    if pack.average_price > 0:
                        row_item["price_vs_vwap_pct"] = round(
                            (ltp - pack.average_price) / pack.average_price * 100, 2
                        )
                    if pack.buy_quantity > 0 and pack.sell_quantity > 0:
                        row_item["buy_sell_ratio"] = round(
                            pack.buy_quantity / pack.sell_quantity, 2
                        )
                if sort_by == "day_high_breakout":
                    if d_high > 0 and range_pos_pct >= 85.0 and row_item["change_pct"] > 0.5:
                        items.append(row_item)
                elif sort_by == "day_low_breakdown":
                    if d_low > 0 and range_pos_pct <= 15.0 and row_item["change_pct"] < -0.5:
                        items.append(row_item)
                else:
                    items.append(row_item)
            if sort_by in ("top_losers", "day_low_breakdown"):
                items.sort(key=lambda x: x["change_pct"])
            elif sort_by == "volume_surges":
                items.sort(key=lambda x: x["volume_ratio"], reverse=True)
            else:
                items.sort(key=lambda x: x["change_pct"], reverse=True)

        return {
            "sort_by": sort_by,
            "sector_filter": sector or None,
            "count": len(items[:limit]),
            "stocks": items[:limit],
        }

    def get_stock_pack(
        self,
        symbol: str,
        exchange: str = "NSE",
        include_intraday: bool = True,
    ) -> dict:
        """
        Return canonical live quote + timestamp, daily/intraday candles, indicators,
        S/R levels, candlestick patterns, cached research, upcoming binary events,
        and recent trade history for `symbol`.
        """
        sym = (symbol or "").upper().strip()
        exch = (exchange or "NSE").upper().strip()
        if not sym:
            return {"error": "symbol is required"}

        # Refresh fresh live quote (LTP + volume + VWAP + depth + circuit limits) so the agent NEVER sees stale data
        live_ltp = 0.0
        live_quote: dict = {}
        quote_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S IST")
        if self.data_client:
            try:
                key = f"{exch}:{sym}"
                q = self.data_client.get_quote([key]) if hasattr(self.data_client, "get_quote") else {}
                if not isinstance(q, dict) or key not in q:
                    q = self.data_client.get_ltp([key])
                if isinstance(q, dict) and key in q:
                    live_quote = q[key] or {}
                    live_ltp = float(live_quote.get("last_price", 0) or 0)
                    if self.portfolio_state is not None:
                        if not hasattr(self.portfolio_state, "_last_quotes"):
                            self.portfolio_state._last_quotes = {}
                        self.portfolio_state._last_quotes[key] = live_quote
            except Exception as e:
                logger.debug(f"Live quote refresh failed for {sym}: {e}")

        if self.warehouse:
            try:
                pack = self.warehouse.ensure_loaded(sym, exch)
                if pack is not None:
                    if live_ltp > 0:
                        pack.ltp = live_ltp
                    if live_quote:
                        ohlc = live_quote.get("ohlc") or {}
                        if ohlc.get("open"):
                            pack.day_open = float(ohlc["open"])
                        if ohlc.get("high"):
                            pack.day_high = float(ohlc["high"])
                        if ohlc.get("low"):
                            pack.day_low = float(ohlc["low"])
                        if live_quote.get("volume"):
                            pack.volume = int(live_quote["volume"])
                        if live_quote.get("average_price"):
                            pack.average_price = float(live_quote["average_price"])
                            pack.vwap = pack.average_price
                        if live_quote.get("buy_quantity"):
                            pack.buy_quantity = int(live_quote["buy_quantity"])
                        if live_quote.get("sell_quantity"):
                            pack.sell_quantity = int(live_quote["sell_quantity"])
                        if live_quote.get("upper_circuit_limit"):
                            pack.upper_circuit_limit = float(live_quote["upper_circuit_limit"])
                        if live_quote.get("lower_circuit_limit"):
                            pack.lower_circuit_limit = float(live_quote["lower_circuit_limit"])
            except Exception as e:
                logger.debug(f"ensure_loaded failed for {sym}: {e}")

        if include_intraday and self.warehouse:
            try:
                self.warehouse.refresh_intraday([sym])
            except Exception as e:
                logger.debug(f"Intraday refresh failed for {sym}: {e}")

        pack_data = None
        if self.deep_dive:
            packs = self.deep_dive.assemble([sym])
            pack_data = packs[0] if packs else None

        if pack_data and live_ltp > 0:
            pack_data.setdefault("price_data", {})["ltp"] = round(live_ltp, 2)
            prev_c = pack_data["price_data"].get("prev_close", 0) or 0
            if prev_c > 0:
                pack_data["price_data"]["change_pct"] = round(
                    ((live_ltp - prev_c) / prev_c) * 100, 2
                )

        cached_research = self.get_research_cache([sym]).get("cached", {}).get(sym)
        events = self._query_upcoming_events(symbol=sym, days_ahead=7)
        recent_trades = self.get_trade_history(symbol=sym, days=10).get("trades", [])
        active_thesis = self.get_thesis_journal(symbol=sym, active_only=True).get("theses", [])

        return {
            "symbol": sym,
            "exchange": exch,
            "canonical_live_ltp": round(
                live_ltp or (pack_data.get("price_data", {}).get("ltp", 0) if pack_data else 0),
                2,
            ),
            "quote_timestamp": quote_ts,
            "deep_dive": pack_data,
            "cached_research": cached_research,
            "upcoming_events": events,
            "active_thesis": active_thesis[0] if active_thesis else None,
            "recent_trades": recent_trades[:5],
        }

    def resolve_symbol(self, query: str, limit: int = 5) -> dict:
        """
        Deterministically map a company name or approximate ticker to canonical
        NSE Nifty 500 + approved ETF tickers. Zero LLM cost, zero hallucinations.
        """
        q = (query or "").strip()
        if not q:
            return {"query": query, "matches": []}

        q_upper = q.upper()
        q_norm = "".join(ch for ch in q_upper if ch.isalnum())
        rows = self._load_nifty500_table()

        # 1. Exact ticker match
        for row in rows:
            if row["symbol"] == q_upper:
                return {"query": query, "exact": row["symbol"], "matches": [row]}

        # 2. Score by ticker/name substring & fuzzy similarity
        scored = []
        for row in rows:
            sym = row["symbol"]
            name_u = row["company_name"].upper()
            name_norm = "".join(ch for ch in name_u if ch.isalnum())

            score = 0.0
            if q_norm == name_norm:
                score = 1.0
            elif name_u.startswith(q_upper + " ") or (len(q_norm) >= 4 and name_norm.startswith(q_norm)):
                score = 0.96
            elif q_norm and q_norm in sym:
                score = 0.92
            elif q_norm and q_norm in name_norm:
                score = 0.88
            elif q_upper in name_u:
                score = 0.88
            else:
                s1 = SequenceMatcher(None, q_norm, sym).ratio()
                s2 = SequenceMatcher(None, q_norm, name_norm).ratio()
                score = max(s1, s2)

            if score >= 0.45:
                scored.append((score, row))

        scored.sort(key=lambda x: x[0], reverse=True)
        top = [{**r, "score": round(s, 3)} for s, r in scored[: max(1, min(limit, 10))]]
        return {
            "query": query,
            "exact": top[0]["symbol"] if top and top[0]["score"] >= 0.85 else None,
            "matches": top,
        }

    def get_news_headlines(self, symbol: str = "", limit: int = 25) -> dict:
        """Fetch mechanically filtered India-relevant market or stock-specific RSS headlines."""
        if not self.news_fetcher:
            return {"headlines": [], "error": "NewsFetcher unavailable"}
        limit = max(1, min(int(limit or 25), 60))
        if symbol:
            items = self.news_fetcher.fetch_stock_news(symbol.upper().strip(), max_headlines=limit)
        else:
            items = self.news_fetcher.fetch_market_headlines(max_headlines=limit, per_source=30)
        return {"symbol": symbol or None, "count": len(items), "headlines": items}

    # ─── 2. PORTFOLIO, THESIS MEMORY & RESEARCH CACHE ───

    def get_portfolio_state(self) -> dict:
        """Complete mode-blind portfolio state: cash, holdings, MIS positions, working orders, limits."""
        if not self.portfolio_state:
            return {"error": "PortfolioStateManager unavailable"}

        state = self.portfolio_state.get_portfolio_state()
        working_orders = self.portfolio_state.get_working_orders()
        limits = self.guardrails.get_effective_limits() if self.guardrails else {}

        # Compute sector weights on current portfolio
        total_val = state.get("total_value", 0) or 0
        sector_weights: dict[str, float] = {}
        sector_map = getattr(self.guardrails, "_sector_map", {}) if self.guardrails else {}
        for h in state.get("holdings", []):
            sec = sector_map.get(h["symbol"], "Other")
            val = (h.get("last_price") or h.get("avg_price") or 0) * h.get("quantity", 0)
            sector_weights[sec] = round(sector_weights.get(sec, 0.0) + val, 2)
        for p in state.get("mis_positions", []):
            sec = sector_map.get(p["symbol"], "Other")
            val = (p.get("ltp") or p.get("entry") or 0) * abs(p.get("quantity", 0))
            sector_weights[sec] = round(sector_weights.get(sec, 0.0) + val, 2)

        sector_pct = (
            {k: round(v / total_val * 100, 2) for k, v in sorted(sector_weights.items(), key=lambda kv: kv[1], reverse=True)}
            if total_val > 0
            else {}
        )

        deployed = max(0.0, total_val - state.get("cash", 0))
        return {
            **state,
            "deployed": round(deployed, 2),
            "deployed_pct": round((deployed / total_val * 100), 2) if total_val > 0 else 0.0,
            "sector_exposure_pct": sector_pct,
            "working_orders": working_orders,
            "effective_limits": limits.get("effective", {}),
            "active_overrides": limits.get("active_overrides", {}),
        }

    def get_thesis_journal(self, symbol: str = "", active_only: bool = True) -> dict:
        """Read structured position theses from SQLite."""
        sql = "SELECT * FROM position_theses WHERE 1=1"
        params: list[Any] = []
        if symbol:
            sql += " AND symbol = ?"
            params.append(symbol.upper().strip())
        if active_only:
            sql += " AND status = 'ACTIVE'"
        sql += " ORDER BY updated_at DESC LIMIT 50"
        rows = self.db.fetchall(sql, tuple(params))
        return {"count": len(rows), "theses": [dict(r) for r in rows]}

    def update_thesis(
        self,
        symbol: str,
        entry_thesis: str = "",
        invalidation_trigger: str = "",
        catalyst_notes: str = "",
        status: str = "ACTIVE",
        close_reason: str = "",
        product: str = "CNC",
        side: str = "BUY",
        confidence: float = 0.0,
        max_hold_days: int = 15,
    ) -> dict:
        """Create or update the active structured thesis for a position."""
        sym = (symbol or "").upper().strip()
        if not sym:
            return {"ok": False, "error": "symbol is required"}
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        existing = self.db.fetchone(
            "SELECT * FROM position_theses WHERE symbol = ? AND status = 'ACTIVE' ORDER BY id DESC LIMIT 1",
            (sym,),
        )
        if existing:
            new_thesis = entry_thesis.strip() or existing["entry_thesis"]
            new_inv = invalidation_trigger.strip() or existing["invalidation_trigger"]
            new_cat = catalyst_notes.strip() or existing["catalyst_notes"]
            new_status = status.upper().strip() if status else "ACTIVE"
            closed_at = now_str if new_status != "ACTIVE" else None
            self.db.execute(
                "UPDATE position_theses SET entry_thesis = ?, invalidation_trigger = ?, "
                "catalyst_notes = ?, status = ?, updated_at = ?, closed_at = COALESCE(?, closed_at), "
                "close_reason = COALESCE(?, close_reason) WHERE id = ?",
                (
                    new_thesis[:1000], new_inv[:500], new_cat[:500],
                    new_status, now_str, closed_at,
                    close_reason[:300] if close_reason else None,
                    existing["id"],
                ),
            )
            return {"ok": True, "action": "updated", "symbol": sym, "status": new_status}

        if not entry_thesis.strip():
            return {"ok": False, "error": "entry_thesis is required when creating a new thesis"}
        self.db.execute(
            "INSERT INTO position_theses "
            "(symbol, product, side, entry_thesis, invalidation_trigger, catalyst_notes, "
            "confidence, max_hold_days, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)",
            (
                sym, product.upper(), side.upper(),
                entry_thesis.strip()[:1000], invalidation_trigger.strip()[:500],
                catalyst_notes.strip()[:500], float(confidence or 0),
                int(max_hold_days or 15), now_str, now_str,
            ),
        )
        return {"ok": True, "action": "created", "symbol": sym, "status": "ACTIVE"}

    def get_trade_history(self, symbol: str = "", days: int = 10) -> dict:
        """Query recent paper trades (optionally filtered by symbol)."""
        cutoff = (date.today() - timedelta(days=max(1, min(int(days or 10), 90)))).isoformat()
        sql = (
            "SELECT id, timestamp, symbol, exchange, transaction_type, quantity, price, "
            "fill_price, product, order_type, stop_loss, target, confidence, status, pnl, reasoning "
            "FROM trades WHERE mode = 'PAPER' AND DATE(timestamp) >= ?"
        )
        params: list[Any] = [cutoff]
        if symbol:
            sql += " AND symbol = ?"
            params.append(symbol.upper().strip())
        sql += " ORDER BY timestamp DESC LIMIT 100"
        rows = self.db.fetchall(sql, tuple(params))
        return {"count": len(rows), "trades": [dict(r) for r in rows]}

    def get_research_cache(self, symbols: list[str]) -> dict:
        """Return fresh cached research for `symbols` and list which symbols are stale/missing."""
        clean = [s.upper().strip() for s in (symbols or []) if s and s.strip()]
        if not clean:
            return {"cached": {}, "missing_or_stale": []}
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        placeholders = ",".join("?" * len(clean))
        rows = self.db.fetchall(
            f"SELECT symbol, fetched_at, expires_at, sentiment, confidence_modifier, payload_json "
            f"FROM research_cache WHERE symbol IN ({placeholders}) AND expires_at >= ?",
            (*clean, now_str),
        )
        cached: dict[str, dict] = {}
        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
            except Exception:
                payload = {}
            cached[r["symbol"]] = {
                "fetched_at": r["fetched_at"],
                "expires_at": r["expires_at"],
                "sentiment": r["sentiment"],
                "confidence_modifier": r["confidence_modifier"],
                **payload,
            }
        missing = [s for s in clean if s not in cached]
        return {"cached": cached, "missing_or_stale": missing}

    def save_research_note(
        self,
        symbol: str,
        recent_news: str,
        sector_context: str = "",
        peer_comparison: str = "",
        red_flags: Optional[list[str]] = None,
        catalysts: Optional[list[str]] = None,
        research_sentiment: str = "NEUTRAL",
        confidence_modifier: float = 0.0,
        upcoming_events: Optional[list[dict]] = None,
        ttl_hours: float = 3.0,
    ) -> dict:
        """
        Save structured per-stock web research into `research_cache` (3h default TTL)
        and upsert any structured binary events into `upcoming_events`.
        """
        sym = (symbol or "").upper().strip()
        if not sym:
            return {"ok": False, "error": "symbol is required"}
        sentiment = (research_sentiment or "NEUTRAL").upper().strip()
        if sentiment not in ("BULLISH", "BEARISH", "NEUTRAL"):
            sentiment = "NEUTRAL"
        mod = max(-0.2, min(0.2, float(confidence_modifier or 0.0)))

        now = datetime.now()
        expires = now + timedelta(hours=max(0.5, min(float(ttl_hours or 3.0), 12.0)))
        payload = {
            "symbol": sym,
            "recent_news": recent_news[:1200],
            "sector_context": sector_context[:600],
            "peer_comparison": peer_comparison[:600],
            "red_flags": [str(x)[:200] for x in (red_flags or [])][:10],
            "catalysts": [str(x)[:200] for x in (catalysts or [])][:10],
            "research_sentiment": sentiment,
            "confidence_modifier": mod,
        }
        self.db.execute(
            "INSERT OR REPLACE INTO research_cache "
            "(symbol, fetched_at, expires_at, sentiment, confidence_modifier, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                sym,
                now.strftime("%Y-%m-%d %H:%M:%S"),
                expires.strftime("%Y-%m-%d %H:%M:%S"),
                sentiment,
                mod,
                json.dumps(payload),
            ),
        )

        events_saved = 0
        for ev in (upcoming_events or []):
            if isinstance(ev, dict) and ev.get("event_date"):
                ev_sym = (ev.get("symbol") or sym).upper().strip()
                ev_type = (ev.get("event_type") or "EARNINGS").upper().strip()
                ev_date = str(ev["event_date"])[:10]
                details = str(ev.get("details", ""))[:300]
                self.db.execute(
                    "INSERT OR REPLACE INTO upcoming_events "
                    "(symbol, event_type, event_date, details, source, updated_at) "
                    "VALUES (?, ?, ?, ?, 'stock_researcher', ?)",
                    (ev_sym, ev_type, ev_date, details, now.strftime("%Y-%m-%d %H:%M:%S")),
                )
                events_saved += 1

        return {"ok": True, "symbol": sym, "expires_at": expires.strftime("%Y-%m-%d %H:%M:%S"), "events_saved": events_saved}

    def save_premarket_brief(
        self,
        global_cues: dict,
        fii_dii_summary: str,
        brief_summary: str,
        earnings_calendar: Optional[list[str]] = None,
        macro_events: Optional[list[str]] = None,
        sector_themes: Optional[list[str]] = None,
        risk_flags: Optional[list[str]] = None,
        structured_events: Optional[list[dict]] = None,
    ) -> dict:
        """Persist today's pre-market brief JSON and upsert structured binary events into SQLite."""
        today_str = date.today().isoformat()
        out_dir = os.path.join(self._outputs_dir, today_str)
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, "premarket_brief.json")

        brief = {
            "date": today_str,
            "global_cues": global_cues or {},
            "fii_dii_summary": fii_dii_summary or "",
            "earnings_calendar": earnings_calendar or [],
            "macro_events": macro_events or [],
            "sector_themes": sector_themes or [],
            "risk_flags": risk_flags or [],
            "brief_summary": brief_summary or "",
        }
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(brief, f, indent=2)

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        events_saved = 0
        for ev in (structured_events or []):
            if isinstance(ev, dict) and ev.get("symbol") and ev.get("event_date"):
                self.db.execute(
                    "INSERT OR REPLACE INTO upcoming_events "
                    "(symbol, event_type, event_date, details, source, updated_at) "
                    "VALUES (?, ?, ?, ?, 'premarket_analyst', ?)",
                    (
                        str(ev["symbol"]).upper().strip(),
                        str(ev.get("event_type", "EARNINGS")).upper().strip(),
                        str(ev["event_date"])[:10],
                        str(ev.get("details", ""))[:300],
                        now_str,
                    ),
                )
                events_saved += 1

        return {"ok": True, "path": out_path, "events_saved": events_saved}

    def get_playbook(self) -> dict:
        """Return active bounded strategy rules, risk overrides, and effective guardrail limits."""
        playbook = self.playbook_manager.load_playbook(prune_expired=True)
        risk_cfg = self.playbook_manager.load_risk_config()
        limits = self.guardrails.get_effective_limits() if self.guardrails else {}
        return {
            "active_rules": playbook.get("rules", []),
            "max_rules": self.playbook_manager.max_rules,
            "risk_overrides": risk_cfg.get("overrides", {}),
            "overrides_expires_at": risk_cfg.get("expires_at"),
            "effective_limits": limits.get("effective", {}),
        }

    # ─── 3. PRE-FLIGHT SIMULATION & GUARDRAIL-GATED EXECUTION ───

    def simulate_order(
        self,
        action: str,
        symbol: str,
        product: str = "CNC",
        order_type: str = "LIMIT",
        quantity: int = 0,
        price: float = 0.0,
        stop_loss: Optional[float] = None,
        target: Optional[float] = None,
        confidence: float = 0.0,
        exchange: str = "NSE",
        max_hold_days: int = 20,
        override_cooldown_catalyst: str = "",
    ) -> dict:
        """Dry-run an order through GuardrailEngine with fresh live LTP before committing."""
        if not self.guardrails:
            return {"is_valid": False, "errors": ["GuardrailEngine unavailable"]}

        sym = (symbol or "").upper().strip()
        exch = (exchange or "NSE").upper().strip()
        self._refresh_single_ltp(sym, exch)

        act = (action or "").upper().strip()
        prod = (product or "CNC").upper().strip()
        tx = self._resolve_tx_type(act, sym, prod)
        order = {
            "action": act,
            "transaction_type": tx,
            "symbol": sym,
            "exchange": exch,
            "product": prod,
            "order_type": (order_type or "LIMIT").upper().strip(),
            "quantity": int(quantity or 0),
            "price": float(price or 0),
            "stop_loss": float(stop_loss) if stop_loss else None,
            "target": float(target) if target else None,
            "confidence": float(confidence or 0),
            "max_hold_days": int(max_hold_days or 20),
            "override_cooldown_catalyst": override_cooldown_catalyst,
        }
        return self.guardrails.dry_run_order(order)

    def _resolve_tx_type(self, act: str, symbol: str, product: str) -> str:
        """Resolve BUY/SELL/EXIT into broker transaction_type (EXIT on MIS short -> BUY)."""
        if act in ("BUY", "SELL"):
            return act
        if act == "EXIT":
            if self.portfolio_state and (product == "MIS" or (self.portfolio_state.get_holdings_qty(symbol) or 0) <= 0):
                for p in (self.portfolio_state.get_positions() or []):
                    if (p.get("symbol") or "").upper() == symbol.upper():
                        if str(p.get("side", "")).upper() == "SELL":
                            return "BUY"
                        break
            return "SELL"
        return act

    def place_order(
        self,
        action: str,
        symbol: str,
        quantity: int,
        product: str = "CNC",
        order_type: str = "LIMIT",
        price: float = 0.0,
        stop_loss: Optional[float] = None,
        target: Optional[float] = None,
        confidence: float = 0.0,
        timeframe: str = "SWING",
        max_hold_days: int = 20,
        thesis: str = "",
        invalidation_trigger: str = "",
        reasoning: str = "",
        exchange: str = "NSE",
        override_cooldown_catalyst: str = "",
    ) -> dict:
        """
        Validate an order through GuardrailEngine and execute via ExecutionEngine.
        Automatically records/closes the position's structured thesis on fill.
        """
        if not self.guardrails or not self.execution_engine:
            return {"executed": False, "errors": ["Execution stack unavailable"]}

        sym = (symbol or "").upper().strip()
        exch = (exchange or "NSE").upper().strip()
        act = (action or "").upper().strip()
        if act not in ("BUY", "SELL", "EXIT"):
            return {"executed": False, "errors": [f"place_order only accepts BUY/SELL/EXIT, got {act}"]}

        # Sanity check: ensure reasoning doesn't contradict action (MCX defense-in-depth)
        low_reason = (reasoning or "").lower()
        for phrase in ("deferring this", "not entering", "estimated entry pending verification", "without confirmed cmp"):
            if phrase in low_reason and act == "BUY":
                return {
                    "executed": False,
                    "errors": [f"BLOCKED: Reasoning contradicts BUY action (contains '{phrase}')"],
                }

        self._refresh_single_ltp(sym, exch)
        prod = (product or "CNC").upper().strip()
        tx = self._resolve_tx_type(act, sym, prod)
        was_closing = self.guardrails._is_closing_order(sym, prod, tx, act)
        order = {
            "action": act,
            "transaction_type": tx,
            "symbol": sym,
            "exchange": exch,
            "product": prod,
            "order_type": (order_type or "LIMIT").upper().strip(),
            "quantity": int(quantity or 0),
            "price": float(price or 0),
            "stop_loss": float(stop_loss) if stop_loss else None,
            "target": float(target) if target else None,
            "confidence": float(confidence or 0),
            "timeframe": (timeframe or "SWING").upper().strip(),
            "max_hold_days": int(max_hold_days or 20),
            "reasoning": (reasoning or thesis or "")[:500],
            "override_cooldown_catalyst": override_cooldown_catalyst,
        }

        validation = self.guardrails.validate_order(order)
        gr_logger = GRLogger(self.db, self.guardrail_csv_logger)
        gr_logger.log_validation(order, validation)

        if not validation.is_valid:
            if self.trade_csv_logger:
                self.trade_csv_logger.log_trade({
                    **order,
                    "status": "REJECTED",
                    "guardrail_result": "FAILED",
                    "guardrail_errors": "; ".join(validation.errors),
                    "mode": "PAPER",
                })
            return {
                "executed": False,
                "status": "BLOCKED",
                "errors": validation.errors,
                "warnings": validation.warnings,
            }

        exec_result = self.execution_engine.execute_order(validation.order, self.session_id)

        # Auto-maintain structured thesis journal (only create on opening entries, never clobber on cover/exit)
        status = exec_result.get("status", "")
        if not was_closing and tx == "BUY" and status in ("COMPLETE", "OPEN"):
            self.update_thesis(
                symbol=sym,
                entry_thesis=thesis or reasoning or f"BUY {sym} @ {exec_result.get('fill_price') or price}",
                invalidation_trigger=invalidation_trigger or f"SL {validation.order.get('stop_loss')} or thesis break",
                product=order["product"],
                side="BUY",
                confidence=order["confidence"],
                max_hold_days=order["max_hold_days"],
            )
        elif not was_closing and tx == "SELL" and order["product"] == "MIS" and status == "COMPLETE":
            self.update_thesis(
                symbol=sym,
                entry_thesis=thesis or reasoning or f"SHORT {sym}",
                invalidation_trigger=invalidation_trigger or f"SL {validation.order.get('stop_loss')}",
                product="MIS",
                side="SELL",
                confidence=order["confidence"],
            )

        return {
            "executed": status in ("COMPLETE", "OPEN", "TRIGGER PENDING"),
            "status": status,
            "order_id": exec_result.get("order_id"),
            "fill_price": exec_result.get("fill_price"),
            "message": exec_result.get("message"),
            "warnings": validation.warnings,
        }

    def modify_position(
        self,
        symbol: str,
        new_stop_loss: Optional[float] = None,
        new_target: Optional[float] = None,
        reasoning: str = "",
        exchange: str = "NSE",
    ) -> dict:
        """Validate and execute an SL/target modification on an existing CNC or MIS position."""
        if not self.guardrails or not self.execution_engine:
            return {"executed": False, "errors": ["Execution stack unavailable"]}

        sym = (symbol or "").upper().strip()
        exch = (exchange or "NSE").upper().strip()
        self._refresh_single_ltp(sym, exch)

        order = {
            "action": "MODIFY",
            "symbol": sym,
            "exchange": exch,
            "new_stop_loss": float(new_stop_loss) if new_stop_loss is not None else None,
            "new_target": float(new_target) if new_target is not None else None,
            "reasoning": (reasoning or "")[:300],
        }
        validation = self.guardrails.validate_order(order)
        GRLogger(self.db, self.guardrail_csv_logger).log_validation(order, validation)

        if not validation.is_valid:
            return {
                "executed": False,
                "status": "BLOCKED",
                "errors": validation.errors,
                "warnings": validation.warnings,
            }

        res = self.execution_engine.execute_order(validation.order, self.session_id)
        return {
            "executed": res.get("status") == "MODIFIED",
            "status": res.get("status"),
            "message": res.get("message"),
            "warnings": validation.warnings,
        }

    def cancel_order(self, order_id: str, reason: str = "") -> dict:
        """Cancel an OPEN working order and release its reserved cash."""
        if not self.paper_broker:
            return {"executed": False, "error": "PaperBroker unavailable"}
        res = self.paper_broker.cancel_order(order_id.strip(), reason=reason[:120])
        return {"executed": res.get("status") == "CANCELLED", **res}

    # ─── 4. STRATEGY ANALYTICS, COUNTERFACTUALS & AUTONOMOUS PLAYBOOK ───

    def get_session_analytics(self, days: int = 5) -> dict:
        """Rolling performance, conviction-vs-sizing calibration, guardrail blocks, and agent stats."""
        days = max(1, min(int(days or 5), 60))
        cutoff = (date.today() - timedelta(days=days)).isoformat()

        perf = self.performance.get_rolling_performance(days=days) if self.performance else {}
        summaries = [
            dict(r) for r in self.db.fetchall(
                "SELECT * FROM daily_summaries WHERE mode = 'PAPER' AND date >= ? ORDER BY date DESC",
                (cutoff,),
            )
        ]

        # Conviction vs sizing calibration on recent BUYs
        buys = self.db.fetchall(
            "SELECT symbol, fill_price, price, quantity, confidence, stop_loss, target, timestamp "
            "FROM trades WHERE mode = 'PAPER' AND transaction_type = 'BUY' "
            "AND status = 'COMPLETE' AND DATE(timestamp) >= ? ORDER BY timestamp DESC",
            (cutoff,),
        )
        start_cap = float(self.config.get("experiment", {}).get("starting_capital", 1000000))
        sizing_audit = []
        for b in buys:
            px = float(b["fill_price"] or b["price"] or 0)
            size_pct = round((px * b["quantity"]) / start_cap * 100, 2) if start_cap > 0 else 0.0
            sl = float(b["stop_loss"] or 0)
            sl_pct = round((px - sl) / px * 100, 2) if (px > 0 and sl > 0) else 0.0
            sizing_audit.append({
                "symbol": b["symbol"],
                "timestamp": b["timestamp"],
                "confidence": b["confidence"],
                "size_pct": size_pct,
                "sl_pct": sl_pct,
                "risk_budget_pct": round(size_pct * sl_pct / 100, 3),
            })

        # Guardrail block summary
        gr_rows = self.db.fetchall(
            "SELECT is_valid, errors_json FROM guardrail_log WHERE DATE(timestamp) >= ?",
            (cutoff,),
        )
        total_gr = len(gr_rows)
        blocked_gr = sum(1 for r in gr_rows if not r["is_valid"])
        block_reasons: dict[str, int] = {}
        for r in gr_rows:
            if not r["is_valid"]:
                try:
                    errs = json.loads(r["errors_json"] or "[]")
                except Exception:
                    errs = []
                for e in errs:
                    key = str(e)[:80]
                    block_reasons[key] = block_reasons.get(key, 0) + 1

        # Deployment stats from portfolio_snapshots
        snaps = self.db.fetchall(
            "SELECT total_value, deployed FROM portfolio_snapshots "
            "WHERE mode = 'PAPER' AND DATE(timestamp) >= ? AND total_value > 0",
            (cutoff,),
        )
        dep_pcts = [s["deployed"] / s["total_value"] * 100 for s in snaps]

        return {
            "window_days": days,
            "rolling_performance": perf,
            "daily_summaries": summaries,
            "deployment": {
                "samples": len(dep_pcts),
                "avg_pct": round(sum(dep_pcts) / len(dep_pcts), 1) if dep_pcts else 0.0,
                "min_pct": round(min(dep_pcts), 1) if dep_pcts else 0.0,
                "max_pct": round(max(dep_pcts), 1) if dep_pcts else 0.0,
            },
            "conviction_sizing_audit": sizing_audit[:30],
            "guardrails": {
                "total_checks": total_gr,
                "blocked": blocked_gr,
                "top_block_reasons": sorted(block_reasons.items(), key=lambda kv: kv[1], reverse=True)[:10],
            },
        }

    def get_counterfactuals(self, days: int = 5) -> dict:
        """
        Compare recent exits AND researched-but-not-bought BULLISH candidates against
        current prices so the EOD Strategy Reviewer measures both exit quality and
        opportunity cost.
        """
        days = max(1, min(int(days or 5), 30))
        cutoff = (date.today() - timedelta(days=days)).isoformat()

        # 1. Exited trades vs current price
        exits = self.db.fetchall(
            "SELECT symbol, exchange, fill_price, price, pnl, reasoning, timestamp "
            "FROM trades WHERE mode = 'PAPER' AND transaction_type = 'SELL' "
            "AND status = 'COMPLETE' AND DATE(timestamp) >= ? ORDER BY timestamp DESC LIMIT 30",
            (cutoff,),
        )
        exit_cf = []
        for ex in exits:
            sym = ex["symbol"]
            exit_px = float(ex["fill_price"] or ex["price"] or 0)
            now_px = self._lookup_current_price(sym, ex["exchange"] or "NSE")
            post_pct = round((now_px - exit_px) / exit_px * 100, 2) if (exit_px > 0 and now_px > 0) else None
            exit_cf.append({
                "symbol": sym,
                "exit_timestamp": ex["timestamp"],
                "exit_price": exit_px,
                "current_price": now_px,
                "post_exit_move_pct": post_pct,
                "realized_pnl": ex["pnl"],
                "reasoning": (ex["reasoning"] or "")[:160],
            })

        # 2. Researched BULLISH names that were NOT bought
        researched = self.db.fetchall(
            "SELECT symbol, fetched_at, sentiment, confidence_modifier FROM research_cache "
            "WHERE DATE(fetched_at) >= ? AND sentiment = 'BULLISH' ORDER BY confidence_modifier DESC LIMIT 25",
            (cutoff,),
        )
        bought_rows = self.db.fetchall(
            "SELECT DISTINCT symbol FROM trades WHERE mode = 'PAPER' AND transaction_type = 'BUY' "
            "AND status = 'COMPLETE' AND DATE(timestamp) >= ?",
            (cutoff,),
        )
        bought_syms = {r["symbol"] for r in bought_rows}

        declined_cf = []
        for r in researched:
            sym = r["symbol"]
            if sym in bought_syms:
                continue
            now_px = self._lookup_current_price(sym, "NSE")
            pack = self.warehouse.get_stock_data(sym) if self.warehouse else None
            declined_cf.append({
                "symbol": sym,
                "researched_at": r["fetched_at"],
                "confidence_modifier": r["confidence_modifier"],
                "current_price": now_px,
                "day_change_pct": pack.change_pct if pack else None,
            })

        return {
            "window_days": days,
            "exits_post_move": exit_cf,
            "declined_bullish_candidates": declined_cf,
        }

    def update_playbook(
        self,
        op: str,
        rule_id: str,
        rule_text: str = "",
        evidence: str = "",
        review_after_days: int = 10,
        retire_reason: str = "",
    ) -> dict:
        """Schema-validated CRUD on config/playbook.yaml (hard cap: 12 active rules)."""
        return self.playbook_manager.mutate_playbook(
            op=op,
            rule_id=rule_id,
            rule_text=rule_text,
            evidence=evidence,
            review_after_days=review_after_days,
            retire_reason=retire_reason,
        )

    def update_risk_overrides(
        self,
        overrides: dict,
        reason: str,
        agent_name: str = "strategy_reviewer",
        expires_after_days: int = 3,
    ) -> dict:
        """Schema-validated writer for src/agents/risk_config.yaml with auto-expiry."""
        res = self.playbook_manager.update_risk_overrides(
            overrides=overrides,
            reason=reason,
            agent_name=agent_name,
            expires_after_days=expires_after_days,
        )
        if res.get("ok") and self.guardrails:
            # Force immediate reload on GuardrailEngine
            self.guardrails._override_mtime = 0.0
            self.guardrails._apply_agent_overrides()
        return res

    # ─── INTERNAL HELPERS ───

    def _refresh_single_ltp(self, symbol: str, exchange: str = "NSE") -> float:
        if not symbol or not self.data_client:
            return 0.0
        try:
            key = f"{exchange}:{symbol}"
            q = self.data_client.get_ltp([key])
            if isinstance(q, dict) and key in q:
                if self.portfolio_state is not None:
                    if not hasattr(self.portfolio_state, "_last_quotes"):
                        self.portfolio_state._last_quotes = {}
                    self.portfolio_state._last_quotes[key] = q[key]
                return float(q[key].get("last_price", 0) or 0)
        except Exception:
            pass
        return 0.0

    def _lookup_current_price(self, symbol: str, exchange: str = "NSE") -> float:
        if self.warehouse:
            pack = self.warehouse.get_stock_data(symbol)
            if pack and pack.ltp > 0:
                return round(float(pack.ltp), 2)
        return round(self._refresh_single_ltp(symbol, exchange), 2)

    def _query_upcoming_events(self, symbol: str = "", days_ahead: int = 3) -> list[dict]:
        today = date.today()
        end = today + timedelta(days=max(0, int(days_ahead)))
        sql = "SELECT symbol, event_type, event_date, details, source FROM upcoming_events WHERE event_date >= ? AND event_date <= ?"
        params: list[Any] = [today.isoformat(), end.isoformat()]
        if symbol:
            sql += " AND symbol = ?"
            params.append(symbol.upper().strip())
        sql += " ORDER BY event_date ASC LIMIT 50"
        try:
            return [dict(r) for r in self.db.fetchall(sql, tuple(params))]
        except Exception:
            return []

    def _load_today_premarket_brief(self) -> Optional[dict]:
        path = os.path.join(self._outputs_dir, date.today().isoformat(), "premarket_brief.json")
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return None
        return None

    def _load_nifty500_table(self) -> list[dict]:
        if self._nifty500_table is not None:
            return self._nifty500_table
        rows: list[dict] = []
        csv_path = os.path.join(self.project_root, "config", "nifty500.csv")
        if os.path.exists(csv_path):
            try:
                with open(csv_path, encoding="utf-8") as f:
                    for r in csv.DictReader(f):
                        sym = (r.get("Symbol") or "").strip().upper()
                        name = (r.get("Company Name") or "").strip()
                        ind = (r.get("Industry") or "").strip()
                        if sym:
                            rows.append({"symbol": sym, "company_name": name, "industry": ind})
            except Exception as e:
                logger.warning(f"Failed loading nifty500.csv: {e}")

        seen = {r["symbol"] for r in rows}
        for etf in self.config.get("etfs", {}).get("approved", []):
            etf_u = str(etf).upper().strip()
            if etf_u and etf_u not in seen:
                rows.append({"symbol": etf_u, "company_name": f"{etf_u} ETF", "industry": "ETF"})
                seen.add(etf_u)

        self._nifty500_table = rows
        return rows


def build_mcp_server(toolbox: TradingToolbox) -> MCPServer:
    """Register all TradingToolbox methods on an MCPServer instance."""
    mcp = MCPServer(
        name="trading-mcp",
        instructions=(
            "Mode-blind Indian equity (NSE/BSE) trading & analytics MCP server. "
            "Always verify live LTP via get_stock_pack and pre-validate via simulate_order "
            "before calling place_order."
        ),
    )

    @mcp.tool()
    def get_market_overview() -> str:
        """Get live NSE/BSE indices, India VIX, market breadth, sector heatmap, ETFs, macro snapshot, and pre-market brief."""
        return json.dumps(toolbox.get_market_overview(), default=str)

    @mcp.tool()
    def scan_universe(
        sort_by: str = "top_gainers",
        sector: str = "",
        min_volume_ratio: float = 0.0,
        min_price: float = 0.0,
        limit: int = 20,
    ) -> str:
        """Screen the ~510-stock NSE/BSE universe. sort_by: top_gainers|top_losers|volume_surges|near_52w_high|near_52w_low|gap_up|gap_down|sector_leaders."""
        return json.dumps(
            toolbox.scan_universe(sort_by, sector, min_volume_ratio, min_price, limit),
            default=str,
        )

    @mcp.tool()
    def get_stock_pack(symbol: str, exchange: str = "NSE", include_intraday: bool = True) -> str:
        """Get canonical live LTP + timestamp, daily/5m intraday candles, indicators, levels, patterns, cached research, upcoming events, active thesis, and recent trades for a symbol."""
        return json.dumps(toolbox.get_stock_pack(symbol, exchange, include_intraday), default=str)

    @mcp.tool()
    def resolve_symbol(query: str, limit: int = 5) -> str:
        """Resolve a company name or approximate ticker to canonical NSE Nifty 500 / ETF ticker symbols."""
        return json.dumps(toolbox.resolve_symbol(query, limit), default=str)

    @mcp.tool()
    def get_news_headlines(symbol: str = "", limit: int = 25) -> str:
        """Fetch India-relevant RSS/Google News headlines (market-wide if symbol is empty, else stock-specific)."""
        return json.dumps(toolbox.get_news_headlines(symbol, limit), default=str)

    @mcp.tool()
    def get_portfolio_state() -> str:
        """Get current portfolio cash, reserved cash, deployment %, P&L, sector weights, CNC holdings (with days_held, SL, target, LTP), MIS positions, working orders, and active guardrail limits."""
        return json.dumps(toolbox.get_portfolio_state(), default=str)

    @mcp.tool()
    def get_thesis_journal(symbol: str = "", active_only: bool = True) -> str:
        """Read structured position theses (entry thesis, invalidation trigger, catalysts) for held or historical positions."""
        return json.dumps(toolbox.get_thesis_journal(symbol, active_only), default=str)

    @mcp.tool()
    def update_thesis(
        symbol: str,
        entry_thesis: str = "",
        invalidation_trigger: str = "",
        catalyst_notes: str = "",
        status: str = "ACTIVE",
        close_reason: str = "",
    ) -> str:
        """Update the structured thesis record for an open position."""
        return json.dumps(
            toolbox.update_thesis(
                symbol=symbol,
                entry_thesis=entry_thesis,
                invalidation_trigger=invalidation_trigger,
                catalyst_notes=catalyst_notes,
                status=status,
                close_reason=close_reason,
            ),
            default=str,
        )

    @mcp.tool()
    def get_trade_history(symbol: str = "", days: int = 10) -> str:
        """Query recent executed trades and realized P&L (optionally filtered by symbol)."""
        return json.dumps(toolbox.get_trade_history(symbol, days), default=str)

    @mcp.tool()
    def get_research_cache(symbols: list[str]) -> str:
        """Check which symbols already have fresh intraday research (<3h old) and which are missing/stale."""
        return json.dumps(toolbox.get_research_cache(symbols), default=str)

    @mcp.tool()
    def save_research_note(
        symbol: str,
        recent_news: str,
        sector_context: str = "",
        peer_comparison: str = "",
        red_flags: list[str] | None = None,
        catalysts: list[str] | None = None,
        research_sentiment: str = "NEUTRAL",
        confidence_modifier: float = 0.0,
        upcoming_events: list[dict] | None = None,
    ) -> str:
        """Save structured web research for a stock into the 3h research cache and record any upcoming binary events (earnings, concall, ex-date)."""
        return json.dumps(
            toolbox.save_research_note(
                symbol=symbol,
                recent_news=recent_news,
                sector_context=sector_context,
                peer_comparison=peer_comparison,
                red_flags=red_flags,
                catalysts=catalysts,
                research_sentiment=research_sentiment,
                confidence_modifier=confidence_modifier,
                upcoming_events=upcoming_events,
            ),
            default=str,
        )

    @mcp.tool()
    def save_premarket_brief(
        global_cues: dict,
        fii_dii_summary: str,
        brief_summary: str,
        earnings_calendar: list[str] | None = None,
        macro_events: list[str] | None = None,
        sector_themes: list[str] | None = None,
        risk_flags: list[str] | None = None,
        structured_events: list[dict] | None = None,
    ) -> str:
        """Save today's pre-market macro brief JSON and upsert verified earnings/board-meet/ex-date rows into upcoming_events."""
        return json.dumps(
            toolbox.save_premarket_brief(
                global_cues=global_cues,
                fii_dii_summary=fii_dii_summary,
                brief_summary=brief_summary,
                earnings_calendar=earnings_calendar,
                macro_events=macro_events,
                sector_themes=sector_themes,
                risk_flags=risk_flags,
                structured_events=structured_events,
            ),
            default=str,
        )

    @mcp.tool()
    def get_playbook() -> str:
        """Get active bounded strategy rules (config/playbook.yaml), risk overrides, and effective guardrail limits."""
        return json.dumps(toolbox.get_playbook(), default=str)

    @mcp.tool()
    def simulate_order(
        action: str,
        symbol: str,
        product: str = "CNC",
        order_type: str = "LIMIT",
        quantity: int = 0,
        price: float = 0.0,
        stop_loss: float | None = None,
        target: float | None = None,
        confidence: float = 0.0,
        exchange: str = "NSE",
        max_hold_days: int = 20,
        override_cooldown_catalyst: str = "",
    ) -> str:
        """Pre-flight dry-run of an order against deterministic guardrails. Returns pass/fail, errors, margin_required (5x MIS leverage), R:R, risk budget %, max safe qty, and sector/CNC exposure after order."""
        return json.dumps(
            toolbox.simulate_order(
                action=action, symbol=symbol, product=product, order_type=order_type,
                quantity=quantity, price=price, stop_loss=stop_loss, target=target,
                confidence=confidence, exchange=exchange, max_hold_days=max_hold_days,
                override_cooldown_catalyst=override_cooldown_catalyst,
            ),
            default=str,
        )

    @mcp.tool()
    def place_order(
        action: str,
        symbol: str,
        quantity: int,
        product: str = "CNC",
        order_type: str = "LIMIT",
        price: float = 0.0,
        stop_loss: float | None = None,
        target: float | None = None,
        confidence: float = 0.0,
        timeframe: str = "SWING",
        max_hold_days: int = 20,
        thesis: str = "",
        invalidation_trigger: str = "",
        reasoning: str = "",
        exchange: str = "NSE",
        override_cooldown_catalyst: str = "",
    ) -> str:
        """Place a guardrail-validated BUY, SELL, or EXIT order and automatically maintain the position thesis journal."""
        return json.dumps(
            toolbox.place_order(
                action=action, symbol=symbol, quantity=quantity, product=product,
                order_type=order_type, price=price, stop_loss=stop_loss, target=target,
                confidence=confidence, timeframe=timeframe, max_hold_days=max_hold_days,
                thesis=thesis, invalidation_trigger=invalidation_trigger,
                reasoning=reasoning, exchange=exchange,
                override_cooldown_catalyst=override_cooldown_catalyst,
            ),
            default=str,
        )

    @mcp.tool()
    def modify_position(
        symbol: str,
        new_stop_loss: float | None = None,
        new_target: float | None = None,
        reasoning: str = "",
        exchange: str = "NSE",
    ) -> str:
        """Tighten stop-loss and/or adjust target on an existing CNC holding or MIS position."""
        return json.dumps(
            toolbox.modify_position(symbol, new_stop_loss, new_target, reasoning, exchange),
            default=str,
        )

    @mcp.tool()
    def cancel_order(order_id: str, reason: str = "") -> str:
        """Cancel an OPEN working order and release reserved cash."""
        return json.dumps(toolbox.cancel_order(order_id, reason), default=str)

    @mcp.tool()
    def get_session_analytics(days: int = 5) -> str:
        """Get rolling win rate, profit factor, conviction-vs-sizing audit, deployment stats, and guardrail block breakdown."""
        return json.dumps(toolbox.get_session_analytics(days), default=str)

    @mcp.tool()
    def get_counterfactuals(days: int = 5) -> str:
        """Compare recent exits and researched-but-declined BULLISH candidates against current prices."""
        return json.dumps(toolbox.get_counterfactuals(days), default=str)

    @mcp.tool()
    def update_playbook(
        op: str,
        rule_id: str,
        rule_text: str = "",
        evidence: str = "",
        review_after_days: int = 10,
        retire_reason: str = "",
    ) -> str:
        """Add, update, or retire a rule in config/playbook.yaml (hard cap 12 active rules, max 280 chars each)."""
        return json.dumps(
            toolbox.update_playbook(op, rule_id, rule_text, evidence, review_after_days, retire_reason),
            default=str,
        )

    @mcp.tool()
    def update_risk_overrides(
        overrides: dict,
        reason: str,
        agent_name: str = "strategy_reviewer",
        expires_after_days: int = 3,
    ) -> str:
        """Update time-bounded guardrail overrides in src/agents/risk_config.yaml. Pass overrides={} to revert all to base."""
        return json.dumps(
            toolbox.update_risk_overrides(overrides, reason, agent_name, expires_after_days),
            default=str,
        )

    return mcp


class _BearerAuthASGI:
    """Minimal ASGI middleware enforcing per-boot Bearer auth on /mcp while allowing /health."""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path == "/health":
                resp = JSONResponse({"status": "ok"})
                await resp(scope, receive, send)
                return
            if self.token:
                headers = {k.lower(): v for k, v in scope.get("headers", [])}
                auth = headers.get(b"authorization", b"").decode("utf-8", errors="ignore")
                if auth != f"Bearer {self.token}":
                    resp = JSONResponse({"error": "Unauthorized"}, status_code=401)
                    await resp(scope, receive, send)
                    return
        await self.app(scope, receive, send)


class TradingMCPServer:
    """
    Hosts `trading-mcp` over localhost Streamable HTTP in a background daemon thread
    and writes `<workspace>/.agents/mcp_config.json` for Antigravity CLI discovery.
    """

    def __init__(
        self,
        toolbox: TradingToolbox,
        host: str = "127.0.0.1",
        port: int = 8765,
        auth_token: Optional[str] = None,
    ):
        self.toolbox = toolbox
        self.host = host
        self.port = int(port)
        self.auth_token = auth_token if auth_token is not None else secrets.token_urlsafe(24)
        self.mcp = build_mcp_server(toolbox)
        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/mcp"

    @property
    def health_url(self) -> str:
        return f"http://{self.host}:{self.port}/health"

    def start(self, wait_ready_seconds: float = 5.0) -> None:
        """Start uvicorn in a background daemon thread and wait until /health responds."""
        if self._thread and self._thread.is_alive():
            return

        starlette_app = self.mcp.streamable_http_app(
            streamable_http_path="/mcp",
            json_response=True,
            stateless_http=True,
            host=self.host,
        )
        wrapped_app = _BearerAuthASGI(starlette_app, self.auth_token)

        uv_config = uvicorn.Config(
            wrapped_app,
            host=self.host,
            port=self.port,
            log_level="warning",
            access_log=False,
        )
        self._server = uvicorn.Server(uv_config)
        # Disable uvicorn signal handlers since main.py owns SIGINT/SIGTERM
        self._server.install_signal_handlers = lambda: None

        def _run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(self._server.serve())
            except Exception as e:
                logger.error(f"TradingMCPServer exited with error: {e}")
            finally:
                loop.close()

        self._thread = threading.Thread(target=_run, name="trading-mcp-http", daemon=True)
        self._thread.start()

        # Poll /health briefly until socket is ready
        import urllib.request
        deadline = time.time() + wait_ready_seconds
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(self.health_url, timeout=0.5) as r:
                    if r.status == 200:
                        logger.info(f"TradingMCPServer listening at {self.url}")
                        return
            except Exception:
                time.sleep(0.1)
        logger.warning(f"TradingMCPServer started thread but /health did not answer within {wait_ready_seconds}s")

    def stop(self) -> None:
        """Gracefully shut down the HTTP server thread."""
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        logger.info("TradingMCPServer stopped")

    def write_mcp_config(self, workspace_dir: str) -> str:
        """
        Write MCP discovery configs for BOTH Antigravity CLI (`.agents/mcp_config.json`)
        and Claude Code CLI (`.claude/mcp_config.json`) with the localhost URL and
        per-boot Bearer header.
        """
        # 1. Antigravity CLI (.agents/mcp_config.json)
        agents_dir = os.path.join(workspace_dir, ".agents")
        os.makedirs(agents_dir, exist_ok=True)
        cfg_path = os.path.join(agents_dir, "mcp_config.json")

        tools_cfg = {name: {"eager": True} for name in sorted(EAGER_TOOLS)}
        entry: dict[str, Any] = {
            "serverUrl": self.url,
            "timeoutSeconds": 120,
            "tools": tools_cfg,
        }
        if self.auth_token:
            entry["headers"] = {"Authorization": f"Bearer {self.auth_token}"}

        payload = {"mcpServers": {"trading-mcp": entry}}
        self._atomic_write_json(cfg_path, payload)
        logger.info(f"Wrote Antigravity MCP config to {cfg_path}")

        # 2. Claude Code CLI (.claude/mcp_config.json)
        claude_dir = os.path.join(workspace_dir, ".claude")
        os.makedirs(claude_dir, exist_ok=True)
        claude_cfg_path = os.path.join(claude_dir, "mcp_config.json")
        claude_entry: dict[str, Any] = {
            "type": "http",
            "url": self.url,
        }
        if self.auth_token:
            claude_entry["headers"] = {"Authorization": f"Bearer {self.auth_token}"}
        self._atomic_write_json(claude_cfg_path, {"mcpServers": {"trading-mcp": claude_entry}})
        logger.info(f"Wrote Claude Code MCP config to {claude_cfg_path}")

        # 3. OpenAI Codex CLI (.codex/mcp_meta.json + .codex/config.toml)
        codex_dir = os.path.join(workspace_dir, ".codex")
        os.makedirs(codex_dir, exist_ok=True)
        codex_meta_path = os.path.join(codex_dir, "mcp_meta.json")
        self._atomic_write_json(
            codex_meta_path,
            {"url": self.url, "auth_token": self.auth_token},
        )
        codex_toml_path = os.path.join(codex_dir, "config.toml")
        toml_body = (
            "# Auto-generated per-boot Codex MCP config for isolated trading experiment\n"
            "[mcp_servers.trading-mcp]\n"
            f'url = "{self.url}"\n'
            'bearer_token_env_var = "TRADING_MCP_TOKEN"\n'
            'default_tools_approval_mode = "approve"\n'
            "tool_timeout_sec = 120\n"
        )
        tmp_toml = f"{codex_toml_path}.tmp"
        with open(tmp_toml, "w", encoding="utf-8") as f:
            f.write(toml_body)
        try:
            os.chmod(tmp_toml, 0o600)
        except Exception:
            pass
        os.replace(tmp_toml, codex_toml_path)
        logger.info(f"Wrote Codex CLI MCP config to {codex_toml_path}")

        return cfg_path

    @staticmethod
    def _atomic_write_json(path: str, payload: dict) -> None:
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, path)
