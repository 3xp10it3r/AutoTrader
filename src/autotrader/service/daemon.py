"""Autonomous trading daemon with kill-switch polling, reconciliation, and webhook alerts."""

from __future__ import annotations

import json
import signal
import time
import urllib.request
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from autotrader.broker.kite import KiteLiveBroker
from autotrader.broker.paper import PaperBroker
from autotrader.config import AppConfig
from autotrader.data.market_sim import build_option_chain_from_bar, generate_synthetic_sessions
from autotrader.execution.engine import ExecutionEngine
from autotrader.execution.ledger import TradeLedger
from autotrader.models import TradingMode, UnderlyingBar
from autotrader.risk.manager import RiskManager
from autotrader.strategies.base import parse_hhmm
from autotrader.strategies.registry import build_strategy

IST = ZoneInfo("Asia/Kolkata")


def send_webhook_alert(webhook_url: str, event: str, payload: dict[str, Any]) -> None:
    if not webhook_url:
        return
    body = json.dumps({"event": event, "payload": payload, "ts": datetime.now(IST).isoformat()}).encode(
        "utf-8"
    )
    req = urllib.request.Request(
        webhook_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception:  # noqa: BLE001
        pass


class AutoTraderDaemon:
    """Runs the deterministic strategy -> risk -> hedge-first execution loop autonomously."""

    def __init__(self, cfg: AppConfig, strategy_name: str | None = None) -> None:
        self.cfg = cfg
        self.strategy = build_strategy(cfg, strategy_name=strategy_name)
        self.ledger = TradeLedger(cfg.general.db_path)
        self.risk = RiskManager(cfg)
        self._stop_requested = False

        if cfg.general.mode == TradingMode.LIVE:
            interlock_errors = cfg.validate_live_interlocks()
            if interlock_errors:
                self.ledger.close()
                raise RuntimeError(
                    "LIVE mode safety interlock failed:\n- " + "\n- ".join(interlock_errors)
                )
            self.broker = KiteLiveBroker(cfg, verify_ip_on_init=True)
        else:
            self.broker = PaperBroker(
                initial_cash=cfg.capital.initial_capital,
                slippage_bps=cfg.execution.paper_slippage_bps,
            )

        self.engine = ExecutionEngine(
            cfg=cfg,
            broker=self.broker,
            risk_manager=self.risk,
            ledger=self.ledger,
            alert_fn=lambda ev, data: send_webhook_alert(cfg.kite.alert_webhook_url, ev, data),
            max_fill_polls=0 if cfg.general.mode == TradingMode.PAPER else None,
        )

    def request_stop(self, *_args: Any) -> None:
        self._stop_requested = True

    def run_simulated_paper_session(self, seed: int = 101) -> dict[str, Any]:
        """Run one complete intraday paper session and persist all orders/trades to SQLite."""
        if self.cfg.general.mode != TradingMode.PAPER or not isinstance(self.broker, PaperBroker):
            raise RuntimeError("run_simulated_paper_session requires PAPER mode.")

        sessions = generate_synthetic_sessions(num_days=1, seed=seed)
        bars = sessions[0]
        self.strategy.reset_session()
        trades_closed = 0
        blocked = 0

        for bar in bars:
            chain = build_option_chain_from_bar(
                bar=bar,
                underlying=self.cfg.market.underlying,
                lot_size=self.cfg.market.lot_size,
                strike_step=self.cfg.market.strike_step,
                exchange=self.cfg.market.exchange,
            )
            self.broker.update_chain(chain)

            if self.ledger.is_kill_switch_active():
                if self.engine.open_structures:
                    reps = self.engine.emergency_flatten_all(chain=chain, now=bar.timestamp)
                    trades_closed += sum(1 for r in reps if r.closed_trade)
                break

            daily = self.ledger.daily_summary(bar.timestamp.date())
            open_mtm = sum(s.mark_to_market(chain) for s in self.engine.open_structures)
            if self.engine.open_structures and (
                daily["net_pnl_inr"] + open_mtm <= -self.cfg.effective_max_daily_loss()
            ):
                reps = self.engine.emergency_flatten_all(
                    chain=chain,
                    reason="DAILY_LOSS_CIRCUIT_BREAKER",
                    now=bar.timestamp,
                )
                trades_closed += sum(1 for r in reps if r.closed_trade)
                break

            intents = self.strategy.evaluate(bar, chain, self.engine.open_structures)
            for intent in intents:
                rep = self.engine.execute_intent(intent, chain=chain, now=bar.timestamp)
                if not rep.success:
                    blocked += 1
                elif rep.closed_trade:
                    trades_closed += 1

        # Verify zero residual position mismatches against PaperBroker
        mismatches = self.engine.reconcile_positions()
        summary = self.ledger.daily_summary(bars[-1].timestamp.date())
        return {
            "mode": "PAPER",
            "strategy": self.strategy.name,
            "session_date": bars[0].timestamp.date().isoformat(),
            "trades_closed": trades_closed,
            "blocked_intents": blocked,
            "reconciliation_mismatches": mismatches,
            "daily_summary": summary,
            "available_cash_inr": self.broker.get_available_margin(),
        }

    def run_live_loop(self, max_cycles: int | None = None) -> dict[str, Any]:
        """Run continuous live polling loop on a whitelisted static-IP host during IST market hours."""
        if not isinstance(self.broker, KiteLiveBroker):
            raise RuntimeError("run_live_loop requires LIVE mode with KiteLiveBroker.")

        signal.signal(signal.SIGINT, self.request_stop)
        signal.signal(signal.SIGTERM, self.request_stop)

        self.broker.refresh_instruments()
        self.strategy.reset_session()
        market_close = parse_hhmm(self.cfg.market.market_close)
        cycles = 0
        cum_pv = 0.0
        cum_vol = 0.0

        while not self._stop_requested:
            if max_cycles is not None and cycles >= max_cycles:
                break
            now = datetime.now(IST)
            if now.time().replace(second=0, microsecond=0) > market_close:
                break

            chain = self.broker.get_option_chain()
            # Reconcile every 12 cycles (~1 minute at 5s interval)
            if cycles % 12 == 0:
                mismatches = self.engine.reconcile_positions()
                if mismatches:
                    break

            if self.ledger.is_kill_switch_active():
                if self.engine.open_structures:
                    self.engine.emergency_flatten_all(chain=chain, now=now)
                break

            # Enforce intraday daily loss circuit breaker on live MTM
            daily = self.ledger.daily_summary(now.date())
            open_mtm = sum(s.mark_to_market(chain) for s in self.engine.open_structures)
            if self.engine.open_structures and (
                daily["net_pnl_inr"] + open_mtm <= -self.cfg.effective_max_daily_loss()
            ):
                self.engine.emergency_flatten_all(
                    chain=chain, reason="DAILY_LOSS_CIRCUIT_BREAKER", now=now
                )
                break

            # Approximate intraday VWAP & ATM IV from live option chain snapshot
            atm_strike = chain.nearest_strike(chain.spot_price)
            atm_q = next(
                (q for (k, _), q in chain.quotes.items() if k == atm_strike),
                None,
            )
            atm_iv = atm_q.iv if atm_q else 0.15
            vol = float(atm_q.volume) if atm_q and atm_q.volume > 0 else 1.0
            cum_pv += chain.spot_price * vol
            cum_vol += vol
            bar = UnderlyingBar(
                timestamp=now,
                open=chain.spot_price,
                high=chain.spot_price,
                low=chain.spot_price,
                close=chain.spot_price,
                volume=vol,
                vwap=round(cum_pv / cum_vol, 2),
                iv=atm_iv,
            )

            intents = self.strategy.evaluate(bar, chain, self.engine.open_structures)
            for intent in intents:
                self.engine.execute_intent(intent, chain=chain, now=now)

            cycles += 1
            time.sleep(max(1, self.cfg.execution.poll_interval_seconds))

        return {
            "mode": "LIVE",
            "strategy": self.strategy.name,
            "cycles": cycles,
            "kill_switch": self.ledger.is_kill_switch_active(),
            "open_structures": len(self.engine.open_structures),
        }

    def close(self) -> None:
        self.ledger.close()
