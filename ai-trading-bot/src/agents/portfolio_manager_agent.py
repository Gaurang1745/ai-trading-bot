"""
Stateful Portfolio Manager Agent.

Maintains a persistent daily `agy` (`stream-json`) session for intraday
continuity and warm KV-cache reuse, interacting with the trading engine
exclusively via `trading-mcp` tools + `search_web`.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from src.agents.agy_runner import AgyAgentRunner, AgyAgentRun, AgyPersistentSession

logger = logging.getLogger(__name__)


class PortfolioManagerAgent:
    """Stateful intraday & swing Portfolio Manager backed by Antigravity CLI."""

    def __init__(self, runner: AgyAgentRunner, config: dict):
        self.runner = runner
        self.config = config
        agy_cfg = config.get("agy", {}) or {}
        runner_cfg = config.get("agent_runner", {}) or {}
        models_cfg = agy_cfg.get("models", {}) or {}
        self.model = models_cfg.get("portfolio_manager", agy_cfg.get("default_model", "gemini-4-neon-high"))
        self.max_turns_per_session = int(
            runner_cfg.get("pm_max_turns_per_session", agy_cfg.get("pm_max_turns_per_session", 12))
        )
        self.turn_timeout_seconds = int(
            runner_cfg.get("pm_turn_timeout_seconds", agy_cfg.get("pm_turn_timeout_seconds", 420))
        )
        self.use_persistent_session = bool(
            runner_cfg.get("pm_persistent_session", agy_cfg.get("pm_persistent_session", True))
        )

        self._session: Optional[AgyPersistentSession] = None

    def _get_session(self) -> AgyPersistentSession:
        if self._session is None:
            self._session = self.runner.create_persistent_session(
                agent_name="portfolio-manager",
                model=self.model,
                max_turns=self.max_turns_per_session,
                turn_timeout_seconds=self.turn_timeout_seconds,
            )
        return self._session

    def run_cycle(
        self,
        trigger_reason: str = "scheduled",
        event_context: Optional[list[dict]] = None,
    ) -> AgyAgentRun:
        """Execute one trading decision turn (scheduled or event-driven)."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S IST")
        exp = self.config.get("experiment", {})
        start_str = exp.get("start_date", "2026-12-09")
        duration = exp.get("duration_days", 180)
        try:
            day_num = max(1, (datetime.now().date() - datetime.strptime(start_str, "%Y-%m-%d").date()).days + 1)
        except Exception:
            day_num = 1

        event_block = ""
        if event_context:
            lines = [f"- {ev}" for ev in event_context[:8]]
            event_block = (
                "\n## Urgent Trigger Events Since Last Turn\n"
                + "\n".join(lines)
                + "\nPrioritize inspecting the affected symbols and portfolio risk first.\n"
            )

        prompt = (
            f"Trading Cycle — {now_str} (Experiment Day {day_num}/{duration})\n"
            f"Trigger: {trigger_reason}\n"
            f"{event_block}\n"
            "Execute your full cycle discipline via trading-mcp:\n"
            "1. Call get_portfolio_state(), get_thesis_journal(), get_playbook(), and get_market_overview().\n"
            "2. Audit every open working order (keep or cancel_order) and every held position "
            "(get_stock_pack -> HOLD / modify_position / EXIT only on genuine thesis break or approaching binary event).\n"
            "3. Screen for high-conviction new CNC or MIS setups via scan_universe() and get_news_headlines(). "
            "Check get_research_cache() on shortlisted symbols; use search_web + save_research_note() for any uncached candidate you seriously consider.\n"
            "4. Verify live LTP via get_stock_pack() and run simulate_order() BEFORE every place_order().\n"
            "5. Respond with your concise JSON cycle summary."
        )

        if self.use_persistent_session:
            return self._get_session().ask(
                prompt,
                trigger_reason=trigger_reason,
                call_type="TRADING_DECISION",
            )

        return self.runner.run_agent(
            agent_name="portfolio-manager",
            prompt=prompt,
            model=self.model,
            timeout_seconds=self.turn_timeout_seconds,
            trigger_reason=trigger_reason,
            call_type="TRADING_DECISION",
        )

    def close(self) -> None:
        """Gracefully close the persistent daily session (e.g., at market close or shutdown)."""
        if self._session is not None:
            self._session.close()
            self._session = None
