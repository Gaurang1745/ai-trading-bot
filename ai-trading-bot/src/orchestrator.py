"""
Main Orchestrator (v2 — Agentic on Antigravity CLI + Gemini 4 Neon + MCP).

Ties together:
  - Deterministic market/broker/risk/execution engine (Dhan HQ, DataWarehouse,
    PaperBroker with CNC+MIS SL/target execution, hardened GuardrailEngine)
  - In-process Streamable HTTP MCP server (`trading-mcp` on 127.0.0.1)
  - Unified Antigravity CLI harness (`AgyAgentRunner`, persistent daily session
    for Portfolio Manager, one-shot structured runs for Pre-Market / Research /
    Risk Critic / EOD Strategy Reviewer)
  - QuotaGuard (`agy usage --json` + deduplicated SMTP Email & Telegram alerts)
  - Hybrid APScheduler (45-min cadence + debounced event-driven wakeups)
"""

from __future__ import annotations

import csv
import logging
import os
import shutil
import threading
import time
from datetime import date, datetime
from typing import Optional

import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

from src.agents.agy_runner import AgyAgentRunner
from src.agents.playbook import PlaybookManager
from src.agents.portfolio_manager_agent import PortfolioManagerAgent
from src.agents.premarket_agent import PreMarketResearchAgent
from src.agents.quota_guard import QuotaGuard
from src.agents.risk_monitor_agent import RiskMonitorAgent
from src.agents.strategy_agent import PostMarketStrategyAgent
from src.agents.watchlist_research_agent import WatchlistResearchAgent
from src.ai.llm_logger import LLMInteractionLogger
from src.broker.dhan_auth import DhanAuth
from src.broker.dhan_client import DhanDataClient
from src.broker.instruments import InstrumentManager
from src.data.data_warehouse import DataWarehouse
from src.data.deep_dive import DeepDiveAssembler
from src.data.indicators import IndicatorEngine
from src.data.levels import LevelCalculator
from src.data.market_data import MarketDataFetcher
from src.data.market_pulse import MarketPulseAggregator
from src.data.patterns import PatternDetector
from src.data.universe import UniverseFilter
from src.database.db import Database
from src.database.migrations import initialize_paper_cash, run_migrations
from src.mcp.trading_server import TradingMCPServer, TradingToolbox
from src.news.macro_data import MacroDataFetcher
from src.news.news_fetcher import NewsFetcher
from src.notifications.email_notifier import create_email_notifier
from src.notifications.telegram_bot import create_notifier
from src.trading.execution_engine import ExecutionEngine
from src.trading.guardrails import GuardrailEngine
from src.trading.mis_exit import MISAutoExitEngine
from src.trading.order_reconciler import OrderReconciler
from src.trading.paper_broker import PaperBroker
from src.trading.performance import PerformanceTracker
from src.trading.portfolio_state import PortfolioStateManager
from src.trading.sl_health_check import SLHealthCheck
from src.trading.trade_logger import GuardrailLogger, PnLLogger, TradeLogger

logger = logging.getLogger(__name__)


