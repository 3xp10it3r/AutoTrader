"""Exact 2026 Zerodha / NSE / BSE Indian Options statutory and brokerage cost model.

Rates verified for FY 2026-27 (post April 1, 2026 Budget STT revision):
- Brokerage (Zerodha Options): Flat INR 20 per executed order.
- STT (Options): 0.15% on sell-side premium turnover (0.15% on intrinsic value if exercised).
- Exchange Transaction Charges (incl. IPFT on NSE):
    - NFO (NSE Options): 0.03553% on buy & sell premium turnover.
    - BFO (BSE Options): 0.03550% on buy & sell premium turnover (effective Jan 1, 2027; 0.0325% in Dec 2026).
- SEBI Turnover Fee: INR 10 per crore (0.0001%) on premium turnover.
- Stamp Duty (Options): 0.003% on buy-side premium turnover.
- GST: 18% on (Brokerage + Exchange Transaction Charges + SEBI Charges).
"""

from __future__ import annotations

from dataclasses import dataclass

from autotrader.models import Side


@dataclass(frozen=True)
class FeeSchedule:
    brokerage_per_order: float = 20.0
    stt_sell_rate: float = 0.0015          # 0.15% on sell-side premium (from Apr 1, 2026)
    stt_exercise_rate: float = 0.0015      # 0.15% on intrinsic value if ITM option exercised
    nfo_txn_rate: float = 0.0003553        # 0.03503% NSE txn + 0.0005% IPFT
    bfo_txn_rate: float = 0.0003550        # 0.0355% BSE Sensex/Bankex options
    sebi_rate: float = 0.000001            # INR 10 per crore
    stamp_duty_buy_rate: float = 0.00003   # 0.003% on buy-side premium
    gst_rate: float = 0.18                 # 18% on brokerage + exchange + SEBI


DEFAULT_FEE_SCHEDULE = FeeSchedule()


@dataclass(frozen=True)
class OrderCostBreakdown:
    turnover: float
    brokerage: float
    stt: float
    exchange_txn: float
    sebi_fee: float
    stamp_duty: float
    gst: float
    total: float


def calculate_option_order_cost(
    price: float,
    quantity: int,
    side: Side,
    exchange: str = "NFO",
    schedule: FeeSchedule = DEFAULT_FEE_SCHEDULE,
) -> OrderCostBreakdown:
    """Calculate exact statutory and brokerage charges for a single executed option order."""
    turnover = max(0.0, float(price) * abs(int(quantity)))
    brokerage = schedule.brokerage_per_order if quantity > 0 else 0.0

    exch_rate = schedule.bfo_txn_rate if exchange.upper() == "BFO" else schedule.nfo_txn_rate
    exchange_txn = turnover * exch_rate
    sebi_fee = turnover * schedule.sebi_rate
    stt = turnover * schedule.stt_sell_rate if side == Side.SELL else 0.0
    stamp_duty = turnover * schedule.stamp_duty_buy_rate if side == Side.BUY else 0.0
    gst = (brokerage + exchange_txn + sebi_fee) * schedule.gst_rate

    total = brokerage + stt + exchange_txn + sebi_fee + stamp_duty + gst
    return OrderCostBreakdown(
        turnover=round(turnover, 2),
        brokerage=round(brokerage, 2),
        stt=round(stt, 2),
        exchange_txn=round(exchange_txn, 2),
        sebi_fee=round(sebi_fee, 4),
        stamp_duty=round(stamp_duty, 2),
        gst=round(gst, 2),
        total=round(total, 2),
    )


def estimate_exercise_stt(
    intrinsic_value_per_unit: float,
    quantity: int,
    schedule: FeeSchedule = DEFAULT_FEE_SCHEDULE,
) -> float:
    """Calculate buyer STT trap if an ITM long option is left unclosed at expiry."""
    return round(max(0.0, intrinsic_value_per_unit) * abs(quantity) * schedule.stt_exercise_rate, 2)


def apply_slippage(price: float, side: Side, slippage_bps: float, tick_size: float = 0.05) -> float:
    """Apply adverse execution slippage (higher fill on BUY, lower fill on SELL)."""
    factor = slippage_bps / 10_000.0
    raw = price * (1.0 + factor) if side == Side.BUY else price * (1.0 - factor)
    ticks = round(max(raw, tick_size) / tick_size)
    return round(max(ticks * tick_size, tick_size), 4)
