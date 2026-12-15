"""
Technical indicator computation engine.
Uses pandas_ta for most indicators. Computed on OHLCV DataFrames.
"""

import logging
from typing import Optional

import pandas as pd

logger = logging.getLogger(__name__)

try:
    import pandas_ta as ta
    HAS_PANDAS_TA = True
except ImportError:
    HAS_PANDAS_TA = False
    logger.warning("pandas_ta not installed. Indicators will be limited.")


class IndicatorEngine:
    """Computes technical indicators on OHLCV DataFrames."""

    def compute_all(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Compute all indicators on a daily OHLCV DataFrame.
        Adds columns in-place and returns the enriched DataFrame.
        Expects columns: open, high, low, close, volume
        """
        if df is None or df.empty or len(df) < 5:
            return df

        df = df.copy()

        if not HAS_PANDAS_TA:
            return self._compute_basic(df)

        try:
            # RSI (14)
            df["rsi_14"] = ta.rsi(df["close"], length=14)

            # MACD (12, 26, 9)
            macd = ta.macd(df["close"], fast=12, slow=26, signal=9)
            if macd is not None:
                df["macd"] = macd.iloc[:, 0]
                df["macd_histogram"] = macd.iloc[:, 1]
                df["macd_signal"] = macd.iloc[:, 2]

            # SMA (20, 50, 200)
            df["sma_20"] = ta.sma(df["close"], length=20)
            df["sma_50"] = ta.sma(df["close"], length=50)
            df["sma_200"] = ta.sma(df["close"], length=200)

            # EMA (9)
            df["ema_9"] = ta.ema(df["close"], length=9)

            # Bollinger Bands (20, 2)
            bbands = ta.bbands(df["close"], length=20, std=2)
            if bbands is not None:
                df["bb_upper"] = bbands.iloc[:, 2]
                df["bb_mid"] = bbands.iloc[:, 1]
                df["bb_lower"] = bbands.iloc[:, 0]

            # ADX (14)
            adx = ta.adx(df["high"], df["low"], df["close"], length=14)
            if adx is not None:
                df["adx_14"] = adx.iloc[:, 0]

            # ATR (14)
            df["atr_14"] = ta.atr(df["high"], df["low"], df["close"], length=14)

            # Volume SMA (20)
            df["vol_sma_20"] = ta.sma(df["volume"], length=20)

            # Supertrend (10, 3)
            st = ta.supertrend(df["high"], df["low"], df["close"], length=10, multiplier=3)
            if st is not None:
                # Column names vary by version, take the trend direction and value
                for col in st.columns:
                    if "SUPERTd" in col:
                        df["supertrend_direction"] = st[col]
                    elif "SUPERT_" in col and "SUPERTd" not in col and "SUPERTl" not in col and "SUPERTs" not in col:
                        df["supertrend_value"] = st[col]

        except Exception as e:
            logger.error(f"Error computing indicators: {e}")

        return df

    def compute_vwap(self, intraday_df: pd.DataFrame) -> Optional[float]:
        """
        Compute VWAP from intraday data.
        VWAP = cumsum(price * volume) / cumsum(volume)
        """
        if intraday_df is None or intraday_df.empty:
            return None

        try:
            df = intraday_df.copy()
            typical_price = (df["high"] + df["low"] + df["close"]) / 3
            cum_vol = df["volume"].cumsum()
            cum_tp_vol = (typical_price * df["volume"]).cumsum()

            vwap_series = cum_tp_vol / cum_vol
            return round(float(vwap_series.iloc[-1]), 2) if len(vwap_series) > 0 else None
        except Exception as e:
            logger.error(f"Error computing VWAP: {e}")
            return None

    def get_latest_indicators(self, df: pd.DataFrame) -> dict:
        """Extract the latest indicator values as a dict for prompt building."""
        if df is None or df.empty:
            return {}

        latest = df.iloc[-1]
        result = {}

        for col in [
            "rsi_14", "macd", "macd_histogram", "macd_signal",
            "sma_20", "sma_50", "sma_200", "ema_9",
            "bb_upper", "bb_mid", "bb_lower",
            "adx_14", "atr_14", "vol_sma_20",
            "supertrend_direction", "supertrend_value",
        ]:
            val = latest.get(col)
            if pd.notna(val):
                result[col] = round(float(val), 2) if isinstance(val, (int, float)) else val

        # Add derived signals
        close = latest.get("close", 0)
        if close and result.get("sma_20"):
            result["price_vs_sma20"] = "above" if close > result["sma_20"] else "below"
        if close and result.get("sma_50"):
            result["price_vs_sma50"] = "above" if close > result["sma_50"] else "below"
        if close and result.get("sma_200"):
            result["price_vs_sma200"] = "above" if close > result["sma_200"] else "below"
        if close and result.get("ema_9"):
            result["price_vs_ema9"] = "above" if close > result["ema_9"] else "below"

        # MACD signal
        macd_val = result.get("macd", 0)
        macd_sig = result.get("macd_signal", 0)
        if macd_val and macd_sig:
            if macd_val > macd_sig:
                result["macd_crossover"] = "bullish_crossover"
            elif macd_val < macd_sig:
                result["macd_crossover"] = "bearish_crossover"
            else:
                result["macd_crossover"] = "neutral"

        # MACD histogram expanding/contracting
        hist = result.get("macd_histogram", 0)
        if len(df) >= 2:
            prev_hist = df.iloc[-2].get("macd_histogram")
            if pd.notna(prev_hist) and pd.notna(hist):
                result["macd_hist_trend"] = (
                    "expanding" if abs(hist) > abs(prev_hist) else "contracting"
                )

        # Supertrend signal
        st_dir = result.get("supertrend_direction")
        if st_dir is not None:
            result["supertrend_signal"] = "BUY" if st_dir == 1 else "SELL"

        return result

    def _compute_basic(self, df: pd.DataFrame) -> pd.DataFrame:
        """Fallback basic indicators without pandas_ta."""
        # Simple SMA
        df["sma_20"] = df["close"].rolling(20).mean()
        df["sma_50"] = df["close"].rolling(50).mean()

        # Simple RSI
        delta = df["close"].diff()
        gain = delta.clip(lower=0).rolling(14).mean()
        loss = (-delta.clip(upper=0)).rolling(14).mean()
        rs = gain / loss
        df["rsi_14"] = 100 - (100 / (1 + rs))

        # Volume SMA
        df["vol_sma_20"] = df["volume"].rolling(20).mean()

        return df

    # ─── INSTITUTIONAL INTRADAY ANALYTICS (5m / 15m / VWAP / ORB / CPR / ToD RVOL) ───

    @staticmethod
    def _expected_nse_volume_fraction(minutes_elapsed: float) -> float:
        """
        Approximate cumulative fraction of NSE full-day volume elapsed `minutes_elapsed`
        after 09:15 IST (375-minute session, U-shaped intraday curve: heavier first 45m & last 45m).
        """
        m = max(5.0, min(375.0, float(minutes_elapsed)))
        # Piecewise U-curve weights summing to 1.0 over 375 mins:
        # 0..45m (first 45m): 25% | 45..330m (mid 285m): 53% | 330..375m (last 45m): 22%
        if m <= 45.0:
            return 0.25 * (m / 45.0)
        if m <= 330.0:
            return 0.25 + 0.53 * ((m - 45.0) / 285.0)
        return 0.78 + 0.22 * ((m - 330.0) / 45.0)

    def _compute_tf_indicators(self, df: pd.DataFrame) -> dict:
        """Compute core intraday indicators (EMA 9/20/50, RSI 14, ATR 14, MACD, Supertrend) on a bar DataFrame."""
        if df is None or df.empty or len(df) < 3:
            return {}
        work = df.copy()
        out: dict = {"bars": len(work)}
        close = work["close"].astype(float)
        high = work["high"].astype(float)
        low = work["low"].astype(float)
        last_close = float(close.iloc[-1])

        def _last(series) -> Optional[float]:
            if series is None or len(series) == 0:
                return None
            v = series.iloc[-1]
            return round(float(v), 2) if pd.notna(v) else None

        if HAS_PANDAS_TA:
            if len(work) >= 5:
                out["ema_9"] = _last(ta.ema(close, length=min(9, len(work))))
            if len(work) >= 10:
                out["ema_20"] = _last(ta.ema(close, length=min(20, len(work))))
            if len(work) >= 25:
                out["ema_50"] = _last(ta.ema(close, length=min(50, len(work))))
            if len(work) >= 15:
                out["rsi_14"] = _last(ta.rsi(close, length=14))
                atr = _last(ta.atr(high, low, close, length=14))
                if atr is not None:
                    out["atr_14"] = atr
                    if last_close > 0:
                        out["atr_14_pct"] = round(atr / last_close * 100, 2)
            elif len(work) >= 5:
                tr = pd.concat([
                    high - low,
                    (high - close.shift(1)).abs(),
                    (low - close.shift(1)).abs(),
                ], axis=1).max(axis=1)
                atr = _last(tr.rolling(len(work)).mean())
                if atr is not None:
                    out["atr_14"] = atr
                    if last_close > 0:
                        out["atr_14_pct"] = round(atr / last_close * 100, 2)
            if len(work) >= 26:
                macd = ta.macd(close, fast=12, slow=26, signal=9)
                if macd is not None and not macd.empty:
                    out["macd"] = _last(macd.iloc[:, 0])
                    out["macd_hist"] = _last(macd.iloc[:, 1])
                    out["macd_signal"] = _last(macd.iloc[:, 2])
            if len(work) >= 12:
                st = ta.supertrend(high, low, close, length=10, multiplier=3)
                if st is not None and not st.empty:
                    for col in st.columns:
                        if "SUPERTd" in col:
                            d = st[col].iloc[-1]
                            if pd.notna(d):
                                out["supertrend_signal"] = "BUY" if int(d) == 1 else "SELL"
                        elif "SUPERT_" in col and "SUPERTd" not in col and "SUPERTl" not in col and "SUPERTs" not in col:
                            v = _last(st[col])
                            if v is not None:
                                out["supertrend_value"] = v
        else:
            out["ema_9"] = _last(close.ewm(span=9, adjust=False).mean())
            out["ema_20"] = _last(close.ewm(span=20, adjust=False).mean())
            if len(work) >= 25:
                out["ema_50"] = _last(close.ewm(span=50, adjust=False).mean())
            if len(work) >= 15:
                delta = close.diff()
                avg_gain = delta.clip(lower=0.0).ewm(alpha=1 / 14, adjust=False).mean()
                avg_loss = (-delta.clip(upper=0.0)).ewm(alpha=1 / 14, adjust=False).mean()
                g, l = float(avg_gain.iloc[-1]), float(avg_loss.iloc[-1])
                out["rsi_14"] = 100.0 if l == 0 and g > 0 else (50.0 if l == 0 else round(100.0 - 100.0 / (1.0 + g / l), 2))
            tr = pd.concat([
                high - low,
                (high - close.shift(1)).abs(),
                (low - close.shift(1)).abs(),
            ], axis=1).max(axis=1)
            atr = _last(tr.rolling(min(14, len(work))).mean())
            if atr is not None:
                out["atr_14"] = atr
                if last_close > 0:
                    out["atr_14_pct"] = round(atr / last_close * 100, 2)
            if len(work) >= 26:
                ema12 = close.ewm(span=12, adjust=False).mean()
                ema26 = close.ewm(span=26, adjust=False).mean()
                macd_line = ema12 - ema26
                sig_line = macd_line.ewm(span=9, adjust=False).mean()
                out["macd"] = _last(macd_line)
                out["macd_signal"] = _last(sig_line)
                out["macd_hist"] = _last(macd_line - sig_line)

        # Handle monotonic uptrend/downtrend where pandas_ta RSI returns NaN/None
        if len(work) >= 15 and out.get("rsi_14") is None:
            delta = close.diff().dropna()
            g = float(delta.clip(lower=0.0).tail(14).mean())
            l = float((-delta.clip(upper=0.0)).tail(14).mean())
            out["rsi_14"] = 100.0 if l == 0 and g > 0 else (50.0 if l == 0 else round(100.0 - 100.0 / (1.0 + g / l), 2))

        return {k: v for k, v in out.items() if v is not None}

    def compute_intraday_analytics(
        self,
        intraday_df: Optional[pd.DataFrame],
        daily_df: Optional[pd.DataFrame] = None,
        ltp: float = 0.0,
        avg_daily_vol: float = 0.0,
        official_vwap: float = 0.0,
        buy_quantity: int = 0,
        sell_quantity: int = 0,
        upper_circuit: float = 0.0,
        lower_circuit: float = 0.0,
        live_volume: int = 0,
    ) -> dict:
        """
        Compute institutional intraday perception pack from 5-min bars + live quote + daily history:
          - VWAP + ±1σ / ±2σ VWAP bands (+ official NSE tick-weighted VWAP when available)
          - Order book imbalance (total buy vs sell depth qty) & circuit-limit proximity
          - Opening Range (OR15: 09:15-09:30, OR30: 09:15-09:45)
          - Classic Pivot Points & Central Pivot Range (CPR: TC, Pivot, BC, width %)
          - Previous Day High/Low/Close (PDH/PDL/PDC) & Session High/Low/Range position
          - 5m, 15m, 30m, and 60m (hourly) NSE-aligned indicators & candles (0 extra API calls)
          - Time-of-day adjusted relative volume (tod_rvol)
        """
        result: dict = {}

        # 0. Live quote microstructure (available even before first 5-min candle closes)
        px_live = float(ltp or 0.0)
        if buy_quantity > 0 and sell_quantity > 0:
            result["order_book_imbalance"] = {
                "buy_qty": int(buy_quantity),
                "sell_qty": int(sell_quantity),
                "buy_sell_ratio": round(buy_quantity / sell_quantity, 2),
            }
        if upper_circuit > 0 or lower_circuit > 0:
            cl: dict = {}
            if upper_circuit > 0:
                cl["upper"] = round(float(upper_circuit), 2)
                if px_live > 0:
                    cl["dist_to_uc_pct"] = round((upper_circuit - px_live) / px_live * 100, 2)
            if lower_circuit > 0:
                cl["lower"] = round(float(lower_circuit), 2)
                if px_live > 0:
                    cl["dist_to_lc_pct"] = round((px_live - lower_circuit) / px_live * 100, 2)
            result["circuit_limits"] = cl
        if official_vwap and official_vwap > 0:
            result["vwap_bands"] = {
                "vwap": round(float(official_vwap), 2),
                "official_vwap": round(float(official_vwap), 2),
                "price_vs_vwap_pct": (
                    round((px_live - official_vwap) / official_vwap * 100, 2)
                    if px_live > 0 else 0.0
                ),
            }

        # 1. Classic Pivots & CPR from most recent completed daily candle
        if daily_df is not None and not daily_df.empty:
            try:
                prev = daily_df.iloc[-1]
                pdh = round(float(prev["high"]), 2)
                pdl = round(float(prev["low"]), 2)
                pdc = round(float(prev["close"]), 2)
                pivot = (pdh + pdl + pdc) / 3.0
                bc = (pdh + pdl) / 2.0
                tc = (pivot - bc) + pivot
                cpr_top, cpr_bot = max(tc, bc), min(tc, bc)
                result["prev_day"] = {"pdh": pdh, "pdl": pdl, "pdc": pdc}
                result["pivots_cpr"] = {
                    "pivot": round(pivot, 2),
                    "cpr_tc": round(cpr_top, 2),
                    "cpr_bc": round(cpr_bot, 2),
                    "cpr_width_pct": round((cpr_top - cpr_bot) / pivot * 100, 3) if pivot > 0 else 0.0,
                    "r1": round(2 * pivot - pdl, 2),
                    "r2": round(pivot + (pdh - pdl), 2),
                    "s1": round(2 * pivot - pdh, 2),
                    "s2": round(pivot - (pdh - pdl), 2),
                }
            except Exception as e:
                logger.debug(f"CPR/pivot calc failed: {e}")

        if intraday_df is None or intraday_df.empty:
            return result

        try:
            df = intraday_df.copy()
            df["date"] = pd.to_datetime(df["date"])
            df = df.sort_values("date").reset_index(drop=True)
            # Filter to latest trading date present in intraday_df
            latest_day = df["date"].dt.date.iloc[-1]
            df = df[df["date"].dt.date == latest_day].reset_index(drop=True)
            if df.empty:
                return result

            px = float(ltp or df["close"].iloc[-1] or 0.0)
            s_open = round(float(df["open"].iloc[0]), 2)
            s_high = round(float(df["high"].max()), 2)
            s_low = round(float(df["low"].min()), 2)
            rng = s_high - s_low
            result["session"] = {
                "open": s_open,
                "high": s_high,
                "low": s_low,
                "range_pct": round(rng / s_low * 100, 2) if s_low > 0 else 0.0,
                "position_in_range_pct": round((px - s_low) / rng * 100, 1) if rng > 0 else 50.0,
                "bars_5m": len(df),
            }

            # 2. VWAP + ±1σ / ±2σ VWAP Bands (anchor to official NSE tick-weighted VWAP when present)
            tp = (df["high"].astype(float) + df["low"].astype(float) + df["close"].astype(float)) / 3.0
            vol = df["volume"].astype(float).clip(lower=0.0)
            cum_vol = float(vol.sum())
            if cum_vol > 0:
                bar_vwap = float((tp * vol).sum() / cum_vol)
                vwap = float(official_vwap) if (official_vwap and official_vwap > 0) else bar_vwap
                var = float(((tp - vwap) ** 2 * vol).sum() / cum_vol)
                std = var ** 0.5
                vb = {
                    "vwap": round(vwap, 2),
                    "upper_1sd": round(vwap + std, 2),
                    "lower_1sd": round(vwap - std, 2),
                    "upper_2sd": round(vwap + 2 * std, 2),
                    "lower_2sd": round(vwap - 2 * std, 2),
                    "price_vs_vwap_pct": round((px - vwap) / vwap * 100, 2) if vwap > 0 and px > 0 else 0.0,
                }
                if official_vwap and official_vwap > 0:
                    vb["official_vwap"] = round(float(official_vwap), 2)
                result["vwap_bands"] = vb

            # 3. Opening Range (OR15: first 3 5-min bars, OR30: first 6 5-min bars)
            or15 = df.iloc[: min(3, len(df))]
            or30 = df.iloc[: min(6, len(df))]
            or15_h, or15_l = round(float(or15["high"].max()), 2), round(float(or15["low"].min()), 2)
            or30_h, or30_l = round(float(or30["high"].max()), 2), round(float(or30["low"].min()), 2)

            def _or_pos(p: float, hi: float, lo: float) -> str:
                if p > hi:
                    return "above_orh"
                if p < lo:
                    return "below_orl"
                return "inside"

            result["opening_range"] = {
                "or15_high": or15_h,
                "or15_low": or15_l,
                "pos_vs_or15": _or_pos(px, or15_h, or15_l),
                "or30_high": or30_h,
                "or30_low": or30_l,
                "pos_vs_or30": _or_pos(px, or30_h, or30_l),
            }

            # 4. Time-of-day adjusted relative volume (prefer live cumulative exchange volume when larger)
            eff_vol = max(cum_vol, float(live_volume or 0))
            if avg_daily_vol and avg_daily_vol > 0 and eff_vol > 0:
                mins_elapsed = max(5.0, len(df) * 5.0)
                exp_frac = self._expected_nse_volume_fraction(mins_elapsed)
                exp_vol = avg_daily_vol * exp_frac
                if exp_vol > 0:
                    result["tod_rvol"] = round(eff_vol / exp_vol, 2)

            # 5. 5-minute indicators
            result["indicators_5m"] = self._compute_tf_indicators(df)

            # 6. Resample 5m bars -> 15m, 30m, 60m aligned to NSE 09:15 IST open (0 extra API calls)
            df_idx = df.set_index("date")
            agg_spec = {
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum",
            }
            df_15m = df_idx.resample(
                "15min", label="left", closed="left", origin="start_day", offset="15min"
            ).agg(agg_spec).dropna(subset=["open", "close"]).reset_index()
            if not df_15m.empty:
                result["indicators_15m"] = self._compute_tf_indicators(df_15m)
                bars_15m = []
                for _, row in df_15m.tail(8).iterrows():
                    bars_15m.append({
                        "time": str(row["date"])[11:16],
                        "o": round(float(row["open"]), 2),
                        "h": round(float(row["high"]), 2),
                        "l": round(float(row["low"]), 2),
                        "c": round(float(row["close"]), 2),
                        "vol_l": round(float(row["volume"]) / 1e5, 2),
                    })
                result["candles_15m"] = bars_15m

            df_30m = df_idx.resample(
                "30min", label="left", closed="left", origin="start_day", offset="15min"
            ).agg(agg_spec).dropna(subset=["open", "close"]).reset_index()
            if len(df_30m) >= 3:
                result["indicators_30m"] = self._compute_tf_indicators(df_30m)

            df_60m = df_idx.resample(
                "60min", label="left", closed="left", origin="start_day", offset="15min"
            ).agg(agg_spec).dropna(subset=["open", "close"]).reset_index()
            if not df_60m.empty:
                if len(df_60m) >= 3:
                    result["indicators_60m"] = self._compute_tf_indicators(df_60m)
                result["candles_60m"] = [
                    {
                        "time": str(row["date"])[11:16],
                        "o": round(float(row["open"]), 2),
                        "h": round(float(row["high"]), 2),
                        "l": round(float(row["low"]), 2),
                        "c": round(float(row["close"]), 2),
                        "vol_l": round(float(row["volume"]) / 1e5, 2),
                    }
                    for _, row in df_60m.tail(7).iterrows()
                ]

        except Exception as e:
            logger.debug(f"compute_intraday_analytics failed: {e}")

        return result