class Orchestrator:
    """Central coordinator for the v2 agentic trading system."""

    def __init__(self, config_path: str = "config/config.yaml"):
        self._project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        load_dotenv(os.path.join(self._project_root, "config", ".env"))

        resolved_cfg = (
            config_path if os.path.isabs(config_path)
            else os.path.join(self._project_root, config_path)
        )
        self.config = self._load_config(resolved_cfg)
        self._resolve_env_vars(self.config)

        self.session_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        self._is_running = False
        self._scheduler: Optional[BackgroundScheduler] = None
        self._cycle_lock = threading.Lock()

        # Event-driven wakeup state (reset each trading date)
        self._event_date: str = date.today().isoformat()
        self._event_wakeups_today: int = 0
        self._last_pm_turn_at: Optional[datetime] = None
        self._last_risk_critic_at: Optional[datetime] = None
        self._last_reviewed_prices: dict[str, float] = {}
        self._last_reviewed_nifty: float = 0.0

        self._setup_logging()
        self._init_components()
        logger.info(f"Orchestrator v2 initialized. Session: {self.session_id}")

    def _load_config(self, path: str) -> dict:
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)

    def _resolve_env_vars(self, config: dict):
        for key, value in config.items():
            if isinstance(value, dict):
                self._resolve_env_vars(value)
            elif isinstance(value, str) and value.startswith("${") and value.endswith("}"):
                config[key] = os.environ.get(value[2:-1], "")

    def _setup_logging(self):
        log_dir = self.config.get("logging", {}).get("log_dir", "logs")
        if not os.path.isabs(log_dir):
            log_dir = os.path.join(self._project_root, log_dir)
        os.makedirs(log_dir, exist_ok=True)
        log_level = self.config.get("logging", {}).get("level", "INFO")
        log_file = os.path.join(log_dir, "app.log")
        logging.basicConfig(
            level=getattr(logging, log_level, logging.INFO),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            handlers=[
                logging.FileHandler(log_file, encoding="utf-8"),
                logging.StreamHandler(),
            ],
        )

    def _init_components(self):
        # Database
        db_path = self.config.get("database", {}).get("path", "data/trading_bot.db")
        if not os.path.isabs(db_path):
            db_path = os.path.join(self._project_root, db_path)
        self.db = Database(db_path)
        run_migrations(self.db)

        # Notifications (Telegram + SMTP Email)
        self.notifier = create_notifier(self.config)
        self.email_notifier = create_email_notifier(self.config)

        # Data client + auth (initialized in boot)
        self.data_client = None
        self.dhan_auth: Optional[DhanAuth] = None

        # Instruments & Data layer
        self.instruments = InstrumentManager(
            data_client=None,
            cache_path=os.path.join(self._project_root, "data", "instruments_cache.csv"),
        )
        self.indicator_engine = IndicatorEngine()
        self.level_calculator = LevelCalculator()
        self.pattern_detector = PatternDetector()
        self.market_data: Optional[MarketDataFetcher] = None
        self.warehouse: Optional[DataWarehouse] = None
        self.pulse_aggregator: Optional[MarketPulseAggregator] = None
        self.deep_dive: Optional[DeepDiveAssembler] = None
        self.universe_filter: Optional[UniverseFilter] = None
        self.news_fetcher: Optional[NewsFetcher] = None
        self.macro_fetcher: Optional[MacroDataFetcher] = None

        # Trading layer
        self.portfolio_state: Optional[PortfolioStateManager] = None
        self.guardrails: Optional[GuardrailEngine] = None
        self.paper_broker: Optional[PaperBroker] = None
        self.execution_engine: Optional[ExecutionEngine] = None
        self.order_reconciler: Optional[OrderReconciler] = None
        self.mis_exit: Optional[MISAutoExitEngine] = None
        self.sl_health: Optional[SLHealthCheck] = None
        self.performance = PerformanceTracker(self.db, self.config)

        # Audit & CSV loggers
        log_dir = self.config.get("logging", {}).get("log_dir", "logs")
        if not os.path.isabs(log_dir):
            log_dir = os.path.join(self._project_root, log_dir)
        self.llm_logger = LLMInteractionLogger(self.db, self.config)
        self.llm_logger.set_day_number(self._get_day_number())
        self.trade_logger = TradeLogger(log_dir=os.path.join(log_dir, "trades"))
        self.guardrail_logger = GuardrailLogger(log_dir=os.path.join(log_dir, "guardrails"))
        self.pnl_logger = PnLLogger(log_dir=os.path.join(log_dir, "pnl"))

        # Playbook, isolated agent workspace & Antigravity CLI Agent Harness
        paths_cfg = self.config.get("paths", {}) or {}

        def _abs_path(rel_or_abs: str) -> str:
            expanded = os.path.expanduser(rel_or_abs)
            return expanded if os.path.isabs(expanded) else os.path.join(self._project_root, expanded)

        self._playbook_path = _abs_path(paths_cfg.get("playbook", os.path.join("config", "playbook.yaml")))
        self._risk_config_path = _abs_path(paths_cfg.get("risk_config", os.path.join("src", "agents", "risk_config.yaml")))
        self._agent_workspace = _abs_path(paths_cfg["agent_workspace"]) if paths_cfg.get("agent_workspace") else self._project_root
        self._agent_prompts_src = _abs_path(paths_cfg["agent_prompts_src"]) if paths_cfg.get("agent_prompts_src") else ""
        self._outputs_dir = _abs_path(paths_cfg.get("outputs_dir", os.path.join("src", "agents", "outputs")))
        self._sync_agent_workspace()

        self.playbook_manager = PlaybookManager(
            playbook_path=self._playbook_path,
            risk_config_path=self._risk_config_path,
        )
        self.quota_guard = QuotaGuard(
            config=self.config,
            db=self.db,
            notifier=self.notifier,
            email_notifier=self.email_notifier,
            agy_bin=self.config.get("agy", {}).get("binary", "agy"),
        )
        self.agy_runner = AgyAgentRunner(
            config=self.config,
            db=self.db,
            llm_logger=self.llm_logger,
            notifier=self.notifier,
            email_notifier=self.email_notifier,
            project_root=self._project_root,
            agent_workspace=self._agent_workspace,
            session_id=self.session_id,
            quota_guard=self.quota_guard,
        )

        self._primary_provider = str(
            (self.config.get("agent_runner") or {}).get("provider", "agy") or "agy"
        ).strip().lower()

        # Agents (routed by primary provider: agy / claude / codex)
        self.portfolio_manager = PortfolioManagerAgent(self.agy_runner, self.config)
        self.premarket_agent = PreMarketResearchAgent(self.agy_runner, self.config, outputs_dir=self._outputs_dir)
        self.watchlist_research = WatchlistResearchAgent(self.agy_runner, self.config, db=self.db)
        self.risk_monitor = RiskMonitorAgent(self.agy_runner, self.config, outputs_dir=self._outputs_dir)
        self.strategy_agent = PostMarketStrategyAgent(self.agy_runner, self.config, outputs_dir=self._outputs_dir)

        # In-process MCP Server (started during boot)
        self.toolbox: Optional[TradingToolbox] = None
        self.mcp_server: Optional[TradingMCPServer] = None

    def _sync_agent_workspace(self):
        """
        Sync version-controlled agent prompts into an isolated external workspace
        directory (outside the main git repo so `agy` never walks up to parent `.agents/`).
        """
        if not self._agent_prompts_src or self._agent_workspace == self._project_root:
            return
        try:
            dest_agents = os.path.join(self._agent_workspace, ".agents", "agents")
            os.makedirs(dest_agents, exist_ok=True)
            if os.path.isdir(self._agent_prompts_src):
                shutil.copytree(self._agent_prompts_src, dest_agents, dirs_exist_ok=True)
                logger.info(f"Synced agent workspace prompts: {self._agent_prompts_src} -> {dest_agents}")
        except Exception as e:
            logger.error(f"Failed syncing agent workspace prompts: {e}")

    # ─── BOOT SEQUENCE ───

    def boot(self):
        """Full system boot: Dhan auth, universe, DataWarehouse, paper cash, MCP server, agy quota check."""
        logger.info("=" * 60)
        logger.info("ORCHESTRATOR v2 BOOT SEQUENCE STARTING")
        logger.info("=" * 60)

        self._init_data_client()
        self._init_broker_components()

        logger.info("Step 3: Building tradeable universe...")
        universe = self._build_universe()

        logger.info("Step 4: Booting data warehouse...")
        sector_map = self._load_sector_map()
        self.warehouse.boot(universe, sector_map)
        if bool((self.config.get("data", {}) or {}).get("local_reader_only", False)) and universe:
            try:
                self.warehouse.refresh_quotes(universe)
            except Exception as e:
                logger.debug(f"Initial local quote warm-up skipped: {e}")
        if self.guardrails and sector_map:
            self.guardrails.set_sector_map(sector_map)

        logger.info("Step 5: Fetching pre-market news & macro...")
        self._fetch_premarket_data()

        logger.info("Step 6: Initializing paper cash...")
        initialize_paper_cash(
            self.db,
            self.config.get("experiment", {}).get("starting_capital", 1000000),
        )

        logger.info("Step 7: Starting in-process trading-mcp Streamable HTTP server...")
        self._start_mcp_server()

        if self._primary_provider == "agy":
            logger.info("Step 8: Checking Antigravity CLI auth & Gemini quota...")
            quota = self.quota_guard.check_quota(save_snapshot=True)
            logger.info(
                f"Antigravity quota check: level={quota.alert_level}, "
                f"5h={quota.five_hour_pct}%, weekly={quota.weekly_pct}%"
            )
            fb_note = " + Claude Code fallback" if self.agy_runner.claude_fallback_enabled else ""
            provider_summary = f"Antigravity CLI + Gemini 4 Neon{fb_note}"
            quota_line = f"Quota: 5h={quota.five_hour_pct}% / wk={quota.weekly_pct}%."
        elif self._primary_provider == "claude":
            provider_summary = (
                f"Claude Code CLI ({self.agy_runner.claude_default_model}, "
                f"effort={self.agy_runner.claude_effort}, strict single-provider)"
            )
            quota_line = "Subscription: Anthropic Max OAuth."
            logger.info(f"Step 8: Primary provider = {provider_summary} (skipping agy quota check)")
        else:
            provider_summary = (
                f"Codex CLI ({self.agy_runner.codex_default_model}, "
                f"effort={self.agy_runner.codex_reasoning_effort}, strict single-provider)"
            )
            quota_line = "Subscription: OpenAI Codex OAuth."
            logger.info(f"Step 8: Primary provider = {provider_summary} (skipping agy quota check)")

        self._is_running = True
        logger.info("BOOT SEQUENCE COMPLETE")
        self.notifier.send_message(
            f"Bot v2 started ({provider_summary}).\n"
            f"Universe: {len(universe)} stocks | {quota_line}\n"
            f"Session: {self.session_id}"
        )

    def _init_data_client(self):
        logger.info("Step 1: Initializing Dhan data client...")
        try:
            data_cfg = self.config.get("data", {}) or {}
            local_reader_only = bool(data_cfg.get("local_reader_only", False))
            sync_service_url = str(data_cfg.get("sync_service_url", "") or "")
            raw_cache_path = data_cfg.get("shared_cache_path", os.path.join("data", "shared_market_cache.db"))
            shared_cache_path = (
                raw_cache_path
                if (not raw_cache_path or os.path.isabs(raw_cache_path))
                else os.path.join(self._project_root, raw_cache_path)
            )
            instruments_csv = os.path.join(self._project_root, "data", "instruments_cache.csv")

            if local_reader_only:
                self.data_client = DhanDataClient(
                    client_id="",
                    access_token="",
                    notifier=self.notifier,
                    shared_cache_path=shared_cache_path or None,
                    local_reader_only=True,
                    sync_service_url=sync_service_url,
                    instruments_cache_path=instruments_csv,
                )
                logger.info(
                    f"Dhan data client initialized in LOCAL-READER mode "
                    f"(cache={shared_cache_path}, backfill={sync_service_url or 'none'}, 0 direct Dhan calls)"
                )
                return

            dhan_config = self.config.get("dhan", {})
            client_id = dhan_config.get("client_id", "")
            pin = dhan_config.get("pin", "")
            totp_secret = dhan_config.get("totp_secret", "")
            fallback_token = dhan_config.get("access_token", "")
            if not client_id:
                logger.warning("Dhan client_id not configured. Data client unavailable.")
                return
            token_file = os.path.join(self._project_root, "data", "dhan_token.json")
            self.dhan_auth = DhanAuth(
                client_id=client_id,
                pin=pin,
                totp_secret=totp_secret,
                token_file=token_file,
                fallback_token=fallback_token,
            )
            access_token = self.dhan_auth.get_token()
            self.data_client = DhanDataClient(
                client_id=client_id,
                access_token=access_token,
                notifier=self.notifier,
                shared_cache_path=shared_cache_path or None,
                token_file=token_file,
                local_reader_only=False,
                instruments_cache_path=instruments_csv,
            )
            logger.info("Dhan data client initialized")
        except Exception as e:
            logger.warning(f"Dhan data client initialization failed: {e}")

    def _init_broker_components(self):
        logger.info("Step 2: Initializing broker & trading components...")
        self.instruments = InstrumentManager(
            data_client=self.data_client,
            cache_path=os.path.join(self._project_root, "data", "instruments_cache.csv"),
        )
        self.market_data = MarketDataFetcher(
            data_client=self.data_client,
            instrument_manager=self.instruments,
        )
        self.warehouse = DataWarehouse(
            market_data=self.market_data,
            indicator_engine=self.indicator_engine,
            level_calculator=self.level_calculator,
            pattern_detector=self.pattern_detector,
            config=self.config,
        )
        self.pulse_aggregator = MarketPulseAggregator(self.warehouse, self.config)
        self.deep_dive = DeepDiveAssembler(self.warehouse, self.config)
        self.universe_filter = UniverseFilter(instrument_manager=self.instruments, config=self.config)
        self.macro_fetcher = MacroDataFetcher(data_client=self.data_client, config=self.config)
        self.news_fetcher = NewsFetcher(config=self.config, claude_client=None)

        self.portfolio_state = PortfolioStateManager(
            data_client=self.data_client,
            db=self.db,
            config=self.config,
        )
        self.guardrails = GuardrailEngine(
            config=self.config,
            portfolio_state=self.portfolio_state,
            instrument_manager=self.instruments,
            notifier=self.notifier,
            db=self.db,
            risk_override_path=self._risk_config_path,
        )
        self.paper_broker = PaperBroker(
            db=self.db,
            data_client=self.data_client,
            market_data=self.market_data,
            notifier=self.notifier,
            config=self.config,
        )
        self.execution_engine = ExecutionEngine(
            db=self.db,
            config=self.config,
            notifier=self.notifier,
            trade_logger=self.trade_logger,
            paper_broker=self.paper_broker,
        )
        self.order_reconciler = OrderReconciler(
            db=self.db,
            notifier=self.notifier,
            market_data=self.market_data,
            paper_broker=self.paper_broker,
        )
        self.mis_exit = MISAutoExitEngine(
            portfolio_state=self.portfolio_state,
            config=self.config,
            notifier=self.notifier,
            db=self.db,
            paper_broker=self.paper_broker,
            data_client=self.data_client,
        )
        self.sl_health = SLHealthCheck(
            db=self.db,
            notifier=self.notifier,
            config=self.config,
            market_data=self.market_data,
            paper_broker=self.paper_broker,
        )

    def _start_mcp_server(self):
        mcp_cfg = self.config.get("mcp", {})
        host = mcp_cfg.get("host", "127.0.0.1")
        port = int(mcp_cfg.get("port", 8765))

        self.toolbox = TradingToolbox(
            config=self.config,
            db=self.db,
            warehouse=self.warehouse,
            pulse_aggregator=self.pulse_aggregator,
            deep_dive=self.deep_dive,
            portfolio_state=self.portfolio_state,
            guardrails=self.guardrails,
            execution_engine=self.execution_engine,
            paper_broker=self.paper_broker,
            instruments=self.instruments,
            news_fetcher=self.news_fetcher,
            macro_fetcher=self.macro_fetcher,
            performance=self.performance,
            playbook_manager=self.playbook_manager,
            guardrail_csv_logger=self.guardrail_logger,
            trade_csv_logger=self.trade_logger,
            data_client=self.data_client,
            project_root=self._project_root,
            outputs_dir=self._outputs_dir,
            session_id=self.session_id,
            index_quotes_fn=self._fetch_index_quotes,
            etf_quotes_fn=self._fetch_etf_quotes,
        )
        self.mcp_server = TradingMCPServer(self.toolbox, host=host, port=port)
        self.mcp_server.start()
        self.mcp_server.write_mcp_config(self._agent_workspace)

    def _build_universe(self) -> list[str]:
        local_reader_only = bool((self.config.get("data", {}) or {}).get("local_reader_only", False))
        if local_reader_only:
            if not self.instruments.load_cache():
                logger.warning("Local-reader mode: instruments_cache.csv not found yet (start market-data-sync first)")
        elif self.data_client:
            try:
                self.instruments.refresh_instruments()
            except Exception as e:
                logger.warning(f"Failed to refresh instruments: {e}")
                self.instruments.load_cache()
        else:
            self.instruments.load_cache()
        if self.universe_filter:
            return self.universe_filter.refresh()
        return []

    def _load_sector_map(self) -> dict[str, str]:
        sector_map: dict[str, str] = {}
        csv_path = os.path.join(self._project_root, "config", "nifty500.csv")
        if os.path.exists(csv_path):
            try:
                with open(csv_path, encoding="utf-8") as f:
                    for row in csv.DictReader(f):
                        sym = (row.get("Symbol") or "").strip()
                        ind = (row.get("Industry") or "").strip()
                        if sym and ind:
                            sector_map[sym] = ind
            except Exception as e:
                logger.warning(f"Failed to read nifty500.csv: {e}")

        yaml_path = os.path.join(self._project_root, "config", "sector_mapping.yaml")
        try:
            with open(yaml_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
            for sector_name, info in (data or {}).get("sectors", {}).items():
                for stock in (info or {}).get("stocks", []) or []:
                    sector_map[stock] = sector_name
        except Exception as e:
            logger.warning(f"Failed to load sector_mapping.yaml: {e}")

        logger.info(f"Sector map assembled: {len(sector_map)} stocks tagged")
        return sector_map

    def _fetch_premarket_data(self):
        try:
            if self.macro_fetcher:
                self.macro_fetcher.get_macro_snapshot()
        except Exception as e:
            logger.warning(f"Pre-market macro fetch failed: {e}")
        try:
            if self.news_fetcher:
                self.news_fetcher.fetch_market_headlines(max_headlines=100, per_source=30)
        except Exception as e:
            logger.warning(f"Pre-market news fetch failed: {e}")

    # ─── TRADING CYCLE (SCHEDULED OR EVENT-DRIVEN) ───

    def run_market_pulse_cycle(
        self,
        trigger_reason: str = "scheduled",
        event_context: Optional[list[dict]] = None,
    ):
        """
        Execute one agentic Portfolio Manager turn:
          1. Check circuit breaker & Gemini quota (alerts at <25%/<10%, pauses only at exhausted/auth error)
          2. Refresh live universe quotes
          3. Wake stateful Portfolio Manager (`agy` + `trading-mcp` tools)
          4. Save mark-to-market snapshot & update event baselines
        """
        if not self._is_running:
            return

        if not self._cycle_lock.acquire(blocking=False):
            logger.info(f"Skipping cycle ({trigger_reason}): previous cycle still running")
            return

        try:
            if self.agy_runner.circuit_breaker.is_safe_mode():
                logger.warning("SAFE MODE active: skipping agent trading cycle")
                return

            if self._primary_provider == "agy":
                quota = self.quota_guard.check_quota(save_snapshot=True)
                if (not quota.auth_ok or quota.is_exhausted) and not self.agy_runner.claude_fallback_enabled:
                    logger.warning(
                        f"Skipping agent cycle: quota/auth status = {quota.alert_level} ({quota.error_message})"
                    )
                    return
                if not quota.auth_ok or quota.is_exhausted:
                    logger.warning(
                        f"Antigravity status={quota.alert_level}; continuing via Claude Code fallback"
                    )

            self.llm_logger.set_day_number(self._get_day_number())
            logger.info(f"--- Agentic Trading Cycle ({trigger_reason}) ---")

            # Refresh quotes across universe so scan_universe() and get_market_overview() are fresh
            self._refresh_data()

            run = self.portfolio_manager.run_cycle(
                trigger_reason=trigger_reason,
                event_context=event_context,
            )
            self._last_pm_turn_at = datetime.now()

            logger.info(
                f"Portfolio Manager turn done: status={run.status}, "
                f"tools={run.tool_calls_count}, duration={run.duration_seconds:.1f}s"
            )

            # Update baseline prices for event detection
            self._snapshot_review_baselines()

            # Mark-to-market portfolio snapshot for live dashboard
            try:
                self.performance.save_portfolio_snapshot(
                    self.portfolio_state.get_portfolio_state()
                )
            except Exception as e:
                logger.warning(f"Portfolio snapshot failed (non-critical): {e}")

        except Exception as e:
            logger.error(f"Trading cycle failed: {e}", exc_info=True)
        finally:
            self._cycle_lock.release()

    def _refresh_data(self):
        if not self.warehouse or not self.warehouse.is_booted:
            return
        try:
            universe = self.warehouse.get_loaded_symbols()
            self.warehouse.refresh_quotes(universe)
            held = self.portfolio_state.get_held_symbols() if self.portfolio_state else []
            if held:
                self.warehouse.refresh_intraday(held)
        except Exception as e:
            logger.error(f"Data refresh failed: {e}")

    # ─── DETERMINISTIC 5-MIN MONITOR + EVENT DETECTOR ───

    def _run_intraday_monitor(self):
        """
        Deterministic 5-min loop (0 LLM quota):
          1. Execute CNC & MIS SL/target checks + auto-trailing SL
          2. Reconcile pending OPEN LIMIT orders
          3. Check held-stock & Nifty shock moves -> debounced event wakeup for PM
          4. Check elevated risk thresholds -> debounced wakeup for Risk Critic
        """
        if not self._is_running:
            return

        today = date.today().isoformat()
        if self._event_date != today:
            self._event_date = today
            self._event_wakeups_today = 0
            self._last_reviewed_prices.clear()
            self._last_reviewed_nifty = 0.0

        urgent_events: list[dict] = []

        # 1. SL & target execution + auto-trailing SL
        if self.sl_health:
            try:
                sl_events = self.sl_health.check()
                if sl_events:
                    urgent_events.extend(sl_events)
            except Exception as e:
                logger.error(f"SL health check error: {e}")

        # 2. LIMIT / SL order reconciliation
        if self.order_reconciler:
            try:
                fill_events = self.order_reconciler.reconcile_paper_sl_targets()
                if fill_events:
                    urgent_events.extend(fill_events)
            except Exception as e:
                logger.error(f"Order reconciler error: {e}")

        # 3. Price-shock & risk-threshold detection
        ev_cfg = self.config.get("events", {})
        held_thresh = float(ev_cfg.get("held_move_trigger_pct", 2.5))
        nifty_thresh = float(ev_cfg.get("nifty_move_trigger_pct", 1.0))

        try:
            state = self.portfolio_state.get_portfolio_state() if self.portfolio_state else None
        except Exception:
            state = None

        if state:
            # Monitor BOTH CNC holdings and open MIS positions for price-shock wakeups
            monitored_items = [
                (h.get("symbol", ""), float(h.get("last_price") or 0))
                for h in state.get("holdings", [])
            ] + [
                (p.get("symbol", ""), float(p.get("ltp") or 0))
                for p in state.get("mis_positions", [])
            ]
            for sym, ltp in monitored_items:
                base_px = self._last_reviewed_prices.get(sym, 0)
                if ltp > 0 and base_px > 0:
                    move_pct = ((ltp - base_px) / base_px) * 100
                    if abs(move_pct) >= held_thresh:
                        urgent_events.append({
                            "event": "HELD_PRICE_SHOCK",
                            "symbol": sym,
                            "move_pct": round(move_pct, 2),
                            "ltp": ltp,
                            "prev_reviewed": base_px,
                        })

            # Check Nifty & VIX
            indices = self._fetch_index_quotes()
            nifty_ltp = float((indices.get("NSE:NIFTY 50") or {}).get("last_price") or 0)
            if nifty_ltp > 0 and self._last_reviewed_nifty > 0:
                nifty_move = ((nifty_ltp - self._last_reviewed_nifty) / self._last_reviewed_nifty) * 100
                if abs(nifty_move) >= nifty_thresh:
                    urgent_events.append({
                        "event": "NIFTY_SHOCK",
                        "move_pct": round(nifty_move, 2),
                        "nifty_ltp": nifty_ltp,
                    })

            # 4. Evaluate Risk Critic triggers (only wakes agent when truly elevated)
            self._maybe_trigger_risk_critic(state, indices, ev_cfg)

        # 5. Debounced event wakeup for Portfolio Manager
        if urgent_events and ev_cfg.get("enabled", True):
            max_wakeups = int(ev_cfg.get("max_event_wakeups_per_day", 4))
            debounce_min = float(ev_cfg.get("debounce_minutes", 10))
            since_last = (
                (datetime.now() - self._last_pm_turn_at).total_seconds() / 60
                if self._last_pm_turn_at else 999.0
            )
            if self._event_wakeups_today < max_wakeups and since_last >= debounce_min:
                self._event_wakeups_today += 1
                trigger_tag = f"event:{urgent_events[0].get('event', 'ALERT')}"
                logger.info(
                    f"Triggering event wakeup #{self._event_wakeups_today}/{max_wakeups}: {trigger_tag}"
                )
                self.run_market_pulse_cycle(
                    trigger_reason=trigger_tag,
                    event_context=urgent_events,
                )

    def _maybe_trigger_risk_critic(self, state: dict, indices: dict, ev_cfg: dict) -> None:
        """Invoke Risk Critic ONLY when a deterministic risk threshold actually fires."""
        cooldown = float(ev_cfg.get("risk_critic_cooldown_minutes", 60))
        if self._last_risk_critic_at:
            elapsed = (datetime.now() - self._last_risk_critic_at).total_seconds() / 60
            if elapsed < cooldown:
                return

        total_val = float(state.get("total_value") or 0)
        if total_val <= 0:
            return

        pnl = state.get("daily_pnl") or {}
        day_pnl = float(pnl.get("realized", 0)) + float(pnl.get("unrealized", 0))
        drawdown_pct = (-day_pnl / total_val * 100) if day_pnl < 0 else 0.0

        # Max sector concentration
        sector_map = getattr(self.guardrails, "_sector_map", {}) if self.guardrails else {}
        sec_vals: dict[str, float] = {}
        for h in state.get("holdings", []):
            sec = sector_map.get(h["symbol"], "Other")
            sec_vals[sec] = sec_vals.get(sec, 0.0) + (h.get("last_price") or h.get("avg_price") or 0) * h.get("quantity", 0)
        max_sec_name, max_sec_pct = ("", 0.0)
        if sec_vals:
            top_sec, top_val = max(sec_vals.items(), key=lambda kv: kv[1])
            max_sec_name, max_sec_pct = top_sec, round(top_val / total_val * 100, 2)

        vix_chg = float((indices.get("NSE:INDIA VIX") or {}).get("change_pct") or 0)

        reasons = []
        if drawdown_pct >= float(ev_cfg.get("risk_drawdown_trigger_pct", 1.5)):
            reasons.append(f"intraday_drawdown={drawdown_pct:.2f}%")
        if max_sec_pct >= float(ev_cfg.get("risk_sector_trigger_pct", 25.0)):
            reasons.append(f"sector_concentration={max_sec_name}:{max_sec_pct:.1f}%")
        if vix_chg >= float(ev_cfg.get("risk_vix_spike_pct", 10.0)):
            reasons.append(f"vix_spike=+{vix_chg:.1f}%")

        if not reasons:
            return

        trigger_str = "; ".join(reasons)
        logger.warning(f"Risk Critic threshold fired: {trigger_str}")
        self._last_risk_critic_at = datetime.now()
        try:
            run = self.risk_monitor.run(
                trigger_reason=trigger_str,
                risk_metrics={
                    "drawdown_pct": round(drawdown_pct, 2),
                    "max_sector": max_sec_name,
                    "max_sector_pct": max_sec_pct,
                    "vix_change_pct": vix_chg,
                    "day_pnl": round(day_pnl, 2),
                },
            )
            if run.structured_output and run.structured_output.get("risk_level") in ("HIGH", "CRITICAL"):
                findings = "; ".join(run.structured_output.get("findings", [])[:2])
                self.notifier.send_error_alert(
                    f"Risk Critic {run.structured_output.get('risk_level')}", findings
                )
        except Exception as e:
            logger.error(f"Risk Critic run failed: {e}")

    def _snapshot_review_baselines(self):
        try:
            if self.portfolio_state:
                for h in self.portfolio_state.get_holdings():
                    if h.get("last_price"):
                        self._last_reviewed_prices[h["symbol"]] = float(h["last_price"])
                for p in self.portfolio_state.get_positions():
                    if p.get("ltp"):
                        self._last_reviewed_prices[p["symbol"]] = float(p["ltp"])
            indices = self._fetch_index_quotes()
            nifty = float((indices.get("NSE:NIFTY 50") or {}).get("last_price") or 0)
            if nifty > 0:
                self._last_reviewed_nifty = nifty
        except Exception:
            pass

    # ─── EOD & HOUSEKEEPING SEQUENCES ───

    def _run_eod_order_cleanup(self):
        """15:25 IST: Expire stale unfilled LIMIT orders and close the daily PM session."""
        try:
            if self.paper_broker:
                self.paper_broker.expire_open_orders(reason="EOD 15:25 expiry")
        except Exception as e:
            logger.error(f"EOD order expiry failed: {e}")
        try:
            self.portfolio_manager.close()
        except Exception as e:
            logger.warning(f"Failed closing daily PM session: {e}")

    def run_eod_review(self):
        """15:40 IST: Save EOD snapshot, daily summary, Telegram alert, and refresh daily candle cache."""
        logger.info("--- EOD Review ---")
        try:
            portfolio = self.portfolio_state.get_portfolio_state()
            self.performance.save_portfolio_snapshot(portfolio)
            self.llm_logger.rebuild_daily_costs()
            self.performance.save_daily_summary(portfolio_value=portfolio.get("total_value", 0))

            summary = self.performance.get_daily_summary()
            exp_label = self.config.get("experiment", {}).get("name", "AI Trading Bot")
            if self._primary_provider == "agy":
                quota = self.quota_guard.check_quota(save_snapshot=True)
                provider_line = f"Gemini Quota: 5h={quota.five_hour_pct}% | Weekly={quota.weekly_pct}%"
            elif self._primary_provider == "claude":
                provider_line = f"Provider: Claude Code ({self.agy_runner.claude_default_model}, effort={self.agy_runner.claude_effort})"
            else:
                provider_line = f"Provider: Codex CLI ({self.agy_runner.codex_default_model}, effort={self.agy_runner.codex_reasoning_effort})"
            msg = (
                f"{exp_label} — EOD Summary (Day {self._get_day_number()})\n"
                f"Trades: {summary.get('trades_count', 0)} "
                f"(W:{summary.get('wins', 0)} L:{summary.get('losses', 0)})\n"
                f"Day Realized Net P&L: INR {summary.get('total_pnl', 0):+,.2f}\n"
                f"Cumulative Realized P&L: INR {summary.get('cumulative_pnl', 0):+,.2f}\n"
                f"Portfolio Value: INR {portfolio.get('total_value', 0):,.2f} "
                f"(Cash: INR {portfolio.get('cash', 0):,.2f})\n"
                f"{provider_line}"
            )
            self.notifier.send_daily_summary(msg)
            if self.email_notifier:
                self.email_notifier.send_email(
                    f"EOD Summary — Day {self._get_day_number()} (INR {summary.get('total_pnl', 0):+,.0f})",
                    msg,
                )
            logger.info("EOD review complete")
        except Exception as e:
            logger.error(f"EOD review failed: {e}", exc_info=True)

        # Force-refresh daily candle cache for tomorrow (owned by primary bot; secondary bots share cache)
        refresh_eod_cache = bool(self.config.get("data", {}).get("refresh_daily_cache_at_eod", True))
        if refresh_eod_cache:
            try:
                if self.warehouse:
                    logger.info("Refreshing daily candle cache for tomorrow...")
                    self.warehouse.warm_universe(force_refresh=True)
            except Exception as e:
                logger.warning(f"Universe cache refresh failed (non-critical): {e}")

    def run_daily_backup(self):
        backup_dir = self.config.get("backup", {}).get("local_dir", "backups")
        if not os.path.isabs(backup_dir):
            backup_dir = os.path.join(self._project_root, backup_dir)
        today = date.today().isoformat()
        dest = os.path.join(backup_dir, today)
        try:
            os.makedirs(dest, exist_ok=True)
            db_path = self.config.get("database", {}).get("path", "data/trading_bot.db")
            if not os.path.isabs(db_path):
                db_path = os.path.join(self._project_root, db_path)
            if os.path.exists(db_path):
                shutil.copy2(db_path, os.path.join(dest, os.path.basename(db_path)))
            shutil.copytree(
                os.path.join(self._project_root, "config"),
                os.path.join(dest, "config"),
                dirs_exist_ok=True,
            )
            logger.info(f"Daily backup saved to {dest}")
        except Exception as e:
            logger.error(f"Backup failed: {e}")

    # ─── SCHEDULER ───

    def start_scheduler(self):
        """Start APScheduler with all v2 hybrid cadence + deterministic jobs."""
        self._scheduler = BackgroundScheduler(timezone="Asia/Kolkata")

        # Daily Dhan TOTP token refresh: skipped when local_reader_only=true (market-data-sync owns 06:30 refresh)
        data_cfg = self.config.get("data", {}) or {}
        if not bool(data_cfg.get("local_reader_only", False)):
            owns_token_refresh = bool(data_cfg.get("owns_dhan_token_refresh", True))
            tok_min = 30 if owns_token_refresh else 35
            self._scheduler.add_job(
                self._run_token_refresh,
                CronTrigger(hour=6, minute=tok_min, timezone="Asia/Kolkata"),
                id="dhan_token_refresh", replace_existing=True,
            )

        # 07:15 Morning Antigravity auth & quota health check (only for agy-primary bots)
        if self._primary_provider == "agy":
            self._scheduler.add_job(
                lambda: self.quota_guard.check_quota(save_snapshot=True),
                CronTrigger(day_of_week="mon-fri", hour=7, minute=15, timezone="Asia/Kolkata"),
                id="morning_quota_check", replace_existing=True,
            )

        pipe_cfg = self.config.get("pipeline", {}) or {}

        def _hm(key: str, default: str) -> tuple[int, int]:
            raw = str(pipe_cfg.get(key, default))
            parts = raw.split(":")
            return int(parts[0]), int(parts[1])

        # Pre-Market Research Analyst (default 07:45; staggered for secondary experiments)
        pm_h, pm_m = _hm("premarket_time_ist", "07:45")
        self._scheduler.add_job(
            self._run_premarket_research,
            CronTrigger(day_of_week="mon-fri", hour=pm_h, minute=pm_m, timezone="Asia/Kolkata"),
            id="premarket_research", replace_existing=True,
        )

        # Scheduled Portfolio Manager turns (default 8 turns/day, every 45m)
        schedule_times = self.config.get("pipeline", {}).get(
            "decision_schedule_ist",
            ["09:20", "10:05", "10:50", "11:35", "12:20", "13:05", "13:50", "14:35"],
        )
        for idx, hhmm in enumerate(schedule_times):
            h, m = (int(x) for x in str(hhmm).split(":"))
            self._scheduler.add_job(
                self.run_market_pulse_cycle,
                CronTrigger(day_of_week="mon-fri", hour=h, minute=m, timezone="Asia/Kolkata"),
                kwargs={"trigger_reason": f"scheduled_{hhmm}"},
                id=f"pm_cycle_{idx:02d}_{h:02d}{m:02d}",
                replace_existing=True,
            )

        # Deterministic 5-min intraday monitor (CNC+MIS SL/target, trailing SL, LIMITs, events, risk thresholds)
        mon_interval = int(self.config.get("events", {}).get("check_interval_minutes", 5))
        self._scheduler.add_job(
            self._run_intraday_monitor,
            CronTrigger(day_of_week="mon-fri", hour="9-15", minute=f"*/{mon_interval}", timezone="Asia/Kolkata"),
            id="intraday_monitor", replace_existing=True,
        )

        # 4-stage MIS Auto-Exit
        if self.mis_exit:
            self._scheduler.add_job(
                self.mis_exit.stage_1_graceful_exit,
                CronTrigger(day_of_week="mon-fri", hour=15, minute=0, timezone="Asia/Kolkata"),
                id="mis_exit_stage_1", replace_existing=True,
            )
            self._scheduler.add_job(
                self.mis_exit.stage_2_retry_unfilled,
                CronTrigger(day_of_week="mon-fri", hour=15, minute=5, timezone="Asia/Kolkata"),
                id="mis_exit_stage_2", replace_existing=True,
            )
            self._scheduler.add_job(
                self.mis_exit.stage_3_force_market_close,
                CronTrigger(day_of_week="mon-fri", hour=15, minute=10, timezone="Asia/Kolkata"),
                id="mis_exit_stage_3", replace_existing=True,
            )
            self._scheduler.add_job(
                self.mis_exit.stage_4_emergency_check,
                CronTrigger(day_of_week="mon-fri", hour=15, minute=12, timezone="Asia/Kolkata"),
                id="mis_exit_stage_4", replace_existing=True,
            )

        # 15:25 Expire unfilled day LIMIT orders & close persistent daily session
        self._scheduler.add_job(
            self._run_eod_order_cleanup,
            CronTrigger(day_of_week="mon-fri", hour=15, minute=25, timezone="Asia/Kolkata"),
            id="eod_order_cleanup", replace_existing=True,
        )

        # EOD summary + optional daily candle cache refresh (default 15:40)
        eod_h, eod_m = _hm("eod_time_ist", "15:40")
        self._scheduler.add_job(
            self.run_eod_review,
            CronTrigger(day_of_week="mon-fri", hour=eod_h, minute=eod_m, timezone="Asia/Kolkata"),
            id="eod_review", replace_existing=True,
        )

        # Autonomous Daily Strategy Review (default 16:00)
        sd_h, sd_m = _hm("strategy_daily_time_ist", "16:00")
        self._scheduler.add_job(
            self._run_strategy_review_daily,
            CronTrigger(day_of_week="mon-fri", hour=sd_h, minute=sd_m, timezone="Asia/Kolkata"),
            id="strategy_review_daily", replace_existing=True,
        )

        # Daily backup (default 16:30; staggerable across co-located experiments)
        bk_h, bk_m = _hm("backup_time_ist", "16:30")
        self._scheduler.add_job(
            self.run_daily_backup,
            CronTrigger(day_of_week="mon-fri", hour=bk_h, minute=bk_m, timezone="Asia/Kolkata"),
            id="daily_backup", replace_existing=True,
        )

        # Saturday Autonomous Weekly Strategy Review (gemini-4-neon-xhigh, default 09:00)
        sw_h, sw_m = _hm("strategy_weekly_time_ist", "09:00")
        self._scheduler.add_job(
            self._run_strategy_review_weekly,
            CronTrigger(day_of_week="sat", hour=sw_h, minute=sw_m, timezone="Asia/Kolkata"),
            id="strategy_review_weekly", replace_existing=True,
        )

        self._scheduler.start()
        logger.info(f"Scheduler started ({len(schedule_times)} daily PM turns + event monitor)")

    # ─── AUTH & AGENT WRAPPERS ───

    def _run_token_refresh(self):
        if not self.dhan_auth:
            logger.warning("Token refresh skipped: DhanAuth not configured")
            return
        try:
            owns_token_refresh = bool(self.config.get("data", {}).get("owns_dhan_token_refresh", True))
            if owns_token_refresh:
                new_token = self.dhan_auth.force_refresh()
            else:
                # Secondary bot: read primary bot's freshly refreshed shared token file (only minting if stale)
                new_token = self.dhan_auth.get_token(reload_from_disk=True)
            if self.data_client:
                if hasattr(self.data_client, "refresh_access_token"):
                    self.data_client.refresh_access_token(new_token)
                elif hasattr(self.data_client, "dhan"):
                    dhan = self.data_client.dhan
                    dhan.access_token = new_token
                    if isinstance(getattr(dhan, "header", None), dict):
                        dhan.header["access-token"] = new_token
                logger.info(
                    f"Dhan token {'refreshed' if owns_token_refresh else 'reloaded from shared cache'} and wired into data client"
                )
        except Exception as e:
            logger.error(f"Dhan token refresh failed: {e}")
            if self.notifier:
                self.notifier.send_error_alert("Dhan token refresh failed", str(e))

    def _run_premarket_research(self):
        try:
            if self._primary_provider == "agy":
                quota = self.quota_guard.check_quota(save_snapshot=True)
                if (not quota.auth_ok or quota.is_exhausted) and not self.agy_runner.claude_fallback_enabled:
                    return
            result = self.premarket_agent.run()
            logger.info(f"Pre-market analyst: {result.status} ({result.duration_seconds:.1f}s)")
        except Exception as e:
            logger.error(f"Pre-market analyst failed: {e}")

    def _run_strategy_review_daily(self):
        try:
            if self._primary_provider == "agy":
                quota = self.quota_guard.check_quota(save_snapshot=True)
                if (not quota.auth_ok or quota.is_exhausted) and not self.agy_runner.claude_fallback_enabled:
                    return
            result = self.strategy_agent.run_daily()
            logger.info(f"Strategy review (daily): {result.status} ({result.duration_seconds:.1f}s)")
        except Exception as e:
            logger.error(f"Daily strategy review failed: {e}")

    def _run_strategy_review_weekly(self):
        try:
            if self._primary_provider == "agy":
                quota = self.quota_guard.check_quota(save_snapshot=True)
                if (not quota.auth_ok or quota.is_exhausted) and not self.agy_runner.claude_fallback_enabled:
                    return
            result = self.strategy_agent.run_weekly()
            logger.info(f"Strategy review (weekly): {result.status} ({result.duration_seconds:.1f}s)")
        except Exception as e:
            logger.error(f"Weekly strategy review failed: {e}")

    def stop(self):
        """Graceful, idempotent shutdown."""
        self._is_running = False
        try:
            if self.portfolio_manager:
                self.portfolio_manager.close()
        except Exception:
            pass
        try:
            if self.mcp_server:
                self.mcp_server.stop()
        except Exception:
            pass
        if self._scheduler is not None and self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        if self.db:
            self.db.close()
        logger.info("Orchestrator stopped")

    # ─── HELPERS ───

    def _fetch_index_quotes(self) -> dict:
        if not self.data_client:
            return {}
        index_keys = [
            "NSE:NIFTY 50", "NSE:NIFTY BANK", "NSE:NIFTY IT",
            "NSE:NIFTY PHARMA", "NSE:NIFTY AUTO", "NSE:NIFTY METAL",
            "NSE:NIFTY REALTY", "NSE:NIFTY ENERGY", "NSE:NIFTY PSU BANK",
            "NSE:INDIA VIX",
        ]
        if not hasattr(self, "_index_prev_close_cache"):
            self._index_prev_close_cache: dict[str, tuple[str, float]] = {}
        today = date.today().isoformat()
        try:
            quotes = self.data_client.get_quote(index_keys)
            for key, data in quotes.items():
                ltp = data.get("last_price", 0)
                cached = self._index_prev_close_cache.get(key)
                prev_close = cached[1] if cached and cached[0] == today else 0
                if prev_close == 0:
                    try:
                        prev_close = self.data_client.get_index_prev_close(key)
                        if prev_close > 0:
                            self._index_prev_close_cache[key] = (today, prev_close)
                    except Exception:
                        prev_close = 0
                if prev_close > 0 and ltp > 0:
                    data["change_pct"] = round(((ltp - prev_close) / prev_close) * 100, 2)
                    if "ohlc" in data:
                        data["ohlc"]["close"] = prev_close
                else:
                    data["change_pct"] = 0
            return quotes
        except Exception as e:
            logger.warning(f"Failed to fetch index quotes: {e}")
            return {}

    def _fetch_etf_quotes(self) -> dict:
        if not self.data_client:
            return {}
        approved = self.config.get("etfs", {}).get("approved", [])
        keys = [f"NSE:{etf}" for etf in approved]
        try:
            return self.data_client.get_quote(keys)
        except Exception as e:
            logger.warning(f"Failed to fetch ETF quotes: {e}")
            return {}

    def _get_day_number(self) -> int:
        start_str = self.config.get("experiment", {}).get("start_date", "2026-12-09")
        start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
        return max(1, (date.today() - start_date).days + 1)
