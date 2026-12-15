"""
Dhan API wrapper for market data.
Provides: live quotes, OHLC candles (5min, daily), instrument lookup.
Rate limits: 1 req/sec, 20K requests/day.
No order execution — paper trading only.
"""

import csv
import logging
import os
import time
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd
import requests

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))


class RateLimiter:
    """Token-bucket rate limiter."""

    def __init__(self, max_calls: int, period_seconds: float):
        self.max_calls = max_calls
        self.period = period_seconds
        self.calls: list[float] = []
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.time()
            self.calls = [t for t in self.calls if now - t < self.period]
            if len(self.calls) >= self.max_calls:
                sleep_time = self.period - (now - self.calls[0])
                if sleep_time > 0:
                    time.sleep(sleep_time)
            self.calls.append(time.time())


class DhanDataClient:
    """
    Market data client using Dhan API.
    Provides the same interface as KiteClientWrapper (data methods only).
    Handles symbol-to-security_id translation internally.
    """

    def __init__(
        self,
        client_id: str,
        access_token: str,
        notifier=None,
        shared_cache_path: Optional[str] = None,
        token_file: Optional[str] = None,
        local_reader_only: bool = False,
        sync_service_url: str = "",
        instruments_cache_path: Optional[str] = None,
    ):
        self._client_id = client_id
        self._access_token = access_token
        self._token_file = token_file
        self._local_reader_only = bool(local_reader_only)
        self._sync_service_url = (sync_service_url or "").rstrip("/")
        self._instruments_cache_path = instruments_cache_path
        self._token_file_mtime: float = self._read_token_mtime()
        self._last_stale_warn_at: float = 0.0
        self.dhan = (
            None
            if (self._local_reader_only or not client_id or not access_token)
            else self._build_sdk_client(client_id, access_token)
        )
        self.notifier = notifier
        self._shared_cache = None
        if shared_cache_path:
            try:
                from src.data.shared_market_cache import SharedMarketCache
                self._shared_cache = SharedMarketCache(shared_cache_path)
            except Exception as e:
                logger.warning(f"SharedMarketCache disabled: {e}")

        # Rate limiter: Dhan market-feed endpoints are sticky when bursted;
        # 1 req / 2s across all market-feed endpoints avoids "805 too many requests"
        self._limiter = RateLimiter(max_calls=1, period_seconds=2.0)

        # Symbol mapping: "NSE:RELIANCE" -> (security_id, dhan_segment)
        # dhan_segment is NSE_EQ / BSE_EQ / IDX_I / NSE_CURRENCY / BSE_CURRENCY
        self._symbol_info: dict[str, tuple[int, str]] = {}
        # Reverse: security_id -> "NSE:RELIANCE"
        self._secid_to_symbol: dict[int, str] = {}
        # Equity-only view kept for backwards-compat callers
        self._symbol_to_secid: dict[str, int] = {}

        # Aliases — the pulse code uses Kite-style names; Dhan uses different ones.
        # Keys are "EXCHANGE:SYMBOL" as passed in; values are the Dhan
        # trading-symbol key we look up.
        self._aliases: dict[str, str] = {
            "NSE:NIFTY 50": "NSE:NIFTY",
            "NSE:NIFTY BANK": "NSE:BANKNIFTY",
            "NSE:NIFTY IT": "NSE:NIFTYIT",
            "NSE:INDIA VIX": "NSE:INDIA VIX",
        }
        if self._instruments_cache_path:
            self._load_mapping_from_csv(self._instruments_cache_path)

    @staticmethod
    def _build_sdk_client(client_id: str, access_token: str):
        import dhanhq as dhanhq_pkg
        DhanHQ = dhanhq_pkg.dhanhq
        DhanContext = getattr(dhanhq_pkg, "DhanContext", None)
        if DhanContext is not None:
            return DhanHQ(DhanContext(client_id, access_token))
        return DhanHQ(client_id=client_id, access_token=access_token)

    def _read_token_mtime(self) -> float:
        if not self._token_file:
            return 0.0
        try:
            import os as _os
            return _os.path.getmtime(self._token_file)
        except OSError:
            return 0.0

    def _sync_shared_token_if_updated(self) -> None:
        """Hot-reload shared data/dhan_token.json if another co-located process refreshed it."""
        if not self._token_file:
            return
        mtime = self._read_token_mtime()
        if mtime <= self._token_file_mtime:
            return
        try:
            import json as _json
            with open(self._token_file, "r", encoding="utf-8") as f:
                data = _json.load(f)
            new_tok = (data or {}).get("accessToken", "")
            self._token_file_mtime = mtime
            if new_tok and new_tok != self._access_token:
                self.refresh_access_token(new_tok)
                logger.info("DhanDataClient hot-reloaded updated shared token from disk")
        except Exception as e:
            logger.debug(f"Shared token reload skipped: {e}")

    def refresh_access_token(self, new_token: str) -> None:
        """Swap in a refreshed Dhan access token (keeps symbol maps & rate limiter)."""
        self._access_token = new_token
        self.dhan = self._build_sdk_client(self._client_id, new_token)
        self._token_file_mtime = self._read_token_mtime()

    def _load_mapping_from_csv(self, csv_path: str) -> None:
        """Populate symbol <-> security_id maps from local instruments_cache.csv (zero network calls)."""
        if not csv_path or not os.path.exists(csv_path):
            return
        try:
            loaded = 0
            with open(csv_path, "r", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    exchange = str(row.get("exchange") or "").strip()
                    symbol = str(row.get("tradingsymbol") or "").strip()
                    if not exchange or not symbol:
                        continue
                    try:
                        sec_id = int(row.get("instrument_token") or 0)
                    except (ValueError, TypeError):
                        continue
                    if sec_id <= 0:
                        continue
                    seg = str(row.get("segment") or "")
                    inst_type = str(row.get("instrument_type") or "")
                    is_eq = inst_type == "EQ" or seg.endswith("-EQ")
                    dhan_seg = (
                        ("NSE_EQ" if exchange == "NSE" else "BSE_EQ")
                        if is_eq
                        else ("IDX_I" if seg.endswith("-I") else f"{exchange}_EQ")
                    )
                    key = f"{exchange}:{symbol}"
                    if key not in self._symbol_info:
                        self._symbol_info[key] = (sec_id, dhan_seg)
                        self._secid_to_symbol[sec_id] = key
                        if is_eq:
                            self._symbol_to_secid[key] = sec_id
                        loaded += 1
            if loaded:
                logger.info(f"Loaded {loaded} symbol mappings from local cache {csv_path}")
        except Exception as e:
            logger.debug(f"Failed loading symbol mapping from CSV {csv_path}: {e}")

    def _ensure_mapping(self, keys: list[str]) -> None:
        """Ensure all keys have security_id mappings. Load instruments if needed."""
        missing = [k for k in keys if k not in self._symbol_to_secid]
        if missing and not self._symbol_to_secid:
            if self._local_reader_only:
                if self._instruments_cache_path:
                    self._load_mapping_from_csv(self._instruments_cache_path)
                return
            logger.info("Loading Dhan instrument list for symbol mapping...")
            self._load_instrument_mapping()

    def _load_instrument_mapping(self) -> None:
        """
        Load the full instrument list and build symbol -> (sec_id, segment) map.
        Supports equity (E), indices (I), and currency (C) segments.
        Derivatives (D) are skipped — we don't trade F&O.
        """
        try:
            df = self.dhan.fetch_security_list(mode='compact')
            if df is None or df.empty:
                logger.error("Failed to fetch Dhan security list")
                return

            eq_count = idx_count = cur_count = 0
            for _, row in df.iterrows():
                exchange = str(row.get("SEM_EXM_EXCH_ID", ""))
                symbol = str(row.get("SEM_TRADING_SYMBOL", "")).strip()
                seg_letter = str(row.get("SEM_SEGMENT", "")).strip()
                try:
                    sec_id = int(row.get("SEM_SMST_SECURITY_ID", 0))
                except (ValueError, TypeError):
                    continue

                if not symbol or sec_id == 0:
                    continue

                # Determine Dhan segment code
                dhan_seg = None
                if seg_letter == "E":
                    dhan_seg = "NSE_EQ" if exchange == "NSE" else "BSE_EQ"
                    eq_count += 1
                elif seg_letter == "I":
                    dhan_seg = "IDX_I"
                    idx_count += 1
                elif seg_letter == "C":
                    dhan_seg = (
                        "NSE_CURRENCY" if exchange == "NSE" else "BSE_CURRENCY"
                    )
                    cur_count += 1
                else:
                    continue  # skip derivatives

                key = f"{exchange}:{symbol}"
                # Only set if not already present — avoids currency futures
                # clobbering the spot symbol (there are many USDINR-FUT rows).
                if key not in self._symbol_info:
                    self._symbol_info[key] = (sec_id, dhan_seg)
                    self._secid_to_symbol[sec_id] = key
                    if seg_letter == "E":
                        self._symbol_to_secid[key] = sec_id

            logger.info(
                f"Loaded Dhan symbols — equity:{eq_count} index:{idx_count} "
                f"currency:{cur_count} (total distinct keys: {len(self._symbol_info)})"
            )
        except Exception as e:
            logger.error(f"Failed to load Dhan instrument mapping: {e}")

    def _resolve(self, key: str) -> Optional[tuple[int, str]]:
        """
        Resolve a user-facing key like "NSE:NIFTY 50" to (sec_id, dhan_segment).
        Applies alias table so orchestrator can keep Kite-style names.
        """
        self._ensure_mapping([key])
        # Direct hit first
        info = self._symbol_info.get(key)
        if info:
            return info
        # Try alias
        alias = self._aliases.get(key)
        if alias:
            return self._symbol_info.get(alias)
        return None

    def _get_secid(self, key: str) -> Optional[int]:
        """Back-compat: return just the security_id."""
        info = self._resolve(key)
        return info[0] if info else None

    def _retry(self, func, max_retries: int = 3, delay: float = 1.0):
        """Retry with exponential backoff."""
        for attempt in range(max_retries):
            try:
                return func()
            except Exception as e:
                if attempt == max_retries - 1:
                    logger.error(f"Final retry failed: {e}")
                    raise
                wait = delay * (2 ** attempt)
                logger.warning(
                    f"Retry {attempt + 1}/{max_retries} after {wait:.1f}s: {str(e)[:100]}"
                )
                time.sleep(wait)

    def _is_rate_limit_response(self, resp: dict) -> bool:
        """Detect Dhan's '805 too many requests' or empty-remarks transient throttle failure."""
        if not isinstance(resp, dict) or resp.get("status") == "success":
            return False
        raw_low = str(resp).lower()
        # Never treat real auth failures as rate limits
        if any(tok in raw_low for tok in ("dh-906", "invalid token", "unauthorized", "token expired")):
            return False
        data = resp.get("data", {})
        if isinstance(data, dict):
            inner = data.get("data", {})
            if isinstance(inner, dict) and "805" in inner:
                return True
        if any(tok in raw_low for tok in ("805", "too many requests", "rate limit")):
            return True
        # Dhan frequently returns an all-None remarks dict on burst throttling
        remarks = resp.get("remarks")
        if (
            isinstance(remarks, dict)
            and remarks.get("error_code") is None
            and remarks.get("error_type") is None
            and remarks.get("error_message") is None
        ):
            return True
        return False

    @staticmethod
    def _is_nse_market_hours(now_ist: Optional[datetime] = None) -> bool:
        dt = now_ist or datetime.now(IST)
        if dt.weekday() >= 5:
            return False
        mins = dt.hour * 60 + dt.minute
        return (9 * 60 + 15) <= mins <= (15 * 60 + 30)

    def _warn_if_sync_stale(self) -> None:
        """Warn (rate-limited to every 5m) if market-data-sync heartbeat is stale during market hours."""
        if not self._shared_cache or not self._is_nse_market_hours():
            return
        now = time.time()
        if now - self._last_stale_warn_at < 300:
            return
        health = self._shared_cache.get_sync_health()
        age = health.get("age_seconds")
        if age is not None and age > 120:
            self._last_stale_warn_at = now
            logger.warning(
                f"SharedMarketCache heartbeat is stale ({age:.0f}s old) during NSE market hours — "
                f"check market-data-sync.service"
            )

    def _call_market_feed(self, method_name: str, seg_groups: dict) -> dict:
        """
        Call a Dhan market-feed method (ticker_data / ohlc_data / quote_data) with
        rate-limit awareness and shared-token hot-reload.
        """
        if self.dhan is None:
            return {"status": "failure", "remarks": "Dhan SDK disabled in local_reader_only mode"}
        self._sync_shared_token_if_updated()
        method = getattr(self.dhan, method_name)
        backoff = 2.0
        for attempt in range(3):
            self._limiter.wait()
            resp = method(seg_groups)
            if isinstance(resp, dict) and resp.get("status") == "success":
                return resp
            if self._is_rate_limit_response(resp):
                logger.warning(
                    f"Dhan {method_name} rate-limited/throttled, "
                    f"backing off {backoff:.0f}s (attempt {attempt + 1}/3)"
                )
                time.sleep(backoff)
                backoff *= 2
                continue
            # Non-rate-limit failure: return immediately so caller can log it
            return resp
        return resp

    # ─── QUOTES ───

    def get_full_quote(self, instruments: list[str], bypass_cache: bool = False) -> dict:
        """
        Fetch full market-depth quotes via Dhan `quote_data` (single bulk call up to 900 symbols):
        returns last_price, ohlc, live cumulative volume, official exchange average_price (VWAP),
        buy_quantity, sell_quantity, 52-week high/low, and upper/lower circuit limits.
        Used by `market-data-sync.service`; falls back to `get_quote` in local_reader_only mode.
        """
        if self._local_reader_only:
            return self.get_quote(instruments)

        result: dict[str, dict] = {}
        missing = list(instruments)
        if not bypass_cache and self._shared_cache is not None and instruments:
            cached = self._shared_cache.get_quotes(instruments, require_ohlc=True)
            if cached:
                result.update(cached)
                missing = [k for k in instruments if k not in cached]
                if not missing:
                    return result

        self._ensure_mapping(missing)

        seg_groups: dict[str, list[int]] = {}
        key_by_secid: dict[int, str] = {}
        for key in missing:
            info = self._resolve(key)
            if not info:
                continue
            sec_id, segment = info
            seg_groups.setdefault(segment, []).append(sec_id)
            key_by_secid[sec_id] = key

        if not seg_groups:
            return result

        fetched: dict[str, dict] = {}
        # Chunk any segment >900 to stay safely below Dhan's 1000-instrument limit
        for segment, sec_ids in seg_groups.items():
            for i in range(0, len(sec_ids), 900):
                chunk = sec_ids[i : i + 900]
                resp = self._call_market_feed("quote_data", {segment: chunk})
                if not isinstance(resp, dict) or resp.get("status") != "success":
                    logger.warning(
                        f"Dhan quote_data failed for {segment} ({len(chunk)} syms): "
                        f"{resp.get('remarks', '') if isinstance(resp, dict) else resp}; falling back to ohlc_data"
                    )
                    resp = self._call_market_feed("ohlc_data", {segment: chunk})
                if not isinstance(resp, dict) or resp.get("status") != "success":
                    logger.error(f"Dhan quote_data/ohlc_data failed for {segment}: {resp.get('remarks', '') if isinstance(resp, dict) else resp}")
                    continue

                outer = resp.get("data")
                inner = outer.get("data", {}) if isinstance(outer, dict) else {}
                for _, sec_data in inner.items():
                    if not isinstance(sec_data, dict):
                        continue
                    for sec_id_str, quote in sec_data.items():
                        try:
                            sec_id = int(sec_id_str)
                        except (ValueError, TypeError):
                            continue
                        key = key_by_secid.get(sec_id, "")
                        if not key or not isinstance(quote, dict):
                            continue
                        fetched[key] = {
                            "last_price": float(quote.get("last_price", 0) or 0),
                            "ohlc": quote.get("ohlc", {}) or {},
                            "volume": int(quote.get("volume", 0) or 0),
                            "average_price": float(quote.get("average_price", 0) or 0),
                            "buy_quantity": int(quote.get("buy_quantity", 0) or 0),
                            "sell_quantity": int(quote.get("sell_quantity", 0) or 0),
                            "last_quantity": int(quote.get("last_quantity", 0) or 0),
                            "net_change": float(quote.get("net_change", 0) or 0),
                            "high_52w": float(quote.get("52_week_high", 0) or 0),
                            "low_52w": float(quote.get("52_week_low", 0) or 0),
                            "upper_circuit_limit": float(quote.get("upper_circuit_limit", 0) or 0),
                            "lower_circuit_limit": float(quote.get("lower_circuit_limit", 0) or 0),
                            "last_trade_time": str(quote.get("last_trade_time", "") or ""),
                        }

        if fetched and self._shared_cache is not None:
            self._shared_cache.put_quotes(fetched, has_ohlc=True)
        result.update(fetched)
        return result

    def get_quote(self, instruments: list[str], bypass_cache: bool = False) -> dict:
        """
        Get OHLC quotes for instruments (LTP + open/high/low/close + volume + VWAP/depth if synced).
        In `local_reader_only` mode, reads exclusively from `SharedMarketCache` (zero Dhan calls).
        """
        if self._local_reader_only:
            if self._shared_cache is None or not instruments:
                return {}
            self._warn_if_sync_stale()
            return self._shared_cache.get_quotes(instruments, require_ohlc=True, ttl_sec=0)

        result: dict[str, dict] = {}
        missing = list(instruments)
        if not bypass_cache and self._shared_cache is not None and instruments:
            cached = self._shared_cache.get_quotes(instruments, require_ohlc=True)
            if cached:
                result.update(cached)
                missing = [k for k in instruments if k not in cached]
                if not missing:
                    return result

        self._ensure_mapping(missing)

        # Group by proper Dhan segment (NSE_EQ / IDX_I / NSE_CURRENCY / ...)
        seg_groups: dict[str, list[int]] = {}
        key_by_secid: dict[int, str] = {}

        for key in missing:
            info = self._resolve(key)
            if not info:
                continue
            sec_id, segment = info
            seg_groups.setdefault(segment, []).append(sec_id)
            key_by_secid[sec_id] = key

        if not seg_groups:
            return result

        resp = self._call_market_feed("ohlc_data", seg_groups)

        if not isinstance(resp, dict) or resp.get("status") != "success":
            logger.error(f"Dhan ohlc_data failed: {resp.get('remarks', '') if isinstance(resp, dict) else resp}")
            return result

        # Dhan wraps: {"status": "success", "data": {"data": {"NSE_EQ": {...}}, "status": "success"}}
        outer = resp.get("data")
        inner = outer.get("data", {}) if isinstance(outer, dict) else {}
        fetched: dict[str, dict] = {}

        for segment, sec_data in inner.items():
            if not isinstance(sec_data, dict):
                continue
            for sec_id_str, quote in sec_data.items():
                try:
                    sec_id = int(sec_id_str)
                except (ValueError, TypeError):
                    continue
                key = key_by_secid.get(sec_id, "")
                if not key:
                    continue
                fetched[key] = {
                    "last_price": quote.get("last_price", 0),
                    "ohlc": quote.get("ohlc", {}),
                    "volume": quote.get("volume", 0),
                    "last_quantity": quote.get("last_quantity", 0),
                    "net_change": quote.get("net_change", 0),
                }

        if fetched and self._shared_cache is not None:
            self._shared_cache.put_quotes(fetched, has_ohlc=True)
        result.update(fetched)
        return result

    def get_ltp(self, instruments: list[str]) -> dict:
        """
        Get last traded prices (lighter than full quote).
        In `local_reader_only` mode, reads exclusively from `SharedMarketCache` (zero Dhan calls).
        """
        if self._local_reader_only:
            if self._shared_cache is None or not instruments:
                return {}
            self._warn_if_sync_stale()
            cached = self._shared_cache.get_quotes(instruments, require_ohlc=False, ttl_sec=0)
            return {k: {"last_price": v.get("last_price", 0)} for k, v in cached.items()}

        result: dict[str, dict] = {}
        missing = list(instruments)
        if self._shared_cache is not None and instruments:
            cached = self._shared_cache.get_quotes(
                instruments, require_ohlc=False, ttl_sec=self._shared_cache.ltp_ttl_sec
            )
            if cached:
                for k, v in cached.items():
                    result[k] = {"last_price": v.get("last_price", 0)}
                missing = [k for k in instruments if k not in result]
                if not missing:
                    return result

        self._ensure_mapping(missing)

        seg_groups: dict[str, list[int]] = {}
        key_by_secid: dict[int, str] = {}

        for key in missing:
            info = self._resolve(key)
            if not info:
                continue
            sec_id, segment = info
            seg_groups.setdefault(segment, []).append(sec_id)
            key_by_secid[sec_id] = key

        if not seg_groups:
            return result

        resp = self._call_market_feed("ticker_data", seg_groups)

        if not isinstance(resp, dict) or resp.get("status") != "success":
            logger.error(f"Dhan ticker_data failed: {resp.get('remarks', '') if isinstance(resp, dict) else resp}")
            return result

        outer = resp.get("data")
        inner = outer.get("data", {}) if isinstance(outer, dict) else {}
        fetched: dict[str, dict] = {}

        for segment, sec_data in inner.items():
            if not isinstance(sec_data, dict):
                continue
            for sec_id_str, quote in sec_data.items():
                try:
                    sec_id = int(sec_id_str)
                except (ValueError, TypeError):
                    continue
                key = key_by_secid.get(sec_id, "")
                if not key:
                    continue
                fetched[key] = {"last_price": quote.get("last_price", 0)}

        if fetched and self._shared_cache is not None:
            self._shared_cache.put_quotes(fetched, has_ohlc=False)
        result.update(fetched)
        return result

    # ─── HISTORICAL DATA ───

    def get_historical_data(
        self,
        instrument_token: int,
        from_date: datetime,
        to_date: datetime,
        interval: str = "day",
    ) -> list[dict]:
        """
        Fetch historical candle data. Matches KiteClientWrapper interface.
        instrument_token is actually the Dhan security_id.
        interval: "day", "5minute", "15minute", etc.
        Returns list of dicts with: date, open, high, low, close, volume
        """
        security_id = str(instrument_token)

        if interval == "day":
            return self._fetch_daily(security_id, from_date, to_date)
        else:
            # Extract minute interval: "5minute" -> 5
            minute_interval = int(interval.replace("minute", ""))
            return self._fetch_intraday(security_id, from_date, to_date, minute_interval)

    def _fetch_daily(
        self, security_id: str, from_date: datetime, to_date: datetime,
        exchange_segment: str = "NSE_EQ", instrument_type: str = "EQUITY",
    ) -> list[dict]:
        """Fetch daily candles from Dhan. Pass IDX_I / INDEX for indices."""
        self._limiter.wait()
        resp = self._retry(lambda: self.dhan.historical_daily_data(
            security_id=security_id,
            exchange_segment=exchange_segment,
            instrument_type=instrument_type,
            from_date=from_date.strftime("%Y-%m-%d"),
            to_date=to_date.strftime("%Y-%m-%d"),
            expiry_code=0,
        ))

        return self._parse_candle_response(resp)

    def get_index_prev_close(self, key: str) -> float:
        """
        Get yesterday's close for an index like 'NSE:NIFTY 50'.
        Uses SharedMarketCache (daily TTL). In `local_reader_only` mode, never calls Dhan.
        """
        if self._shared_cache is not None:
            cached = self._shared_cache.get_index_prev_close(
                key, fallback_latest_date=self._local_reader_only
            )
            if cached > 0:
                return cached
        if self._local_reader_only:
            if self._shared_cache is not None:
                q = self._shared_cache.get_quotes([key], require_ohlc=True, ttl_sec=0).get(key) or {}
                ohlc = q.get("ohlc") or {}
                return float(ohlc.get("close") or 0.0)
            return 0.0
        info = self._resolve(key)
        if not info:
            return 0.0
        sec_id, segment = info
        if segment != "IDX_I":
            return 0.0
        to_date = datetime.now()
        from_date = to_date - timedelta(days=10)
        try:
            candles = self._fetch_daily(
                str(sec_id), from_date, to_date,
                exchange_segment="IDX_I", instrument_type="INDEX",
            )
            if not candles or len(candles) < 1:
                return 0.0
            from datetime import date as _d
            last = candles[-1]
            last_date = last["date"].date() if hasattr(last["date"], "date") else None
            val = 0.0
            if last_date is not None and last_date < _d.today():
                val = float(last["close"])
            elif len(candles) >= 2:
                val = float(candles[-2]["close"])
            if val > 0 and self._shared_cache is not None:
                self._shared_cache.put_index_prev_close(key, val)
            return val
        except Exception as e:
            logger.warning(f"get_index_prev_close failed for {key}: {e}")
            return 0.0

    def _request_sync_backfill(self, symbol_key: str, interval: int) -> None:
        """Ask local single-writer market-data-sync service to backfill morning intraday bars."""
        if not self._sync_service_url or not symbol_key or ":" not in symbol_key:
            return
        exch, sym = symbol_key.split(":", 1)
        url = f"{self._sync_service_url}/intraday/{exch}/{sym}"
        try:
            requests.get(url, params={"interval": int(interval)}, timeout=10)
        except Exception as e:
            logger.debug(f"Sync service backfill request failed for {symbol_key}: {e}")

    @staticmethod
    def _merge_intraday_candles(backfill: list[dict], live_bars: list[dict]) -> list[dict]:
        """Merge backfilled morning bars with newer locally-built bars (deduped by timestamp)."""
        if not backfill:
            return live_bars
        if not live_bars:
            return backfill
        by_ts: dict[int, dict] = {}
        for c in backfill:
            dt = c["date"]
            ts = int(dt.timestamp()) if hasattr(dt, "timestamp") else int(dt)
            by_ts[ts] = c
        for c in live_bars:
            dt = c["date"]
            ts = int(dt.timestamp()) if hasattr(dt, "timestamp") else int(dt)
            # Prefer live_bars for any bar at or after the last backfilled bar
            by_ts[ts] = c
        return [by_ts[ts] for ts in sorted(by_ts.keys())]

    def _fetch_intraday(
        self,
        security_id: str,
        from_date: datetime,
        to_date: datetime,
        interval: int,
        symbol_key: Optional[str] = None,
    ) -> list[dict]:
        """
        Fetch intraday candles.
        - First checks local 1-min bars (`shared_bars_1m`) resampled losslessly to `interval`.
        - In `local_reader_only` mode: NEVER calls Dhan directly; only requests a one-time
          localhost backfill from `market-data-sync` if today's morning bars are missing.
        """
        now_ist = datetime.now(IST)
        td = to_date.strftime("%Y-%m-%d")
        key = symbol_key
        if not key:
            try:
                key = self._secid_to_symbol.get(int(security_id))
            except (ValueError, TypeError):
                key = None

        if self._shared_cache is not None and key:
            bars_1m = self._shared_cache.get_resampled_candles(key, interval, trade_date=td)
            if bars_1m and self._shared_cache.has_morning_coverage(key, td):
                return bars_1m
        else:
            bars_1m = []

        if self._local_reader_only:
            if self._shared_cache is None:
                return []
            ttl = self._shared_cache.intraday_ttl_sec if self._is_nse_market_hours(now_ist) else 0
            cached = self._shared_cache.get_intraday_candles(security_id, interval, td, ttl_sec=ttl)
            if cached is None and self._sync_service_url and key:
                # Only ask syncer for today's backfill if market has opened on a weekday
                if now_ist.weekday() < 5 and (now_ist.hour * 60 + now_ist.minute) >= (9 * 60 + 16):
                    self._request_sync_backfill(key, interval)
                    cached = self._shared_cache.get_intraday_candles(
                        security_id, interval, td, ttl_sec=0
                    )
            if cached or bars_1m:
                return self._merge_intraday_candles(cached or [], bars_1m)
            # Pre-market / weekend fallback: return latest session's intraday bars
            if key:
                fallback = self._shared_cache.get_resampled_candles(
                    key, interval, trade_date=td, fallback_latest_date=True
                )
                if fallback:
                    return fallback
            return self._shared_cache.get_intraday_candles(
                security_id, interval, td, ttl_sec=0, fallback_latest_date=True
            ) or []

        if self._shared_cache is not None:
            cached = self._shared_cache.get_intraday_candles(security_id, interval, td)
            if cached is not None:
                return self._merge_intraday_candles(cached, bars_1m)
        if self.dhan is None:
            return bars_1m
        self._sync_shared_token_if_updated()
        self._limiter.wait()
        resp = self._retry(lambda: self.dhan.intraday_minute_data(
            security_id=security_id,
            exchange_segment="NSE_EQ",
            instrument_type="EQUITY",
            from_date=from_date.strftime("%Y-%m-%d %H:%M:%S"),
            to_date=to_date.strftime("%Y-%m-%d %H:%M:%S"),
            interval=interval,
        ))
        candles = self._parse_candle_response(resp)
        if candles and self._shared_cache is not None:
            self._shared_cache.put_intraday_candles(security_id, interval, candles, td)
        return self._merge_intraday_candles(candles, bars_1m)

    def get_index_intraday_candles(
        self, key: str, interval_min: int = 15, trade_date: Optional[str] = None
    ) -> list[dict]:
        """Read locally resampled intraday bars for an index (e.g. 'NSE:NIFTY 50') with 0 Dhan calls."""
        if self._shared_cache is None:
            return []
        return self._shared_cache.get_resampled_candles(
            key, interval_min=interval_min, trade_date=trade_date, fallback_latest_date=True
        )

    def _parse_candle_response(self, resp: dict) -> list[dict]:
        """
        Parse Dhan's parallel-array candle format into list of dicts.
        Input: {"open": [...], "high": [...], "low": [...], "close": [...], "volume": [...], "timestamp": [...]}
        Output: [{"date": datetime, "open": float, "high": float, "low": float, "close": float, "volume": int}, ...]
        """
        if resp.get("status") != "success":
            logger.error(f"Dhan historical data failed: {resp.get('remarks', '')}")
            return []

        # Dhan nests historical data inside resp["data"]["data"] too
        outer = resp.get("data", {})
        if not isinstance(outer, dict):
            return []
        # Try nested structure first, fall back to flat
        data = outer.get("data", outer) if isinstance(outer.get("data"), dict) else outer

        opens = data.get("open", [])
        highs = data.get("high", [])
        lows = data.get("low", [])
        closes = data.get("close", [])
        volumes = data.get("volume", [])
        timestamps = data.get("timestamp", [])

        if not timestamps:
            return []

        candles = []
        for i in range(len(timestamps)):
            dt = datetime.fromtimestamp(timestamps[i], tz=IST)
            candles.append({
                "date": dt,
                "open": opens[i] if i < len(opens) else 0,
                "high": highs[i] if i < len(highs) else 0,
                "low": lows[i] if i < len(lows) else 0,
                "close": closes[i] if i < len(closes) else 0,
                "volume": volumes[i] if i < len(volumes) else 0,
            })

        return candles

    def get_daily_candles(self, instrument_token: int, days: int = 30) -> list[dict]:
        """Fetch daily OHLCV candles for the last N days."""
        to_date = datetime.now()
        from_date = to_date - timedelta(days=days + 5)  # buffer for weekends
        return self.get_historical_data(instrument_token, from_date, to_date, "day")

    def get_intraday_candles(
        self,
        instrument_token: int,
        interval: str = "5minute",
        symbol_key: Optional[str] = None,
    ) -> list[dict]:
        """Fetch today's intraday candles (from local 1m bars or shared cache)."""
        now_ist = datetime.now(IST)
        today_open = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
        minute_interval = int(str(interval).replace("minute", ""))
        return self._fetch_intraday(
            str(instrument_token),
            today_open,
            now_ist,
            minute_interval,
            symbol_key=symbol_key,
        )

    # ─── INSTRUMENTS ───

    def get_instruments(self, exchange: str = "NSE") -> list[dict]:
        """
        Get instrument list in Kite-compatible format.
        Returns list of dicts with: exchange, tradingsymbol, instrument_token, instrument_type, etc.
        """
        try:
            df = self.dhan.fetch_security_list(mode='compact')
            if df is None or df.empty:
                return []

            # Filter by exchange
            df = df[df["SEM_EXM_EXCH_ID"] == exchange]

            instruments = []
            for _, row in df.iterrows():
                segment = str(row.get("SEM_SEGMENT", ""))
                inst_type = str(row.get("SEM_EXCH_INSTRUMENT_TYPE", ""))

                # Determine if equity
                is_eq = segment == "E"

                instruments.append({
                    "exchange": exchange,
                    "tradingsymbol": str(row.get("SEM_TRADING_SYMBOL", "")),
                    "instrument_token": int(row.get("SEM_SMST_SECURITY_ID", 0)),
                    "instrument_type": "EQ" if is_eq else inst_type,
                    "segment": f"{exchange}-EQ" if is_eq else f"{exchange}-{segment}",
                    "tick_size": float(row.get("SEM_TICK_SIZE", 0.05)),
                    "lot_size": int(row.get("SEM_LOT_UNITS", 1)),
                    "name": str(row.get("SM_SYMBOL_NAME", "")),
                })

            return instruments
        except Exception as e:
            logger.error(f"Failed to fetch Dhan instruments: {e}")
            return []
