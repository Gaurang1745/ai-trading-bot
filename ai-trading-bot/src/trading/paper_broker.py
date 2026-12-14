"""
Paper Broker — Simulated trade execution and portfolio management.

Consolidates ALL paper trading write/mutation logic:
  - Order execution with slippage simulation
  - CNC holding CRUD (buy averaging, sell reducing)
  - MIS position CRUD (open, close with P&L)
  - Paper order persistence
  - Cash balance updates
  - OHLC-based SL/target/LIMIT fill reconciliation
  - Position closure (SL hit, target hit, MIS auto-exit)
  - Pending order cancellation

Used by: ExecutionEngine, OrderReconciler, SLHealthCheck, MISAutoExitEngine.
"""

import logging
import uuid
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)

MIS_BROKERAGE = 20  # Zerodha flat cap per intraday order (min of 0.03% or INR 20)
SLIPPAGE_PCT = 0.0005  # 0.05% adverse slippage for MARKET orders

# Zerodha Indian Equity Statutory & Regulatory Charge Rates
_NSE_EXCHANGE_TXN_PCT = 0.0000297   # 0.00297% NSE equity transaction charge
_BSE_EXCHANGE_TXN_PCT = 0.0000375   # 0.00375% BSE equity transaction charge
_SEBI_TURNOVER_PCT = 0.000001       # 0.0001% (INR 10 per crore)
_CNC_STT_PCT = 0.001                # 0.10% on both BUY and SELL
_MIS_STT_SELL_PCT = 0.00025         # 0.025% on SELL side only
_CNC_STAMP_BUY_PCT = 0.00015        # 0.015% on BUY side only
_MIS_STAMP_BUY_PCT = 0.00003        # 0.003% on BUY side only
_GST_RATE = 0.18                    # 18% GST on (brokerage + exchange_txn + sebi)
_CDSL_DP_SELL_CHARGE = 13.50        # INR 13.50 + 18% GST (= INR 15.93) on CNC SELL


def calculate_zerodha_charges(
    turnover: float,
    product: str,
    tx_type: str,
    exchange: str = "NSE",
) -> dict:
    """
    Compute realistic Zerodha equity brokerage + statutory taxes for ONE executed leg.
    Returns dict with component breakdown and rounded `total`.
    """
    turnover = max(0.0, float(turnover or 0.0))
    if turnover <= 0:
        return {
            "brokerage": 0.0, "stt": 0.0, "exchange_txn": 0.0,
            "sebi": 0.0, "stamp_duty": 0.0, "gst": 0.0, "dp": 0.0, "total": 0.0,
        }

    prod = (product or "CNC").upper().strip()
    tx = (tx_type or "BUY").upper().strip()
    exch = (exchange or "NSE").upper().strip()

    brokerage = 0.0 if prod == "CNC" else min(float(MIS_BROKERAGE), turnover * 0.0003)
    if prod == "CNC":
        stt = turnover * _CNC_STT_PCT
        stamp_duty = turnover * _CNC_STAMP_BUY_PCT if tx == "BUY" else 0.0
        dp_base = _CDSL_DP_SELL_CHARGE if tx == "SELL" else 0.0
    else:
        stt = turnover * _MIS_STT_SELL_PCT if tx == "SELL" else 0.0
        stamp_duty = turnover * _MIS_STAMP_BUY_PCT if tx == "BUY" else 0.0
        dp_base = 0.0

    exch_rate = _BSE_EXCHANGE_TXN_PCT if exch == "BSE" else _NSE_EXCHANGE_TXN_PCT
    exchange_txn = turnover * exch_rate
    sebi = turnover * _SEBI_TURNOVER_PCT
    gst = (brokerage + exchange_txn + sebi + dp_base) * _GST_RATE
    total = round(brokerage + stt + exchange_txn + sebi + stamp_duty + dp_base + gst, 2)

    return {
        "brokerage": round(brokerage, 2),
        "stt": round(stt, 2),
        "exchange_txn": round(exchange_txn, 2),
        "sebi": round(sebi, 2),
        "stamp_duty": round(stamp_duty, 2),
        "dp": round(dp_base, 2),
        "gst": round(gst, 2),
        "total": total,
    }


def estimate_roundtrip_charges(turnover: float, product: str, exchange: str = "NSE") -> float:
    """Estimate total Zerodha BUY + SELL charges for a round-trip of `turnover`."""
    if turnover <= 0:
        return 0.0
    buy_c = calculate_zerodha_charges(turnover, product, "BUY", exchange)["total"]
    sell_c = calculate_zerodha_charges(turnover, product, "SELL", exchange)["total"]
    return round(buy_c + sell_c, 2)


def generate_paper_order_id() -> str:
    """Generate a unique paper order ID."""
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    short_uuid = uuid.uuid4().hex[:6]
    return f"PAPER_{ts}_{short_uuid}"


