"""
Antigravity CLI Quota Monitor & Alerter (`QuotaGuard`).

Polls `agy usage --json`, persists snapshots to SQLite `quota_snapshots`,
and sends deduplicated Email (SMTP) + Telegram alerts when remaining quota
drops below configured warning (25%) or critical (10%) thresholds, or when
`agy` authentication requires renewal.

Does NOT silently downgrade models — keeps full model quality until exhausted.
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class QuotaStatus:
    """Parsed snapshot from `agy usage --json`."""
    group_name: str
    five_hour_pct: Optional[float] = None
    weekly_pct: Optional[float] = None
    reset_time_5h: str = ""
    reset_time_weekly: str = ""
    alert_level: str = "OK"  # OK | WARNING | CRITICAL | EXHAUSTED | AUTH_ERROR | ERROR
    auth_ok: bool = True
    error_message: str = ""
    raw_groups: list = None

    @property
    def is_exhausted(self) -> bool:
        return self.alert_level == "EXHAUSTED"

    @property
    def min_remaining_pct(self) -> Optional[float]:
        vals = [v for v in (self.five_hour_pct, self.weekly_pct) if v is not None]
        return min(vals) if vals else None


class QuotaGuard:
    """Monitors Antigravity CLI subscription quota and sends Email + Telegram alerts."""

    def __init__(
        self,
        config: dict,
        db=None,
        notifier=None,
        email_notifier=None,
        agy_bin: str = "agy",
    ):
        self.config = config
        self.db = db
        self.notifier = notifier
        self.email_notifier = email_notifier
        self.agy_bin = agy_bin

        agy_cfg = config.get("agy", {})
        self.group_name = agy_cfg.get("quota_group", "Gemini Models")
        self.warning_pct = float(agy_cfg.get("quota_warning_pct", 25.0))
        self.critical_pct = float(agy_cfg.get("quota_critical_pct", 10.0))
        # Only treat Gemini as EXHAUSTED when it is truly at/below this (default 0% = fully used)
        self.exhausted_pct = float(agy_cfg.get("quota_exhausted_pct", 0.0))

        # Deduplicate alerts per (bucket_window, reset_time, level)
        self._sent_alerts: set[tuple[str, str, str]] = set()
        self._last_status: Optional[QuotaStatus] = None

    def check_quota(self, save_snapshot: bool = True) -> QuotaStatus:
        """Run `agy usage --json`, parse Gemini bucket, persist, and fire alerts if needed."""
        try:
            proc = subprocess.run(
                [self.agy_bin, "usage", "--json"],
                capture_output=True,
                text=True,
                timeout=25,
            )
        except FileNotFoundError:
            status = QuotaStatus(
                group_name=self.group_name,
                alert_level="ERROR",
                auth_ok=False,
                error_message=f"'{self.agy_bin}' CLI not found on PATH.",
            )
            self._handle_alerts(status)
            self._last_status = status
            return status
        except Exception as e:
            status = QuotaStatus(
                group_name=self.group_name,
                alert_level="ERROR",
                auth_ok=True,
                error_message=str(e)[:300],
            )
            self._last_status = status
            return status

        status = self.parse_usage_output(proc.stdout, proc.stderr, proc.returncode)
        if save_snapshot and status.alert_level not in ("ERROR", "AUTH_ERROR"):
            self._save_snapshot(status)
        self._handle_alerts(status)
        self._last_status = status
        return status

    def parse_usage_output(self, stdout: str, stderr: str = "", returncode: int = 0) -> QuotaStatus:
        """Pure parser for `agy usage --json` output (unit-testable)."""
        combined_err = f"{stdout}\n{stderr}".lower()
        if "authentication required" in combined_err or "not authenticated" in combined_err:
            return QuotaStatus(
                group_name=self.group_name,
                alert_level="AUTH_ERROR",
                auth_ok=False,
                error_message="Antigravity CLI authentication required. SSH in and run `agy` to sign in.",
            )

        if returncode != 0 and not stdout.strip():
            return QuotaStatus(
                group_name=self.group_name,
                alert_level="ERROR",
                auth_ok=False,
                error_message=(stderr or f"agy usage exited {returncode}")[:300],
            )

        try:
            payload = json.loads(stdout.strip())
        except Exception as e:
            return QuotaStatus(
                group_name=self.group_name,
                alert_level="ERROR",
                auth_ok=True,
                error_message=f"Failed parsing agy usage JSON: {e}",
            )

        if payload.get("status") == "ERROR":
            err = str(payload.get("error", "Unknown agy usage error"))
            is_auth = "auth" in err.lower()
            return QuotaStatus(
                group_name=self.group_name,
                alert_level="AUTH_ERROR" if is_auth else "ERROR",
                auth_ok=not is_auth,
                error_message=err[:300],
            )

        groups = ((payload.get("command") or {}).get("data") or {}).get("groups") or []
        target = None
        for g in groups:
            if (g.get("name") or "").lower() == self.group_name.lower():
                target = g
                break
        if target is None and groups:
            target = groups[0]

        if not target:
            return QuotaStatus(
                group_name=self.group_name,
                alert_level="OK",
                auth_ok=True,
                raw_groups=groups,
            )

        five_h = None
        weekly = None
        reset_5h = ""
        reset_wk = ""

        for b in target.get("buckets") or []:
            window = (b.get("window") or "").lower()
            frac = b.get("remaining_fraction")
            pct = round(float(frac) * 100.0, 1) if isinstance(frac, (int, float)) else None
            if window == "5h":
                five_h = pct
                reset_5h = str(b.get("reset_time") or "")
            elif window == "weekly":
                weekly = pct
                reset_wk = str(b.get("reset_time") or "")

        vals = [v for v in (five_h, weekly) if v is not None]
        min_pct = min(vals) if vals else 100.0

        if min_pct <= self.exhausted_pct:
            level = "EXHAUSTED"
        elif min_pct < self.critical_pct:
            level = "CRITICAL"
        elif min_pct < self.warning_pct:
            level = "WARNING"
        else:
            level = "OK"

        return QuotaStatus(
            group_name=target.get("name", self.group_name),
            five_hour_pct=five_h,
            weekly_pct=weekly,
            reset_time_5h=reset_5h,
            reset_time_weekly=reset_wk,
            alert_level=level,
            auth_ok=True,
            raw_groups=groups,
        )

    def get_last_status(self) -> Optional[QuotaStatus]:
        return self._last_status

    def _save_snapshot(self, status: QuotaStatus) -> None:
        if not self.db:
            return
        try:
            self.db.execute(
                "INSERT INTO quota_snapshots "
                "(timestamp, group_name, five_hour_pct, weekly_pct, "
                "reset_time_5h, reset_time_weekly, alert_level) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    status.group_name,
                    status.five_hour_pct,
                    status.weekly_pct,
                    status.reset_time_5h,
                    status.reset_time_weekly,
                    status.alert_level,
                ),
            )
        except Exception as e:
            logger.warning(f"Failed saving quota snapshot: {e}")

    def _handle_alerts(self, status: QuotaStatus) -> None:
        if status.alert_level == "OK":
            return

        if status.alert_level == "AUTH_ERROR":
            key = ("auth", datetime.now().strftime("%Y-%m-%d"), "AUTH_ERROR")
            if key in self._sent_alerts:
                return
            self._sent_alerts.add(key)
            subject = "[AI Trading Bot] CRITICAL: Antigravity CLI Auth Required"
            body = (
                f"Antigravity CLI authentication failed on the trading bot host.\n\n"
                f"Error: {status.error_message}\n\n"
                f"Action needed: SSH into the remote server and run `agy` to complete "
                f"the Remote SSH OAuth login flow. Deterministic SL/target monitoring continues."
            )
            self._dispatch(subject, body)
            return

        if status.alert_level not in ("WARNING", "CRITICAL", "EXHAUSTED"):
            return

        # Determine which bucket(s) tripped
        triggers = []
        if status.weekly_pct is not None and status.weekly_pct < self.warning_pct:
            lvl = "EXHAUSTED" if status.weekly_pct <= self.exhausted_pct else ("CRITICAL" if status.weekly_pct < self.critical_pct else "WARNING")
            triggers.append(("weekly", status.weekly_pct, status.reset_time_weekly, lvl))
        if status.five_hour_pct is not None and status.five_hour_pct < self.warning_pct:
            lvl = "EXHAUSTED" if status.five_hour_pct <= self.exhausted_pct else ("CRITICAL" if status.five_hour_pct < self.critical_pct else "WARNING")
            triggers.append(("5h", status.five_hour_pct, status.reset_time_5h, lvl))

        for window, pct, reset_ts, lvl in triggers:
            dedup_key = (window, reset_ts or datetime.now().strftime("%Y-%m-%d"), lvl)
            if dedup_key in self._sent_alerts:
                continue
            self._sent_alerts.add(dedup_key)

            subject = (
                f"[AI Trading Bot] {lvl}: {status.group_name} {window} quota at {pct:.1f}%"
            )
            body = (
                f"Antigravity CLI Quota Alert ({lvl})\n"
                f"Group: {status.group_name}\n"
                f"5-Hour Remaining: {status.five_hour_pct if status.five_hour_pct is not None else 'N/A'}% "
                f"(resets: {status.reset_time_5h or 'N/A'})\n"
                f"Weekly Remaining: {status.weekly_pct if status.weekly_pct is not None else 'N/A'}% "
                f"(resets: {status.reset_time_weekly or 'N/A'})\n\n"
                f"Models have NOT been downgraded. "
                + (
                    "Runs now go to the Claude Code fallback (Anthropic Max) until Gemini quota resets. "
                    "Deterministic SL/target and MIS exit jobs remain active.\n\n"
                    "Switching accounts: you can switch the Antigravity login at ANY time (no need to wait "
                    "for market close). The next agent run picks up the new account automatically "
                    "(the Portfolio Manager's warm session restarts on its next turn)."
                    if lvl == "EXHAUSTED"
                    else "No action needed: the bot keeps using Gemini until it is fully exhausted, then "
                    "automatically fails over to Claude Code. If you switch the Antigravity login, the next "
                    "agent run uses the new account automatically."
                )
            )
            self._dispatch(subject, body)

    def _dispatch(self, subject: str, body: str) -> None:
        logger.warning(f"{subject} — {body.splitlines()[0]}")
        if self.email_notifier:
            self.email_notifier.send_email(subject, body)
        if self.notifier:
            try:
                self.notifier.send_error_alert(subject, body)
            except Exception as e:
                logger.warning(f"Telegram quota alert failed: {e}")
