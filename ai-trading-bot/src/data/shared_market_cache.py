"""
Cross-Process Shared Market Data Cache (SQLite WAL).

Allows multiple isolated trading experiments running on the same host
(e.g., Hybrid Swing+MIS and Pure Intraday 5x) to fetch live Dhan quotes,
intraday OHLCV candles, and index previous-close levels ONCE and share them
safely across processes without colliding on Dhan rate limits or leaking
any trading state between experiments.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))


class SharedMarketCache:
    """Thread-safe, multi-process SQLite WAL cache for Dhan market data."""

    def __init__(
        self,
        db_path: str,
        quote_ttl_sec: float = 15.0,
        ltp_ttl_sec: float = 10.0,
        intraday_ttl_sec: float = 60.0,
    ):
        self.db_path = db_path
        self.quote_ttl_sec = float(quote_ttl_sec)
        self.ltp_ttl_sec = float(ltp_ttl_sec)
        self.intraday_ttl_sec = float(intraday_ttl_sec)
        self._local = threading.local()
        self._init_lock = threading.Lock()
        self._initialized = False
        self._ensure_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.conn = conn
        return conn

    def _ensure_schema(self) -> None:
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            try:
                conn = self._conn()
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS shared_quotes (
                        key TEXT PRIMARY KEY,
                        payload_json TEXT NOT NULL,
                        has_ohlc INTEGER NOT NULL DEFAULT 0,
                        updated_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS shared_intraday (
                        sec_id TEXT NOT NULL,
                        interval_min INTEGER NOT NULL,
                        trade_date TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (sec_id, interval_min, trade_date)
                    );
                    CREATE TABLE IF NOT EXISTS shared_index_prev_close (
                        key TEXT NOT NULL,
                        trade_date TEXT NOT NULL,
                        prev_close REAL NOT NULL,
                        PRIMARY KEY (key, trade_date)
                    );
                    CREATE TABLE IF NOT EXISTS shared_bars_1m (
                        key TEXT NOT NULL,
                        trade_date TEXT NOT NULL,
                        bar_ts INTEGER NOT NULL,
                        open REAL NOT NULL,
                        high REAL NOT NULL,
                        low REAL NOT NULL,
                        close REAL NOT NULL,
                        volume INTEGER NOT NULL DEFAULT 0,
                        vwap REAL NOT NULL DEFAULT 0.0,
                        PRIMARY KEY (key, bar_ts)
                    );
                    CREATE INDEX IF NOT EXISTS idx_bars_1m_key_date
                        ON shared_bars_1m (key, trade_date, bar_ts);
                    CREATE TABLE IF NOT EXISTS sync_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    """
                )
                conn.commit()
                self._initialized = True
            except Exception as e:
                logger.warning(f"SharedMarketCache schema init failed (fail-open): {e}")

    # ─── QUOTES & LTP ───

    def get_quotes(
        self, keys: list[str], require_ohlc: bool = True, ttl_sec: Optional[float] = None
    ) -> dict[str, dict]:
        """
        Return cached quote dicts for any keys within TTL.
        Pass `ttl_sec=0` (or negative) to return the latest cached quote regardless
        of age (used in `local_reader_only` mode and after market close).
        """
        if not keys:
            return {}
        ttl = self.quote_ttl_sec if ttl_sec is None else float(ttl_sec)
        use_cutoff = ttl > 0
        cutoff = time.time() - ttl if use_cutoff else 0.0
        found: dict[str, dict] = {}
        try:
            conn = self._conn()
            # Chunk queries to stay well below SQLite's 999-parameter limit
            for i in range(0, len(keys), 400):
                chunk = keys[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                params: list[Any] = list(chunk)
                sql = f"SELECT key, payload_json, has_ohlc FROM shared_quotes WHERE key IN ({placeholders})"
                if use_cutoff:
                    sql += " AND updated_at >= ?"
                    params.append(cutoff)
                if require_ohlc:
                    sql += " AND has_ohlc = 1"
                rows = conn.execute(sql, params).fetchall()
                for key, payload_json, _ in rows:
                    try:
                        data = json.loads(payload_json)
                        if isinstance(data, dict) and data.get("last_price", 0):
                            found[key] = data
                    except Exception:
                        pass
        except Exception as e:
            logger.debug(f"SharedMarketCache get_quotes error: {e}")
        return found

    def put_quotes(self, quotes: dict[str, dict], has_ohlc: bool = True) -> None:
        """Upsert fetched quotes into the shared cache."""
        if not quotes:
            return
        now = time.time()
        try:
            conn = self._conn()
            rows = []
            for key, payload in quotes.items():
                if not isinstance(payload, dict) or not payload.get("last_price"):
                    continue
                if has_ohlc:
                    rows.append((key, json.dumps(payload), 1, now))
                else:
                    # Preserve existing ohlc fields if present, updating last_price & timestamp
                    existing = conn.execute(
                        "SELECT payload_json, has_ohlc FROM shared_quotes WHERE key = ?",
                        (key,),
                    ).fetchone()
                    if existing and existing[1] == 1:
                        try:
                            merged = json.loads(existing[0])
                            merged["last_price"] = payload.get("last_price", merged.get("last_price", 0))
                            rows.append((key, json.dumps(merged), 1, now))
                            continue
                        except Exception:
                            pass
                    rows.append((key, json.dumps(payload), 0, now))
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO shared_quotes (key, payload_json, has_ohlc, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    rows,
                )
                conn.commit()
        except Exception as e:
            logger.debug(f"SharedMarketCache put_quotes error: {e}")

    # ─── INTRADAY CANDLES ───

    def get_intraday_candles(
        self,
        sec_id: str,
        interval_min: int,
        trade_date: Optional[str] = None,
        ttl_sec: Optional[float] = None,
        fallback_latest_date: bool = False,
    ) -> Optional[list[dict]]:
        """
        Return cached intraday OHLCV candles if within TTL, else None.
        Pass `ttl_sec=0` to accept cached candles regardless of age.
        """
        td = trade_date or datetime.now(IST).date().isoformat()
        ttl = self.intraday_ttl_sec if ttl_sec is None else float(ttl_sec)
        use_cutoff = ttl > 0
        cutoff = time.time() - ttl if use_cutoff else 0.0
        try:
            conn = self._conn()
            if use_cutoff:
                row = conn.execute(
                    "SELECT payload_json FROM shared_intraday "
                    "WHERE sec_id = ? AND interval_min = ? AND trade_date = ? AND updated_at >= ?",
                    (str(sec_id), int(interval_min), td, cutoff),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT payload_json FROM shared_intraday "
                    "WHERE sec_id = ? AND interval_min = ? AND trade_date = ?",
                    (str(sec_id), int(interval_min), td),
                ).fetchone()
            if not row and fallback_latest_date:
                row = conn.execute(
                    "SELECT payload_json FROM shared_intraday "
                    "WHERE sec_id = ? AND interval_min = ? "
                    "ORDER BY trade_date DESC LIMIT 1",
                    (str(sec_id), int(interval_min)),
                ).fetchone()
            if not row:
                return None
            raw = json.loads(row[0])
            candles: list[dict] = []
            for c in raw:
                dt = datetime.fromtimestamp(c["ts"], tz=IST)
                candles.append({
                    "date": dt,
                    "open": c["o"],
                    "high": c["h"],
                    "low": c["l"],
                    "close": c["c"],
                    "volume": c["v"],
                })
            return candles
        except Exception as e:
            logger.debug(f"SharedMarketCache get_intraday_candles error: {e}")
            return None

    def put_intraday_candles(
        self,
        sec_id: str,
        interval_min: int,
        candles: list[dict],
        trade_date: Optional[str] = None,
    ) -> None:
        if not candles:
            return
        td = trade_date or date.today().isoformat()
        try:
            compact = []
            for c in candles:
                dt = c.get("date")
                ts = dt.timestamp() if hasattr(dt, "timestamp") else float(dt or 0)
                compact.append({
                    "ts": ts,
                    "o": float(c.get("open", 0) or 0),
                    "h": float(c.get("high", 0) or 0),
                    "l": float(c.get("low", 0) or 0),
                    "c": float(c.get("close", 0) or 0),
                    "v": int(c.get("volume", 0) or 0),
                })
            conn = self._conn()
            conn.execute(
                "INSERT OR REPLACE INTO shared_intraday "
                "(sec_id, interval_min, trade_date, payload_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (str(sec_id), int(interval_min), td, json.dumps(compact), time.time()),
            )
            conn.commit()
        except Exception as e:
            logger.debug(f"SharedMarketCache put_intraday_candles error: {e}")

    # ─── INDEX PREV CLOSE ───

    def get_index_prev_close(
        self,
        key: str,
        trade_date: Optional[str] = None,
        fallback_latest_date: bool = False,
    ) -> float:
        td = trade_date or datetime.now(IST).date().isoformat()
        try:
            conn = self._conn()
            row = conn.execute(
                "SELECT prev_close FROM shared_index_prev_close WHERE key = ? AND trade_date = ?",
                (key, td),
            ).fetchone()
            if not row and fallback_latest_date:
                row = conn.execute(
                    "SELECT prev_close FROM shared_index_prev_close WHERE key = ? "
                    "ORDER BY trade_date DESC LIMIT 1",
                    (key,),
                ).fetchone()
            return float(row[0]) if row else 0.0
        except Exception:
            return 0.0

    def put_index_prev_close(self, key: str, prev_close: float, trade_date: Optional[str] = None) -> None:
        if prev_close <= 0:
            return
        td = trade_date or datetime.now(IST).date().isoformat()
        try:
            conn = self._conn()
            conn.execute(
                "INSERT OR REPLACE INTO shared_index_prev_close (key, trade_date, prev_close) "
                "VALUES (?, ?, ?)",
                (key, td, float(prev_close)),
            )
            conn.commit()
        except Exception:
            pass

    # ─── 1-MINUTE BASE BARS & LOCAL RESAMPLING (5m / 15m / 30m / 60m) ───

    def upsert_1m_bars(
        self,
        rows: list[tuple[str, str, int, float, float, float, float, int, float]],
    ) -> int:
        """
        Batch upsert 1-minute OHLCV bars in a single SQLite WAL transaction.
        Each row: (key, trade_date, bar_ts, open, high, low, close, volume, vwap).
        """
        if not rows:
            return 0
        try:
            conn = self._conn()
            conn.executemany(
                "INSERT OR REPLACE INTO shared_bars_1m "
                "(key, trade_date, bar_ts, open, high, low, close, volume, vwap) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
            return len(rows)
        except Exception as e:
            logger.debug(f"SharedMarketCache upsert_1m_bars error: {e}")
            return 0

    def get_1m_bars(
        self,
        key: str,
        trade_date: Optional[str] = None,
        fallback_latest_date: bool = False,
    ) -> list[dict]:
        """Return ordered 1-minute OHLCV bars for `key` on `trade_date`."""
        td = trade_date or datetime.now(IST).date().isoformat()
        try:
            conn = self._conn()
            rows = conn.execute(
                "SELECT bar_ts, open, high, low, close, volume, vwap "
                "FROM shared_bars_1m WHERE key = ? AND trade_date = ? ORDER BY bar_ts ASC",
                (key, td),
            ).fetchall()
            if not rows and fallback_latest_date:
                latest = conn.execute(
                    "SELECT MAX(trade_date) FROM shared_bars_1m WHERE key = ?",
                    (key,),
                ).fetchone()
                if latest and latest[0]:
                    rows = conn.execute(
                        "SELECT bar_ts, open, high, low, close, volume, vwap "
                        "FROM shared_bars_1m WHERE key = ? AND trade_date = ? ORDER BY bar_ts ASC",
                        (key, latest[0]),
                    ).fetchall()
            out: list[dict] = []
            for bar_ts, o, h, l, c, v, vwap in rows:
                out.append({
                    "date": datetime.fromtimestamp(int(bar_ts), tz=IST),
                    "bar_ts": int(bar_ts),
                    "open": float(o),
                    "high": float(h),
                    "low": float(l),
                    "close": float(c),
                    "volume": int(v),
                    "vwap": float(vwap or 0.0),
                })
            return out
        except Exception as e:
            logger.debug(f"SharedMarketCache get_1m_bars error: {e}")
            return []

    def has_morning_coverage(
        self,
        key: str,
        trade_date: Optional[str] = None,
        max_start_minute_ist: int = 9 * 60 + 25,
    ) -> bool:
        """
        True if `shared_bars_1m` for (key, trade_date) has at least one bar starting
        on or before `max_start_minute_ist` (default 09:25 IST) — meaning the syncer
        was running from market open and no morning Dhan backfill is required.
        """
        td = trade_date or datetime.now(IST).date().isoformat()
        try:
            conn = self._conn()
            row = conn.execute(
                "SELECT MIN(bar_ts), COUNT(*) FROM shared_bars_1m WHERE key = ? AND trade_date = ?",
                (key, td),
            ).fetchone()
            if not row or not row[0] or int(row[1] or 0) == 0:
                return False
            first_dt = datetime.fromtimestamp(int(row[0]), tz=IST)
            first_min = first_dt.hour * 60 + first_dt.minute
            return first_min <= max_start_minute_ist
        except Exception:
            return False

    def get_resampled_candles(
        self,
        key: str,
        interval_min: int = 5,
        trade_date: Optional[str] = None,
        fallback_latest_date: bool = False,
    ) -> list[dict]:
        """
        Losslessly resample 1-minute base bars into NSE session-aligned candles
        (anchored at 09:15 IST so 5m=09:15/09:20..., 15m=09:15/09:30...,
        30m=09:15/09:45..., 60m=09:15/10:15/11:15...).
        """
        bars_1m = self.get_1m_bars(key, trade_date=trade_date, fallback_latest_date=fallback_latest_date)
        if not bars_1m:
            return []
        iv = max(1, int(interval_min))
        if iv == 1:
            return [
                {
                    "date": b["date"],
                    "open": b["open"],
                    "high": b["high"],
                    "low": b["low"],
                    "close": b["close"],
                    "volume": b["volume"],
                }
                for b in bars_1m
            ]

        anchor_min = 9 * 60 + 15  # 09:15 IST NSE market open
        buckets: dict[int, dict] = {}
        order: list[int] = []
        for b in bars_1m:
            dt: datetime = b["date"]
            minute_of_day = dt.hour * 60 + dt.minute
            if minute_of_day >= anchor_min:
                bucket_min = anchor_min + ((minute_of_day - anchor_min) // iv) * iv
            else:
                bucket_min = (minute_of_day // iv) * iv
            b_dt = dt.replace(hour=bucket_min // 60, minute=bucket_min % 60, second=0, microsecond=0)
            b_ts = int(b_dt.timestamp())
            cur = buckets.get(b_ts)
            if cur is None:
                buckets[b_ts] = {
                    "date": b_dt,
                    "open": b["open"],
                    "high": b["high"],
                    "low": b["low"],
                    "close": b["close"],
                    "volume": int(b["volume"]),
                }
                order.append(b_ts)
            else:
                if b["high"] > cur["high"]:
                    cur["high"] = b["high"]
                if b["low"] < cur["low"]:
                    cur["low"] = b["low"]
                cur["close"] = b["close"]
                cur["volume"] += int(b["volume"])

        return [buckets[ts] for ts in order]

    def prune_old_bars(self, keep_days: int = 5) -> int:
        """Keep only the most recent `keep_days` distinct trade_dates across bar/intraday tables."""
        keep = max(1, int(keep_days))
        deleted = 0
        try:
            conn = self._conn()
            dates = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT trade_date FROM shared_bars_1m ORDER BY trade_date DESC"
                ).fetchall()
            ]
            if len(dates) > keep:
                cutoff_date = dates[keep - 1]
                cur = conn.execute(
                    "DELETE FROM shared_bars_1m WHERE trade_date < ?", (cutoff_date,)
                )
                deleted += cur.rowcount or 0
                conn.execute(
                    "DELETE FROM shared_intraday WHERE trade_date < ?", (cutoff_date,)
                )
                conn.execute(
                    "DELETE FROM shared_index_prev_close WHERE trade_date < ?", (cutoff_date,)
                )
                conn.commit()
        except Exception as e:
            logger.debug(f"SharedMarketCache prune_old_bars error: {e}")
        return deleted

    # ─── SYNC SERVICE METADATA & HEARTBEAT ───

    def set_meta(self, key: str, value: Any) -> None:
        try:
            conn = self._conn()
            val_str = value if isinstance(value, str) else json.dumps(value)
            conn.execute(
                "INSERT OR REPLACE INTO sync_meta (key, value, updated_at) VALUES (?, ?, ?)",
                (key, val_str, time.time()),
            )
            conn.commit()
        except Exception as e:
            logger.debug(f"SharedMarketCache set_meta error: {e}")

    def get_meta(self, key: str, default: Any = None) -> Any:
        try:
            conn = self._conn()
            row = conn.execute(
                "SELECT value FROM sync_meta WHERE key = ?", (key,)
            ).fetchone()
            if not row:
                return default
            raw = row[0]
            try:
                return json.loads(raw)
            except Exception:
                return raw
        except Exception:
            return default

    def get_sync_health(self) -> dict:
        """Return syncer heartbeat metadata and staleness age in seconds."""
        try:
            conn = self._conn()
            rows = conn.execute("SELECT key, value, updated_at FROM sync_meta").fetchall()
            out: dict[str, Any] = {}
            for k, v, _ in rows:
                try:
                    out[k] = json.loads(v)
                except Exception:
                    out[k] = v
            last_sync = float(out.get("last_quote_sync_at") or 0.0)
            out["age_seconds"] = round(max(0.0, time.time() - last_sync), 1) if last_sync > 0 else None
            return out
        except Exception:
            return {}
