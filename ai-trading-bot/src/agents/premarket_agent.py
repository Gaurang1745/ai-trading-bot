"""
Pre-Market Research Agent (Antigravity CLI + Gemini 4 Neon).
Runs at 07:45 IST to gather overnight global cues, FII/DII flows, macro context,
and verified NSE earnings/corporate-action events via `trading-mcp`.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime

from src.agents.agy_runner import AgyAgentRunner, AgyAgentRun

logger = logging.getLogger(__name__)


class PreMarketResearchAgent:
    """Gathers pre-market intelligence via web search and persists via MCP."""

    def __init__(self, runner: AgyAgentRunner, config: dict, outputs_dir: str | None = None):
        self.runner = runner
        self.config = config
        agy_cfg = config.get("agy", {}) or {}
        models_cfg = agy_cfg.get("models", {}) or {}
        self.model = models_cfg.get("premarket_analyst", agy_cfg.get("default_model", "gemini-4-neon-high"))
        self._schemas_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schemas")
        self._outputs_dir = outputs_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "outputs")

    def run(self) -> AgyAgentRun:
        """Run pre-market research. Returns AgyAgentRun."""
        today_str = datetime.now().strftime("%Y-%m-%d")
        schema_path = os.path.join(self._schemas_dir, "premarket_summary.json")

        prompt = (
            f"Run the pre-market Indian equity research briefing for {today_str} (NSE/BSE).\n"
            "Search the web for overnight US/EU/Asia closes, GIFT Nifty, latest provisional FII/DII flows, "
            "RBI/macro events, sector themes, risk flags, and major Indian earnings/concalls/board meetings/ex-dates "
            "scheduled today and over the next 3 trading sessions.\n"
            "Verify every listed company's canonical NSE ticker with resolve_symbol() before calling "
            "save_premarket_brief() with both readable lists and structured_events."
        )

        return self.runner.run_agent(
            agent_name="premarket-analyst",
            prompt=prompt,
            model=self.model,
            json_schema=schema_path if os.path.exists(schema_path) else None,
            timeout_seconds=420,
            trigger_reason="premarket_schedule",
            call_type="PRE_MARKET",
        )

    def get_latest_brief(self) -> dict | None:
        """Read today's pre-market brief JSON if available."""
        date_str = datetime.now().strftime("%Y-%m-%d")
        path = os.path.join(self._outputs_dir, date_str, "premarket_brief.json")
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(f"Failed to read premarket brief: {e}")
        return None
