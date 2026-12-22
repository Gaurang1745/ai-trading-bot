"""
Guardrail Validation Engine.
Every trading decision is validated here BEFORE execution.
This is the most safety-critical component.
"""

import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Optional

import yaml

logger = logging.getLogger(__name__)

# Agent-managed override file (written by Risk Critic / Strategy agents)
_RISK_OVERRIDE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "agents", "risk_config.yaml",
)


@dataclass
class ValidationResult:
    """Result of guardrail validation for a single order."""
    is_valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    order: dict = field(default_factory=dict)  # potentially modified order


def _add_trading_days(start: date, n: int) -> date:
    """Advance `start` by `n` weekday trading sessions."""
    cur = start
    added = 0
    while added < n:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            added += 1
    return cur


class GuardrailEngine:
    """
    Validates every trading decision against deterministic hard rules.
    Every order MUST pass all checks before any paper/live execution.
    """

    def __init__(
        self,
        config: dict,
        portfolio_state,
        instrument_manager=None,
        notifier=None,
        db=None,
        risk_override_path: Optional[str] = None,
    ):
        self.config = config
        self.portfolio = portfolio_state
        self.instruments = instrument_manager
        self.notifier = notifier
        self.db = db
        self._override_path = risk_override_path or _RISK_OVERRIDE_PATH

        trading = config.get("trading", {})
        risk = config.get("risk", {})

        self._allowed_products = {
            str(p).upper().strip() for p in (trading.get("products") or ["CNC", "MIS"])
        } or {"CNC", "MIS"}
        self._max_position_pct = trading.get("max_position_pct", 0.20)
        self._max_mis_position_pct = trading.get("max_mis_position_pct", 0.30)
        self._max_mis_gross_pct = trading.get("max_mis_gross_pct", 0.60)
        self._mis_leverage = max(1.0, float(trading.get("mis_leverage", 5.0)))
        self._max_sector_pct = trading.get("max_sector_pct", 0.35)
        self._max_deployed_pct = trading.get("max_deployed_pct", 0.90)
        self._min_cash_buffer_pct = trading.get("min_cash_buffer_pct", 0.10)
        self._min_mis_cash_buffer_pct = trading.get("min_mis_cash_buffer_pct", 0.02)
        self._min_stock_price = trading.get("min_stock_price", 10)
        self._max_cnc_hold_days = trading.get("max_cnc_hold_days", 30)
        self._unwind_days = trading.get("unwind_phase_days", 5)
        self._no_new_mis_after = trading.get("no_new_mis_after", "14:30")

        self._daily_loss_limit_pct = risk.get("daily_loss_limit_pct", 0.075)
        self._default_sl_pct = risk.get("default_sl_pct", 0.02)
        self._min_sl_pct = risk.get("min_sl_pct", 0.005)
        self._max_sl_pct = risk.get("max_sl_pct", 0.05)
        self._min_confidence = risk.get("min_confidence", 0.50)
        self._min_risk_reward = risk.get("min_risk_reward", 1.5)
        self._max_risk_per_trade_pct = risk.get("max_risk_per_trade_pct", 0.01)
        self._max_ltp_deviation_pct = risk.get("max_ltp_deviation_pct", 0.05)
        self._min_trail_gap_pct = risk.get("min_trail_gap_pct", 0.01)
        self._min_mis_trail_gap_pct = risk.get("min_mis_trail_gap_pct", 0.005)
        self._min_modify_delta_pct = float(risk.get("min_modify_delta_pct", 0.005))
        self._allow_same_session_reentry = bool(risk.get("allow_same_session_reentry", False))
        self._allow_same_session_average_down = bool(risk.get("allow_same_session_average_down", False))
        self._skip_event_gate = bool(risk.get("skip_event_gate", False))
        self._allow_widening_sl = bool(risk.get("allow_widening_sl", False))
        self._event_trade_max_pct = risk.get("event_trade_max_pct", 0.05)
        self._event_trade_min_confidence = risk.get("event_trade_min_confidence", 0.70)
        self._duplicate_window = config.get("resilience", {}).get(
            "duplicate_order_window_min", 5
        )

        # Save base values so overrides never loosen past operator floors
        self._base_params = {
            "daily_loss_limit_pct": self._daily_loss_limit_pct,
            "default_sl_pct": self._default_sl_pct,
            "min_sl_pct": self._min_sl_pct,
            "max_sl_pct": self._max_sl_pct,
            "min_confidence": self._min_confidence,
            "min_risk_reward": self._min_risk_reward,
            "max_risk_per_trade_pct": self._max_risk_per_trade_pct,
            "max_position_pct": self._max_position_pct,
            "max_mis_position_pct": self._max_mis_position_pct,
            "max_mis_gross_pct": self._max_mis_gross_pct,
            "max_sector_pct": self._max_sector_pct,
            "max_deployed_pct": self._max_deployed_pct,
            "min_cash_buffer_pct": self._min_cash_buffer_pct,
        }
        self._override_mtime: float = 0.0
        self._active_overrides: dict[str, float] = {}

        # ASM/GSM list (loaded externally)
        self._asm_gsm_list: set[str] = set()

        # Sector map (symbol -> sector name), set externally by orchestrator
        self._sector_map: dict[str, str] = {}

    def set_asm_gsm_list(self, symbols: list[str]) -> None:
        """Update the ASM/GSM restricted list."""
        self._asm_gsm_list = set(symbols)

    def set_sector_map(self, sector_map: dict[str, str]) -> None:
        """Set symbol -> sector mapping, used for concentration check."""
        self._sector_map = sector_map or {}

    def get_effective_limits(self) -> dict:
        """Return currently effective guardrail thresholds (after overrides)."""
        self._apply_agent_overrides()
        return {
            "base": dict(self._base_params),
            "active_overrides": dict(self._active_overrides),
            "effective": {k: getattr(self, f"_{k}") for k in self._base_params},
        }

    def _validate_modify(self, order: dict) -> ValidationResult:
        """
        Validate a MODIFY (SL/target adjustment) decision.
        Rules:
          - Symbol must be currently held (holdings or MIS position)
          - new_stop_loss may only *tighten* (raise for long, lower for short)
          - Trail-gap discipline: long SL <= live_ltp * (1 - min_trail_gap_pct)
          - No-op and <0.5% micro-SL churn are rejected
          - new_target must be on the correct side of entry
        """
        errors: list[str] = []
        warnings: list[str] = []
        symbol = order.get("symbol", "")
        exchange = order.get("exchange", "NSE")
        if not symbol:
            return ValidationResult(False, errors=["BLOCKED: MODIFY missing symbol"], order=order)

        # Locate current position context
        holding_qty = self.portfolio.get_holdings_qty(symbol)
        raw_positions = self.portfolio.get_positions()
        mis_positions = [
            p for p in (raw_positions if isinstance(raw_positions, list) else [])
            if p.get("symbol") == symbol
        ]
        if (not isinstance(holding_qty, (int, float)) or holding_qty <= 0) and not mis_positions:
            errors.append(f"BLOCKED: MODIFY for {symbol} but no open position/holding")
            return ValidationResult(False, errors=errors, order=order)

        # Determine side + current entry/SL/target + LTP
        live_ltp = 0.0
        if mis_positions:
            pos = mis_positions[0]
            side = pos.get("side", "BUY")
            entry = pos.get("entry", 0) or 0
            current_sl = pos.get("stop_loss") or 0
            current_target = pos.get("target") or 0
            live_ltp = pos.get("ltp") or 0
        else:
            side = "BUY"
            raw_holdings = self.portfolio.get_holdings()
            holdings = raw_holdings if isinstance(raw_holdings, list) else []
            h_match = next((h for h in holdings if h.get("symbol") == symbol), {})
            entry = h_match.get("avg_price", 0) or 0
            current_sl = h_match.get("stop_loss") or 0
            current_target = h_match.get("target") or 0
            live_ltp = h_match.get("last_price") or 0

        if not live_ltp:
            live_ltp = self._get_ltp(symbol, exchange)

        new_sl = order.get("new_stop_loss")
        new_target = order.get("new_target")

        if new_sl is None and new_target is None:
            errors.append("BLOCKED: MODIFY must set new_stop_loss and/or new_target")
            return ValidationResult(False, errors=errors, order=order)

        # No-op check
        sl_unchanged = (new_sl is None) or (current_sl and abs(new_sl - current_sl) < 1e-6)
        tgt_unchanged = (new_target is None) or (current_target and abs(new_target - current_target) < 1e-6)
        if sl_unchanged and tgt_unchanged:
            errors.append(
                f"BLOCKED: No-op MODIFY for {symbol} (SL={current_sl}, Target={current_target} unchanged)"
            )
            return ValidationResult(False, errors=errors, order=order)

        # SL tightening + trail-gap floor (1.0% CNC, 0.5% MIS; widening permitted only if allow_widening_sl=True)
        effective_trail_gap = self._min_mis_trail_gap_pct if mis_positions else self._min_trail_gap_pct
        if new_sl is not None and entry > 0:
            if side == "BUY":
                if not self._allow_widening_sl and current_sl and new_sl < current_sl:
                    errors.append(
                        f"BLOCKED: MODIFY SL for long {symbol} may only raise "
                        f"(current {current_sl}, requested {new_sl})"
                    )
                if live_ltp > 0:
                    max_allowed_sl = round(live_ltp * (1 - effective_trail_gap), 2)
                    if new_sl > max_allowed_sl:
                        errors.append(
                            f"BLOCKED: MODIFY SL {new_sl} violates {effective_trail_gap*100:.1f}% "
                            f"trail-gap floor below LTP {live_ltp:.2f} (max allowed {max_allowed_sl:.2f})"
                        )
                if new_sl > entry:
                    warnings.append(
                        f"MODIFY sets SL above entry ({new_sl} > {entry}) — locking in profit"
                    )
            else:  # SELL / short
                if not self._allow_widening_sl and current_sl and new_sl > current_sl:
                    errors.append(
                        f"BLOCKED: MODIFY SL for short {symbol} may only lower "
                        f"(current {current_sl}, requested {new_sl})"
                    )
                if live_ltp > 0:
                    min_allowed_sl = round(live_ltp * (1 + effective_trail_gap), 2)
                    if new_sl < min_allowed_sl:
                        errors.append(
                            f"BLOCKED: MODIFY SL {new_sl} violates {effective_trail_gap*100:.1f}% "
                            f"trail-gap floor above LTP {live_ltp:.2f} (min allowed {min_allowed_sl:.2f})"
                        )

            # Micro-modify churn guard (<0.5% delta when target not also changing)
            if current_sl and new_target is None:
                delta_pct = abs(new_sl - current_sl) / current_sl
                moving_to_breakeven = (
                    side == "BUY" and current_sl < entry and new_sl >= entry
                ) or (
                    side == "SELL" and current_sl > entry and new_sl <= entry
                )
                if 0 < delta_pct < self._min_modify_delta_pct and not moving_to_breakeven:
                    errors.append(
                        f"BLOCKED: Micro-MODIFY on {symbol} ({delta_pct*100:.2f}% SL change < {self._min_modify_delta_pct*100:.2f}% minimum)"
                    )

        # Target sanity
        if new_target is not None and entry > 0:
            if side == "BUY" and new_target <= entry:
                errors.append(
                    f"BLOCKED: MODIFY target for long {symbol} must exceed entry "
                    f"({new_target} <= {entry})"
                )
            if side == "SELL" and new_target >= entry:
                errors.append(
                    f"BLOCKED: MODIFY target for short {symbol} must be below entry "
                    f"({new_target} >= {entry})"
                )

        if errors:
            return ValidationResult(False, errors=errors, warnings=warnings, order=order)
        return ValidationResult(True, warnings=warnings, order=order)

    def _apply_agent_overrides(self) -> None:
        """
        Load overrides from risk_config.yaml and apply them.
        Accepts BOTH nested (overrides.risk.* / overrides.trading.*) and flat
        (overrides.*) keys so schema drift never silently disables overrides.
        Supports optional expiry (`expires_at: "YYYY-MM-DD"`) at block or key level.
        Base config values remain the loose-direction floor.
        Re-reads only when the file's mtime changes.
        """
        if not self._override_path or not os.path.exists(self._override_path):
            return
        try:
            mtime = os.path.getmtime(self._override_path)
            if mtime <= self._override_mtime:
                return
            with open(self._override_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except Exception as e:
            logger.warning(f"Could not read {self._override_path}: {e}")
            return

        overrides = data.get("overrides") or {}
        if not isinstance(overrides, dict):
            self._override_mtime = mtime
            return

        today = date.today()
        # Optional top-level expiry on the entire overrides block
        block_expiry = data.get("expires_at") or overrides.get("expires_at")
        if block_expiry and self._is_expired(block_expiry, today):
            logger.info(f"Risk overrides expired ({block_expiry}); reverting to base config")
            for k, v in self._base_params.items():
                setattr(self, f"_{k}", v)
            self._active_overrides = {}
            self._override_mtime = mtime
            return

        # Flatten nested risk/trading sections AND top-level flat keys
        flat_overrides: dict[str, object] = {}
        for k, v in overrides.items():
            if k in ("risk", "trading") and isinstance(v, dict):
                for sub_k, sub_v in v.items():
                    flat_overrides[sub_k] = sub_v
            elif k != "expires_at":
                flat_overrides[k] = v

        # Parameters where HIGHER = tighter
        tighter_when_higher = {
            "min_confidence", "min_sl_pct", "min_cash_buffer_pct", "min_risk_reward",
        }
        # Parameters where LOWER = tighter
        tighter_when_lower = {
            "daily_loss_limit_pct",
            "default_sl_pct", "max_sl_pct", "max_risk_per_trade_pct",
            "max_position_pct", "max_mis_position_pct", "max_mis_gross_pct",
            "max_sector_pct", "max_deployed_pct",
        }

        # Reset to base before applying
        for k, v in self._base_params.items():
            setattr(self, f"_{k}", v)
        self._active_overrides = {}

        applied = []
        for param, raw_val in flat_overrides.items():
            if param not in self._base_params:
                logger.warning(f"Ignoring unknown risk override key: {param}")
                continue

            # Support dict form {"value": 0.60, "expires_at": "2026-12-15"}
            if isinstance(raw_val, dict):
                if raw_val.get("expires_at") and self._is_expired(raw_val["expires_at"], today):
                    logger.info(f"Override '{param}' expired ({raw_val['expires_at']}); using base")
                    continue
                new_value = raw_val.get("value")
            else:
                new_value = raw_val

            if not isinstance(new_value, (int, float)):
                continue

            base_value = self._base_params[param]
            if param in tighter_when_higher:
                effective = max(float(new_value), float(base_value))
            elif param in tighter_when_lower:
                effective = min(float(new_value), float(base_value))
            else:
                continue

            setattr(self, f"_{param}", effective)
            if abs(effective - float(base_value)) > 1e-9:
                self._active_overrides[param] = effective
                applied.append(f"{param}={effective}")

        self._override_mtime = mtime
        if applied:
            logger.info(f"Guardrail overrides applied: {', '.join(applied)}")

    @staticmethod
    def _is_expired(expiry_str, today: date) -> bool:
        try:
            exp_date = datetime.strptime(str(expiry_str)[:10], "%Y-%m-%d").date()
            return today > exp_date
        except Exception:
            return False

    def validate_order(self, order: dict, *, bypass_market_hours: bool = False) -> ValidationResult:
        """
        Validate a single order dict against all deterministic rules.
        Returns ValidationResult with is_valid, errors, warnings, and order.
        """
        self._apply_agent_overrides()
        errors: list[str] = []
        warnings: list[str] = []
        order = dict(order)  # work on a copy

        action = order.get("action", "").upper()
        if action in ("NO_ACTION", "HOLD"):
            return ValidationResult(is_valid=True, order=order)

        if action == "CANCEL":
            if not order.get("order_id"):
                return ValidationResult(
                    False, errors=["BLOCKED: CANCEL missing order_id"], order=order
                )
            return ValidationResult(True, order=order)

        if action == "MODIFY":
            return self._validate_modify(order)

        # ─── INSTRUMENT CHECKS ───
        exchange = order.get("exchange", "")
        if exchange not in ("NSE", "BSE"):
            errors.append(
                f"BLOCKED: Exchange must be NSE or BSE. Got: {exchange}"
            )

        product = order.get("product", "")
        if product not in ("CNC", "MIS"):
            errors.append(
                f"BLOCKED: Product must be CNC or MIS. Got: {product}"
            )
        elif product not in self._allowed_products:
            allowed_str = "/".join(sorted(self._allowed_products))
            errors.append(
                f"BLOCKED: Product {product} is not permitted on this desk (allowed: {allowed_str})"
            )

        # ─── SYMBOL VALIDATION ───
        symbol = order.get("symbol", "")
        if self.instruments and not self.instruments.is_valid_symbol(symbol):
            errors.append(f"BLOCKED: Symbol {symbol} not found in instrument list")

        # ─── ASM/GSM CHECK ───
        if symbol in self._asm_gsm_list:
            errors.append(f"BLOCKED: {symbol} is on ASM/GSM restricted list")

        tx_type = order.get("transaction_type", order.get("action", "")).upper()
        if tx_type == "EXIT":
            # Resolve EXIT side from existing position: covering an open MIS short requires BUY!
            resolved_tx = "SELL"
            if product == "MIS" or (self.portfolio.get_holdings_qty(symbol) or 0) <= 0:
                for p in (self.portfolio.get_positions() or []):
                    if (p.get("symbol") or "").upper() == symbol.upper():
                        if str(p.get("side", "")).upper() == "SELL":
                            resolved_tx = "BUY"
                        break
            tx_type = resolved_tx
            order["transaction_type"] = resolved_tx

        order_type = order.get("order_type", "LIMIT").upper()
        price = float(order.get("price") or 0)
        qty = int(order.get("quantity") or 0)
        live_ltp = self._get_ltp(symbol, exchange or "NSE")

        # Determine whether this is a new-risk entry vs closing an existing position
        is_closing_order = self._is_closing_order(symbol, product, tx_type, action)

        # ─── QUANTITY CHECK ───
        if qty <= 0:
            errors.append(f"BLOCKED: Order quantity must be > 0. Got: {qty}")

        # ─── PRICE CHECK ───
        if price and price < self._min_stock_price and order_type == "LIMIT":
            errors.append(
                f"BLOCKED: Stock price INR {price} below INR {self._min_stock_price} threshold"
            )

        # ─── LIVE LTP DEVIATION SANITY CHECK (prevents stale-price fills like MCX) ───
        if live_ltp > 0 and order_type == "LIMIT" and price > 0:
            deviation = abs(price - live_ltp) / live_ltp
            if deviation > self._max_ltp_deviation_pct:
                errors.append(
                    f"BLOCKED: LIMIT price INR {price:.2f} deviates {deviation*100:.1f}% "
                    f"from live LTP INR {live_ltp:.2f} (max {self._max_ltp_deviation_pct*100:.0f}%)"
                )

        # ─── SHORT SELLING CHECK (SEBI) ───
        if tx_type == "SELL" and product == "CNC":
            holdings_qty = self.portfolio.get_holdings_qty(symbol)
            if isinstance(holdings_qty, (int, float)) and holdings_qty < qty:
                errors.append(
                    f"BLOCKED: Cannot short-sell in CNC. "
                    f"Holdings: {holdings_qty}, Order qty: {qty}"
                )

        # ─── DUPLICATE WORKING ORDER CHECK ───
        if not is_closing_order and hasattr(self.portfolio, "get_working_orders"):
            working = self.portfolio.get_working_orders()
            if isinstance(working, list):
                dups = [
                    w for w in working
                    if w.get("symbol") == symbol
                    and w.get("transaction_type", "").upper() == tx_type
                    and w.get("status") == "OPEN"
                ]
                if dups:
                    errors.append(
                        f"BLOCKED: Duplicate working {tx_type} order already OPEN for {symbol} "
                        f"(order_id={dups[0].get('order_id')})"
                    )

        # Reference price for sizing, SL, R:R, and risk-budget checks
        entry_ref = price if (order_type == "LIMIT" and price > 0) else (live_ltp or price)
        portfolio_value = self.portfolio.total_value()
        position_value = entry_ref * qty if entry_ref and qty else 0.0

        # ─── POSITION SIZING ───
        if not is_closing_order and portfolio_value > 0:
            pos_cap_pct = self._max_mis_position_pct if product == "MIS" else self._max_position_pct
            max_position = portfolio_value * pos_cap_pct
            if position_value > max_position:
                errors.append(
                    f"BLOCKED: Position value ({product}) INR {position_value:,.0f} exceeds "
                    f"{pos_cap_pct*100:.0f}% of portfolio (INR {max_position:,.0f})"
                )
            if product == "MIS" and position_value > 0:
                current_mis_gross = self._current_mis_gross_notional()
                mis_gross_after = current_mis_gross + position_value
                max_mis_gross = portfolio_value * self._max_mis_gross_pct
                if mis_gross_after > max_mis_gross:
                    errors.append(
                        f"BLOCKED: Concurrent MIS gross notional INR {mis_gross_after:,.0f} "
                        f"({mis_gross_after/portfolio_value*100:.1f}%) exceeds "
                        f"{self._max_mis_gross_pct*100:.0f}% cap (INR {max_mis_gross:,.0f})"
                    )

        # ─── CASH BUFFER, MARGIN & MAX DEPLOYED CHECK (new entries only; never block closing orders!) ───
        if not is_closing_order and position_value > 0 and portfolio_value > 0:
            cash = self.portfolio.get_available_cash()
            if product == "CNC" and tx_type == "BUY":
                remaining_cash = cash - position_value
                min_cash = portfolio_value * self._min_cash_buffer_pct
                if remaining_cash < min_cash:
                    errors.append(
                        f"BLOCKED: Order would breach {self._min_cash_buffer_pct*100:.0f}% cash buffer. "
                        f"Cash after: INR {remaining_cash:,.0f}, Min: INR {min_cash:,.0f}"
                    )

                current_cnc = self._current_cnc_deployed(portfolio_value, cash)
                deployed_after = current_cnc + position_value
                max_deploy = portfolio_value * self._max_deployed_pct
                if deployed_after > max_deploy:
                    errors.append(
                        f"BLOCKED: Gross CNC deployment INR {deployed_after:,.0f} ({deployed_after/portfolio_value*100:.1f}%) "
                        f"exceeds max {self._max_deployed_pct*100:.0f}% cap (INR {max_deploy:,.0f})"
                    )
            elif product == "MIS" and tx_type in ("BUY", "SELL"):
                # MIS intraday uses 5x leverage (1/mis_leverage margin blocked for BOTH longs & shorts)
                margin_required = position_value / self._mis_leverage
                remaining_cash = cash - margin_required
                min_mis_cash = portfolio_value * self._min_mis_cash_buffer_pct
                if remaining_cash < min_mis_cash:
                    errors.append(
                        f"BLOCKED: Insufficient MIS margin ({self._mis_leverage:g}x leverage). "
                        f"Margin needed: INR {margin_required:,.0f}, Cash after: INR {remaining_cash:,.0f}, "
                        f"Min intraday cash floor ({self._min_mis_cash_buffer_pct*100:.0f}%): INR {min_mis_cash:,.0f}"
                    )

        # ─── DAILY LOSS LIMIT (entries only — disabled when daily_loss_limit_pct >= 1.0) ───
        if not is_closing_order and portfolio_value > 0 and self._daily_loss_limit_pct < 1.0:
            daily_pnl = self.portfolio.get_daily_pnl()
            total_daily_loss = daily_pnl.get("realized", 0) + daily_pnl.get("unrealized", 0)
            daily_limit = portfolio_value * self._daily_loss_limit_pct
            if total_daily_loss < -daily_limit:
                errors.append(
                    f"BLOCKED: Daily loss limit hit. "
                    f"Current loss: INR {abs(total_daily_loss):,.0f}, "
                    f"Limit: INR {daily_limit:,.0f}"
                )

        # ─── SECTOR CONCENTRATION (new entries only; uncapped when max_sector_pct >= 5.0) ───
        if not is_closing_order and tx_type == "BUY" and position_value > 0 and portfolio_value > 0 and self._max_sector_pct < 5.0:
            new_sector = self._sector_map.get(symbol, "")
            if new_sector:
                current_sector_value = self._current_sector_exposure(new_sector)
                total_sector_value = current_sector_value + position_value
                max_sector_value = portfolio_value * self._max_sector_pct
                if total_sector_value > max_sector_value:
                    errors.append(
                        f"BLOCKED: Sector '{new_sector}' concentration would exceed "
                        f"{self._max_sector_pct*100:.0f}% "
                        f"(current INR {current_sector_value:,.0f} + new INR {position_value:,.0f} "
                        f"= INR {total_sector_value:,.0f}; max INR {max_sector_value:,.0f})"
                    )

        # ─── TIMING CHECKS ───
        if not bypass_market_hours:
            now = datetime.now().time()
            mis_cutoff_parts = self._no_new_mis_after.split(":")
            mis_cutoff = time(int(mis_cutoff_parts[0]), int(mis_cutoff_parts[1]))

            if product == "MIS" and not is_closing_order and now > mis_cutoff:
                errors.append(f"BLOCKED: No new MIS orders after {self._no_new_mis_after} IST")

            if now < time(9, 15) or now > time(15, 30):
                if not (now >= time(9, 0) and product == "CNC"):
                    errors.append("BLOCKED: Outside market hours")

        # ─── STOP-LOSS, TARGET, R:R & PER-POSITION RISK BUDGET (entries only) ───
        if not is_closing_order:
            if not order.get("stop_loss"):
                if tx_type == "BUY":
                    order["stop_loss"] = round(entry_ref * (1 - self._default_sl_pct), 2) if entry_ref else None
                elif tx_type == "SELL":
                    order["stop_loss"] = round(entry_ref * (1 + self._default_sl_pct), 2) if entry_ref else None
                warnings.append(
                    f"WARNING: No stop-loss specified. Applied default {self._default_sl_pct*100:.0f}% SL."
                )

            sl = float(order.get("stop_loss") or 0)
            sl_pct = 0.0
            if sl and entry_ref > 0:
                if tx_type == "BUY" and sl >= entry_ref:
                    errors.append(
                        f"BLOCKED: Stop-loss ({sl:.2f}) must be strictly below entry ({entry_ref:.2f}) for BUY"
                    )
                elif tx_type == "SELL" and sl <= entry_ref:
                    errors.append(
                        f"BLOCKED: Stop-loss ({sl:.2f}) must be strictly above entry ({entry_ref:.2f}) for short SELL"
                    )
                else:
                    sl_pct = abs(entry_ref - sl) / entry_ref
                    if sl_pct < self._min_sl_pct:
                        errors.append(
                            f"BLOCKED: SL too tight ({sl_pct*100:.2f}%). Min {self._min_sl_pct*100:.1f}%."
                        )
                    if sl_pct > self._max_sl_pct:
                        errors.append(
                            f"BLOCKED: SL too wide ({sl_pct*100:.2f}%). Max {self._max_sl_pct*100:.1f}%."
                        )

            if not order.get("target"):
                default_target_pct = max(0.03, round((sl_pct or self._default_sl_pct) * self._min_risk_reward, 4))
                if tx_type == "BUY":
                    order["target"] = round(entry_ref * (1 + default_target_pct), 2) if entry_ref else None
                elif tx_type == "SELL":
                    order["target"] = round(entry_ref * (1 - default_target_pct), 2) if entry_ref else None
                warnings.append("WARNING: No target specified. Applied default target.")

            target = float(order.get("target") or 0)
            if target and entry_ref > 0:
                if tx_type == "BUY" and target <= entry_ref:
                    errors.append(
                        f"BLOCKED: Target ({target:.2f}) must be above entry ({entry_ref:.2f}) for BUY"
                    )
                elif tx_type == "SELL" and target >= entry_ref:
                    errors.append(
                        f"BLOCKED: Target ({target:.2f}) must be below entry ({entry_ref:.2f}) for short SELL"
                    )
                elif sl_pct > 0 and self._min_risk_reward > 0:
                    reward = abs(target - entry_ref)
                    risk_amt = abs(entry_ref - sl)
                    rr = reward / risk_amt if risk_amt > 0 else 0
                    if rr < self._min_risk_reward - 1e-6:
                        errors.append(
                            f"BLOCKED: Risk-reward 1:{rr:.2f} below minimum 1:{self._min_risk_reward:g}"
                        )

            # Per-position risk budget: position_pct * sl_pct <= max_risk_per_trade_pct (e.g. 1.0%)
            if portfolio_value > 0 and position_value > 0 and sl_pct > 0 and self._max_risk_per_trade_pct < 5.0:
                pos_pct = position_value / portfolio_value
                risk_budget_pct = pos_pct * sl_pct
                if risk_budget_pct > self._max_risk_per_trade_pct + 1e-9:
                    max_safe_qty = int(
                        (portfolio_value * self._max_risk_per_trade_pct)
                        / (entry_ref * sl_pct)
                    ) if entry_ref > 0 else 0
                    errors.append(
                        f"BLOCKED: Per-position risk budget {risk_budget_pct*100:.2f}% "
                        f"({pos_pct*100:.1f}% size x {sl_pct*100:.2f}% SL) exceeds "
                        f"{self._max_risk_per_trade_pct*100:.2f}% cap. Max qty for this SL: {max_safe_qty}"
                    )

            # ─── CONFIDENCE CHECK ───
            confidence = float(order.get("confidence") or 0)
            if self._min_confidence > 0 and confidence < self._min_confidence:
                errors.append(
                    f"BLOCKED: Confidence ({confidence}) below {self._min_confidence} threshold"
                )

            # ─── SAME-SESSION AVERAGE-DOWN BAN ───
            if not self._allow_same_session_average_down and tx_type == "BUY" and hasattr(self.portfolio, "get_same_session_buy"):
                same_day = self.portfolio.get_same_session_buy(symbol)
                if isinstance(same_day, dict):
                    first_entry = float(same_day.get("fill_price") or same_day.get("price") or 0)
                    cur_px = live_ltp or entry_ref
                    if first_entry > 0 and cur_px > 0:
                        intraday_ret = (cur_px - first_entry) / first_entry
                        if intraday_ret < -0.005:
                            errors.append(
                                f"BLOCKED: Same-session average-down prohibited on losing {symbol} "
                                f"(bought today @ {first_entry:.2f}, now {cur_px:.2f}, {intraday_ret*100:+.2f}%)"
                            )

            # ─── SAME-SESSION ROUND-TRIP COOLDOWN ───
            if (
                not self._allow_same_session_reentry
                and tx_type == "BUY"
                and hasattr(self.portfolio, "get_recent_exit")
            ):
                recent_exit = self.portfolio.get_recent_exit(symbol, lookback_days=7)
                if isinstance(recent_exit, dict):
                    exit_ts = str(recent_exit.get("timestamp", ""))
                    if exit_ts[:10] == date.today().isoformat() and not order.get("override_cooldown_catalyst"):
                        errors.append(
                            f"BLOCKED: Same-session re-entry cooldown on {symbol} "
                            f"(exited earlier today at {exit_ts[11:16]}). "
                            f"Provide explicit new post-exit catalyst in override_cooldown_catalyst to override."
                        )
                    elif not order.get("override_cooldown_catalyst"):
                        warnings.append(
                            f"WARNING: {symbol} was exited recently ({exit_ts[:10]}). Verify new catalyst justifies re-entry."
                        )

            # ─── UPCOMING BINARY EVENT GATE ───
            # Hard-block/cap genuine binary catalysts (EARNINGS / CONCALL / REGULATORY);
            # warn-only on routine corporate actions (EX_DATE / BOARD_MEET). Skipped when skip_event_gate=True.
            events = [] if self._skip_event_gate else self._get_upcoming_events(symbol)
            if events:
                hard_types = {"EARNINGS", "CONCALL", "REGULATORY"}
                hard_events = [
                    e for e in events
                    if str(e.get("event_type", "")).upper().strip() in hard_types
                ]
                soft_events = [
                    e for e in events
                    if str(e.get("event_type", "")).upper().strip() not in hard_types
                ]
                for se in soft_events:
                    warnings.append(
                        f"WARNING: Upcoming {se.get('event_type')} on {symbol} "
                        f"({se.get('event_date')}): {str(se.get('details', ''))[:80]}"
                    )
                if hard_events:
                    today_iso = date.today().isoformat()
                    same_day_events = [
                        e for e in hard_events if str(e.get("event_date", ""))[:10] == today_iso
                    ]
                    if same_day_events:
                        ev = same_day_events[0]
                        errors.append(
                            f"BLOCKED: Same-session binary event on {symbol} "
                            f"({ev.get('event_type')}: {ev.get('details', '')[:100]})"
                        )
                    else:
                        # Within 3 trading sessions: event-trade constraints
                        if portfolio_value > 0 and position_value > portfolio_value * self._event_trade_max_pct:
                            errors.append(
                                f"BLOCKED: Upcoming binary event on {symbol} ({hard_events[0].get('event_date')}) — "
                                f"event-trade size capped at {self._event_trade_max_pct*100:.0f}% of portfolio"
                            )
                        if confidence < self._event_trade_min_confidence:
                            errors.append(
                                f"BLOCKED: Upcoming binary event on {symbol} ({hard_events[0].get('event_date')}) — "
                                f"event-trade requires confidence >= {self._event_trade_min_confidence:.2f}"
                            )

            # ─── EXPERIMENT PHASE CHECK ───
            exp = self.config.get("experiment", {})
            start_str = exp.get("start_date", "2026-03-01")
            start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
            duration = exp.get("duration_days", 180)
            end_date = start_date + timedelta(days=duration)
            today = datetime.now().date()
            trading_days_left = 0
            d = today
            while d <= end_date:
                if d.weekday() < 5:
                    trading_days_left += 1
                d += timedelta(days=1)

            if trading_days_left <= self._unwind_days:
                if product == "CNC" and tx_type == "BUY":
                    errors.append(
                        f"BLOCKED: In unwind phase (last {self._unwind_days} trading days). "
                        f"No new CNC positions allowed."
                    )

            # ─── CNC HOLD DURATION CHECK ───
            max_hold = int(order.get("max_hold_days") or 0)
            if product == "CNC" and max_hold > self._max_cnc_hold_days:
                warnings.append(
                    f"WARNING: Max hold days ({max_hold}) exceeds {self._max_cnc_hold_days}-day limit. "
                    f"Capping."
                )
                order["max_hold_days"] = self._max_cnc_hold_days

        result = ValidationResult(
            is_valid=len(errors) == 0,
            errors=errors,
            warnings=warnings,
            order=order,
        )

        if not result.is_valid:
            logger.warning(
                f"Guardrail BLOCKED {symbol} {tx_type}: {'; '.join(errors)}"
            )
        if warnings:
            logger.info(f"Guardrail warnings for {symbol}: {'; '.join(warnings)}")

        return result

    def dry_run_order(self, order: dict, *, bypass_market_hours: bool = False) -> dict:
        """
        Pre-flight simulation for agentic tool use.
        Runs validate_order() and returns all computed risk/sizing metrics so
        the agent can inspect and self-correct before committing an order.
        """
        result = self.validate_order(order, bypass_market_hours=bypass_market_hours)
        checked = result.order
        symbol = checked.get("symbol", "")
        exchange = checked.get("exchange", "NSE")
        tx_type = checked.get("transaction_type", checked.get("action", "")).upper()
        order_type = checked.get("order_type", "LIMIT").upper()
        price = float(checked.get("price") or 0)
        qty = int(checked.get("quantity") or 0)
        sl = float(checked.get("stop_loss") or 0)
        target = float(checked.get("target") or 0)

        live_ltp = self._get_ltp(symbol, exchange)
        entry_ref = price if (order_type == "LIMIT" and price > 0) else (live_ltp or price)
        portfolio_value = self.portfolio.total_value() or 0.0
        cash = self.portfolio.get_available_cash() or 0.0
        position_value = entry_ref * qty if entry_ref and qty else 0.0
        position_pct = (position_value / portfolio_value) if portfolio_value > 0 else 0.0

        sl_pct = (abs(entry_ref - sl) / entry_ref) if (entry_ref > 0 and sl > 0) else 0.0
        target_pct = (abs(target - entry_ref) / entry_ref) if (entry_ref > 0 and target > 0) else 0.0
        rr_ratio = (target_pct / sl_pct) if sl_pct > 0 else 0.0
        risk_budget_pct = position_pct * sl_pct
        max_qty_for_risk_budget = (
            int((portfolio_value * self._max_risk_per_trade_pct) / (entry_ref * sl_pct))
            if (portfolio_value > 0 and entry_ref > 0 and sl_pct > 0)
            else 0
        )

        sector = self._sector_map.get(symbol, "Unknown")
        sector_before = self._current_sector_exposure(sector) if sector != "Unknown" else 0.0
        sector_after_pct = (
            ((sector_before + (position_value if tx_type == "BUY" else 0.0)) / portfolio_value)
            if portfolio_value > 0 else 0.0
        )
        ltp_dev_pct = (
            (abs(price - live_ltp) / live_ltp)
            if (live_ltp > 0 and price > 0) else 0.0
        )
        product = checked.get("product", "CNC").upper()
        is_closing = self._is_closing_order(symbol, product, tx_type, checked.get("action", "").upper())
        margin_required = (
            0.0 if is_closing
            else (position_value / self._mis_leverage if product == "MIS" else position_value)
        )
        if is_closing:
            cash_after = cash + (position_value if product == "CNC" else margin_required)
        elif product == "MIS":
            cash_after = cash - margin_required
        else:
            cash_after = cash - position_value if tx_type == "BUY" else cash + position_value

        current_cnc = self._current_cnc_deployed(portfolio_value, cash)
        cnc_after = current_cnc + (position_value if (product == "CNC" and tx_type == "BUY" and not is_closing) else 0.0)
        cnc_deployed_after_pct = (cnc_after / portfolio_value) if portfolio_value > 0 else 0.0
        mis_gross_after = self._current_mis_gross_notional() + (
            position_value if (product == "MIS" and not is_closing) else 0.0
        )
        mis_gross_after_pct = (mis_gross_after / portfolio_value) if portfolio_value > 0 else 0.0
        deployed_after_pct = (
            ((portfolio_value - cash_after) / portfolio_value)
            if portfolio_value > 0 else 0.0
        )

        from src.trading.paper_broker import estimate_roundtrip_charges
        est_rt_charges = estimate_roundtrip_charges(position_value, product, exchange) if position_value > 0 else 0.0
        breakeven_move_pct = (est_rt_charges / position_value * 100.0) if position_value > 0 else 0.0

        return {
            "is_valid": result.is_valid,
            "errors": result.errors,
            "warnings": result.warnings,
            "metrics": {
                "symbol": symbol,
                "product": product,
                "live_ltp": round(live_ltp, 2),
                "entry_ref": round(entry_ref, 2),
                "ltp_deviation_pct": round(ltp_dev_pct * 100, 2),
                "position_value": round(position_value, 2),
                "position_pct": round(position_pct * 100, 2),
                "mis_leverage": self._mis_leverage if product == "MIS" else 1.0,
                "margin_required": round(margin_required, 2),
                "est_roundtrip_charges": est_rt_charges,
                "breakeven_move_pct": round(breakeven_move_pct, 3),
                "sl_pct": round(sl_pct * 100, 2),
                "target_pct": round(target_pct * 100, 2),
                "rr_ratio": round(rr_ratio, 2),
                "risk_budget_pct": round(risk_budget_pct * 100, 3),
                "max_risk_budget_pct": round(self._max_risk_per_trade_pct * 100, 3),
                "max_qty_for_risk_budget": max_qty_for_risk_budget,
                "sector": sector,
                "sector_after_pct": round(sector_after_pct * 100, 2),
                "cash_after": round(cash_after, 2),
                "deployed_after_pct": round(deployed_after_pct * 100, 2),
                "cnc_deployed_after_pct": round(cnc_deployed_after_pct * 100, 2),
                "mis_gross_after_pct": round(mis_gross_after_pct * 100, 2),
            },
            "upcoming_events": self._get_upcoming_events(symbol),
            "normalized_order": checked,
        }

    def validate_all_decisions(self, decisions: list[dict]) -> list[ValidationResult]:
        """Validate a list of decisions."""
        return [self.validate_order(decision) for decision in decisions]

    def _is_closing_order(self, symbol: str, product: str, tx_type: str, action: str) -> bool:
        """True when an order reduces/closes an existing holding or MIS position."""
        if action == "EXIT":
            return True
        if product == "CNC" and tx_type == "SELL":
            return True
        if product == "MIS":
            raw_positions = self.portfolio.get_positions()
            if isinstance(raw_positions, list):
                for p in raw_positions:
                    if p.get("symbol") == symbol:
                        side = p.get("side", "").upper()
                        if (side == "BUY" and tx_type == "SELL") or (side == "SELL" and tx_type == "BUY"):
                            return True
        return False

    def _get_upcoming_events(self, symbol: str) -> list[dict]:
        """Query upcoming binary events for `symbol` within the next 3 trading days."""
        if not self.db or not symbol:
            return []
        try:
            today = date.today()
            horizon = _add_trading_days(today, 3)
            rows = self.db.fetchall(
                "SELECT symbol, event_type, event_date, details, source "
                "FROM upcoming_events "
                "WHERE symbol = ? AND event_date >= ? AND event_date <= ? "
                "ORDER BY event_date ASC",
                (symbol, today.isoformat(), horizon.isoformat()),
            )
            return [dict(r) for r in rows]
        except Exception:
            return []

    def _current_cnc_deployed(self, portfolio_value: float, cash: float) -> float:
        """Gross CNC holdings market value (falls back to portfolio_value - cash for mock portfolios)."""
        if hasattr(self.portfolio, "get_holdings"):
            raw_holdings = self.portfolio.get_holdings()
            if isinstance(raw_holdings, list):
                return sum(
                    (h.get("last_price") or h.get("avg_price") or 0) * h.get("quantity", 0)
                    for h in raw_holdings
                )
        return max(0.0, portfolio_value - cash)

    def _current_mis_gross_notional(self) -> float:
        """Sum of gross notional values across all currently open MIS positions."""
        if hasattr(self.portfolio, "get_positions"):
            raw_positions = self.portfolio.get_positions()
            if isinstance(raw_positions, list):
                return sum(
                    (p.get("ltp") or p.get("entry") or 0) * abs(p.get("quantity", 0))
                    for p in raw_positions
                )
        return 0.0

    def _current_sector_exposure(self, sector: str) -> float:
        """
        Sum the INR value of all currently-held positions (CNC holdings + MIS
        open positions) that belong to `sector`.
        """
        if not sector:
            return 0.0
        total = 0.0
        raw_holdings = self.portfolio.get_holdings()
        if isinstance(raw_holdings, list):
            for h in raw_holdings:
                sym = h.get("symbol", "")
                if self._sector_map.get(sym, "") == sector:
                    total += (h.get("last_price", 0) or h.get("avg_price", 0)) * h.get("quantity", 0)
        raw_positions = self.portfolio.get_positions()
        if isinstance(raw_positions, list):
            for p in raw_positions:
                sym = p.get("symbol", "")
                if self._sector_map.get(sym, "") == sector:
                    total += (p.get("ltp", 0) or p.get("entry", 0)) * abs(p.get("quantity", 0))
        return total

    def _get_ltp(self, symbol: str, exchange: str = "NSE") -> float:
        """Get LTP for a symbol from portfolio state data."""
        quotes = getattr(self.portfolio, "_last_quotes", None)
        if not isinstance(quotes, dict):
            return 0.0
        key = f"{exchange}:{symbol}"
        if key in quotes and isinstance(quotes[key], dict):
            return float(quotes[key].get("last_price", 0) or 0)
        return 0.0
