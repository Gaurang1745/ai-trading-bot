"""
Autonomous Post-Market Strategy Reviewer (Antigravity CLI + Gemini 4 Neon).

Runs daily at 16:00 IST (`gemini-4-neon-high`) and weekly on Saturday 09:00 IST
(`gemini-4-neon-xhigh`). Uses `get_session_analytics()` + `get_counterfactuals()`
to autonomously evolve the bounded `config/playbook.yaml` (max 12 rules) and
time-bounded `risk_config.yaml` overrides via schema-validated MCP tools.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime

from src.agents.agy_runner import AgyAgentRunner, AgyAgentRun

logger = logging.getLogger(__name__)


class PostMarketStrategyAgent:
    """Autonomous post-market performance & counterfactual strategy reviewer."""

    def __init__(self, runner: AgyAgentRunner, config: dict, outputs_dir: str | None = None):
        self.runner = runner
        self.config = config
        agy_cfg = config.get("agy", {}) or {}
        models_cfg = agy_cfg.get("models", {}) or {}
        default_m = agy_cfg.get("default_model", "gemini-4-neon-high")
        self.daily_model = models_cfg.get("strategy_daily", default_m)
        self.weekly_model = models_cfg.get("strategy_weekly", "gemini-4-neon-xhigh")
        self._schemas_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schemas")
        self._outputs_dir = outputs_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "outputs")

    def run_daily(self) -> AgyAgentRun:
        return self._run("daily")

    def run_weekly(self) -> AgyAgentRun:
        return self._run("weekly")

    def _run(self, review_type: str) -> AgyAgentRun:
        date_str = datetime.now().strftime("%Y-%m-%d")
        schema_path = os.path.join(self._schemas_dir, "strategy_review.json")
        lookback_days = 14 if review_type == "weekly" else 5
        model = self.weekly_model if review_type == "weekly" else self.daily_model
        timeout = 900 if review_type == "weekly" else 600

        prompt = (
            f"Run the autonomous {review_type.upper()} post-market strategy review for {date_str}.\n"
            f"1. Call get_session_analytics(days={lookback_days}), get_counterfactuals(days={lookback_days}), "
            f"get_portfolio_state(), get_trade_history(days={lookback_days}), get_thesis_journal(active_only=False), "
            f"and get_playbook().\n"
            "2. Evaluate realized attribution, conviction-vs-sizing calibration, deployment utilization, "
            "and counterfactual returns on both exits and declined BULLISH candidates.\n"
            "3. Update config/playbook.yaml ONLY via update_playbook() (hard cap 12 active rules; prefer "
            "updating/retiring stale rules over adding new ones) and update/revert time-bounded overrides "
            "via update_risk_overrides() if justified by evidence.\n"
            "4. Return your structured JSON review."
        )

        run = self.runner.run_agent(
            agent_name="strategy-reviewer",
            prompt=prompt,
            model=model,
            json_schema=schema_path if os.path.exists(schema_path) else None,
            timeout_seconds=timeout,
            trigger_reason=f"strategy_{review_type}",
            call_type="EOD_REVIEW",
        )

        if run.structured_output:
            out_dir = os.path.join(self._outputs_dir, date_str)
            os.makedirs(out_dir, exist_ok=True)
            out_path = os.path.join(out_dir, f"strategy_review_{review_type}.json")
            try:
                with open(out_path, "w", encoding="utf-8") as f:
                    json.dump(run.structured_output, f, indent=2)
            except Exception as e:
                logger.warning(f"Failed writing {out_path}: {e}")

        return run

    def get_latest_review(self) -> dict | None:
        date_str = datetime.now().strftime("%Y-%m-%d")
        out_dir = os.path.join(self._outputs_dir, date_str)
        for rtype in ("weekly", "daily"):
            path = os.path.join(out_dir, f"strategy_review_{rtype}.json")
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        return json.load(f)
                except Exception:
                    pass
        return None
