"""
Antigravity CLI (`agy`) Agent Runner.

Replaces both ClaudeClient (Anthropic SDK) and AgentSubprocessRunner (claude CLI)
with a single unified harness over `agy` headless mode:
  - One-shot runs (`agy -p ... --output-format stream-json [--json-schema ...]`)
  - Persistent daily sessions (`agy --input-format stream-json --output-format stream-json`)
    for warm KV-cache reuse and full intraday conversational continuity
  - Scoped session-only `--settings` JSON per role so live agents can only call
    their permitted `trading-mcp` tools + `search_web` (no raw bash / file writes)
  - Full step-by-step tool trajectory capture to `logs/<date>/trajectories/`
  - Circuit breaker for sustained CLI outages
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Tools always denied to live trading/research/strategy agents so they cannot
# bypass GuardrailEngine or edit Python code / SQLite directly.
ALWAYS_DENY_TOOLS = [
    "run_command",
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "delete_file",
]

# Role-based MCP tool denials (in addition to ALWAYS_DENY_TOOLS)
ROLE_DENY_MCP_TOOLS: dict[str, list[str]] = {
    "premarket-analyst": [
        "mcp_trading-mcp_place_order",
        "mcp_trading-mcp_modify_position",
        "mcp_trading-mcp_cancel_order",
        "mcp_trading-mcp_update_thesis",
        "mcp_trading-mcp_update_playbook",
        "mcp_trading-mcp_update_risk_overrides",
    ],
    "stock-researcher": [
        "mcp_trading-mcp_place_order",
        "mcp_trading-mcp_modify_position",
        "mcp_trading-mcp_cancel_order",
        "mcp_trading-mcp_update_thesis",
        "mcp_trading-mcp_save_premarket_brief",
        "mcp_trading-mcp_update_playbook",
        "mcp_trading-mcp_update_risk_overrides",
    ],
    "portfolio-manager": [
        "mcp_trading-mcp_save_premarket_brief",
        "mcp_trading-mcp_update_playbook",
        "mcp_trading-mcp_update_risk_overrides",
    ],
    "risk-critic": [
        "mcp_trading-mcp_place_order",
        "mcp_trading-mcp_modify_position",
        "mcp_trading-mcp_cancel_order",
        "mcp_trading-mcp_update_thesis",
        "mcp_trading-mcp_save_premarket_brief",
        "mcp_trading-mcp_update_playbook",
    ],
    "strategy-reviewer": [
        "mcp_trading-mcp_place_order",
        "mcp_trading-mcp_modify_position",
        "mcp_trading-mcp_cancel_order",
        "mcp_trading-mcp_update_thesis",
        "mcp_trading-mcp_save_premarket_brief",
    ],
}


class AgyCircuitBreaker:
    """Trips SAFE MODE if `agy` fails continuously for `timeout_minutes`."""

    _STALE_STREAK_MINUTES = 60

    def __init__(self, config: dict, notifier=None, email_notifier=None):
        self.timeout_minutes = config.get("resilience", {}).get(
            "agy_safe_mode_timeout_min",
            config.get("resilience", {}).get("claude_safe_mode_timeout_min", 15),
        )
        self.last_successful_call = datetime.now()
        self.first_failure_at: Optional[datetime] = None
        self.in_safe_mode = False
        self.notifier = notifier
        self.email_notifier = email_notifier

    def record_success(self) -> None:
        self.last_successful_call = datetime.now()
        self.first_failure_at = None
        if self.in_safe_mode:
            self.in_safe_mode = False
            msg = "Antigravity CLI recovered. Exiting SAFE MODE."
            logger.info(msg)
            if self.notifier:
                self.notifier.send_message(msg)

    def record_failure(self, error: Any) -> None:
        now = datetime.now()
        if (
            self.first_failure_at is not None
            and (now - self.first_failure_at).total_seconds() / 60 > self._STALE_STREAK_MINUTES
        ):
            self.first_failure_at = None
        if self.first_failure_at is None:
            self.first_failure_at = now
        streak_min = (now - self.first_failure_at).total_seconds() / 60
        if streak_min >= self.timeout_minutes and not self.in_safe_mode:
            self.in_safe_mode = True
            msg = (
                f"Antigravity CLI failing for {streak_min:.0f} min ({str(error)[:160]}). "
                f"SAFE MODE activated — no new trades; deterministic SL/target & MIS exits remain active."
            )
            logger.error(msg)
            if self.notifier:
                self.notifier.send_safe_mode_alert(msg)
            if self.email_notifier:
                self.email_notifier.send_email("[AI Trading Bot] SAFE MODE Activated", msg)

    def is_safe_mode(self) -> bool:
        return self.in_safe_mode


@dataclass
class AgyAgentRun:
    """Complete record of one agent turn or one-shot invocation (`agy` or `claude` fallback)."""
    agent_name: str
    model: str
    started_at: datetime
    provider: str = "agy"  # "agy" | "claude"
    finished_at: Optional[datetime] = None
    exit_code: Optional[int] = None
    duration_seconds: float = 0.0
    status: str = "RUNNING"  # SUCCESS | ERROR | TIMEOUT | EXHAUSTED
    conversation_id: str = ""
    response: str = ""
    structured_output: Optional[dict] = None
    error_message: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cache_read_tokens: int = 0
    total_tokens: int = 0
    tool_calls_count: int = 0
    steps: list[dict] = field(default_factory=list)
    trajectory_file: Optional[str] = None
    trigger_reason: str = "scheduled"
    stderr: str = ""


def parse_stream_json_events(lines: list[str]) -> dict:
    """
    Parse NDJSON events from `agy --output-format stream-json`.
    Pure function (easy to unit-test with recorded/mocked stdout).
    """
    conversation_id = ""
    steps: list[dict] = []
    tool_calls_count = 0
    result_payload: Optional[dict] = None
    text_chunks: list[str] = []

    for raw in lines:
        line = (raw or "").strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue

        ev_type = ev.get("event")
        if ev_type == "init":
            conversation_id = ev.get("conversation_id") or conversation_id
        elif ev_type == "step_update":
            su = ev.get("step_update") or {}
            conversation_id = su.get("conversation_id") or conversation_id
            step_type = su.get("step_type", "")
            state = su.get("state", "")

            if su.get("text_delta"):
                text_chunks.append(su["text_delta"])

            if state == "DONE":
                entry: dict[str, Any] = {
                    "step_index": su.get("step_index"),
                    "step_type": step_type,
                    "duration_seconds": su.get("duration_seconds"),
                }
                if su.get("usage"):
                    entry["usage"] = su["usage"]
                if step_type == "tool" or su.get("tool_info"):
                    tool_calls_count += 1
                    ti = su.get("tool_info") or {}
                    entry["tool_name"] = su.get("tool_name") or ti.get("name")
                    entry["parameters"] = ti.get("parameters")
                    out = ti.get("output")
                    entry["output_preview"] = (str(out)[:1500] if out is not None else "")
                    if ti.get("error"):
                        entry["error"] = ti["error"]
                    steps.append(entry)
                elif step_type == "agent_response":
                    entry["text_preview"] = (su.get("text_delta") or "")[:1000]
                    steps.append(entry)
                elif su.get("subagent_info"):
                    entry["subagent_info"] = su["subagent_info"]
                    steps.append(entry)
        elif ev_type == "result":
            result_payload = ev.get("result") or {}
            conversation_id = result_payload.get("conversation_id") or conversation_id

    if result_payload is None:
        return {
            "conversation_id": conversation_id,
            "status": "ERROR",
            "response": "".join(text_chunks),
            "structured_output": None,
            "error": "No terminal result event received from agy stream-json",
            "usage": {},
            "duration_seconds": 0.0,
            "tool_calls_count": tool_calls_count,
            "steps": steps,
        }

    return {
        "conversation_id": conversation_id,
        "status": result_payload.get("status", "ERROR"),
        "response": result_payload.get("response", "".join(text_chunks)),
        "structured_output": result_payload.get("structured_output"),
        "error": result_payload.get("error"),
        "usage": result_payload.get("usage") or {},
        "duration_seconds": float(result_payload.get("duration_seconds") or 0.0),
        "tool_calls_count": tool_calls_count,
        "steps": steps,
    }


def _flatten_claude_tool_content(content: Any) -> str:
    """Flatten Claude tool_result content (string or list of content blocks) into text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or item))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return str(content)


