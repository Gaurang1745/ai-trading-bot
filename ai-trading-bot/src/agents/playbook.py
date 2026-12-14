"""
Bounded Strategy Playbook & Risk Override Manager.

Replaces unbounded appending to system_prompt.py and giant narrative YAML files
with schema-validated, size-capped, expiry-aware state files:
  - config/playbook.yaml (hard cap: MAX_ACTIVE_RULES concise rules)
  - src/agents/risk_config.yaml (nested overrides + compact bounded changelog)
"""

import logging
import os
from datetime import date, datetime, timedelta
from typing import Optional

import yaml

logger = logging.getLogger(__name__)

MAX_ACTIVE_RULES = 12
MAX_RULE_TEXT_LEN = 280
MAX_CHANGELOG_ENTRIES = 30

ALLOWED_RISK_OVERRIDES = {
    "daily_loss_limit_pct",
    "default_sl_pct",
    "min_sl_pct",
    "max_sl_pct",
    "min_confidence",
    "min_risk_reward",
    "max_risk_per_trade_pct",
}
ALLOWED_TRADING_OVERRIDES = {
    "max_position_pct",
    "max_mis_position_pct",
    "max_mis_gross_pct",
    "max_sector_pct",
    "max_deployed_pct",
    "min_cash_buffer_pct",
}