class PaperBroker:
    """
    Simulated broker for paper trading.
    All paper trading DB mutations flow through this class.
    """

    def __init__(self, db, data_client, market_data=None, notifier=None, config: Optional[dict] = None):
        self.db = db
        self.data_client = data_client
        self.market_data = market_data
        self.notifier = notifier
        self.config = config or {}
        trading_cfg = self.config.get("trading", {}) if isinstance(self.config, dict) else {}
        self._mis_leverage = max(1.0, float(trading_cfg.get("mis_leverage", 5.0)))

    # ─── ORDER EXECUTION ───

    def execute_order(self, order: dict) -> dict:
        """
        Simulate order execution with realistic conditions.
        Returns {order_id, status, fill_price, message}.
        """
        symbol = order.get("symbol", "")
        exchange = order.get("exchange", "NSE")
        tx_type = order.get("transaction_type", order.get("action", "BUY"))
        order_type = order.get("order_type", "LIMIT")
        limit_price = order.get("price", 0)
        quantity = order.get("quantity", 0)
        product = order.get("product", "CNC")

        ltp = self.get_ltp(symbol, exchange)
        if ltp <= 0:
            return {
                "order_id": generate_paper_order_id(),
                "status": "REJECTED",
                "fill_price": None,
                "message": f"Cannot get LTP for {symbol}",
            }

        fill_price = None

        if order_type == "MARKET":
            if tx_type == "BUY":
                fill_price = round(ltp * (1 + SLIPPAGE_PCT), 2)
            else:
                fill_price = round(ltp * (1 - SLIPPAGE_PCT), 2)

        elif order_type == "LIMIT":
            if tx_type == "BUY" and ltp <= limit_price:
                # Real exchanges fill a marketable BUY LIMIT at the inside ask (LTP),
                # never at an inflated limit price (prevents stale-price fill blowouts).
                fill_price = ltp
            elif tx_type == "SELL" and ltp >= limit_price:
                fill_price = ltp
            else:
                order_id = generate_paper_order_id()
                self.save_order(order, order_id, "OPEN", None)
                if limit_price > 0 and quantity > 0:
                    reserve_amt = 0.0
                    if product == "CNC" and tx_type == "BUY":
                        reserve_amt = round(limit_price * quantity, 2)
                    elif product == "MIS":
                        # Reserve 20% (1/mis_leverage) margin on opening MIS LIMIT orders (long or short)
                        existing = self.db.fetchone(
                            "SELECT quantity FROM paper_positions WHERE symbol = ? AND product = 'MIS'",
                            (symbol,),
                        )
                        is_closing_mis = bool(
                            existing
                            and (
                                (existing["quantity"] > 0 and tx_type == "SELL")
                                or (existing["quantity"] < 0 and tx_type == "BUY")
                            )
                        )
                        if not is_closing_mis:
                            reserve_amt = round((limit_price * quantity) / self._mis_leverage, 2)
                    if reserve_amt > 0:
                        try:
                            self.db.reserve_cash(order_id, reserve_amt)
                        except Exception as e:
                            logger.warning(f"Failed to reserve cash for {order_id}: {e}")
                return {
                    "order_id": order_id,
                    "status": "OPEN",
                    "fill_price": None,
                    "message": f"LIMIT order pending. LTP={ltp}, Limit={limit_price}",
                }

        elif order_type == "SL":
            order_id = generate_paper_order_id()
            self.save_order(order, order_id, "TRIGGER PENDING", None)
            return {
                "order_id": order_id,
                "status": "TRIGGER PENDING",
                "fill_price": None,
                "message": "SL order registered for monitoring",
            }

        if fill_price:
            order_id = generate_paper_order_id()
            leg_charges = calculate_zerodha_charges(
                fill_price * quantity, product, tx_type, exchange
            )["total"]

            realized_pnl = self.apply_fill(
                symbol, exchange, tx_type, quantity, fill_price, product,
                brokerage=None,
                stop_loss=order.get("stop_loss") or 0,
                target=order.get("target") or 0,
                max_hold_days=order.get("max_hold_days") or 20,
                record_pnl=False,
            )
            self.save_order(order, order_id, "COMPLETE", fill_price)

            return {
                "order_id": order_id,
                "status": "COMPLETE",
                "fill_price": fill_price,
                "charges": leg_charges,
                "realized_pnl": realized_pnl,
                "message": f"Paper fill: {tx_type} {quantity}x {symbol} @ {fill_price} (charges INR {leg_charges:.2f})",
            }

        return {
            "order_id": generate_paper_order_id(),
            "status": "REJECTED",
            "fill_price": None,
            "message": "Order could not be filled",
        }

    def _sync_trade_fill(self, order_id: str, fill_price: float):
        """Mirror a paper_orders fill onto the trades row with the same order_id.

        Two tables track the same logical event:
          - paper_orders is the broker-side order book; the prompt's
            OPEN/PENDING section reads from here.
          - trades is the user-facing trade journal; the dashboard's
            "Today's Trades" table, the EOD review, and daily summaries
            read from here.
        When OrderReconciler flips a LIMIT/SL row in paper_orders to
        COMPLETE, the matching trades row stays at OPEN unless we mirror
        the change. The dashboard would then show a phantom OPEN row for
        a trade that has actually filled, and EOD aggregation would
        under-count fills. This sync keeps the two tables consistent."""
        if not order_id:
            return
        try:
            self.db.execute(
                "UPDATE trades SET status = 'COMPLETE', fill_price = ?, "
                "fill_timestamp = ? WHERE order_id = ? AND status = 'OPEN'",
                (fill_price, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), order_id),
            )
        except Exception as e:
            logger.error(f"Failed to sync trade fill for {order_id}: {e}")

    # ─── PORTFOLIO MUTATIONS ───

    def apply_fill(
        self, symbol: str, exchange: str, tx_type: str,
        quantity: int, fill_price: float, product: str,
        brokerage: Optional[float] = None,
        stop_loss: float = 0, target: float = 0,
        order_id: str = "",
        max_hold_days: int = 20,
        record_pnl: bool = True,
    ) -> Optional[float]:
        """
        Apply a fill to the paper portfolio.
        - CNC (1x delivery): debits full BUY notional + Zerodha charges, credits SELL proceeds - charges.
        - MIS (5x intraday margin = 1/mis_leverage): blocks margin + Zerodha charges from paper_cash
          on BOTH long and short entries (short-sale proceeds are NEVER credited as spendable cash),
          and releases margin + realized P&L - exit charges on close/reduction.
        When `brokerage` is None (default for all live/simulated fills), exact Zerodha statutory
        charges (brokerage, STT, exchange txn, SEBI, stamp duty, GST, DP) are deducted from cash
        and subtracted from realized P&L so reported P&L is true net-after-tax profit.
        Returns realized P&L if a position/holding was reduced or closed, else None.
        """
        use_zerodha = brokerage is None
        leg_charges = (
            calculate_zerodha_charges(fill_price * quantity, product, tx_type, exchange)["total"]
            if use_zerodha
            else float(brokerage)
        )

        realized_pnl: Optional[float] = None
        if product == "CNC":
            # Capture pre-sell holding avg_price to compute net-of-charges round-trip P&L
            pre_holding = (
                self.db.fetchone("SELECT quantity, avg_price FROM paper_holdings WHERE symbol = ?", (symbol,))
                if (tx_type == "SELL" and use_zerodha)
                else None
            )
            realized_pnl = self.update_holdings(
                symbol, exchange, tx_type, quantity, fill_price,
                stop_loss=stop_loss, target=target, max_hold_days=max_hold_days,
                record_pnl=False,
            )
            if realized_pnl is not None and use_zerodha and pre_holding:
                sold_qty = min(quantity, int(pre_holding["quantity"]))
                buy_chg = calculate_zerodha_charges(
                    float(pre_holding["avg_price"]) * sold_qty, "CNC", "BUY", exchange
                )["total"]
                realized_pnl = round(realized_pnl - buy_chg - leg_charges, 2)
            cost = fill_price * quantity
            self.update_cash(tx_type, cost, leg_charges)
        else:
            pre_pos = (
                self.db.fetchone(
                    "SELECT quantity, entry_price FROM paper_positions WHERE symbol = ? AND product = 'MIS'",
                    (symbol,),
                )
                if use_zerodha
                else None
            )
            cash_delta = self._compute_mis_cash_delta(
                symbol, tx_type, quantity, fill_price, leg_charges
            )
            realized_pnl = self.update_positions(
                symbol, exchange, tx_type, quantity, fill_price,
                stop_loss=stop_loss, target=target,
                record_pnl=False,
            )
            if realized_pnl is not None and use_zerodha and pre_pos:
                old_qty = int(pre_pos["quantity"])
                old_entry = float(pre_pos["entry_price"] or 0)
                closed_qty = min(quantity, abs(old_qty))
                entry_side = "BUY" if old_qty > 0 else "SELL"
                entry_chg = calculate_zerodha_charges(
                    old_entry * closed_qty, "MIS", entry_side, exchange
                )["total"]
                exit_chg = calculate_zerodha_charges(
                    fill_price * closed_qty, "MIS", tx_type, exchange
                )["total"]
                realized_pnl = round(realized_pnl - entry_chg - exit_chg, 2)
            self.db.execute(
                "UPDATE paper_cash SET balance = balance + ? WHERE id = 1",
                (round(cash_delta, 2),),
            )

        if realized_pnl is not None and record_pnl:
            self._attach_or_record_pnl(symbol, realized_pnl, product=product, exchange=exchange, order_id=order_id)

        if order_id:
            try:
                self.db.execute(
                    "DELETE FROM paper_reserved_cash WHERE order_id = ?",
                    (order_id,),
                )
            except Exception:
                pass
        return realized_pnl

    def _compute_mis_cash_delta(
        self, symbol: str, tx_type: str, quantity: int, fill_price: float, brokerage: float
    ) -> float:
        """
        Compute exact paper_cash delta for an MIS fill under self._mis_leverage (default 5x).
        Both longs and shorts block (notional / leverage) margin on entry; closing releases
        that margin plus realized P&L minus brokerage.
        """
        lev = self._mis_leverage
        row = self.db.fetchone(
            "SELECT quantity, entry_price FROM paper_positions WHERE symbol = ? AND product = 'MIS'",
            (symbol,),
        )
        signed_qty = quantity if tx_type == "BUY" else -quantity
        if not row:
            # Fresh MIS open (long or short): block 1/lev margin + brokerage
            margin = (fill_price * quantity) / lev
            return -(margin + brokerage)

        old_qty = int(row["quantity"])
        old_entry = float(row["entry_price"] or 0)
        new_qty = old_qty + signed_qty

        if (old_qty > 0 and signed_qty > 0) or (old_qty < 0 and signed_qty < 0):
            # Scale-in on same side: block additional margin + brokerage
            added_margin = (fill_price * quantity) / lev
            return -(added_margin + brokerage)

        if new_qty == 0 or (old_qty > 0 and new_qty > 0) or (old_qty < 0 and new_qty < 0):
            # Full or partial close: release margin on closed shares + realized P&L - brokerage
            closed_qty = abs(signed_qty)
            margin_released = (old_entry * closed_qty) / lev
            pnl = (
                (fill_price - old_entry) * closed_qty
                if old_qty > 0
                else (old_entry - fill_price) * closed_qty
            )
            return margin_released + pnl - brokerage

        # Reversal across zero: close entire old_qty, then block margin on remaining new_qty
        closed_qty = abs(old_qty)
        margin_released = (old_entry * closed_qty) / lev
        pnl = (fill_price - old_entry) * old_qty  # signed old_qty handles both long & short
        new_margin = (fill_price * abs(new_qty)) / lev
        return margin_released + pnl - new_margin - brokerage

    def _attach_or_record_pnl(
        self, symbol: str, pnl: float, product: str = "MIS", exchange: str = "NSE", order_id: str = ""
    ) -> None:
        """Attach realized P&L to an existing trades row by order_id if present, else record a CLOSE row."""
        if order_id:
            existing = self.db.fetchone(
                "SELECT id FROM trades WHERE order_id = ? LIMIT 1", (order_id,)
            )
            if existing:
                self.db.execute(
                    "UPDATE trades SET pnl = ? WHERE id = ?", (round(pnl, 2), existing["id"])
                )
                return
        self.record_trade_pnl(symbol, round(pnl, 2), product=product, exchange=exchange)

    def update_holdings(
        self, symbol: str, exchange: str, tx_type: str,
        quantity: int, fill_price: float,
        stop_loss: float = 0, target: float = 0,
        max_hold_days: int = 20,
        record_pnl: bool = True,
    ) -> Optional[float]:
        """CNC holding CRUD. BUY: average-up or insert. SELL: reduce or delete and return realized P&L."""
        row = self.db.fetchone(
            "SELECT * FROM paper_holdings WHERE symbol = ?", (symbol,)
        )
        today_str = datetime.now().strftime("%Y-%m-%d")

        if tx_type == "BUY":
            if row and row["quantity"] > 0:
                old_qty = row["quantity"]
                old_avg = row["avg_price"]
                new_qty = old_qty + quantity
                new_avg = ((old_avg * old_qty) + (fill_price * quantity)) / new_qty
                new_sl = stop_loss if stop_loss else (row["stop_loss"] if "stop_loss" in row.keys() else 0)
                new_tgt = target if target else (row["target"] if "target" in row.keys() else 0)
                entry_date = (row["entry_date"] if "entry_date" in row.keys() and row["entry_date"] else today_str)
                hold_days = max_hold_days or (row["max_hold_days"] if "max_hold_days" in row.keys() and row["max_hold_days"] else 20)
                self.db.execute(
                    "UPDATE paper_holdings SET quantity = ?, avg_price = ?, "
                    "stop_loss = ?, target = ?, entry_date = ?, max_hold_days = ? "
                    "WHERE symbol = ?",
                    (new_qty, round(new_avg, 2), new_sl or 0, new_tgt or 0, entry_date, hold_days, symbol),
                )
            else:
                self.db.execute(
                    "INSERT OR REPLACE INTO paper_holdings "
                    "(symbol, exchange, quantity, avg_price, stop_loss, target, entry_date, max_hold_days) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (symbol, exchange, quantity, fill_price, stop_loss or 0, target or 0, today_str, max_hold_days or 20),
                )
            return None
        elif tx_type == "SELL":
            if row:
                old_qty = row["quantity"]
                avg_price = row["avg_price"]
                actual_sold = min(quantity, old_qty)
                new_qty = max(0, old_qty - quantity)
                pnl = round((fill_price - avg_price) * actual_sold, 2)
                if new_qty == 0:
                    self.db.execute(
                        "DELETE FROM paper_holdings WHERE symbol = ?", (symbol,)
                    )
                    self._close_active_thesis(symbol, f"CNC SELL @ {fill_price:.2f}")
                else:
                    self.db.execute(
                        "UPDATE paper_holdings SET quantity = ? WHERE symbol = ?",
                        (new_qty, symbol),
                    )
                if record_pnl:
                    self.record_trade_pnl(symbol, pnl, product="CNC", exchange=exchange)
                return pnl
        return None

    def update_positions(
        self, symbol: str, exchange: str, tx_type: str,
        quantity: int, fill_price: float,
        stop_loss: float = 0, target: float = 0,
        record_pnl: bool = True,
    ) -> Optional[float]:
        """
        MIS position CRUD. Opens, adjusts, or closes positions.
        Returns realized P&L if position was reduced or closed, else None.
        """
        row = self.db.fetchone(
            "SELECT * FROM paper_positions WHERE symbol = ? AND product = 'MIS'",
            (symbol,),
        )

        signed_qty = quantity if tx_type == "BUY" else -quantity

        if row:
            old_qty = row["quantity"]
            old_entry = float(row["entry_price"] or 0)
            new_qty = old_qty + signed_qty
            if new_qty == 0:
                pnl = round((fill_price - old_entry) * old_qty, 2)
                self.db.execute(
                    "DELETE FROM paper_positions WHERE symbol = ? AND product = 'MIS'",
                    (symbol,),
                )
                if record_pnl:
                    self.record_trade_pnl(symbol, pnl)
                self._close_active_thesis(symbol, f"MIS flat @ {fill_price:.2f}")
                return pnl
            elif (old_qty > 0 and signed_qty > 0) or (old_qty < 0 and signed_qty < 0):
                # Adding to same side -> weighted-average entry price
                new_entry = round(
                    (old_entry * abs(old_qty) + fill_price * abs(signed_qty)) / abs(new_qty),
                    2,
                )
                self.db.execute(
                    "UPDATE paper_positions SET quantity = ?, entry_price = ? "
                    "WHERE symbol = ? AND product = 'MIS'",
                    (new_qty, new_entry, symbol),
                )
            elif (old_qty > 0 and new_qty > 0) or (old_qty < 0 and new_qty < 0):
                # Partial close on opposite side -> realize P&L on closed qty
                closed_qty = abs(signed_qty)
                pnl = round(
                    (fill_price - old_entry) * closed_qty
                    if old_qty > 0
                    else (old_entry - fill_price) * closed_qty,
                    2,
                )
                self.db.execute(
                    "UPDATE paper_positions SET quantity = ? "
                    "WHERE symbol = ? AND product = 'MIS'",
                    (new_qty, symbol),
                )
                if record_pnl:
                    self.record_trade_pnl(symbol, pnl)
                return pnl
            else:
                # Reversed across zero -> realize P&L on old_qty, reset entry & side
                pnl = round((fill_price - old_entry) * old_qty, 2)
                new_side = "BUY" if new_qty > 0 else "SELL"
                self.db.execute(
                    "UPDATE paper_positions SET quantity = ?, entry_price = ?, side = ? "
                    "WHERE symbol = ? AND product = 'MIS'",
                    (new_qty, fill_price, new_side, symbol),
                )
                if record_pnl:
                    self.record_trade_pnl(symbol, pnl)
                return pnl
        else:
            side = "BUY" if tx_type == "BUY" else "SELL"
            self.db.execute(
                "INSERT INTO paper_positions "
                "(symbol, exchange, product, quantity, entry_price, side, "
                "entry_timestamp, stop_loss, target) "
                "VALUES (?, ?, 'MIS', ?, ?, ?, ?, ?, ?)",
                (symbol, exchange, signed_qty, fill_price, side,
                 datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 stop_loss or 0, target or 0),
            )
        return None

    def close_position(self, symbol: str, exit_price: float, reason: str = ""):
        """
        Auto-close an MIS position at exit_price (SL/Target/15:00 square-off).
        Releases blocked margin + settles realized P&L - brokerage, deletes position,
        and logs ONE complete closing trade row with actual side, qty, fill_price, and pnl.
        """
        try:
            pos = self.db.fetchone(
                "SELECT * FROM paper_positions WHERE symbol = ? AND quantity != 0",
                (symbol,),
            )
            if not pos:
                return

            qty = int(pos["quantity"])
            entry = float(pos["entry_price"] or 0)
            exch = pos["exchange"] if "exchange" in pos.keys() and pos["exchange"] else "NSE"
            abs_qty = abs(qty)

            if qty > 0:  # Long -> closing SELL
                gross_pnl = (exit_price - entry) * abs_qty
                entry_tx, close_tx = "BUY", "SELL"
            else:  # Short -> closing BUY
                gross_pnl = (entry - exit_price) * abs_qty
                entry_tx, close_tx = "SELL", "BUY"

            entry_charges = calculate_zerodha_charges(entry * abs_qty, "MIS", entry_tx, exch)["total"]
            exit_charges = calculate_zerodha_charges(exit_price * abs_qty, "MIS", close_tx, exch)["total"]
            pnl = round(gross_pnl - entry_charges - exit_charges, 2)

            self.db.execute(
                "DELETE FROM paper_positions WHERE symbol = ? AND product = 'MIS'",
                (symbol,),
            )

            # Release locked MIS margin + settle gross P&L minus exit Zerodha charges
            # (entry charges were already deducted from paper_cash on open -> net cash delta == pnl!)
            margin_released = (entry * abs_qty) / self._mis_leverage
            cash_delta = round(margin_released + gross_pnl - exit_charges, 2)
            self.db.execute(
                "UPDATE paper_cash SET balance = balance + ? WHERE id = 1",
                (cash_delta,),
            )

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            order_id = generate_paper_order_id()
            self.db.execute(
                """INSERT INTO trades
                   (timestamp, symbol, exchange, transaction_type, quantity, price,
                    product, order_type, reasoning, order_id, status, fill_price,
                    fill_timestamp, mode, pnl)
                   VALUES (?, ?, ?, ?, ?, ?, 'MIS', 'MARKET', ?, ?, 'COMPLETE', ?, ?, 'PAPER', ?)""",
                (now_str, symbol, exch, close_tx, abs_qty, exit_price, reason, order_id, exit_price, now_str, pnl),
            )
            self._close_active_thesis(symbol, f"{reason} @ {exit_price:.2f}")

            logger.info(
                f"Paper {reason}: {symbol} closed @ INR {exit_price}, "
                f"P&L: INR {pnl:.0f}"
            )

            if self.notifier:
                self.notifier.send_message(
                    f"{reason}: {symbol} @ INR {exit_price:.2f} "
                    f"(P&L: INR {pnl:+,.0f})"
                )

            return {
                "event": "MIS_SL_HIT" if "SL" in reason else "MIS_TARGET_HIT" if "Target" in reason else "MIS_CLOSED",
                "symbol": symbol,
                "product": "MIS",
                "exit_price": exit_price,
                "pnl": round(pnl, 2),
                "reason": reason,
            }

        except Exception as e:
            logger.error(f"Paper close position error for {symbol}: {e}")
            return None

    def close_holding(
        self, symbol: str, exit_price: float, reason: str = "", exchange: str = "NSE"
    ) -> Optional[dict]:
        """
        Auto-close a CNC holding at exit_price (e.g., CNC SL triggered or Target hit).
        Computes realized P&L, removes holding, credits cash, logs ONE complete SELL
        trade row with P&L, closes active thesis, and returns an event dict.
        """
        try:
            holding = self.db.fetchone(
                "SELECT * FROM paper_holdings WHERE symbol = ? AND quantity > 0",
                (symbol,),
            )
            if not holding:
                return None

            qty = holding["quantity"]
            avg_price = holding["avg_price"]
            exch = holding["exchange"] if "exchange" in holding.keys() else exchange
            gross_pnl = (exit_price - avg_price) * qty
            buy_charges = calculate_zerodha_charges(avg_price * qty, "CNC", "BUY", exch)["total"]
            sell_charges = calculate_zerodha_charges(exit_price * qty, "CNC", "SELL", exch)["total"]
            pnl = round(gross_pnl - buy_charges - sell_charges, 2)

            self.db.execute(
                "DELETE FROM paper_holdings WHERE symbol = ?", (symbol,)
            )
            self.update_cash("SELL", exit_price * qty, brokerage=sell_charges)

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            order_id = generate_paper_order_id()
            self.db.execute(
                """INSERT INTO trades
                   (timestamp, symbol, exchange, transaction_type, quantity, price,
                    product, order_type, reasoning, order_id, status, fill_price,
                    fill_timestamp, mode, pnl)
                   VALUES (?, ?, ?, 'SELL', ?, ?, 'CNC', 'MARKET', ?, ?, 'COMPLETE', ?, ?, 'PAPER', ?)""",
                (now_str, symbol, exch, qty, exit_price, reason, order_id, exit_price, now_str, pnl),
            )
            self._close_active_thesis(symbol, f"{reason} @ {exit_price:.2f}")

            logger.info(
                f"Paper CNC {reason}: {symbol} x{qty} closed @ INR {exit_price:.2f}, "
                f"P&L: INR {pnl:+,.0f}"
            )
            if self.notifier:
                self.notifier.send_message(
                    f"CNC {reason}: {symbol} x{qty} @ INR {exit_price:.2f} "
                    f"(P&L: INR {pnl:+,.0f})"
                )

            return {
                "event": "CNC_SL_HIT" if "SL" in reason else "CNC_TARGET_HIT" if "Target" in reason else "CNC_CLOSED",
                "symbol": symbol,
                "product": "CNC",
                "quantity": qty,
                "exit_price": exit_price,
                "pnl": pnl,
                "reason": reason,
            }
        except Exception as e:
            logger.error(f"Paper close holding error for {symbol}: {e}")
            return None

    def _close_active_thesis(self, symbol: str, close_reason: str = ""):
        """Mark any active thesis for symbol as CLOSED."""
        try:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.db.execute(
                "UPDATE position_theses SET status = 'CLOSED', closed_at = ?, "
                "updated_at = ?, close_reason = ? "
                "WHERE symbol = ? AND status = 'ACTIVE'",
                (now_str, now_str, close_reason[:300], symbol),
            )
        except Exception:
            pass  # Table may not exist in minimal legacy tests

    def update_cash(self, tx_type: str, cost: float, brokerage: float = 0):
        """Update paper_cash balance. BUY: debit. SELL: credit."""
        if tx_type == "BUY":
            self.db.execute(
                "UPDATE paper_cash SET balance = balance - ? WHERE id = 1",
                (cost + brokerage,),
            )
        else:
            self.db.execute(
                "UPDATE paper_cash SET balance = balance + ? WHERE id = 1",
                (cost - brokerage,),
            )

    # ─── ORDER PERSISTENCE ───

    def save_order(
        self, order: dict, order_id: str, status: str,
        fill_price: Optional[float] = None,
    ):
        """Save a paper order to the paper_orders table."""
        try:
            self.db.execute(
                """INSERT INTO paper_orders
                   (order_id, symbol, exchange, transaction_type, quantity, price,
                    trigger_price, product, order_type, status, fill_price, tag)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    order_id,
                    order.get("symbol", ""),
                    order.get("exchange", "NSE"),
                    order.get("transaction_type", order.get("action", "")),
                    order.get("quantity", 0),
                    order.get("price", 0),
                    order.get("stop_loss") or order.get("trigger_price"),
                    order.get("product", "CNC"),
                    order.get("order_type", "LIMIT"),
                    status,
                    fill_price,
                    order.get("tag", ""),
                ),
            )
        except Exception as e:
            logger.error(f"Failed to save paper order: {e}")

    def cancel_order(self, order_id: str, reason: str = "") -> dict:
        """Cancel an OPEN or TRIGGER PENDING paper order and release reserved cash."""
        row = self.db.fetchone(
            "SELECT * FROM paper_orders WHERE order_id = ?", (order_id,)
        )
        if not row:
            return {"status": "NOT_FOUND", "message": f"Order {order_id} not found"}
        if row["status"] not in ("OPEN", "TRIGGER PENDING"):
            return {
                "status": "INVALID_STATE",
                "message": f"Order {order_id} is already {row['status']}",
            }

        self.db.execute(
            "UPDATE paper_orders SET status = 'CANCELLED', tag = ? WHERE order_id = ?",
            ((reason or "cancelled")[:120], order_id),
        )
        self.db.execute(
            "UPDATE trades SET status = 'CANCELLED' WHERE order_id = ? AND status IN ('OPEN', 'TRIGGER PENDING')",
            (order_id,),
        )
        self.db.release_cash_reservation(order_id)
        logger.info(f"Cancelled paper order {order_id} ({row['symbol']}): {reason}")
        return {
            "status": "CANCELLED",
            "order_id": order_id,
            "symbol": row["symbol"],
            "message": f"Cancelled {order_id} ({row['symbol']}): {reason or 'cancelled'}",
        }

    def expire_open_orders(self, reason: str = "EOD expiry") -> list[dict]:
        """Cancel all remaining OPEN LIMIT orders (e.g., at 15:25 IST) and release cash."""
        open_orders = self.db.fetchall(
            "SELECT order_id, symbol FROM paper_orders WHERE status = 'OPEN'"
        )
        cancelled = []
        for row in open_orders:
            res = self.cancel_order(row["order_id"], reason=reason)
            if res.get("status") == "CANCELLED":
                cancelled.append(res)
        if cancelled:
            logger.info(f"Expired {len(cancelled)} open order(s): {reason}")
        return cancelled

    def cancel_pending_mis_orders(self):
        """Cancel all OPEN MIS paper orders and release their reserved cash."""
        rows = self.db.fetchall(
            "SELECT order_id FROM paper_orders WHERE status = 'OPEN' AND product = 'MIS'"
        )
        self.db.execute(
            "UPDATE paper_orders SET status = 'CANCELLED' "
            "WHERE status = 'OPEN' AND product = 'MIS'"
        )
        for row in rows:
            self.db.release_cash_reservation(row["order_id"])

    # ─── OHLC-BASED RECONCILIATION ───

    def reconcile_sl_orders(self):
        """Check TRIGGER PENDING SL orders against OHLC candle range."""
        sl_orders = self.db.fetchall(
            """SELECT * FROM paper_orders
               WHERE status = 'TRIGGER PENDING'
               AND order_type IN ('SL', 'SL-M')"""
        )

        for order in sl_orders:
            order = dict(order)
            symbol = order["symbol"]
            exchange = order.get("exchange", "NSE")
            trigger_price = order.get("trigger_price") or order.get("price", 0)
            if not trigger_price:
                continue

            candle = self.get_candle_or_ltp(symbol, exchange)
            if candle is None:
                continue

            tx_type = order["transaction_type"]
            triggered = False

            if tx_type == "SELL" and candle["low"] <= trigger_price:
                triggered = True
            elif tx_type == "BUY" and candle["high"] >= trigger_price:
                triggered = True

            if triggered:
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.db.execute(
                    "UPDATE paper_orders SET status = 'COMPLETE', "
                    "fill_price = ?, fill_timestamp = ? WHERE order_id = ?",
                    (trigger_price, now_str, order["order_id"]),
                )
                self._sync_trade_fill(order["order_id"], trigger_price)

                self.apply_fill(
                    symbol, exchange, tx_type, order["quantity"],
                    trigger_price, order.get("product", "CNC"),
                    brokerage=None,
                    order_id=order["order_id"],
                )

                logger.info(
                    f"Paper SL triggered: {tx_type} {symbol} @ INR {trigger_price}"
                )
                if self.notifier:
                    self.notifier.send_message(
                        f"SL triggered: {tx_type} {symbol} @ INR {trigger_price}"
                    )

    def reconcile_limit_orders(self) -> list[dict]:
        """Check OPEN LIMIT orders against OHLC candle range. Returns fill events."""
        limit_orders = self.db.fetchall(
            """SELECT * FROM paper_orders
               WHERE status = 'OPEN'
               AND order_type = 'LIMIT'"""
        )
        events = []

        for order in limit_orders:
            order = dict(order)
            symbol = order["symbol"]
            exchange = order.get("exchange", "NSE")
            limit_price = order.get("price", 0)
            if not limit_price:
                continue

            candle = self.get_candle_or_ltp(symbol, exchange)
            if candle is None:
                continue

            tx_type = order["transaction_type"]
            filled = False
            fill_price = limit_price

            if tx_type == "BUY" and candle["low"] <= limit_price:
                filled = True
                if candle.get("open", 0) > 0 and candle["open"] < limit_price:
                    fill_price = round(candle["open"], 2)
            elif tx_type == "SELL" and candle["high"] >= limit_price:
                filled = True
                if candle.get("open", 0) > 0 and candle["open"] > limit_price:
                    fill_price = round(candle["open"], 2)

            if filled:
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.db.execute(
                    "UPDATE paper_orders SET status = 'COMPLETE', "
                    "fill_price = ?, fill_timestamp = ? WHERE order_id = ?",
                    (fill_price, now_str, order["order_id"]),
                )
                self._sync_trade_fill(order["order_id"], fill_price)

                # Recover stop_loss/target/max_hold_days from original trades row if available
                trade_meta = self.db.fetchone(
                    "SELECT stop_loss, target, max_hold_days FROM trades WHERE order_id = ? LIMIT 1",
                    (order["order_id"],),
                )
                sl_val = (trade_meta["stop_loss"] if trade_meta and trade_meta["stop_loss"] else order.get("trigger_price") or 0)
                tgt_val = (trade_meta["target"] if trade_meta and trade_meta["target"] else 0)
                hold_days = (trade_meta["max_hold_days"] if trade_meta and trade_meta["max_hold_days"] else 20)

                self.apply_fill(
                    symbol, exchange, tx_type, order["quantity"],
                    fill_price, order.get("product", "CNC"),
                    brokerage=None,
                    stop_loss=sl_val,
                    target=tgt_val,
                    order_id=order["order_id"],
                    max_hold_days=hold_days,
                )

                logger.info(
                    f"Paper LIMIT filled: {tx_type} {symbol} @ INR {fill_price}"
                )
                if self.notifier:
                    self.notifier.send_message(
                        f"LIMIT filled: {tx_type} {symbol} x{order['quantity']} "
                        f"@ INR {fill_price}"
                    )
                events.append({
                    "event": "LIMIT_FILLED",
                    "symbol": symbol,
                    "transaction_type": tx_type,
                    "quantity": order["quantity"],
                    "fill_price": fill_price,
                    "order_id": order["order_id"],
                })
        return events

    def check_holding_sl_targets(self) -> list[dict]:
        """
        Check CNC holdings' stored stop_loss / target levels against OHLC candles.
        Executes real paper exits when SL or target is hit (SL checked first).
        """
        holdings = self.db.fetchall(
            "SELECT * FROM paper_holdings WHERE quantity > 0"
        )
        events = []
        for h in holdings:
            h = dict(h)
            symbol = h["symbol"]
            exchange = h.get("exchange", "NSE")
            sl = h.get("stop_loss") or 0
            target = h.get("target") or 0

            # Fallback to latest BUY trade row if holding predates SL/target columns
            if not sl and not target:
                latest_trade = self.db.fetchone(
                    "SELECT stop_loss, target FROM trades WHERE symbol = ? AND exchange = ? "
                    "AND transaction_type = 'BUY' AND status = 'COMPLETE' AND mode = 'PAPER' "
                    "ORDER BY timestamp DESC LIMIT 1",
                    (symbol, exchange),
                )
                if latest_trade:
                    sl = latest_trade["stop_loss"] or 0
                    target = latest_trade["target"] or 0

            if not sl and not target:
                continue

            candle = self.get_candle_or_ltp(symbol, exchange)
            if candle is None:
                continue

            # Conservative priority: SL checked before Target
            if sl > 0 and candle["low"] <= sl:
                exec_price = (
                    round(candle["open"], 2)
                    if candle.get("open", 0) > 0 and candle["open"] < sl
                    else sl
                )
                ev = self.close_holding(symbol, exec_price, "SL triggered", exchange=exchange)
                if ev:
                    events.append(ev)
                continue

            if target > 0 and candle["high"] >= target:
                exec_price = (
                    round(candle["open"], 2)
                    if candle.get("open", 0) > 0 and candle["open"] > target
                    else target
                )
                ev = self.close_holding(symbol, exec_price, "Target hit", exchange=exchange)
                if ev:
                    events.append(ev)

        return events

    def check_holding_sl_orders(self) -> list[dict]:
        """Check explicit TRIGGER PENDING SL orders AND stored CNC holding SL/targets."""
        events = self.check_holding_sl_targets()
        holdings = self.db.fetchall(
            "SELECT * FROM paper_holdings WHERE quantity > 0"
        )
        for h in holdings:
            h = dict(h)
            symbol = h["symbol"]
            exchange = h.get("exchange", "NSE")
            candle = self.get_candle_or_ltp(symbol, exchange)
            if candle is None:
                continue

            sl_orders = self.db.fetchall(
                """SELECT * FROM paper_orders
                   WHERE symbol = ? AND status = 'TRIGGER PENDING'
                   AND order_type IN ('SL', 'SL-M')""",
                (symbol,),
            )

            for sl in sl_orders:
                sl = dict(sl)
                trigger = sl.get("trigger_price") or sl.get("price", 0)
                if not trigger:
                    continue

                tx_type = sl["transaction_type"]
                triggered = False
                if tx_type == "SELL" and candle["low"] <= trigger:
                    triggered = True
                elif tx_type == "BUY" and candle["high"] >= trigger:
                    triggered = True

                if triggered:
                    self.db.execute(
                        "UPDATE paper_orders SET status = 'COMPLETE', "
                        "fill_price = ?, fill_timestamp = ? WHERE order_id = ?",
                        (trigger, datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                         sl["order_id"]),
                    )
                    self._sync_trade_fill(sl["order_id"], trigger)
                    self.apply_fill(
                        symbol, exchange, tx_type, sl["quantity"],
                        trigger, sl.get("product", "CNC"),
                        order_id=sl["order_id"],
                    )
                    logger.info(f"Paper SL triggered: {symbol} @ INR {trigger}")
                    if self.notifier:
                        self.notifier.send_message(
                            f"SL triggered for {symbol} @ INR {trigger}"
                        )
                    events.append({
                        "event": "CNC_SL_HIT",
                        "symbol": symbol,
                        "product": sl.get("product", "CNC"),
                        "exit_price": trigger,
                        "reason": "SL order triggered",
                    })
        return events

    def check_position_sl_targets(self) -> list[dict]:
        """
        Check MIS positions' SL/target levels against OHLC candles.
        SL has priority over target (conservative). Returns list of triggered events.
        """
        positions = self.db.fetchall(
            "SELECT * FROM paper_positions WHERE quantity != 0"
        )
        events = []
        for p in positions:
            p = dict(p)
            symbol = p["symbol"]
            exchange = p.get("exchange", "NSE")
            candle = self.get_candle_or_ltp(symbol, exchange)
            if candle is None:
                continue

            sl = p.get("stop_loss", 0)
            target = p.get("target", 0)
            qty = p["quantity"]
            is_long = qty > 0

            # Check SL first (priority over target)
            if sl:
                if is_long and candle["low"] <= sl:
                    exec_price = (
                        round(candle["open"], 2)
                        if candle.get("open", 0) > 0 and candle["open"] < sl
                        else sl
                    )
                    ev = self.close_position(symbol, exec_price, "SL triggered")
                    if ev:
                        events.append(ev)
                    continue
                elif not is_long and candle["high"] >= sl:
                    exec_price = (
                        round(candle["open"], 2)
                        if candle.get("open", 0) > 0 and candle["open"] > sl
                        else sl
                    )
                    ev = self.close_position(symbol, exec_price, "SL triggered (short)")
                    if ev:
                        events.append(ev)
                    continue

            # Check target
            if target:
                if is_long and candle["high"] >= target:
                    ev = self.close_position(symbol, target, "Target hit")
                    if ev:
                        events.append(ev)
                elif not is_long and candle["low"] <= target:
                    ev = self.close_position(symbol, target, "Target hit (short)")
                    if ev:
                        events.append(ev)
        return events

    # ─── P&L RECORDING ───

    def record_trade_pnl(
        self, symbol: str, pnl: float,
        product: str = "MIS", exchange: str = "NSE",
    ):
        """Record realized P&L for a closed trade in the trades table."""
        self.db.execute(
            "INSERT INTO trades (timestamp, symbol, exchange, transaction_type, "
            "quantity, price, product, order_type, status, mode, pnl) "
            "VALUES (?, ?, ?, 'CLOSE', 0, 0, ?, 'MARKET', 'COMPLETE', 'PAPER', ?)",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), symbol, exchange, product, pnl),
        )

    # ─── SL / TARGET MODIFICATION ───

    def modify_sl_target(
        self, symbol: str, exchange: str = "NSE",
        new_stop_loss: Optional[float] = None,
        new_target: Optional[float] = None,
        reason: str = "",
    ) -> dict:
        """
        Update stop_loss and/or target on an open paper position OR on the
        implied SL/target of a CNC holding (stored as paper_positions row
        with product='CNC' if tracked, otherwise updates the most recent
        matching trade record's stop_loss/target).
        Returns {status, message, old_sl, new_sl, old_target, new_target}.
        """
        result = {
            "status": "NO_CHANGE", "message": "",
            "old_sl": None, "new_sl": None,
            "old_target": None, "new_target": None,
        }

        # Prefer open MIS position row (has sl/target columns)
        pos = self.db.fetchone(
            "SELECT * FROM paper_positions WHERE symbol = ? AND exchange = ? "
            "AND quantity != 0 ORDER BY entry_timestamp DESC LIMIT 1",
            (symbol, exchange),
        )
        updates = []
        params = []
        if pos:
            result["old_sl"] = pos.get("stop_loss") if hasattr(pos, "get") else pos["stop_loss"]
            result["old_target"] = pos.get("target") if hasattr(pos, "get") else pos["target"]
            if new_stop_loss is not None:
                updates.append("stop_loss = ?")
                params.append(new_stop_loss)
                result["new_sl"] = new_stop_loss
            if new_target is not None:
                updates.append("target = ?")
                params.append(new_target)
                result["new_target"] = new_target

            if updates:
                params.extend([symbol, exchange])
                self.db.execute(
                    f"UPDATE paper_positions SET {', '.join(updates)} "
                    f"WHERE symbol = ? AND exchange = ? AND quantity != 0",
                    params,
                )
                result["status"] = "MODIFIED"
                result["message"] = (
                    f"Updated {symbol}: SL {result['old_sl']} -> {result['new_sl']}, "
                    f"TGT {result['old_target']} -> {result['new_target']} ({reason})"
                )
                logger.info(result["message"])
            return result

        # Fall back: update SL/target directly on paper_holdings AND latest BUY trade record
        holding = self.db.fetchone(
            "SELECT * FROM paper_holdings WHERE symbol = ? AND exchange = ? "
            "AND quantity > 0",
            (symbol, exchange),
        )
        if not holding:
            result["message"] = f"No open position or holding for {symbol}"
            return result

        holding_dict = dict(holding)
        result["old_sl"] = holding_dict.get("stop_loss") or 0
        result["old_target"] = holding_dict.get("target") or 0

        latest_trade = self.db.fetchone(
            "SELECT id, stop_loss, target FROM trades WHERE symbol = ? AND exchange = ? "
            "AND transaction_type = 'BUY' AND status = 'COMPLETE' AND mode = 'PAPER' "
            "ORDER BY timestamp DESC LIMIT 1",
            (symbol, exchange),
        )
        if latest_trade:
            if not result["old_sl"]:
                result["old_sl"] = latest_trade["stop_loss"]
            if not result["old_target"]:
                result["old_target"] = latest_trade["target"]

        sets = []
        params = []
        if new_stop_loss is not None:
            sets.append("stop_loss = ?")
            params.append(new_stop_loss)
            result["new_sl"] = new_stop_loss
        if new_target is not None:
            sets.append("target = ?")
            params.append(new_target)
            result["new_target"] = new_target
        if not sets:
            return result

        # Persist on paper_holdings (primary source of truth for CNC SL/target)
        self.db.execute(
            f"UPDATE paper_holdings SET {', '.join(sets)} "
            f"WHERE symbol = ? AND exchange = ? AND quantity > 0",
            [*params, symbol, exchange],
        )

        # Mirror to latest BUY trade row for backward compat with dashboard/queries
        if latest_trade:
            self.db.execute(
                f"UPDATE trades SET {', '.join(sets)} WHERE id = ?",
                [*params, latest_trade["id"]],
            )

        result["status"] = "MODIFIED"
        result["message"] = (
            f"Updated CNC {symbol}: SL {result['old_sl']} -> {result['new_sl']}, "
            f"TGT {result['old_target']} -> {result['new_target']} ({reason})"
        )
        logger.info(result["message"])
        return result

    # ─── MARKET DATA HELPERS ───

    def get_ltp(self, symbol: str, exchange: str = "NSE") -> float:
        """Get last traded price from data client."""
        try:
            key = f"{exchange}:{symbol}"
            quote = self.data_client.get_ltp([key])
            return quote.get(key, {}).get("last_price", 0)
        except Exception as e:
            logger.error(f"Failed to get LTP for {symbol}: {e}")
            return 0

    def get_candle_or_ltp(
        self, symbol: str, exchange: str = "NSE",
    ) -> Optional[dict]:
        """
        Get latest completed OHLC candle. Falls back to synthetic candle
        from LTP if market_data is unavailable.
        """
        if self.market_data:
            try:
                candle = self.market_data.fetch_recent_candle(symbol, exchange)
                if candle:
                    return candle
            except Exception as e:
                logger.debug(f"Candle fetch failed for {symbol}: {e}")

        # Fallback: synthetic candle from LTP
        ltp = self.get_ltp(symbol, exchange)
        if ltp > 0:
            return {"open": ltp, "high": ltp, "low": ltp, "close": ltp, "volume": 0}
        return None