def parse_claude_stream_json_events(lines: list[str]) -> dict:
    """
    Parse NDJSON events from `claude -p --output-format stream-json --verbose`.
    Produces the exact same normalized dict schema as `parse_stream_json_events`
    so dashboard trajectories, DB telemetry, and structured_output work identically.
    """
    session_id = ""
    steps: list[dict] = []
    tool_steps_by_id: dict[str, dict] = {}
    tool_calls_count = 0
    step_idx = 0
    text_chunks: list[str] = []
    result_ev: Optional[dict] = None

    for raw in lines:
        line = (raw or "").strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue

        ev_type = ev.get("type")
        if ev.get("session_id"):
            session_id = str(ev["session_id"])

        if ev_type == "assistant":
            msg = ev.get("message") or {}
            for blk in msg.get("content") or []:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "tool_use":
                    step_idx += 1
                    tool_calls_count += 1
                    entry: dict[str, Any] = {
                        "step_index": step_idx,
                        "step_type": "tool",
                        "tool_name": blk.get("name") or "",
                        "parameters": blk.get("input"),
                        "output_preview": "",
                    }
                    tid = blk.get("id")
                    if tid:
                        tool_steps_by_id[str(tid)] = entry
                    steps.append(entry)
                elif btype == "text":
                    txt = str(blk.get("text") or "")
                    if txt:
                        text_chunks.append(txt)
                        step_idx += 1
                        steps.append({
                            "step_index": step_idx,
                            "step_type": "agent_response",
                            "text_preview": txt[:1000],
                        })
        elif ev_type == "user":
            msg = ev.get("message") or {}
            for blk in msg.get("content") or []:
                if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                    continue
                tid = str(blk.get("tool_use_id") or "")
                out_text = _flatten_claude_tool_content(blk.get("content"))
                target_step = tool_steps_by_id.get(tid)
                if target_step is not None:
                    target_step["output_preview"] = out_text[:1500]
                    if blk.get("is_error"):
                        target_step["error"] = out_text[:500]
        elif ev_type == "result":
            result_ev = ev

    if result_ev is None:
        return {
            "conversation_id": session_id,
            "status": "ERROR",
            "response": "".join(text_chunks),
            "structured_output": None,
            "error": "No terminal result event received from claude stream-json",
            "usage": {},
            "model": "",
            "duration_seconds": 0.0,
            "tool_calls_count": tool_calls_count,
            "steps": steps,
        }

    is_err = bool(result_ev.get("is_error")) or result_ev.get("subtype") != "success"
    resp_text = str(result_ev.get("result") or "".join(text_chunks))
    structured = result_ev.get("structured_output")
    if not isinstance(structured, dict):
        structured = None

    raw_usage = result_ev.get("usage") or {}
    in_tok = int(raw_usage.get("input_tokens") or 0) + int(raw_usage.get("cache_creation_input_tokens") or 0)
    out_tok = int(raw_usage.get("output_tokens") or 0)
    cache_read = int(raw_usage.get("cache_read_input_tokens") or 0)
    out_details = raw_usage.get("output_tokens_details") or {}
    think_tok = int(out_details.get("thinking_tokens") or 0) if isinstance(out_details, dict) else 0
    usage = {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "thinking_tokens": think_tok,
        "cache_read_tokens": cache_read,
        "total_tokens": in_tok + out_tok,
    }

    model_usage = result_ev.get("modelUsage") or {}
    resolved_model = next(iter(model_usage.keys()), "") if isinstance(model_usage, dict) else ""

    err_msg = None
    if is_err:
        errs = result_ev.get("errors")
        if isinstance(errs, list) and errs:
            err_msg = "; ".join(str(x) for x in errs[:3])
        else:
            err_msg = resp_text or str(result_ev.get("subtype") or "Claude CLI error")

    return {
        "conversation_id": session_id,
        "status": "ERROR" if is_err else "SUCCESS",
        "response": resp_text,
        "structured_output": structured,
        "error": err_msg,
        "usage": usage,
        "model": resolved_model,
        "duration_seconds": round(float(result_ev.get("duration_ms") or 0.0) / 1000.0, 2),
        "tool_calls_count": tool_calls_count,
        "steps": steps,
    }


def _flatten_codex_mcp_result(res: Any) -> str:
    """Flatten Codex `mcp_tool_call` item.result payload into a compact text preview."""
    if res is None:
        return ""
    if isinstance(res, str):
        return res
    if isinstance(res, dict):
        content = res.get("content")
        if isinstance(content, list):
            parts = []
            for blk in content:
                if isinstance(blk, dict):
                    parts.append(str(blk.get("text") or blk.get("content") or blk))
                else:
                    parts.append(str(blk))
            return "\n".join(parts)
        if res.get("structured_content") is not None:
            return json.dumps(res["structured_content"], default=str)
        return json.dumps(res, default=str)
    return str(res)


def parse_codex_jsonl_events(lines: list[str]) -> dict:
    """
    Parse JSONL events from `codex exec --json` / `codex exec resume --json`.
    Produces the exact same normalized dict schema as `parse_stream_json_events`
    and `parse_claude_stream_json_events` so dashboard trajectories, DB telemetry,
    and structured_output work identically across Gemini, Claude, and Codex.
    """
    thread_id = ""
    steps: list[dict] = []
    tool_calls_count = 0
    step_idx = 0
    text_chunks: list[str] = []
    turn_completed = False
    turn_failed_err: Optional[str] = None
    last_error: Optional[str] = None
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "cache_read_tokens": 0,
        "total_tokens": 0,
    }

    for raw in lines:
        line = (raw or "").strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue

        ev_type = ev.get("type")
        if ev_type == "thread.started":
            thread_id = str(ev.get("thread_id") or thread_id)
        elif ev_type == "item.completed":
            item = ev.get("item") or {}
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "mcp_tool_call":
                step_idx += 1
                tool_calls_count += 1
                srv = str(item.get("server") or "trading-mcp")
                tname = str(item.get("tool") or "")
                entry: dict[str, Any] = {
                    "step_index": step_idx,
                    "step_type": "tool",
                    "tool_name": f"mcp_{srv}_{tname}" if tname else srv,
                    "parameters": item.get("arguments"),
                    "output_preview": _flatten_codex_mcp_result(item.get("result"))[:1500],
                }
                if item.get("error") or item.get("status") == "failed":
                    err_obj = item.get("error")
                    entry["error"] = (
                        err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj or "MCP tool failed")
                    )[:500]
                steps.append(entry)
            elif itype == "web_search":
                step_idx += 1
                tool_calls_count += 1
                steps.append({
                    "step_index": step_idx,
                    "step_type": "tool",
                    "tool_name": "web_search",
                    "parameters": {"query": item.get("query") or item.get("action") or ""},
                    "output_preview": str(item.get("result") or item.get("status") or "")[:1000],
                })
            elif itype == "command_execution":
                step_idx += 1
                tool_calls_count += 1
                steps.append({
                    "step_index": step_idx,
                    "step_type": "tool",
                    "tool_name": "shell",
                    "parameters": {"command": item.get("command")},
                    "output_preview": str(item.get("aggregated_output") or "")[:1000],
                })
            elif itype in ("agent_message", "message"):
                txt = str(item.get("text") or "")
                if not txt and isinstance(item.get("content"), list):
                    txt = "\n".join(
                        str(b.get("text") or "") for b in item["content"] if isinstance(b, dict) and b.get("text")
                    )
                if txt:
                    text_chunks.append(txt)
                    step_idx += 1
                    steps.append({
                        "step_index": step_idx,
                        "step_type": "agent_response",
                        "text_preview": txt[:1000],
                    })
        elif ev_type == "turn.completed":
            turn_completed = True
            u = ev.get("usage") or {}
            if isinstance(u, dict):
                in_tok = int(u.get("input_tokens") or 0)
                cached_tok = int(u.get("cached_input_tokens") or 0)
                out_tok = int(u.get("output_tokens") or 0)
                think_tok = int(u.get("reasoning_output_tokens") or u.get("thinking_tokens") or 0)
                usage = {
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "thinking_tokens": think_tok,
                    "cache_read_tokens": cached_tok,
                    "total_tokens": in_tok + out_tok,
                }
        elif ev_type == "turn.failed":
            err = ev.get("error") or {}
            turn_failed_err = (
                err.get("message") if isinstance(err, dict) else str(err or "Codex turn failed")
            )
        elif ev_type == "error":
            last_error = str(ev.get("message") or ev.get("error") or "Codex stream error")

    resp_text = text_chunks[-1] if text_chunks else ""
    if turn_completed and not turn_failed_err:
        return {
            "conversation_id": thread_id,
            "status": "SUCCESS",
            "response": resp_text,
            "structured_output": None,
            "error": None,
            "usage": usage,
            "duration_seconds": 0.0,
            "tool_calls_count": tool_calls_count,
            "steps": steps,
        }

    err_msg = turn_failed_err or last_error or "No turn.completed event received from codex exec --json"
    return {
        "conversation_id": thread_id,
        "status": "ERROR",
        "response": resp_text,
        "structured_output": None,
        "error": err_msg,
        "usage": usage,
        "duration_seconds": 0.0,
        "tool_calls_count": tool_calls_count,
        "steps": steps,
    }