class PlaybookManager:
    """Manages bounded strategy rules in config/playbook.yaml and overrides in risk_config.yaml."""

    def __init__(
        self,
        playbook_path: str,
        risk_config_path: str,
        max_rules: int = MAX_ACTIVE_RULES,
    ):
        self.playbook_path = playbook_path
        self.risk_config_path = risk_config_path
        self.max_rules = max_rules

    # ─── PLAYBOOK ───

    def load_playbook(self, prune_expired: bool = True) -> dict:
        """Load playbook YAML, optionally pruning rules past their review_by date."""
        if not os.path.exists(self.playbook_path):
            return {"version": 2, "updated_at": None, "rules": [], "retired_rules": []}
        try:
            with open(self.playbook_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except Exception as e:
            logger.error(f"Failed to read playbook {self.playbook_path}: {e}")
            return {"version": 2, "updated_at": None, "rules": [], "retired_rules": []}

        rules = data.get("rules") or []
        retired = data.get("retired_rules") or []
        if prune_expired and rules:
            today = date.today()
            kept = []
            changed = False
            for r in rules:
                exp = r.get("review_by")
                if exp and self._is_past(exp, today):
                    r = dict(r)
                    r["retired_at"] = today.isoformat()
                    r["retire_reason"] = "expired review_by"
                    retired.insert(0, r)
                    changed = True
                else:
                    kept.append(r)
            if changed:
                data["rules"] = kept
                data["retired_rules"] = retired[:MAX_CHANGELOG_ENTRIES]
                data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self._save_yaml(self.playbook_path, data)
        data.setdefault("rules", [])
        data.setdefault("retired_rules", [])
        return data

    def mutate_playbook(
        self,
        op: str,
        rule_id: str,
        rule_text: str = "",
        evidence: str = "",
        review_after_days: int = 10,
        retire_reason: str = "",
    ) -> dict:
        """
        Schema-validated CRUD on playbook rules.
        op: 'add' | 'update' | 'retire'
        Enforces hard cap of `self.max_rules` active rules and max 280 chars per rule.
        """
        op = (op or "").lower().strip()
        rule_id = (rule_id or "").strip().upper()
        if op not in ("add", "update", "retire"):
            return {"ok": False, "error": f"Invalid op '{op}'. Must be add, update, or retire."}
        if not rule_id:
            return {"ok": False, "error": "rule_id is required (e.g. 'R01')."}

        data = self.load_playbook(prune_expired=True)
        rules: list[dict] = list(data.get("rules") or [])
        retired: list[dict] = list(data.get("retired_rules") or [])
        today = date.today()
        review_days = max(1, min(int(review_after_days or 10), 30))
        review_by = (today + timedelta(days=review_days)).isoformat()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        existing_idx = next((i for i, r in enumerate(rules) if r.get("id") == rule_id), None)

        if op == "retire":
            if existing_idx is None:
                return {"ok": False, "error": f"Rule '{rule_id}' not found in active rules."}
            removed = rules.pop(existing_idx)
            removed["retired_at"] = today.isoformat()
            removed["retire_reason"] = (retire_reason or evidence or "retired by strategy review")[:200]
            retired.insert(0, removed)
            data["rules"] = rules
            data["retired_rules"] = retired[:MAX_CHANGELOG_ENTRIES]
            data["updated_at"] = now_str
            self._save_yaml(self.playbook_path, data)
            return {"ok": True, "op": "retire", "rule_id": rule_id, "active_count": len(rules)}

        clean_text = " ".join((rule_text or "").split()).strip()
        if not clean_text:
            return {"ok": False, "error": "rule_text is required for add/update."}
        if len(clean_text) > MAX_RULE_TEXT_LEN:
            return {
                "ok": False,
                "error": f"rule_text exceeds {MAX_RULE_TEXT_LEN} chars ({len(clean_text)}). Keep rules crisp.",
            }

        clean_evidence = " ".join((evidence or "").split()).strip()[:240]

        if op == "add":
            if existing_idx is not None:
                return {"ok": False, "error": f"Rule '{rule_id}' already exists. Use op='update'."}
            if len(rules) >= self.max_rules:
                return {
                    "ok": False,
                    "error": (
                        f"Playbook is at hard cap ({self.max_rules} active rules). "
                        f"Retire or merge an existing rule before adding '{rule_id}'."
                    ),
                }
            entry = {
                "id": rule_id,
                "text": clean_text,
                "evidence": clean_evidence,
                "added_at": today.isoformat(),
                "updated_at": today.isoformat(),
                "review_by": review_by,
            }
            rules.append(entry)
        elif op == "update":
            if existing_idx is None:
                return {"ok": False, "error": f"Rule '{rule_id}' not found. Use op='add'."}
            entry = dict(rules[existing_idx])
            entry["text"] = clean_text
            if clean_evidence:
                entry["evidence"] = clean_evidence
            entry["updated_at"] = today.isoformat()
            entry["review_by"] = review_by
            rules[existing_idx] = entry

        data["rules"] = rules
        data["retired_rules"] = retired[:MAX_CHANGELOG_ENTRIES]
        data["updated_at"] = now_str
        self._save_yaml(self.playbook_path, data)
        return {"ok": True, "op": op, "rule_id": rule_id, "active_count": len(rules)}

    # ─── RISK OVERRIDES ───

    def load_risk_config(self) -> dict:
        """Load src/agents/risk_config.yaml safely."""
        if not os.path.exists(self.risk_config_path):
            return {"overrides": {"risk": {}, "trading": {}}, "changelog": []}
        try:
            with open(self.risk_config_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except Exception as e:
            logger.error(f"Failed to read risk config {self.risk_config_path}: {e}")
            return {"overrides": {"risk": {}, "trading": {}}, "changelog": []}
        data.setdefault("overrides", {})
        data.setdefault("changelog", [])
        return data

    def update_risk_overrides(
        self,
        overrides: dict,
        reason: str,
        agent_name: str = "strategy_reviewer",
        expires_after_days: int = 3,
    ) -> dict:
        """
        Schema-validated writer for src/agents/risk_config.yaml.
        Routes each parameter into the canonical `overrides.risk` / `overrides.trading`
        sub-section, attaches an expiry date, and keeps changelog bounded to 30 concise entries.
        Pass overrides={} to clear all overrides back to base config.
        """
        if not isinstance(overrides, dict):
            return {"ok": False, "error": "overrides must be a dict."}

        risk_sec: dict[str, float] = {}
        trading_sec: dict[str, float] = {}
        unknown: list[str] = []

        # Allow callers to pass either flat or nested dicts
        flat: dict[str, object] = {}
        for k, v in overrides.items():
            if k in ("risk", "trading") and isinstance(v, dict):
                flat.update(v)
            else:
                flat[k] = v

        for k, v in flat.items():
            if not isinstance(v, (int, float)):
                return {"ok": False, "error": f"Override '{k}' must be numeric, got {type(v).__name__}"}
            if k in ALLOWED_RISK_OVERRIDES:
                risk_sec[k] = round(float(v), 4)
            elif k in ALLOWED_TRADING_OVERRIDES:
                trading_sec[k] = round(float(v), 4)
            else:
                unknown.append(k)

        if unknown:
            return {
                "ok": False,
                "error": f"Unknown override parameter(s): {unknown}. Allowed: {sorted(ALLOWED_RISK_OVERRIDES | ALLOWED_TRADING_OVERRIDES)}",
            }

        existing = self.load_risk_config()
        changelog = list(existing.get("changelog") or [])
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        exp_days = max(1, min(int(expires_after_days or 3), 14))
        expires_at = (date.today() + timedelta(days=exp_days)).isoformat() if (risk_sec or trading_sec) else None

        changelog.insert(0, {
            "timestamp": now_str,
            "agent": agent_name,
            "overrides_set": {**risk_sec, **trading_sec},
            "expires_at": expires_at,
            "reason": " ".join((reason or "").split())[:300],
        })

        new_data = {
            "expires_at": expires_at,
            "overrides": {
                "risk": risk_sec,
                "trading": trading_sec,
            },
            "changelog": changelog[:MAX_CHANGELOG_ENTRIES],
        }
        self._save_yaml(self.risk_config_path, new_data)
        return {
            "ok": True,
            "overrides": new_data["overrides"],
            "expires_at": expires_at,
        }

    @staticmethod
    def _is_past(date_str: str, today: date) -> bool:
        try:
            d = datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
            return today > d
        except Exception:
            return False

    @staticmethod
    def _save_yaml(path: str, data: dict) -> None:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True)
        os.replace(tmp_path, path)
