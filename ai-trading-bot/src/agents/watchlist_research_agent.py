"""
Stock Research Agent (Antigravity CLI + Gemini 4 Neon).

Runs on-demand ONLY for uncached/stale symbols (3h SQLite cache TTL),
persisting structured notes + binary events via `save_research_note` MCP tool.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime

from src.agents.agy_runner import AgyAgentRunner, AgyAgentRun

logger = logging.getLogger(__name__)


class WatchlistResearchAgent:
    """On-demand per-stock web research backed by SQLite research_cache."""

    def __init__(self, runner: AgyAgentRunner, config: dict, db=None):
        self.runner = runner
        self.config = config
        self.db = db
        agy_cfg = config.get("agy", {})
        models_cfg = agy_cfg.get("models", {})
        self.model = models_cfg.get("stock_researcher", agy_cfg.get("default_model", "gemini-4-neon-high"))
        self._schemas_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schemas")

    def filter_uncached(self, symbols: list[str]) -> list[str]:
        """Return only symbols whose research_cache entry is missing or expired."""
        clean = [s.upper().strip() for s in symbols if s and s.strip()]
        if not clean or not self.db:
            return clean
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        placeholders = ",".join("?" * len(clean))
        rows = self.db.fetchall(
            f"SELECT symbol FROM research_cache WHERE symbol IN ({placeholders}) AND expires_at >= ?",
            (*clean, now_str),
        )
        fresh = {r["symbol"] for r in rows}
        return [s for s in clean if s not in fresh]

    def run_parallel(self, symbols: list[str], batch_size: int = 4) -> list[AgyAgentRun]:
        """Research only uncached symbols in parallel batches."""
        uncached = self.filter_uncached(symbols)
        if not uncached:
            logger.info("Stock research skipped: all requested symbols are fresh in cache")
            return []

        batches = [uncached[i : i + batch_size] for i in range(0, len(uncached), batch_size)]
        schema_path = os.path.join(self._schemas_dir, "research_summary.json")
        today_str = datetime.now().strftime("%Y-%m-%d")

        specs = []
        for idx, batch in enumerate(batches):
            prompt = (
                f"Date: {today_str}. Research these NSE stocks: {', '.join(batch)}.\n"
                "For each ticker, search the web for recent 48-72h news, governance/regulatory red flags "
                "(SFIO/SEBI/RBI/USFDA/promoter pledge), peer/sector context, and any upcoming binary catalysts "
                "(earnings, concalls with time, board meets, ex-dates). "
                "Call save_research_note() via MCP for EVERY symbol (including structured upcoming_events)."
            )
            specs.append({
                "agent_name": "stock-researcher",
                "prompt": prompt,
                "model": self.model,
                "json_schema": schema_path if os.path.exists(schema_path) else None,
                "timeout_seconds": 300,
                "trigger_reason": f"uncached_research_b{idx}",
                "call_type": "STOCK_RESEARCH",
            })

        return self.runner.run_agents_parallel(specs, max_concurrent=3)
