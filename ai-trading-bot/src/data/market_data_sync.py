"""
Single-Writer Market Data Sync Daemon (`market-data-sync.service`).

Eliminates all Dhan API rate-limit collisions and cross-process locks when
multiple isolated trading bots run on the same host:
  - Owns ALL Dhan API calls on the VM (zero direct Dhan calls from trading bots)
  - Polls Dhan every 20s during NSE hours (09:15-15:30 IST) in just 2 bulk HTTP calls:
      1) `quote_data` for all ~517 equities + ETFs (LTP, OHLC, live cumulative volume,
         official exchange VWAP `average_price`, `buy_quantity`/`sell_quantity`,
         52w high/low, upper/lower circuit limits)
      2) `ohlc_data` for all 10 indices (NIFTY 50, BANKNIFTY, INDIA VIX, sector indices)
  - Aggregates ticks into 1-minute OHLCV base bars in `data/shared_market_cache.db`
    (`shared_bars_1m`, rolling 5 trading days) so every bot resamples 5m, 15m, 30m,
    and 60m candles + index intraday bars locally in <5ms with ZERO extra API calls
  - Owns the single daily 06:30 IST Dhan TOTP token refresh (`data/dhan_token.json`)
  - Owns the single 09:05 IST instruments + index prev-close refresh
  - Owns the single 15:45 IST EOD daily parquet refresh (`data/candle_cache/`) + bar pruning
  - Exposes a tiny single-threaded localhost HTTP backfill server (`127.0.0.1:8770`)
    ONLY used if the syncer restarts mid-day and early morning bars are missing.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

from src.broker.dhan_auth import DhanAuth
from src.broker.dhan_client import DhanDataClient
from src.broker.instruments import InstrumentManager
from src.data.market_data import MarketDataFetcher
from src.data.shared_market_cache import SharedMarketCache
from src.data.universe import UniverseFilter

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

INDEX_KEYS = [
    "NSE:NIFTY 50",
    "NSE:NIFTY BANK",
    "NSE:NIFTY IT",
    "NSE:NIFTY PHARMA",
    "NSE:NIFTY AUTO",
    "NSE:NIFTY METAL",
    "NSE:NIFTY REALTY",
    "NSE:NIFTY ENERGY",
    "NSE:NIFTY PSU BANK",
    "NSE:INDIA VIX",
]


class OneMinuteBarBuilder:
    """
    Deterministic tick-to-1-minute OHLCV bar aggregator from Dhan `quote_data` / `ohlc_data`.

    Handles cumulative session volume deltas cleanly:
      - If the first tick for a symbol arrives at market open (09:15-09:16 IST),
        records its cumulative volume as the opening minute's volume.
      - If the first tick arrives mid-day (e.g. after a daemon restart), seeds
        `last_cum_volume` with `delta_vol = 0` so multi-hour cumulative volume is
        never falsely dumped into a single 1-minute bar.
    """

    def __init__(self) -> None:
        self._trade_date: str = ""
        self._active_bars: dict[str, dict[str, Any]] = {}
        self._last_cum_vol: dict[str, int] = {}

    def _reset_if_new_day(self, trade_date: str) -> None:
        if self._trade_date != trade_date:
            self._trade_date = trade_date
            self._active_bars.clear()
            self._last_cum_vol.clear()

    def ingest(
        self,
        quotes: dict[str, dict],
        now_ist: Optional[datetime] = None,
    ) -> list[tuple[str, str, int, float, float, float, float, int, float]]:
        """
        Fold a batch of live quotes into 1-minute OHLCV bars.
        Returns rows ready for `SharedMarketCache.upsert_1m_bars(rows)`:
          (key, trade_date, bar_ts, open, high, low, close, volume, vwap)
        """
        dt = (now_ist or datetime.now(IST)).astimezone(IST)
        trade_date = dt.date().isoformat()
        self._reset_if_new_day(trade_date)

        bar_ts = (int(dt.timestamp()) // 60) * 60
        is_opening_minute = (dt.hour == 9 and dt.minute in (15, 16))
        rows: list[tuple[str, str, int, float, float, float, float, int, float]] = []

        for key, q in quotes.items():
            if not isinstance(q, dict):
                continue
            ltp = float(q.get("last_price") or 0.0)
            if ltp <= 0:
                continue

            cum_vol = max(0, int(q.get("volume") or 0))
            vwap = float(q.get("average_price") or 0.0)

            if key not in self._last_cum_vol:
                delta_vol = cum_vol if is_opening_minute else 0
                self._last_cum_vol[key] = cum_vol
            else:
                prev_vol = self._last_cum_vol[key]
                delta_vol = (cum_vol - prev_vol) if cum_vol >= prev_vol else 0
                if cum_vol > prev_vol:
                    self._last_cum_vol[key] = cum_vol

            cur = self._active_bars.get(key)
            if cur is None or cur["bar_ts"] != bar_ts:
                if cur is not None and cur["bar_ts"] < bar_ts:
                    # Emit finalized previous minute one last time
                    rows.append((
                        key,
                        trade_date,
                        cur["bar_ts"],
                        cur["open"],
                        cur["high"],
                        cur["low"],
                        cur["close"],
                        cur["volume"],
                        cur["vwap"],
                    ))
                cur = {
                    "bar_ts": bar_ts,
                    "open": ltp,
                    "high": ltp,
                    "low": ltp,
                    "close": ltp,
                    "volume": delta_vol,
                    "vwap": vwap,
                }
                self._active_bars[key] = cur
            else:
                if ltp > cur["high"]:
                    cur["high"] = ltp
                if ltp < cur["low"]:
                    cur["low"] = ltp
                cur["close"] = ltp
                cur["volume"] += delta_vol
                if vwap > 0:
                    cur["vwap"] = vwap

            rows.append((
                key,
                trade_date,
                cur["bar_ts"],
                cur["open"],
                cur["high"],
                cur["low"],
                cur["close"],
                cur["volume"],
                cur["vwap"],
            ))

        return rows


class MarketDataSyncService:
    """
    Standalone zero-LLM market data syncer for all co-located trading experiments.
    """

    def __init__(
        self,
        config_path: str = "config/config.yaml",
        poll_interval_sec: float = 20.0,
        http_host: str = "127.0.0.1",
        http_port: int = 8770,
        keep_bar_days: int = 5,
    ):
        self._project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        load_dotenv(os.path.join(self._project_root, "config", ".env"))

        resolved_cfg = (
            config_path if os.path.isabs(config_path)
            else os.path.join(self._project_root, config_path)
        )
        with open(resolved_cfg, "r", encoding="utf-8") as f:
            self.config = yaml.safe_load(f) or {}
        self._resolve_env_vars(self.config)

        self.poll_interval_sec = max(5.0, float(poll_interval_sec))
        self.http_host = http_host
        self.http_port = int(http_port)
        self.keep_bar_days = max(1, int(keep_bar_days))

        self._stop_event = threading.Event()
        self._dhan_lock = threading.Lock()
        self._scheduler: Optional[BackgroundScheduler] = None
        self._httpd: Optional[HTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None

        self.dhan_auth: Optional[DhanAuth] = None
        self.data_client: Optional[DhanDataClient] = None
        self.instruments: Optional[InstrumentManager] = None
        self.universe_filter: Optional[UniverseFilter] = None
        self.market_data: Optional[MarketDataFetcher] = None
        self.shared_cache: Optional[SharedMarketCache] = None
        self.bar_builder = OneMinuteBarBuilder()

        self._equity_keys: list[str] = []
        self._universe_symbols: list[str] = []
        self._last_sync_ts: float = 0.0
        self._bars_started_date: str = ""

        self._setup_logging()

    def _resolve_env_vars(self, config: dict) -> None:
        for key, value in config.items():
            if isinstance(value, dict):
                self._resolve_env_vars(value)
            elif isinstance(value, str) and value.startswith("${") and value.endswith("}"):
                config[key] = os.environ.get(value[2:-1], "")

    def _setup_logging(self) -> None:
        log_dir = os.path.join(self._project_root, "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_file = os.path.join(log_dir, "market_data_sync.log")
        root = logging.getLogger()
        if not root.handlers:
            logging.basicConfig(
                level=logging.INFO,
                format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                handlers=[
                    logging.FileHandler(log_file, encoding="utf-8"),
                    logging.StreamHandler(),
                ],
            )

    def boot(self) -> None:
        """Initialize Dhan auth, single-writer DhanDataClient, shared cache, and universe."""
        logger.info("=" * 60)
        logger.info("MARKET DATA SYNC SERVICE BOOTING")
        logger.info("=" * 60)

        data_cfg = self.config.get("data", {}) or {}
        raw_cache_path = data_cfg.get("shared_cache_path", os.path.join("data", "shared_market_cache.db"))
        cache_path = (
            raw_cache_path if os.path.isabs(raw_cache_path)
            else os.path.join(self._project_root, raw_cache_path)
        )
        self.shared_cache = SharedMarketCache(cache_path)

        dhan_cfg = self.config.get("dhan", {}) or {}
        client_id = dhan_cfg.get("client_id", "")
        pin = dhan_cfg.get("pin", "")
        totp_secret = dhan_cfg.get("totp_secret", "")
        fallback_token = dhan_cfg.get("access_token", "")
        token_file = os.path.join(self._project_root, "data", "dhan_token.json")
        instruments_csv = os.path.join(self._project_root, "data", "instruments_cache.csv")

        if not client_id:
            raise RuntimeError("DHAN_CLIENT_ID missing in config/.env — cannot start market-data-sync")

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
            shared_cache_path=cache_path,
            token_file=token_file,
            local_reader_only=False,
            instruments_cache_path=instruments_csv,
        )
        self.instruments = InstrumentManager(
            data_client=self.data_client,
            cache_path=instruments_csv,
        )
        self.market_data = MarketDataFetcher(
            data_client=self.data_client,
            instrument_manager=self.instruments,
            config=self.config,
        )
        self.universe_filter = UniverseFilter(
            instrument_manager=self.instruments,
            config=self.config,
        )

        # Load instruments cache (refresh from Dhan if missing or stale from a previous day)
        self._refresh_instruments_and_universe(force_download=not os.path.exists(instruments_csv))

        # Seed index previous closes for today (cached in SQLite — 0 calls if already present)
        self.seed_index_prev_closes()

        # Perform one initial quote sync immediately so shared_quotes is fresh on boot
        self.sync_quotes_once()
        self.shared_cache.set_meta("syncer_pid", os.getpid())
        self.shared_cache.set_meta("syncer_boot_iso", datetime.now(IST).isoformat())
        logger.info(
            f"MARKET DATA SYNC READY: {len(self._equity_keys)} equities+ETFs + "
            f"{len(INDEX_KEYS)} indices | poll={self.poll_interval_sec:.0f}s | "
            f"backfill=http://{self.http_host}:{self.http_port}"
        )

    def _refresh_instruments_and_universe(self, force_download: bool = False) -> None:
        assert self.instruments is not None and self.universe_filter is not None
        if force_download:
            try:
                with self._dhan_lock:
                    self.instruments.refresh_instruments()
            except Exception as e:
                logger.warning(f"Instrument refresh failed, loading disk cache: {e}")
                self.instruments.load_cache()
        else:
            if not self.instruments.load_cache():
                with self._dhan_lock:
                    self.instruments.refresh_instruments()

        universe = self.universe_filter.refresh()
        approved_etfs = list((self.config.get("etfs", {}) or {}).get("approved", []) or [])
        seen: set[str] = set()
        eq_syms: list[str] = []
        for sym in list(universe) + approved_etfs:
            s = str(sym).strip().upper()
            if s and s not in seen:
                seen.add(s)
                eq_syms.append(s)

        self._universe_symbols = eq_syms
        self._equity_keys = [f"NSE:{s}" for s in eq_syms]
        logger.info(f"Universe loaded for sync: {len(self._equity_keys)} NSE equities+ETFs")

    def seed_index_prev_closes(self) -> int:
        """Ensure today's prev_close is seeded in shared_index_prev_close for all 10 indices."""
        assert self.data_client is not None and self.shared_cache is not None
        today = datetime.now(IST).date().isoformat()
        seeded = 0
        for key in INDEX_KEYS:
            if self.shared_cache.get_index_prev_close(key, trade_date=today) > 0:
                seeded += 1
                continue
            try:
                with self._dhan_lock:
                    val = self.data_client.get_index_prev_close(key)
                if val > 0:
                    seeded += 1
            except Exception as e:
                logger.warning(f"Failed seeding prev_close for {key}: {e}")
        logger.info(f"Index prev_close seeded: {seeded}/{len(INDEX_KEYS)} for {today}")
        return seeded

    @staticmethod
    def is_nse_bar_window(now_ist: Optional[datetime] = None) -> bool:
        """True during NSE regular trading hours Mon-Fri 09:15:00-15:30:59 IST."""
        dt = (now_ist or datetime.now(IST)).astimezone(IST)
        if dt.weekday() >= 5:
            return False
        mins = dt.hour * 60 + dt.minute
        return (9 * 60 + 15) <= mins <= (15 * 60 + 30)

    @staticmethod
    def is_poll_window(now_ist: Optional[datetime] = None) -> bool:
        """True Mon-Fri 09:14-15:32 IST (covers open bell + closing tick)."""
        dt = (now_ist or datetime.now(IST)).astimezone(IST)
        if dt.weekday() >= 5:
            return False
        mins = dt.hour * 60 + dt.minute
        return (9 * 60 + 14) <= mins <= (15 * 60 + 32)

    def sync_quotes_once(
        self,
        record_bars: Optional[bool] = None,
        now_ist: Optional[datetime] = None,
    ) -> dict:
        """
        Execute one full market-wide sync cycle (2 bulk Dhan HTTP calls):
          1. `quote_data` for all equities + ETFs (~517 symbols)
          2. `ohlc_data` for all 10 indices
        Writes all quotes to `shared_quotes` and, during NSE hours, updates 1m bars.
        """
        assert self.data_client is not None and self.shared_cache is not None
        dt = (now_ist or datetime.now(IST)).astimezone(IST)
        t0 = time.time()

        with self._dhan_lock:
            eq_quotes = self.data_client.get_full_quote(self._equity_keys, bypass_cache=True)
            idx_quotes = self.data_client.get_quote(INDEX_KEYS, bypass_cache=True)

        merged: dict[str, dict] = {}
        merged.update(eq_quotes)
        merged.update(idx_quotes)

        should_bar = self.is_nse_bar_window(dt) if record_bars is None else bool(record_bars)
        bars_written = 0
        if should_bar and merged:
            rows = self.bar_builder.ingest(merged, now_ist=dt)
            bars_written = self.shared_cache.upsert_1m_bars(rows)
            td = dt.date().isoformat()
            if self._bars_started_date != td and bars_written > 0:
                self._bars_started_date = td
                self.shared_cache.set_meta("bars_started_date", td)
                self.shared_cache.set_meta("bars_started_iso", dt.isoformat())
            if bars_written > 0:
                self.shared_cache.set_meta("last_bar_ts", (int(dt.timestamp()) // 60) * 60)

        now_ts = time.time()
        self._last_sync_ts = now_ts
        self.shared_cache.set_meta("last_quote_sync_at", now_ts)
        self.shared_cache.set_meta("last_sync_iso", dt.isoformat())
        self.shared_cache.set_meta("synced_equities", len(eq_quotes))
        self.shared_cache.set_meta("synced_indices", len(idx_quotes))
        elapsed = round(now_ts - t0, 2)

        logger.info(
            f"Sync cycle done in {elapsed:.2f}s: eq={len(eq_quotes)}/{len(self._equity_keys)}, "
            f"idx={len(idx_quotes)}/{len(INDEX_KEYS)}, bars_1m={bars_written}"
        )
        return {
            "equities": len(eq_quotes),
            "indices": len(idx_quotes),
            "bars_written": bars_written,
            "elapsed_sec": elapsed,
        }

    def run_token_refresh(self) -> None:
        """06:30 IST daily: single host-wide Dhan TOTP access-token refresh."""
        if not self.dhan_auth or not self.data_client:
            return
        try:
            with self._dhan_lock:
                new_token = self.dhan_auth.force_refresh()
                self.data_client.refresh_access_token(new_token)
            logger.info("06:30 Dhan TOTP token refreshed and persisted to data/dhan_token.json")
        except Exception as e:
            logger.error(f"Dhan TOTP token refresh failed: {e}")

    def run_morning_prep(self) -> None:
        """09:05 IST Mon-Fri: refresh instruments CSV, universe, and today's index prev closes."""
        try:
            self._refresh_instruments_and_universe(force_download=True)
            self.seed_index_prev_closes()
            self.sync_quotes_once(record_bars=False)
            logger.info("09:05 morning prep complete")
        except Exception as e:
            logger.error(f"Morning prep failed: {e}")

    def refresh_eod_daily_cache(self) -> int:
        """15:45 IST Mon-Fri: single daily parquet cache refresh for all symbols + prune old bars."""
        assert self.market_data is not None and self.shared_cache is not None
        t0 = time.time()
        refreshed = 0
        logger.info(f"Starting EOD daily parquet refresh for {len(self._universe_symbols)} symbols...")
        for sym in self._universe_symbols:
            if self._stop_event.is_set():
                break
            try:
                with self._dhan_lock:
                    df = self.market_data.fetch_daily_candles(
                        sym, "NSE", days=400, use_cache=False, cache_only=False
                    )
                if df is not None and not df.empty:
                    refreshed += 1
            except Exception as e:
                logger.warning(f"EOD daily refresh failed for {sym}: {e}")

        pruned = self.shared_cache.prune_old_bars(keep_days=self.keep_bar_days)
        self.shared_cache.set_meta("last_eod_refresh_date", datetime.now(IST).date().isoformat())
        logger.info(
            f"EOD daily cache refresh complete: {refreshed}/{len(self._universe_symbols)} symbols "
            f"in {time.time() - t0:.0f}s (pruned {pruned} old 1m bars)"
        )
        return refreshed

    def backfill_intraday(self, exchange: str, symbol: str, interval_min: int = 5) -> dict:
        """
        Single-threaded on-demand backfill ONLY used when morning 1m bars are missing
        (e.g., if `market-data-sync` was restarted mid-day after 09:25 IST).
        """
        assert self.data_client is not None and self.shared_cache is not None and self.instruments is not None
        exch = exchange.upper().strip()
        sym = symbol.upper().strip()
        key = f"{exch}:{sym}"
        iv = max(1, int(interval_min))
        now_ist = datetime.now(IST)
        td = now_ist.date().isoformat()

        if self.shared_cache.has_morning_coverage(key, td):
            return {"status": "ok", "source": "bars_1m", "key": key}

        sec_id = self.instruments.get_token(exch, sym)
        if not sec_id:
            info = self.data_client._resolve(key)
            sec_id = info[0] if info else None
        if not sec_id:
            return {"status": "not_found", "key": key}

        existing = self.shared_cache.get_intraday_candles(str(sec_id), iv, td)
        if existing is not None:
            return {"status": "ok", "source": "shared_intraday", "key": key, "bars": len(existing)}

        today_open = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
        with self._dhan_lock:
            candles = self.data_client._fetch_intraday(
                str(sec_id), today_open, now_ist, iv, symbol_key=key
            )
        return {"status": "ok", "source": "dhan_backfill", "key": key, "bars": len(candles)}

    def _start_backfill_http_server(self) -> None:
        service = self

        class BackfillHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.debug("BackfillHTTP: " + (format % args))

            def _send_json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/")
                qs = parse_qs(parsed.query)

                if path == "/health":
                    health = service.shared_cache.get_sync_health() if service.shared_cache else {}
                    health["universe_count"] = len(service._equity_keys)
                    self._send_json(200, health)
                    return

                if path == "/quote_refresh":
                    if time.time() - service._last_sync_ts >= 15.0:
                        res = service.sync_quotes_once()
                    else:
                        res = {"status": "fresh", "age_sec": round(time.time() - service._last_sync_ts, 1)}
                    self._send_json(200, res)
                    return

                if path.startswith("/intraday/"):
                    parts = path.split("/")
                    if len(parts) >= 4:
                        exch, sym = parts[2], parts[3]
                        iv = int((qs.get("interval") or ["5"])[0])
                        try:
                            res = service.backfill_intraday(exch, sym, interval_min=iv)
                            self._send_json(200, res)
                        except Exception as e:
                            self._send_json(500, {"status": "error", "error": str(e)[:200]})
                        return

                self._send_json(404, {"status": "not_found"})

        self._httpd = HTTPServer((self.http_host, self.http_port), BackfillHandler)
        self._http_thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="market-data-backfill-http",
            daemon=True,
        )
        self._http_thread.start()
        logger.info(f"Backfill HTTP endpoint listening on http://{self.http_host}:{self.http_port}")

    def start_scheduler(self) -> None:
        self._scheduler = BackgroundScheduler(timezone="Asia/Kolkata")
        self._scheduler.add_job(
            self.run_token_refresh,
            CronTrigger(hour=6, minute=30, timezone="Asia/Kolkata"),
            id="sync_dhan_token_refresh",
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.run_morning_prep,
            CronTrigger(day_of_week="mon-fri", hour=9, minute=5, timezone="Asia/Kolkata"),
            id="sync_morning_prep",
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.refresh_eod_daily_cache,
            CronTrigger(day_of_week="mon-fri", hour=15, minute=45, timezone="Asia/Kolkata"),
            id="sync_eod_daily_cache",
            replace_existing=True,
        )
        self._scheduler.start()
        logger.info("Sync scheduler started (06:30 token, 09:05 prep, 15:45 EOD parquet+prune)")

    def run_forever(self) -> None:
        """Start HTTP backfill server, APScheduler, and the 20-second NSE market-hours loop."""
        self._start_backfill_http_server()
        self.start_scheduler()
        logger.info("Entering market-data-sync poll loop...")

        while not self._stop_event.is_set():
            now_ist = datetime.now(IST)
            if self.is_poll_window(now_ist):
                cycle_start = time.time()
                try:
                    self.sync_quotes_once(now_ist=now_ist)
                except Exception as e:
                    logger.error(f"Poll cycle failed: {e}", exc_info=True)
                elapsed = time.time() - cycle_start
                sleep_for = max(1.0, self.poll_interval_sec - elapsed)
                self._stop_event.wait(timeout=sleep_for)
            else:
                # Idle cleanly outside market hours (heartbeat check every 30s)
                self._stop_event.wait(timeout=30.0)

    def stop(self) -> None:
        self._stop_event.set()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._scheduler is not None and self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        logger.info("MarketDataSyncService stopped")
