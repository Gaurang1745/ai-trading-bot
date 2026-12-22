"""
Threshold-Triggered Risk Critic Agent (Antigravity CLI + Gemini 4 Neon).

Unlike v1 (which spawned an Opus subprocess 14x/day to log 'HOLD'),
this agent is invoked ONLY when deterministic risk checks fire
(e.g., intraday drawdown > 1.5%, sector concentration > 25%, VIX spike > 10%).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime

from src.agents.agy_runner import AgyAgentRunner, AgyAgentRun

logger = logging.getLogger(__name__)


class RiskMonitorAgent:
    """Threshold-triggered portfolio risk critic backed by Antigravity CLI."""

    def __init__(self, runner: AgyAgentRunner, config: dict, outputs_dir: str | None = None):
        self.runner = runner
        self.config = config
        agy_cfg = config.get("agy", {}) or {}
        models_cfg = agy_cfg.get("models", {}) or {}
        self.model = models_cfg.get("risk_critic", agy_cfg.get("default_model", "gemini-4-neon-high"))
        self._schemas_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schemas")
        self._outputs_dir = outputs_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "outputs")

    def run(self, trigger_reason: str = "risk_threshold", risk_metrics: dict | None = None) -> AgyAgentRun:
        """Run a focused risk audit for the fired threshold."""
        now = datetime.now()
        date_str = now.strftime("%Y-%m-%d")
        time_str = now.strftime("%H%M")
        schema_path = os.path.join(self._schemas_dir, "risk_critic.json")

        metrics_json = json.dumps(risk_metrics or {}, indent=2, default=str)
        prompt = (
            f"Risk Critic Triggered at {now.strftime('%Y-%m-%d %H:%M:%S IST')}\n"
            f"Trigger: {trigger_reason}\n"
            f"Snapshot Metrics:\n{metrics_json}\n\n"
            "Inspect get_portfolio_state(), get_thesis_journal(), get_playbook(), and get_trade_history(days=2). "
            "If warranted, adjust time-bounded overrides via update_risk_overrides(..., agent_name='risk_critic'); "
            "otherwise leave overrides unchanged or revert stale ones. Return your concise JSON assessment."
        )

        run = self.runner.run_agent(
            agent_name="risk-critic",
            prompt=prompt,
            model=self.model,
            json_schema=schema_path if os.path.exists(schema_path) else None,
            timeout_seconds=300,
            trigger_reason=trigger_reason,
            call_type="RISK_CRITIC",
        )

        # Save JSON output for dashboard Agent Outputs browser
        if run.structured_output:
            out_dir = os.path.join(self._outputs_dir, date_str)
            os.makedirs(out_dir, exist_ok=True)
            out_path = os.path.join(out_dir, f"risk_assessment_{time_str}.json")
            try:
                with open(out_path, "w", encoding="utf-8") as f:
                    json.dump(run.structured_output, f, indent=2)
            except Exception as e:
                logger.warning(f"Failed writing {out_path}: {e}")

        return run

    def get_latest_assessment(self) -> dict | None:
        date_str = datetime.now().strftime("%Y-%m-%d")
        out_dir = os.path.join(self._outputs_dir, date_str)
        if not os.path.exists(out_dir):
            return None
        files = sorted(
            [f for f in os.listdir(out_dir) if f.startswith("risk_assessment_") and f.endswith(".json")],
            reverse=True,
        )
        if files:
            try:
                with open(os.path.join(out_dir, files[0]), "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(f"Failed reading risk assessment: {e}")
        return None
