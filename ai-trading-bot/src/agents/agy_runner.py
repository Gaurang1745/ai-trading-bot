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
        "mcp_trading-mcp_update_playbook",
        "mcp_trading-mcp_update_risk_overrides",
    ],
    "stock-researcher": [
        "mcp_trading-mcp_place_order",
        "mcp_trading-mcp_modify_position",
        "mcp_trading-mcp_cancel_order",
        "mcp_trading-mcp_update_playbook",
        "mcp_trading-mcp_update_risk_overrides",
    ],
    "portfolio-manager": [
        "mcp_trading-mcp_update_playbook",
        "mcp_trading-mcp_update_risk_overrides",
    ],
    "risk-critic": [
        "mcp_trading-mcp_place_order",
        "mcp_trading-mcp_modify_position",
        "mcp_trading-mcp_cancel_order",
        "mcp_trading-mcp_update_playbook",
    ],
    "strategy-reviewer": [
        "mcp_trading-mcp_place_order",
        "mcp_trading-mcp_modify_position",
        "mcp_trading-mcp_cancel_order",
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
    """Complete record of one `agy` agent turn or one-shot invocation."""
    agent_name: str
    model: str
    started_at: datetime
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
        session_id: str = "",
    ):
        self.config = config
        self.db = db
        self.llm_logger = llm_logger
        self.notifier = notifier
        self.email_notifier = email_notifier
        self.session_id = session_id or datetime.now().strftime("%Y%m%d_%H%M%S")

        self.project_root = project_root or os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        agy_cfg = config.get("agy", {})
        self.agy_bin = agy_cfg.get("binary", "agy")
        self.default_model = agy_cfg.get("default_model", "gemini-4-neon-high")
        self.log_dir = config.get("logging", {}).get("log_dir", "logs")
        if not os.path.isabs(self.log_dir):
            self.log_dir = os.path.join(self.project_root, self.log_dir)

        self.circuit_breaker = AgyCircuitBreaker(config, notifier, email_notifier)
        self._traj_seq = 0
        self._seq_lock = threading.Lock()
        self._role_settings_cache: dict[str, str] = {}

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
        tmp_dir = os.path.join(self.project_root, ".agents", ".runtime_settings")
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
        """Execute a single headless `agy -p` run with full trajectory logging."""
        chosen_model = model or self.default_model
        run = AgyAgentRun(
            agent_name=agent_name,
            model=chosen_model,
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
                cwd=self.project_root,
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
                self.circuit_breaker.record_success()
            elif proc.returncode in (-9, 137) or "timeout" in str(parsed.get("error") or "").lower():
                run.status = "TIMEOUT"
                run.error_message = parsed.get("error") or f"Timed out after {timeout_seconds}s"
                self.circuit_breaker.record_failure(run.error_message)
            else:
                err_txt = str(parsed.get("error") or run.stderr or f"Exit code {proc.returncode}")
                if "quota" in err_txt.lower() or "exhausted" in err_txt.lower() or "rate limit" in err_txt.lower():
                    run.status = "EXHAUSTED"
                else:
                    run.status = "ERROR"
                run.error_message = err_txt[:500]
                self.circuit_breaker.record_failure(run.error_message)

        except FileNotFoundError:
            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)
            run.status = "ERROR"
            run.error_message = f"'{self.agy_bin}' CLI not found on PATH."
            self.circuit_breaker.record_failure(run.error_message)
        except Exception as e:
            run.finished_at = datetime.now()
            run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)
            run.status = "ERROR"
            run.error_message = str(e)[:500]
            self.circuit_breaker.record_failure(run.error_message)

        self._record_run(run, prompt, call_type=call_type or agent_name.upper())
        logger.info(
            f"AgyAgent '{agent_name}' finished: {run.status} ({run.duration_seconds:.1f}s, "
            f"tools={run.tool_calls_count}, tok={run.input_tokens}+{run.output_tokens}, cache={run.cache_read_tokens})"
        )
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

    def _ensure_started(self) -> None:
        today = datetime.now().strftime("%Y-%m-%d")
        needs_restart = (
            self._proc is None
            or self._proc.poll() is not None
            or self._session_date != today
            or self._turns_used >= self.max_turns
        )
        if not needs_restart:
            return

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
            cwd=self.runner.project_root,
        )
        self._session_date = today
        self._turns_used = 0
        self._conversation_id = ""
        self._prev_usage = {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cache_read_tokens": 0}

    def ask(self, prompt: str, trigger_reason: str = "scheduled", call_type: str = "TRADING_DECISION") -> AgyAgentRun:
        """Send one prompt turn to the warm session and wait for its `result` event."""
        with self._lock:
            run = AgyAgentRun(
                agent_name=self.agent_name,
                model=self.model,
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
                    run.status = "SUCCESS"
                    run.exit_code = 0
                    self.runner.circuit_breaker.record_success()
                elif timed_out:
                    run.status = "TIMEOUT"
                    run.error_message = f"Persistent turn timed out after {self.turn_timeout_seconds}s"
                    self.runner.circuit_breaker.record_failure(run.error_message)
                    self.close()
                else:
                    err_txt = str(parsed.get("error") or "Persistent agy turn failed")
                    run.status = "EXHAUSTED" if ("quota" in err_txt.lower() or "exhausted" in err_txt.lower()) else "ERROR"
                    run.error_message = err_txt[:500]
                    self.runner.circuit_breaker.record_failure(run.error_message)
                    self.close()

            except Exception as e:
                run.finished_at = datetime.now()
                run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 2)
                run.status = "ERROR"
                run.error_message = str(e)[:500]
                self.runner.circuit_breaker.record_failure(run.error_message)
                self.close()

            self.runner._record_run(run, prompt, call_type=call_type)
            logger.info(
                f"Persistent '{self.agent_name}' turn #{self._turns_used}: {run.status} "
                f"({run.duration_seconds:.1f}s, tools={run.tool_calls_count}, "
                f"tok={run.input_tokens}+{run.output_tokens}, cache={run.cache_read_tokens})"
            )
            return run

    def close(self) -> None:
        """Close stdin and terminate the child process cleanly."""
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