def _extract_json_fallback(text: str) -> Optional[dict]:
    """Extract JSON dict from text response if structured_output was not returned."""
    if not text:
        return None
    s = text.strip()
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    for fence in ("```json", "```"):
        if fence in s:
            try:
                start = s.index(fence) + len(fence)
                end = s.index("```", start)
                parsed = json.loads(s[start:end].strip())
                if isinstance(parsed, dict):
                    return parsed
            except (ValueError, json.JSONDecodeError):
                pass
    first, last = s.find("{"), s.rfind("}")
    if first != -1 and last > first:
        try:
            parsed = json.loads(s[first : last + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            pass
    return None


class AgyAgentRunner:
    """
    Unified Antigravity CLI runner for one-shot and persistent-session agents.
    Handles scoped permissions, trajectory persistence, DB/CSV logging, and circuit breaking.
    """

    def __init__(
        self,
        config: dict,
        db=None,
        llm_logger=None,
        notifier=None,
        email_notifier=None,
        project_root: Optional[str] = None,
        agent_workspace: Optional[str] = None,
        session_id: str = "",
        quota_guard=None,
    ):
        self.config = config
        self.db = db
        self.llm_logger = llm_logger
        self.notifier = notifier
        self.email_notifier = email_notifier
        self.quota_guard = quota_guard
        self.session_id = session_id or datetime.now().strftime("%Y%m%d_%H%M%S")

        self.project_root = project_root or os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        self.agent_workspace = agent_workspace or self.project_root
        runner_cfg = config.get("agent_runner", {}) or {}
        self.primary_provider = str(runner_cfg.get("provider", "agy") or "agy").strip().lower()
        if self.primary_provider not in ("agy", "claude", "codex"):
            self.primary_provider = "agy"

        agy_cfg = config.get("agy", {}) or {}
        self.agy_bin = agy_cfg.get("binary", "agy")
        self.default_model = agy_cfg.get("default_model", "gemini-4-neon-high")
        self.quota_failover_pct = float(agy_cfg.get("quota_failover_pct", 0.0))

        # Primary Claude config (`claude:`) takes precedence over legacy `claude_fallback:`
        claude_primary_cfg = config.get("claude", {}) or {}
        claude_fb_cfg = config.get("claude_fallback", {}) or {}
        claude_cfg = {**claude_fb_cfg, **claude_primary_cfg}
        self.claude_fallback_enabled = (
            bool(claude_fb_cfg.get("enabled", False)) if self.primary_provider == "agy" else False
        )
        self.claude_bin = claude_cfg.get("binary", "claude")
        self.claude_default_model = claude_cfg.get("default_model", "sonnet")
        self.claude_effort = claude_cfg.get("effort", "high")
        self.claude_models: dict[str, str] = {
            **dict(claude_fb_cfg.get("models") or {}),
            **dict(claude_primary_cfg.get("models") or {}),
        }

        codex_cfg = config.get("codex", {}) or {}
        self.codex_bin = codex_cfg.get("binary", "codex")
        self.codex_default_model = codex_cfg.get("default_model", "gpt-6.3-astra")
        self.codex_reasoning_effort = codex_cfg.get("reasoning_effort", "max")
        self.codex_web_search = str(codex_cfg.get("web_search", "live") or "live")
        self.codex_models: dict[str, str] = dict(codex_cfg.get("models") or {})

        self.log_dir = config.get("logging", {}).get("log_dir", "logs")
        if not os.path.isabs(self.log_dir):
            self.log_dir = os.path.join(self.project_root, self.log_dir)

        self.circuit_breaker = AgyCircuitBreaker(config, notifier, email_notifier)
        self._traj_seq = 0
        self._seq_lock = threading.Lock()
        self._role_settings_cache: dict[str, str] = {}
        self._role_prompt_cache: dict[str, str] = {}
        self._failover_notified_dates: set[str] = set()
        self._transient_notified_dates: set[str] = set()
        self._provider_exhausted_notified_dates: set[str] = set()
        self._consecutive_transient_failures: int = 0

    def should_prefer_claude_fallback(self) -> tuple[bool, str]:
        """Return (True, reason) when Claude Code fallback should be used instead of `agy`."""
        if not self.claude_fallback_enabled:
            return False, ""
        if not self.quota_guard:
            return False, ""
        quota = self.quota_guard.get_last_status()
        if quota is None:
            try:
                quota = self.quota_guard.check_quota(save_snapshot=False)
            except Exception:
                return False, ""
        if not quota.auth_ok:
            return True, f"agy auth unavailable ({quota.alert_level})"
        if quota.is_exhausted:
            return True, f"agy Gemini quota exhausted (5h={quota.five_hour_pct}%, wk={quota.weekly_pct}%)"
        min_pct = quota.min_remaining_pct
        if min_pct is not None and min_pct <= self.quota_failover_pct:
            return True, f"agy Gemini quota {min_pct}% <= {self.quota_failover_pct}% failover threshold"
        return False, ""

    @staticmethod
    def _classify_failover_kind(run: AgyAgentRun) -> str:
        """Distinguish quota/auth exhaustion from a single-turn timeout or transient CLI error."""
        if run.status == "EXHAUSTED":
            return "quota"
        low = (run.error_message or "").lower()
        if any(tok in low for tok in ("quota", "exhausted", "rate limit", "auth", "unauthorized", "login")):
            return "quota"
        return "transient"

    def _turn_mutated_orders(self, started_at: datetime) -> list[dict]:
        """Return any trades/orders recorded in DB since `started_at` (guards against double-replaying a timed-out PM turn)."""
        if not self.db:
            return []
        try:
            rows = self.db.fetchall(
                "SELECT id, symbol, transaction_type, quantity, product, status "
                "FROM trades WHERE timestamp >= ? ORDER BY id ASC",
                (started_at.strftime("%Y-%m-%d %H:%M:%S"),),
            )
            return [dict(r) for r in (rows or [])]
        except Exception:
            return []

    def _notify_failover_once(self, reason: str, kind: str = "quota") -> None:
        """
        Send at most one failover notification per trading date.
          - kind='quota': immediate once-per-day email + Telegram alert on quota/auth exhaustion.
          - kind='transient': single-turn timeout/CLI error while Gemini quota is healthy;
            logs warning on first occurrence and only emails on >=2 consecutive transient failures
            under a distinct non-quota subject so the operator is never misled.
        """
        today = datetime.now().strftime("%Y-%m-%d")
        if kind != "quota":
            self._consecutive_transient_failures += 1
            if self._consecutive_transient_failures < 2:
                logger.warning(
                    f"Single-turn agy transient fallback ({reason}); Gemini quota healthy — "
                    f"suppressing quota failover email."
                )
                return
            if today in self._transient_notified_dates:
                return
            self._transient_notified_dates.add(today)
            msg = (
                f"Repeated transient Antigravity CLI turn failures ({self._consecutive_transient_failures} in a row); "
                f"falling back affected turn(s) to Claude Code CLI.\n"
                f"Note: Gemini quota is NOT exhausted — next turn will still attempt Gemini 4 Neon.\n"
                f"Latest reason: {reason}"
            )
            logger.warning(msg)
            if self.email_notifier:
                try:
                    self.email_notifier.send_email("[AI Trading Bot] Transient Turn Fallback -> Claude Code", msg)
                except Exception:
                    pass
            return

        if today in self._failover_notified_dates:
            return
        self._failover_notified_dates.add(today)
        msg = (
            f"Multi-provider failover active: switching runs from Antigravity CLI (Gemini) "
            f"to Claude Code CLI (Anthropic Max subscription).\n"
            f"Reason: {reason}\n"
            f"Will automatically return to Gemini 4 Neon once Antigravity quota recovers."
        )
        logger.warning(msg)
        if self.notifier:
            try:
                self.notifier.send_message(msg)
            except Exception:
                pass
        if self.email_notifier:
            try:
                self.email_notifier.send_email("[AI Trading Bot] Failover Active -> Claude Code", msg)
            except Exception:
                pass

    def _get_claude_model(self, agent_name: str) -> str:
        return self.claude_models.get(agent_name, self.claude_default_model)

    def _load_claude_system_prompt(self, agent_name: str) -> str:
        """Read `.agents/agents/<role>/agent.md`, strip YAML frontmatter, adapt tool names for Claude."""
        if agent_name in self._role_prompt_cache:
            return self._role_prompt_cache[agent_name]
        md_path = os.path.join(self.agent_workspace, ".agents", "agents", agent_name, "agent.md")
        body = ""
        if os.path.exists(md_path):
            with open(md_path, "r", encoding="utf-8") as f:
                raw = f.read()
            if raw.startswith("---"):
                parts = raw.split("---", 2)
                body = parts[2].strip() if len(parts) >= 3 else raw.strip()
            else:
                body = raw.strip()
        if not body:
            body = f"You are the {agent_name} agent for an Indian equity trading desk."
        body += (
            "\n\nTool environment note: Your web research tools are `WebSearch` and `WebFetch`, "
            "and all trading/market/portfolio tools are exposed via the `trading-mcp` MCP server."
        )
        self._role_prompt_cache[agent_name] = body
        return body

    @staticmethod
    def _load_json_schema_str(json_schema: Optional[str]) -> Optional[str]:
        if not json_schema:
            return None
        s = json_schema.strip()
        if os.path.isfile(s):
            try:
                with open(s, "r", encoding="utf-8") as f:
                    return json.dumps(json.load(f), separators=(",", ":"))
            except Exception as e:
                logger.warning(f"Failed loading JSON schema file {s}: {e}")
                return None
        return s

    @staticmethod
    def _claude_disallowed_tools(agent_name: str) -> list[str]:
        denied = []
        for tool in ROLE_DENY_MCP_TOOLS.get(agent_name, []):
            if tool.startswith("mcp_trading-mcp_"):
                denied.append("mcp__trading-mcp__" + tool[len("mcp_trading-mcp_"):])
            else:
                denied.append(tool)
        return denied

    def _run_claude_once(
        self,
        agent_name: str,
        prompt: str,
        json_schema: Optional[str] = None,
        timeout_seconds: int = 300,
        trigger_reason: str = "scheduled",
        resume_session_id: Optional[str] = None,
        persist_session: bool = False,
    ) -> AgyAgentRun:
        """Execute one headless Claude Code CLI run (Anthropic Max OAuth, zero API calls)."""
        chosen_model = self._get_claude_model(agent_name)
        run = AgyAgentRun(
            agent_name=agent_name,
            model=chosen_model,
            provider="claude",
            started_at=datetime.now(),
            trigger_reason=trigger_reason,
        )

        claude_mcp_cfg = os.path.join(self.agent_workspace, ".claude", "mcp_config.json")
        sys_prompt = self._load_claude_system_prompt(agent_name)
        denied_mcp = self._claude_disallowed_tools(agent_name)

        cmd = [
            self.claude_bin,
            "-p",
            "--model", chosen_model,
            "--effort", self.claude_effort,
            "--output-format", "stream-json",
            "--verbose",
            "--tools", "WebSearch,WebFetch",
            "--allowedTools", "WebSearch,WebFetch,mcp__trading-mcp__*",
            "--permission-mode", "dontAsk",
            "--disable-slash-commands",
            "--system-prompt", sys_prompt,
        ]
        if os.path.exists(claude_mcp_cfg):
            cmd.extend(["--mcp-config", claude_mcp_cfg, "--strict-mcp-config"])
        if denied_mcp:
            cmd.extend(["--disallowedTools", ",".join(denied_mcp)])
        schema_str = self._load_json_schema_str(json_schema)
        if schema_str:
            cmd.extend(["--json-schema", schema_str])
        if resume_session_id:
            cmd.extend(["--resume", resume_session_id])
        elif not persist_session:
            cmd.append("--no-session-persistence")

        # Strip ANTHROPIC_API_KEY so Claude Code ALWAYS uses Anthropic Max OAuth subscription
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}

        logger.info(
            f"ClaudeAgent '{agent_name}' starting (model={chosen_model}, effort={self.claude_effort}, "
            f"resume={bool(resume_session_id)}, timeout={timeout_seconds}s, trigger={trigger_reason})"
        )

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=self.agent_workspace,
                env=env,
            )
            timer = threading.Timer(timeout_seconds + 15, self._kill_proc, [proc, f"claude:{agent_name}"])
            timer.start()
            try:
                stdout, stderr = proc.communicate(input=prompt)
                run.stderr = stderr or ""
                run.exit_code = proc.returncode
            finally:
                timer.cancel()

            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)

            parsed = parse_claude_stream_json_events((stdout or "").splitlines())
            run.conversation_id = parsed["conversation_id"]
            if parsed.get("model"):
                run.model = parsed["model"]
            run.response = parsed["response"]
            run.structured_output = parsed["structured_output"] or _extract_json_fallback(run.response)
            run.steps = parsed["steps"]
            run.tool_calls_count = parsed["tool_calls_count"]

            usage = parsed["usage"]
            run.input_tokens = int(usage.get("input_tokens") or 0)
            run.output_tokens = int(usage.get("output_tokens") or 0)
            run.thinking_tokens = int(usage.get("thinking_tokens") or 0)
            run.cache_read_tokens = int(usage.get("cache_read_tokens") or 0)
            run.total_tokens = int(usage.get("total_tokens") or (run.input_tokens + run.output_tokens))

            if proc.returncode == 0 and parsed["status"] == "SUCCESS":
                run.status = "SUCCESS"
            elif proc.returncode in (-9, 137):
                run.status = "TIMEOUT"
                run.error_message = f"Claude CLI timed out after {timeout_seconds}s"
            else:
                err_txt = str(parsed.get("error") or run.stderr or f"Exit code {proc.returncode}")
                low = err_txt.lower()
                if any(
                    k in low
                    for k in (
                        "rate limit", "usage limit", "limit reached", "hit your limit",
                        "weekly limit", "5-hour", "usage cap", "quota", "overloaded",
                        "insufficient_quota", "out of extra usage", "resets at",
                    )
                ):
                    run.status = "EXHAUSTED"
                else:
                    run.status = "ERROR"
                run.error_message = err_txt[:500]
        except FileNotFoundError:
            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)
            run.status = "ERROR"
            run.error_message = f"'{self.claude_bin}' CLI not found on PATH."
        except Exception as e:
            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)
            run.status = "ERROR"
            run.error_message = str(e)[:500]

        return run

    def _notify_provider_exhausted_once(self, provider: str, reason: str) -> None:
        """Send at most one rate-limit/quota alert per trading day for strict single-provider bots."""
        today = datetime.now().strftime("%Y-%m-%d")
        key = f"{today}:{provider}"
        if key in self._provider_exhausted_notified_dates:
            return
        self._provider_exhausted_notified_dates.add(key)
        msg = (
            f"Strict single-provider bot ({provider.upper()}) hit quota/rate limit — skipping affected turn "
            f"(no cross-provider fallback configured to preserve pure benchmark integrity).\n"
            f"Reason: {reason}"
        )
        logger.warning(msg)
        if self.notifier:
            try:
                self.notifier.send_message(msg)
            except Exception:
                pass
        if self.email_notifier:
            try:
                self.email_notifier.send_email(f"[AI Trading Bot] {provider.upper()} Quota / Rate Limit", msg)
            except Exception:
                pass

    def _get_codex_model(self, agent_name: str) -> str:
        return self.codex_models.get(agent_name, self.codex_default_model)

    @staticmethod
    def _codex_disabled_mcp_tools(agent_name: str) -> list[str]:
        denied = []
        for tool in ROLE_DENY_MCP_TOOLS.get(agent_name, []):
            if tool.startswith("mcp_trading-mcp_"):
                denied.append(tool[len("mcp_trading-mcp_"):])
            else:
                denied.append(tool)
        return denied

    def _load_codex_mcp_meta(self) -> tuple[str, str]:
        """Read localhost MCP URL & per-boot Bearer token written by TradingMCPServer."""
        meta_path = os.path.join(self.agent_workspace, ".codex", "mcp_meta.json")
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return str(data.get("url") or ""), str(data.get("auth_token") or "")
            except Exception as e:
                logger.warning(f"Failed reading Codex MCP metadata {meta_path}: {e}")
        return "", ""

    def _load_codex_system_prompt(self, agent_name: str) -> str:
        """Read `.agents/agents/<role>/agent.md` body and adapt tool notes for Codex CLI."""
        cache_key = f"codex:{agent_name}"
        if cache_key in self._role_prompt_cache:
            return self._role_prompt_cache[cache_key]
        md_path = os.path.join(self.agent_workspace, ".agents", "agents", agent_name, "agent.md")
        body = ""
        if os.path.exists(md_path):
            with open(md_path, "r", encoding="utf-8") as f:
                raw = f.read()
            if raw.startswith("---"):
                parts = raw.split("---", 2)
                body = parts[2].strip() if len(parts) >= 3 else raw.strip()
            else:
                body = raw.strip()
        if not body:
            body = f"You are the {agent_name} agent for an Indian equity trading desk."
        body += (
            "\n\nTool environment note: Use your native `web_search` tool for live web research "
            "(whenever the instructions mention `search_web`), and use the `trading-mcp` MCP server "
            "for all market, portfolio, research-cache, playbook, and order tools. "
            "Do NOT run shell commands or inspect/edit local files."
        )
        self._role_prompt_cache[cache_key] = body
        return body

    def _run_codex_once(
        self,
        agent_name: str,
        prompt: str,
        json_schema: Optional[str] = None,
        timeout_seconds: int = 360,
        trigger_reason: str = "scheduled",
        resume_session_id: Optional[str] = None,
        persist_session: bool = False,
    ) -> AgyAgentRun:
        """Execute one headless OpenAI Codex CLI run (ChatGPT/Codex OAuth subscription, zero API calls)."""
        chosen_model = self._get_codex_model(agent_name)
        run = AgyAgentRun(
            agent_name=agent_name,
            model=chosen_model,
            provider="codex",
            started_at=datetime.now(),
            trigger_reason=trigger_reason,
        )

        mcp_url, mcp_token = self._load_codex_mcp_meta()
        disabled_tools = self._codex_disabled_mcp_tools(agent_name)

        # Build isolated per-invocation config overrides (zero cross-experiment bleed)
        cfg_args: list[str] = [
            "-c", 'approval_policy="never"',
            "-c", 'sandbox_mode="read-only"',
            "-c", f'model_reasoning_effort={json.dumps(self.codex_reasoning_effort)}',
            "-c", f'web_search={json.dumps(self.codex_web_search)}',
        ]
        if mcp_url:
            cfg_args.extend([
                "-c", f'mcp_servers.trading-mcp.url={json.dumps(mcp_url)}',
                "-c", 'mcp_servers.trading-mcp.bearer_token_env_var="TRADING_MCP_TOKEN"',
                "-c", 'mcp_servers.trading-mcp.default_tools_approval_mode="approve"',
                "-c", "mcp_servers.trading-mcp.tool_timeout_sec=120",
            ])
            if disabled_tools:
                cfg_args.extend([
                    "-c", f"mcp_servers.trading-mcp.disabled_tools={json.dumps(disabled_tools)}",
                ])

        if resume_session_id:
            cmd = [
                self.codex_bin, "exec", "resume",
                *cfg_args,
                "-m", chosen_model,
                "--skip-git-repo-check",
                "--trust",
                "--json",
                resume_session_id,
                "-",
            ]
            full_prompt = prompt
        else:
            cmd = [
                self.codex_bin, "exec",
                *cfg_args,
                "-m", chosen_model,
                "--no-subagents",
                "--skip-git-repo-check",
                "--trust",
                "--json",
            ]
            if not persist_session:
                cmd.append("--ephemeral")
            cmd.append("-")

            sys_prompt = self._load_codex_system_prompt(agent_name)
            full_prompt = f"<role_instructions>\n{sys_prompt}\n</role_instructions>\n\n{prompt}"

        schema_str = self._load_json_schema_str(json_schema)
        if schema_str:
            full_prompt += (
                "\n\nRespond ONLY with a single valid JSON object matching this schema "
                f"(no markdown prose outside JSON):\n{schema_str}"
            )

        # Strip OPENAI_API_KEY so Codex ALWAYS uses ChatGPT/Codex OAuth subscription (~/.codex/auth.json)
        env = {k: v for k, v in os.environ.items() if k != "OPENAI_API_KEY"}
        if mcp_token:
            env["TRADING_MCP_TOKEN"] = mcp_token

        logger.info(
            f"CodexAgent '{agent_name}' starting (model={chosen_model}, effort={self.codex_reasoning_effort}, "
            f"resume={bool(resume_session_id)}, timeout={timeout_seconds}s, trigger={trigger_reason})"
        )

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=self.agent_workspace,
                env=env,
            )
            timer = threading.Timer(timeout_seconds + 15, self._kill_proc, [proc, f"codex:{agent_name}"])
            timer.start()
            try:
                stdout, stderr = proc.communicate(input=full_prompt)
                run.stderr = stderr or ""
                run.exit_code = proc.returncode
            finally:
                timer.cancel()

            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)

            parsed = parse_codex_jsonl_events((stdout or "").splitlines())
            run.conversation_id = parsed["conversation_id"]
            run.response = parsed["response"]
            run.structured_output = parsed["structured_output"] or _extract_json_fallback(run.response)
            run.steps = parsed["steps"]
            run.tool_calls_count = parsed["tool_calls_count"]

            usage = parsed["usage"]
            run.input_tokens = int(usage.get("input_tokens") or 0)
            run.output_tokens = int(usage.get("output_tokens") or 0)
            run.thinking_tokens = int(usage.get("thinking_tokens") or 0)
            run.cache_read_tokens = int(usage.get("cache_read_tokens") or 0)
            run.total_tokens = int(usage.get("total_tokens") or (run.input_tokens + run.output_tokens))

            if proc.returncode == 0 and parsed["status"] == "SUCCESS":
                run.status = "SUCCESS"
            elif proc.returncode in (-9, 137):
                run.status = "TIMEOUT"
                run.error_message = f"Codex CLI timed out after {timeout_seconds}s"
            else:
                err_txt = str(parsed.get("error") or run.stderr or f"Exit code {proc.returncode}")
                low = err_txt.lower()
                if any(
                    k in low
                    for k in (
                        "rate limit", "usage limit", "limit reached", "hit your limit",
                        "weekly limit", "5-hour", "usage cap", "quota", "too many requests",
                        "429", "insufficient_quota", "resets at",
                    )
                ):
                    run.status = "EXHAUSTED"
                else:
                    run.status = "ERROR"
                run.error_message = err_txt[:500]
        except FileNotFoundError:
            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)
            run.status = "ERROR"
            run.error_message = f"'{self.codex_bin}' CLI not found on PATH."
        except Exception as e:
            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)
            run.status = "ERROR"
            run.error_message = str(e)[:500]

        return run

    def _get_role_settings_file(self, agent_name: str) -> str:
        """Write a session-only `--settings` JSON file enforcing per-role tool boundaries."""
        if agent_name in self._role_settings_cache and os.path.exists(self._role_settings_cache[agent_name]):
            return self._role_settings_cache[agent_name]

        deny = list(ALWAYS_DENY_TOOLS) + list(ROLE_DENY_MCP_TOOLS.get(agent_name, []))
        settings = {
            "toolPermission": "always-proceed",
            "disableSlashCommands": True,
            "permissions": {
                "deny": deny,
            },
        }
        tmp_dir = os.path.join(self.agent_workspace, ".agents", ".runtime_settings")
        os.makedirs(tmp_dir, exist_ok=True)
        path = os.path.join(tmp_dir, f"{agent_name}_settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
        self._role_settings_cache[agent_name] = path
        return path

    def run_agent(
        self,
        agent_name: str,
        prompt: str,
        model: Optional[str] = None,
        json_schema: Optional[str] = None,
        timeout_seconds: int = 300,
        trigger_reason: str = "scheduled",
        call_type: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> AgyAgentRun:
        """
        Execute a headless agent run routed by `self.primary_provider`:
          - `claude`: Strict Claude Code CLI (Anthropic Max OAuth, zero fallback)
          - `codex`: Strict OpenAI Codex CLI (ChatGPT/Codex OAuth, zero fallback)
          - `agy`: Antigravity CLI (`agy`) primary + optional Claude Code fallback
        """
        if self.primary_provider == "claude":
            run = self._run_claude_once(
                agent_name=agent_name,
                prompt=prompt,
                json_schema=json_schema,
                timeout_seconds=timeout_seconds,
                trigger_reason=trigger_reason,
                persist_session=False,
            )
            if run.status == "SUCCESS":
                self.circuit_breaker.record_success()
            else:
                if run.status == "EXHAUSTED":
                    self._notify_provider_exhausted_once("claude", run.error_message or "rate limit")
                self.circuit_breaker.record_failure(run.error_message or run.status)
            self._record_run(run, prompt, call_type=call_type or agent_name.upper())
            logger.info(
                f"ClaudeAgent '{agent_name}' finished: {run.status} ({run.duration_seconds:.1f}s, "
                f"model={run.model}, tools={run.tool_calls_count}, tok={run.input_tokens}+{run.output_tokens}, cache={run.cache_read_tokens})"
            )
            return run

        if self.primary_provider == "codex":
            run = self._run_codex_once(
                agent_name=agent_name,
                prompt=prompt,
                json_schema=json_schema,
                timeout_seconds=timeout_seconds,
                trigger_reason=trigger_reason,
                persist_session=False,
            )
            if run.status == "SUCCESS":
                self.circuit_breaker.record_success()
            else:
                if run.status == "EXHAUSTED":
                    self._notify_provider_exhausted_once("codex", run.error_message or "rate limit")
                self.circuit_breaker.record_failure(run.error_message or run.status)
            self._record_run(run, prompt, call_type=call_type or agent_name.upper())
            logger.info(
                f"CodexAgent '{agent_name}' finished: {run.status} ({run.duration_seconds:.1f}s, "
                f"model={run.model}, tools={run.tool_calls_count}, tok={run.input_tokens}+{run.output_tokens}, cache={run.cache_read_tokens})"
            )
            return run

        prefer_claude, reason = self.should_prefer_claude_fallback()
        if prefer_claude:
            self._notify_failover_once(reason)
            run = self._run_claude_once(
                agent_name=agent_name,
                prompt=prompt,
                json_schema=json_schema,
                timeout_seconds=timeout_seconds,
                trigger_reason=trigger_reason,
                persist_session=False,
            )
            if run.status == "SUCCESS":
                self.circuit_breaker.record_success()
            else:
                self.circuit_breaker.record_failure(run.error_message or run.status)
            self._record_run(run, prompt, call_type=call_type or agent_name.upper())
            logger.info(
                f"ClaudeAgent '{agent_name}' finished: {run.status} ({run.duration_seconds:.1f}s, "
                f"model={run.model}, tools={run.tool_calls_count}, tok={run.input_tokens}+{run.output_tokens}, cache={run.cache_read_tokens})"
            )
            return run

        run = self._run_agy_once(
            agent_name=agent_name,
            prompt=prompt,
            model=model,
            json_schema=json_schema,
            timeout_seconds=timeout_seconds,
            trigger_reason=trigger_reason,
            conversation_id=conversation_id,
        )

        # Reactive failover if agy hit quota/error/timeout mid-run
        if run.status != "SUCCESS" and self.claude_fallback_enabled:
            mutated = (
                self._turn_mutated_orders(run.started_at)
                if run.status == "TIMEOUT" and agent_name == "portfolio-manager"
                else []
            )
            if mutated:
                syms = ", ".join(f"{m.get('transaction_type')} {m.get('symbol')} x{m.get('quantity')}" for m in mutated[:5])
                logger.warning(
                    f"agy '{agent_name}' timed out AFTER already executing {len(mutated)} order(s) ({syms}); "
                    f"skipping Claude replay to avoid duplicate trades."
                )
                run.error_message = (
                    f"{run.error_message or 'Timed out'}; skipped Claude replay "
                    f"(already executed: {syms})"
                )[:500]
            else:
                fail_kind = self._classify_failover_kind(run)
                fail_reason = f"agy '{agent_name}' returned {run.status}: {(run.error_message or '')[:160]}"
                logger.warning(f"{fail_reason} — failing over to Claude Code CLI (kind={fail_kind})")
                self._notify_failover_once(fail_reason, kind=fail_kind)
                fb_run = self._run_claude_once(
                    agent_name=agent_name,
                    prompt=prompt,
                    json_schema=json_schema,
                    timeout_seconds=timeout_seconds,
                    trigger_reason=trigger_reason,
                    persist_session=False,
                )
                if fb_run.status == "SUCCESS":
                    self.circuit_breaker.record_success()
                    self._record_run(fb_run, prompt, call_type=call_type or agent_name.upper())
                    logger.info(
                        f"ClaudeAgent fallback '{agent_name}' succeeded: ({fb_run.duration_seconds:.1f}s, "
                        f"model={fb_run.model}, tools={fb_run.tool_calls_count})"
                    )
                    return fb_run
                # Both failed — record failure and return fallback error context
                fb_run.error_message = f"agy({run.error_message}) | claude({fb_run.error_message})"[:500]
                self.circuit_breaker.record_failure(fb_run.error_message)
                self._record_run(fb_run, prompt, call_type=call_type or agent_name.upper())
                return fb_run

        if run.status == "SUCCESS":
            self._consecutive_transient_failures = 0
            self.circuit_breaker.record_success()
        else:
            if run.status == "EXHAUSTED" and not self.claude_fallback_enabled:
                self._notify_provider_exhausted_once("agy", run.error_message or "Gemini quota exhausted")
            self.circuit_breaker.record_failure(run.error_message or run.status)

        self._record_run(run, prompt, call_type=call_type or agent_name.upper())
        logger.info(
            f"AgyAgent '{agent_name}' finished: {run.status} ({run.duration_seconds:.1f}s, "
            f"tools={run.tool_calls_count}, tok={run.input_tokens}+{run.output_tokens}, cache={run.cache_read_tokens})"
        )
        return run

    def _run_agy_once(
        self,
        agent_name: str,
        prompt: str,
        model: Optional[str] = None,
        json_schema: Optional[str] = None,
        timeout_seconds: int = 300,
        trigger_reason: str = "scheduled",
        conversation_id: Optional[str] = None,
    ) -> AgyAgentRun:
        """Execute a single headless `agy -p` run (without recording or failing over)."""
        chosen_model = model or self.default_model
        run = AgyAgentRun(
            agent_name=agent_name,
            model=chosen_model,
            provider="agy",
            started_at=datetime.now(),
            trigger_reason=trigger_reason,
        )

        settings_file = self._get_role_settings_file(agent_name)
        cmd = [
            self.agy_bin,
            "-p", prompt,
            "--agent", agent_name,
            "--model", chosen_model,
            "--output-format", "stream-json",
            "--print-timeout", f"{int(timeout_seconds)}s",
            "--settings", settings_file,
        ]
        if json_schema:
            cmd.extend(["--json-schema", json_schema])
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])

        logger.info(
            f"AgyAgent '{agent_name}' starting (model={chosen_model}, timeout={timeout_seconds}s, trigger={trigger_reason})"
        )

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=self.agent_workspace,
            )
            timer = threading.Timer(timeout_seconds + 15, self._kill_proc, [proc, agent_name])
            timer.start()
            try:
                stdout, stderr = proc.communicate()
                run.stderr = stderr or ""
                run.exit_code = proc.returncode
            finally:
                timer.cancel()

            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)

            parsed = parse_stream_json_events((stdout or "").splitlines())
            run.conversation_id = parsed["conversation_id"]
            run.response = parsed["response"]
            run.structured_output = parsed["structured_output"] or _extract_json_fallback(run.response)
            run.steps = parsed["steps"]
            run.tool_calls_count = parsed["tool_calls_count"]

            usage = parsed["usage"]
            run.input_tokens = int(usage.get("input_tokens") or 0)
            run.output_tokens = int(usage.get("output_tokens") or 0)
            run.thinking_tokens = int(usage.get("thinking_tokens") or 0)
            run.cache_read_tokens = int(usage.get("cache_read_tokens") or 0)
            run.total_tokens = int(usage.get("total_tokens") or (run.input_tokens + run.output_tokens))

            if proc.returncode == 0 and parsed["status"] == "SUCCESS":
                run.status = "SUCCESS"
            elif proc.returncode in (-9, 137) or "timeout" in str(parsed.get("error") or "").lower():
                run.status = "TIMEOUT"
                run.error_message = parsed.get("error") or f"Timed out after {timeout_seconds}s"
            else:
                err_txt = str(parsed.get("error") or run.stderr or f"Exit code {proc.returncode}")
                if "quota" in err_txt.lower() or "exhausted" in err_txt.lower() or "rate limit" in err_txt.lower():
                    run.status = "EXHAUSTED"
                else:
                    run.status = "ERROR"
                run.error_message = err_txt[:500]

        except FileNotFoundError:
            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)
            run.status = "ERROR"
            run.error_message = f"'{self.agy_bin}' CLI not found on PATH."
        except Exception as e:
            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)
            run.status = "ERROR"
            run.error_message = str(e)[:500]

        return run

    def run_agents_parallel(self, specs: list[dict], max_concurrent: int = 3) -> list[AgyAgentRun]:
        """Run multiple independent one-shot agents in parallel."""
        results: list[AgyAgentRun] = []
        with ThreadPoolExecutor(max_workers=max(1, max_concurrent)) as pool:
            futs = {pool.submit(self.run_agent, **spec): spec.get("agent_name", "unknown") for spec in specs}
            for fut in as_completed(futs):
                name = futs[fut]
                try:
                    results.append(fut.result())
                except Exception as e:
                    logger.error(f"Parallel agent '{name}' raised: {e}")
                    results.append(AgyAgentRun(
                        agent_name=name,
                        model=self.default_model,
                        started_at=datetime.now(),
                        finished_at=datetime.now(),
                        status="ERROR",
                        error_message=str(e)[:500],
                    ))
        return results

    def create_persistent_session(
        self,
        agent_name: str = "portfolio-manager",
        model: Optional[str] = None,
        max_turns: int = 12,
        turn_timeout_seconds: int = 360,
    ) -> "AgyPersistentSession":
        """Create a persistent daily `stream-json` session for multi-turn KV cache continuity."""
        return AgyPersistentSession(
            runner=self,
            agent_name=agent_name,
            model=model or self.default_model,
            max_turns=max_turns,
            turn_timeout_seconds=turn_timeout_seconds,
        )

    def _record_run(self, run: AgyAgentRun, prompt: str, call_type: str) -> None:
        """Persist trajectory JSON, `agent_runs` row, and `llm_calls` telemetry."""
        traj_path = self._save_trajectory(run, prompt)
        run.trajectory_file = traj_path

        # 1. Insert into agent_runs
        if self.db:
            try:
                self.db.execute(
                    """INSERT INTO agent_runs
                       (agent_name, started_at, finished_at, exit_code, duration_seconds,
                        output_summary, status, error_message, conversation_id, model,
                        thinking_tokens, input_tokens, output_tokens, cache_read_tokens,
                        tool_calls_count, trajectory_file, trigger_reason)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run.agent_name,
                        run.started_at.strftime("%Y-%m-%d %H:%M:%S"),
                        run.finished_at.strftime("%Y-%m-%d %H:%M:%S") if run.finished_at else None,
                        run.exit_code,
                        run.duration_seconds,
                        (run.response or "")[:500],
                        run.status,
                        run.error_message,
                        run.conversation_id,
                        run.model,
                        run.thinking_tokens,
                        run.input_tokens,
                        run.output_tokens,
                        run.cache_read_tokens,
                        run.tool_calls_count,
                        traj_path,
                        run.trigger_reason,
                    ),
                )
            except Exception as e:
                logger.error(f"Failed to insert agent_runs: {e}")

        # 2. Mirror into llm_calls so the existing AI Call Log & Logs Browser continue working
        if self.llm_logger:
            try:
                call_id = self.llm_logger.generate_call_id(call_type)
                sys_file, user_file = self.llm_logger.save_prompt(
                    call_id, f"[agy agent: {run.agent_name}]", prompt, call_type=call_type
                )
                resp_dict = {
                    "id": run.conversation_id or call_id,
                    "model": run.model,
                    "stop_reason": run.status,
                    "usage": {
                        "input_tokens": run.input_tokens,
                        "output_tokens": run.output_tokens,
                        "cache_read_input_tokens": run.cache_read_tokens,
                        "cache_creation_input_tokens": 0,
                        "thinking_tokens": run.thinking_tokens,
                    },
                    "content": run.response,
                    "tool_calls_count": run.tool_calls_count,
                    "trajectory_file": traj_path,
                }
                resp_file = self.llm_logger.save_response(call_id, resp_dict)
                if run.structured_output:
                    self.llm_logger.save_parsed_output(run.structured_output)

                market_bias = None
                decisions_count = 0
                actions_summary = None
                if isinstance(run.structured_output, dict):
                    market_bias = (
                        run.structured_output.get("market_bias")
                        or (run.structured_output.get("market_assessment") or {}).get("bias")
                    )
                    actions = run.structured_output.get("actions_taken") or run.structured_output.get("decisions") or []
                    if isinstance(actions, list):
                        decisions_count = len(actions)
                        actions_summary = "; ".join(str(a)[:60] for a in actions[:6]) or None

                self.llm_logger.log_call(
                    call_id=call_id,
                    session_id=self.session_id,
                    model=run.model,
                    call_type=call_type,
                    response=resp_dict,
                    latency_ms=int(run.duration_seconds * 1000),
                    prompt_file=user_file,
                    response_file=resp_file,
                    system_prompt_file=sys_file,
                    market_bias=market_bias,
                    decisions_count=decisions_count,
                    actions_summary=actions_summary,
                    status=run.status,
                    error_message=run.error_message,
                    http_status_code=200 if run.status == "SUCCESS" else 500,
                )
                if self.db:
                    self.db.execute(
                        "UPDATE llm_calls SET thinking_tokens = ?, conversation_id = ?, trajectory_file = ? "
                        "WHERE call_id = ?",
                        (run.thinking_tokens, run.conversation_id, traj_path, call_id),
                    )
            except Exception as e:
                logger.warning(f"Failed mirroring agy run to llm_calls: {e}")

    def _save_trajectory(self, run: AgyAgentRun, prompt: str) -> str:
        """Save full tool trajectory JSON under `logs/<YYYY-MM-DD>/trajectories/`."""
        date_str = run.started_at.strftime("%Y-%m-%d")
        time_str = run.started_at.strftime("%H%M")
        with self._seq_lock:
            self._traj_seq += 1
            seq = self._traj_seq
        traj_dir = os.path.join(self.log_dir, date_str, "trajectories")
        os.makedirs(traj_dir, exist_ok=True)
        fname = f"{seq:03d}_{time_str}_{run.agent_name}.json"
        fpath = os.path.join(traj_dir, fname)

        payload = {
            "agent_name": run.agent_name,
            "provider": run.provider,
            "model": run.model,
            "trigger_reason": run.trigger_reason,
            "conversation_id": run.conversation_id,
            "started_at": run.started_at.isoformat(),
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "duration_seconds": run.duration_seconds,
            "status": run.status,
            "error_message": run.error_message,
            "usage": {
                "input_tokens": run.input_tokens,
                "output_tokens": run.output_tokens,
                "thinking_tokens": run.thinking_tokens,
                "cache_read_tokens": run.cache_read_tokens,
                "total_tokens": run.total_tokens,
            },
            "tool_calls_count": run.tool_calls_count,
            "prompt": prompt,
            "response": run.response,
            "structured_output": run.structured_output,
            "steps": run.steps,
        }
        try:
            with open(fpath, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, default=str)
        except Exception as e:
            logger.warning(f"Failed saving trajectory {fpath}: {e}")
        # Store path relative to project root for clean cross-platform dashboard reads
        return os.path.relpath(fpath, self.project_root).replace("\\", "/")

    @staticmethod
    def _kill_proc(proc: subprocess.Popen, name: str) -> None:
        try:
            proc.kill()
            logger.warning(f"Killed timed-out agy process for '{name}'")
        except Exception:
            pass


class AgyPersistentSession:
    """
    Maintains ONE warm `agy --input-format stream-json --output-format stream-json`
    child process across the trading day so the Portfolio Manager retains intraday
    continuity and gets high KV-cache hit rates.

    Automatically rotates cleanly after `max_turns` turns or on a new trading date.
    Computes exact per-turn token deltas from cumulative session usage counters.
    """

    def __init__(
        self,
        runner: AgyAgentRunner,
        agent_name: str = "portfolio-manager",
        model: str = "gemini-4-neon-high",
        max_turns: int = 12,
        turn_timeout_seconds: int = 360,
    ):
        self.runner = runner
        self.agent_name = agent_name
        self.model = model
        self.max_turns = max_turns
        self.turn_timeout_seconds = turn_timeout_seconds

        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._session_date: Optional[str] = None
        self._turns_used: int = 0
        self._conversation_id: str = ""
        self._prev_usage = {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cache_read_tokens": 0}
        # Claude Code `--resume` session continuity
        self._claude_session_id: str = ""
        self._claude_session_date: Optional[str] = None
        self._claude_turns_used: int = 0
        # OpenAI Codex `exec resume` session continuity
        self._codex_thread_id: str = ""
        self._codex_session_date: Optional[str] = None
        self._codex_turns_used: int = 0
        self._auth_fingerprint_at_start: Optional[str] = None

    def _ask_claude(self, prompt: str, trigger_reason: str, call_type: str) -> AgyAgentRun:
        """Execute a persistent PM turn on Claude Code CLI using `--resume <session_id>`."""
        today = datetime.now().strftime("%Y-%m-%d")
        if self._claude_session_date != today or self._claude_turns_used >= self.max_turns:
            self._claude_session_id = ""
            self._claude_session_date = today
            self._claude_turns_used = 0

        resume_id = self._claude_session_id or None
        run = self.runner._run_claude_once(
            agent_name=self.agent_name,
            prompt=prompt,
            timeout_seconds=self.turn_timeout_seconds,
            trigger_reason=trigger_reason,
            resume_session_id=resume_id,
            persist_session=True,
        )
        # If resuming a stale/expired session errored (NOT timeout/exhausted, and no orders placed), retry fresh once
        if run.status == "ERROR" and resume_id and not self.runner._turn_mutated_orders(run.started_at):
            logger.warning(f"Claude --resume {resume_id} failed ({run.error_message}); retrying fresh session")
            self._claude_session_id = ""
            self._claude_turns_used = 0
            run = self.runner._run_claude_once(
                agent_name=self.agent_name,
                prompt=prompt,
                timeout_seconds=self.turn_timeout_seconds,
                trigger_reason=trigger_reason,
                resume_session_id=None,
                persist_session=True,
            )

        if run.status == "SUCCESS":
            self._claude_session_id = run.conversation_id or self._claude_session_id
            self._claude_session_date = today
            self._claude_turns_used += 1
            self.runner.circuit_breaker.record_success()
        else:
            if run.status == "EXHAUSTED" and self.runner.primary_provider == "claude":
                self.runner._notify_provider_exhausted_once("claude", run.error_message or "rate limit")
            self.runner.circuit_breaker.record_failure(run.error_message or run.status)

        self.runner._record_run(run, prompt, call_type=call_type)
        logger.info(
            f"Persistent Claude '{self.agent_name}' turn #{self._claude_turns_used}: {run.status} "
            f"({run.duration_seconds:.1f}s, model={run.model}, tools={run.tool_calls_count}, "
            f"tok={run.input_tokens}+{run.output_tokens}, cache={run.cache_read_tokens})"
        )
        return run

    def _ask_codex(self, prompt: str, trigger_reason: str, call_type: str) -> AgyAgentRun:
        """Execute a persistent PM turn on OpenAI Codex CLI using `codex exec resume <thread_id>`."""
        today = datetime.now().strftime("%Y-%m-%d")
        if self._codex_session_date != today or self._codex_turns_used >= self.max_turns:
            self._codex_thread_id = ""
            self._codex_session_date = today
            self._codex_turns_used = 0

        resume_id = self._codex_thread_id or None
        run = self.runner._run_codex_once(
            agent_name=self.agent_name,
            prompt=prompt,
            timeout_seconds=self.turn_timeout_seconds,
            trigger_reason=trigger_reason,
            resume_session_id=resume_id,
            persist_session=True,
        )
        # If resuming a stale/expired thread errored (NOT timeout/exhausted, and no orders placed), retry fresh once
        if run.status == "ERROR" and resume_id and not self.runner._turn_mutated_orders(run.started_at):
            logger.warning(f"Codex resume {resume_id} failed ({run.error_message}); retrying fresh thread")
            self._codex_thread_id = ""
            self._codex_turns_used = 0
            run = self.runner._run_codex_once(
                agent_name=self.agent_name,
                prompt=prompt,
                timeout_seconds=self.turn_timeout_seconds,
                trigger_reason=trigger_reason,
                resume_session_id=None,
                persist_session=True,
            )

        if run.status == "SUCCESS":
            self._codex_thread_id = run.conversation_id or self._codex_thread_id
            self._codex_session_date = today
            self._codex_turns_used += 1
            self.runner.circuit_breaker.record_success()
        else:
            if run.status == "EXHAUSTED":
                self.runner._notify_provider_exhausted_once("codex", run.error_message or "rate limit")
            self.runner.circuit_breaker.record_failure(run.error_message or run.status)

        self.runner._record_run(run, prompt, call_type=call_type)
        logger.info(
            f"Persistent Codex '{self.agent_name}' turn #{self._codex_turns_used}: {run.status} "
            f"({run.duration_seconds:.1f}s, model={run.model}, tools={run.tool_calls_count}, "
            f"tok={run.input_tokens}+{run.output_tokens}, cache={run.cache_read_tokens})"
        )
        return run

    def _ensure_started(self) -> None:
        today = datetime.now().strftime("%Y-%m-%d")
        auth_fp = self._auth_account_fingerprint()
        needs_restart = (
            self._proc is None
            or self._proc.poll() is not None
            or self._session_date != today
            or self._turns_used >= self.max_turns
            or auth_fp != self._auth_fingerprint_at_start
        )
        if not needs_restart:
            return
        if self._proc is not None and auth_fp != self._auth_fingerprint_at_start:
            logger.info("Antigravity account changed since session start; restarting warm agy session on new account")

        self.close()
        settings_file = self.runner._get_role_settings_file(self.agent_name)
        cmd = [
            self.runner.agy_bin,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--agent", self.agent_name,
            "--model", self.model,
            "--settings", settings_file,
        ]
        logger.info(f"Starting persistent agy session for '{self.agent_name}' (model={self.model})")
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=self.runner.agent_workspace,
        )
        self._session_date = today
        self._turns_used = 0
        self._conversation_id = ""
        self._auth_fingerprint_at_start = auth_fp
        self._prev_usage = {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cache_read_tokens": 0}

    @staticmethod
    def _auth_account_fingerprint(token_path: Optional[str] = None) -> Optional[str]:
        """
        Stable fingerprint of the signed-in Antigravity account (`id_token_email` +
        hashed `refresh_token`). Unlike file `mtime`, this stays unchanged when `agy`
        auto-refreshes its short-lived OAuth `access_token` mid-day, and ONLY changes
        when the user actually logs into a different Google account.
        """
        path = token_path or os.path.join(
            os.path.expanduser("~"), ".gemini", "antigravity-cli", "antigravity-oauth-token"
        )
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return None
            email = str(raw.get("id_token_email") or "").strip().lower()
            tok = raw.get("token") if isinstance(raw.get("token"), dict) else {}
            refresh_tok = str(tok.get("refresh_token") or "")
            if not email and not refresh_tok:
                return None
            rt_hash = hashlib.sha256(refresh_tok.encode("utf-8")).hexdigest()[:16] if refresh_tok else ""
            return f"{email}|{rt_hash}"
        except Exception:
            return None

    def ask(self, prompt: str, trigger_reason: str = "scheduled", call_type: str = "TRADING_DECISION") -> AgyAgentRun:
        """Send one prompt turn to the active provider's persistent session."""
        with self._lock:
            if self.runner.primary_provider == "claude":
                return self._ask_claude(prompt, trigger_reason=trigger_reason, call_type=call_type)
            if self.runner.primary_provider == "codex":
                return self._ask_codex(prompt, trigger_reason=trigger_reason, call_type=call_type)

            prefer_claude, reason = self.runner.should_prefer_claude_fallback()
            if prefer_claude:
                self._close_agy_proc()
                self.runner._notify_failover_once(reason)
                return self._ask_claude(prompt, trigger_reason=trigger_reason, call_type=call_type)

            run = AgyAgentRun(
                agent_name=self.agent_name,
                model=self.model,
                provider="agy",
                started_at=datetime.now(),
                trigger_reason=trigger_reason,
            )
            try:
                self._ensure_started()
                assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None

                msg = {"event": "user", "message": {"content": prompt}}
                self._proc.stdin.write(json.dumps(msg) + "\n")
                self._proc.stdin.flush()

                turn_lines: list[str] = []
                timed_out = False

                def _kill_on_timeout():
                    nonlocal timed_out
                    timed_out = True
                    if self._proc:
                        try:
                            self._proc.kill()
                        except Exception:
                            pass

                timer = threading.Timer(self.turn_timeout_seconds, _kill_on_timeout)
                timer.start()
                try:
                    for line in self._proc.stdout:
                        turn_lines.append(line)
                        s = line.strip()
                        if s.startswith("{"):
                            try:
                                ev = json.loads(s)
                                if ev.get("event") == "result":
                                    break
                            except json.JSONDecodeError:
                                pass
                finally:
                    timer.cancel()

                run.finished_at = datetime.now()
                run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)

                parsed = parse_stream_json_events(turn_lines)
                run.conversation_id = parsed["conversation_id"] or self._conversation_id
                self._conversation_id = run.conversation_id
                run.response = parsed["response"]
                run.structured_output = parsed["structured_output"] or _extract_json_fallback(run.response)
                run.steps = parsed["steps"]
                run.tool_calls_count = parsed["tool_calls_count"]

                # Compute exact per-turn token deltas from cumulative session usage
                cum = parsed["usage"] or {}
                c_in = int(cum.get("input_tokens") or 0)
                c_out = int(cum.get("output_tokens") or 0)
                c_think = int(cum.get("thinking_tokens") or 0)
                c_cache = int(cum.get("cache_read_tokens") or 0)

                run.input_tokens = max(0, c_in - self._prev_usage["input_tokens"])
                run.output_tokens = max(0, c_out - self._prev_usage["output_tokens"])
                run.thinking_tokens = max(0, c_think - self._prev_usage["thinking_tokens"])
                run.cache_read_tokens = max(0, c_cache - self._prev_usage["cache_read_tokens"])
                run.total_tokens = run.input_tokens + run.output_tokens

                if parsed["status"] == "SUCCESS" and not timed_out:
                    self._prev_usage = {
                        "input_tokens": c_in,
                        "output_tokens": c_out,
                        "thinking_tokens": c_think,
                        "cache_read_tokens": c_cache,
                    }
                    self._turns_used += 1
                    self._claude_session_id = ""
                    self._claude_turns_used = 0
                    run.status = "SUCCESS"
                    run.exit_code = 0
                    self.runner._consecutive_transient_failures = 0
                    self.runner.circuit_breaker.record_success()
                elif timed_out:
                    run.status = "TIMEOUT"
                    run.error_message = f"Persistent turn timed out after {self.turn_timeout_seconds}s"
                    self._close_agy_proc()
                else:
                    err_txt = str(parsed.get("error") or "Persistent agy turn failed")
                    run.status = "EXHAUSTED" if ("quota" in err_txt.lower() or "exhausted" in err_txt.lower()) else "ERROR"
                    run.error_message = err_txt[:500]
                    self._close_agy_proc()

            except Exception as e:
                run.finished_at = datetime.now()
                run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)
                run.status = "ERROR"
                run.error_message = str(e)[:500]
                self._close_agy_proc()

            if run.status != "SUCCESS" and self.runner.claude_fallback_enabled:
                mutated = (
                    self.runner._turn_mutated_orders(run.started_at)
                    if run.status == "TIMEOUT" and self.agent_name == "portfolio-manager"
                    else []
                )
                if mutated:
                    syms = ", ".join(
                        f"{m.get('transaction_type')} {m.get('symbol')} x{m.get('quantity')}"
                        for m in mutated[:5]
                    )
                    logger.warning(
                        f"Persistent agy '{self.agent_name}' timed out AFTER already executing "
                        f"{len(mutated)} order(s) ({syms}); skipping Claude replay to prevent duplicate trades."
                    )
                    run.error_message = (
                        f"{run.error_message or 'Timed out'}; skipped Claude replay "
                        f"(already executed: {syms})"
                    )[:500]
                else:
                    fail_kind = self.runner._classify_failover_kind(run)
                    fail_reason = f"Persistent agy '{self.agent_name}' returned {run.status}: {(run.error_message or '')[:160]}"
                    logger.warning(f"{fail_reason} — failing over turn to Claude Code CLI (kind={fail_kind})")
                    self.runner._notify_failover_once(fail_reason, kind=fail_kind)
                    return self._ask_claude(prompt, trigger_reason=trigger_reason, call_type=call_type)

            if run.status != "SUCCESS":
                if run.status == "EXHAUSTED" and not self.runner.claude_fallback_enabled:
                    self.runner._notify_provider_exhausted_once("agy", run.error_message or "Gemini quota exhausted")
                self.runner.circuit_breaker.record_failure(run.error_message or run.status)

            self.runner._record_run(run, prompt, call_type=call_type)
            logger.info(
                f"Persistent '{self.agent_name}' turn #{self._turns_used}: {run.status} "
                f"({run.duration_seconds:.1f}s, tools={run.tool_calls_count}, "
                f"tok={run.input_tokens}+{run.output_tokens}, cache={run.cache_read_tokens})"
            )
            return run

    def _close_agy_proc(self) -> None:
        """Close stdin and terminate the `agy` child process cleanly (preserving Claude resume state)."""
        if self._proc is not None:
            try:
                if self._proc.stdin and not self._proc.stdin.closed:
                    self._proc.stdin.close()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
            self._turns_used = 0

    def close(self) -> None:
        """Close child processes and reset `agy`, Claude, and Codex resume sessions."""
        self._close_agy_proc()
        self._claude_session_id = ""
        self._claude_turns_used = 0
        self._codex_thread_id = ""
        self._codex_turns_used = 0
