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
        """Return fresh cached quote dicts for any keys within TTL."""
        if not keys:
            return {}
        ttl = self.quote_ttl_sec if ttl_sec is None else float(ttl_sec)
        cutoff = time.time() - ttl
        found: dict[str, dict] = {}
        try:
            conn = self._conn()
            # Chunk queries to stay well below SQLite's 999-parameter limit
            for i in range(0, len(keys), 400):
                chunk = keys[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                sql = (
                    f"SELECT key, payload_json, has_ohlc FROM shared_quotes "
                    f"WHERE key IN ({placeholders}) AND updated_at >= ?"
                )
                if require_ohlc:
                    sql += " AND has_ohlc = 1"
                rows = conn.execute(sql, [*chunk, cutoff]).fetchall()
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
        self, sec_id: str, interval_min: int, trade_date: Optional[str] = None
    ) -> Optional[list[dict]]:
        """Return cached intraday OHLCV candles if within TTL, else None."""
        td = trade_date or date.today().isoformat()
        cutoff = time.time() - self.intraday_ttl_sec
        try:
            conn = self._conn()
            row = conn.execute(
                "SELECT payload_json FROM shared_intraday "
                "WHERE sec_id = ? AND interval_min = ? AND trade_date = ? AND updated_at >= ?",
                (str(sec_id), int(interval_min), td, cutoff),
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

    def get_index_prev_close(self, key: str, trade_date: Optional[str] = None) -> float:
        td = trade_date or date.today().isoformat()
        try:
            conn = self._conn()
            row = conn.execute(
                "SELECT prev_close FROM shared_index_prev_close WHERE key = ? AND trade_date = ?",
                (key, td),
            ).fetchone()
            return float(row[0]) if row else 0.0
        except Exception:
            return 0.0

    def put_index_prev_close(self, key: str, prev_close: float, trade_date: Optional[str] = None) -> None:
        if prev_close <= 0:
            return
        td = trade_date or date.today().isoformat()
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
