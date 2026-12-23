"""Autonomous trading daemon with startup historical warmup, WebSocket ticks, quote recording,
kill-switch polling, reconciliation, and webhook alerts.
"""

from __future__ import annotations

import json
import signal
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from autotrader.broker.kite import KiteLiveBroker
from autotrader.broker.paper import PaperBroker
from autotrader.broker.ticker import IntradayCandleAggregator, KiteTickerStream
from autotrader.config import AppConfig
from autotrader.data.market_sim import (
    build_option_chain_from_bar,
    generate_synthetic_sessions,
    load_underlying_bars_csv,
)
from autotrader.data.recorder import LiveOptionChainRecorder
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
        self._candle_agg = IntradayCandleAggregator(bar_minutes=5)
        self._recorder = (
            LiveOptionChainRecorder(
                out_dir=cfg.repo_root / cfg.execution.recorder_dir
                if not Path(cfg.execution.recorder_dir).is_absolute()
                else Path(cfg.execution.recorder_dir),
                min_interval_seconds=max(15, cfg.execution.poll_interval_seconds * 3),
            )
            if cfg.execution.record_live_quotes
            else None
        )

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

        # Restore persisted cross-session strategy state across daily Kite OAuth restarts
        self._restore_strategy_state()

    def _state_key(self) -> str:
        return f"strategy_state:{self.strategy.name}"

    def _restore_strategy_state(self) -> None:
        raw = self.ledger.get_state(self._state_key(), "")
        if not raw:
            return
        try:
            self.strategy.restore_state(json.loads(raw))
        except Exception:  # noqa: BLE001
            pass

    def _persist_strategy_state(self) -> None:
        state = self.strategy.export_state()
        if state:
            self.ledger.set_state(self._state_key(), json.dumps(state))

    def warmup_strategy(
        self,
        days: int = 60,
        fallback_csv: str | Path | None = None,
    ) -> int:
        """Seed daily OHLCV + India VIX bars into strategy BEFORE first live/paper tick.

        Fixes the cold-start starvation bug where daily-lookback strategies (e.g. 20d SMA,
        10d Yang-Zhang RV) took 0 trades after daily 06:00 IST Kite OAuth restarts.
        """
        daily_bars: list[UnderlyingBar] = []

        # 1. Preferred: Kite historical daily candles when live broker is active
        if isinstance(self.broker, KiteLiveBroker):
            try:
                daily_bars = self.broker.get_historical_daily_bars(days=days)
            except Exception:  # noqa: BLE001
                daily_bars = []

        # 2. Fallback: aggregate daily OHLCV+VIX from local CSV (e.g. data/nifty_60m_2y.csv)
        if not daily_bars:
            candidates: list[Path] = []
            if fallback_csv is not None:
                candidates.append(Path(fallback_csv))
            sym = self.cfg.market.underlying.lower()
            candidates.append(self.cfg.repo_root / "data" / f"{sym}_60m_2y.csv")
            candidates.append(self.cfg.repo_root / "data" / f"{sym}_5m_60d.csv")
            for cand in candidates:
                if cand.exists():
                    sessions = load_underlying_bars_csv(cand)
                    for sess in sessions[-days:]:
                        if not sess:
                            continue
                        daily_bars.append(
                            UnderlyingBar(
                                timestamp=sess[-1].timestamp,
                                open=sess[0].open,
                                high=max(b.high for b in sess),
                                low=min(b.low for b in sess),
                                close=sess[-1].close,
                                volume=sum(b.volume for b in sess),
                                vwap=sess[-1].vwap,
                                iv=sess[-1].iv,
                            )
                        )
                    break

        if daily_bars:
            self.strategy.warmup(daily_bars)

        # 3. Attach strictly causal T-1 official NSE Participant-Wise OI feed (auto-sync recent in live/recorder)
        try:
            from autotrader.data.oi_analytics import ParticipantOIFeed

            oi_feed = ParticipantOIFeed(csv_path=self.cfg.general.participant_oi_csv_path)
            if isinstance(self.broker, KiteLiveBroker):
                try:
                    oi_feed.sync_recent()
                except Exception:  # noqa: BLE001
                    pass
            if len(oi_feed) > 0:
                self.strategy.set_participant_oi_feed(oi_feed)
        except Exception:  # noqa: BLE001
            pass

        return len(daily_bars)

    def request_stop(self, *_args: Any) -> None:
        self._stop_requested = True

    def run_simulated_paper_session(self, seed: int = 101) -> dict[str, Any]:
        """Run one complete intraday paper session and persist all orders/trades to SQLite."""
        if self.cfg.general.mode != TradingMode.PAPER or not isinstance(self.broker, PaperBroker):
            raise RuntimeError("run_simulated_paper_session requires PAPER mode.")

        warmup_days = self.warmup_strategy(days=60)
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
                else:
                    if rep.opened_structure is not None:
                        self.strategy.on_entry_filled(rep.opened_structure)
                        self._persist_strategy_state()
                    if rep.closed_trade:
                        trades_closed += 1

        # Verify zero residual position mismatches against PaperBroker
        mismatches = self.engine.reconcile_positions()
        summary = self.ledger.daily_summary(bars[-1].timestamp.date())
        return {
            "mode": "PAPER",
            "strategy": self.strategy.name,
            "warmup_daily_bars": warmup_days,
            "session_date": bars[0].timestamp.date().isoformat(),
            "trades_closed": trades_closed,
            "blocked_intents": blocked,
            "reconciliation_mismatches": mismatches,
            "daily_summary": summary,
            "available_cash_inr": self.broker.get_available_margin(),
        }

    def run_kite_paper_recorder(
        self,
        max_cycles: int | None = None,
        quote_broker: KiteLiveBroker | None = None,
    ) -> dict[str, Any]:
        """Run PAPER execution against LIVE Kite multi-expiry quotes while recording real bid/ask & OI.

        NEVER sends any live order to Zerodha: reads market quotes via `KiteLiveBroker` (read-only)
        and executes all simulated fills inside `PaperBroker` + SQLite `TradeLedger`.
        """
        if not isinstance(self.broker, PaperBroker):
            raise RuntimeError("run_kite_paper_recorder requires PAPER mode.")

        reader = quote_broker or KiteLiveBroker(self.cfg, verify_ip_on_init=False)
        reader.refresh_instruments()
        warmup_bars = 0
        try:
            hist = reader.get_historical_daily_bars(days=60)
            if hist:
                self.strategy.warmup(hist)
                warmup_bars = len(hist)
        except Exception:  # noqa: BLE001
            warmup_bars = self.warmup_strategy(days=60)

        self.strategy.reset_session()
        self._candle_agg.reset()
        from autotrader.data.instruments import exchange_fno_close_time

        configured_close = parse_hhmm(self.cfg.market.market_close)
        cycles = 0
        recorded_rows = 0

        while not self._stop_requested:
            if max_cycles is not None and cycles >= max_cycles:
                break
            now = datetime.now(IST)
            effective_close = max(configured_close, exchange_fno_close_time(now.date()))
            if max_cycles is None and now.time().replace(second=0, microsecond=0) > effective_close:
                break

            req_exps = {leg.contract.expiry for s in self.engine.open_structures for leg in s.legs}
            chain = reader.get_option_chain(required_expiries=req_exps, num_expiries=2)
            self.broker.update_chain(chain)
            live_vix = reader.last_vix if reader.last_vix > 0 else (chain.atm_iv() or 0.14)
            if self._recorder is not None:
                recorded_rows += self._recorder.record(chain, vix=live_vix)

            if self.ledger.is_kill_switch_active():
                if self.engine.open_structures:
                    self.engine.emergency_flatten_all(chain=chain, now=now)
                break

            daily = self.ledger.daily_summary(now.date())
            open_mtm = sum(s.mark_to_market(chain) for s in self.engine.open_structures)
            if self.engine.open_structures and (
                daily["net_pnl_inr"] + open_mtm <= -self.cfg.effective_max_daily_loss()
            ):
                self.engine.emergency_flatten_all(
                    chain=chain, reason="DAILY_LOSS_CIRCUIT_BREAKER", now=now
                )
                break

            atm_strike = chain.nearest_strike(chain.spot_price)
            atm_q = next((q for (k, _), q in chain.quotes.items() if k == atm_strike), None)
            vol = float(atm_q.volume) if atm_q and atm_q.volume > 0 else 1.0
            bar = self._candle_agg.update(chain.spot_price, vol, now, vix=live_vix)

            intents = self.strategy.evaluate(bar, chain, self.engine.open_structures)
            for intent in intents:
                rep = self.engine.execute_intent(intent, chain=chain, now=now)
                if rep.success and rep.opened_structure is not None:
                    self.strategy.on_entry_filled(rep.opened_structure)
                    self._persist_strategy_state()

            cycles += 1
            if max_cycles is None or cycles < max_cycles:
                time.sleep(max(1, self.cfg.execution.poll_interval_seconds))

        return {
            "mode": "PAPER_LIVE_QUOTES",
            "strategy": self.strategy.name,
            "warmup_daily_bars": warmup_bars,
            "cycles": cycles,
            "recorded_quote_rows": recorded_rows,
            "open_structures": len(self.engine.open_structures),
        }

    def run_live_loop(self, max_cycles: int | None = None) -> dict[str, Any]:
        """Run continuous live loop on a whitelisted static-IP host during IST market hours.

        Includes:
        - Automatic 60-day historical OHLCV + India VIX + T-1 NSE Participant OI warmup on startup.
        - Optional KiteTicker WebSocket streaming with seamless REST fallback.
        - Multi-expiry option chain fetching (near + next weekly + open structures' expiries).
        - Calendar-aware SEBI CAS 2.0 F&O close monitoring (15:45 IST from Dec 7, 2026).
        - True live `NSE:INDIA VIX` & real intraday OHLCV candle aggregation.
        - Live multi-expiry quote recording + persistent SQLite strategy state.
        """
        if not isinstance(self.broker, KiteLiveBroker):
            raise RuntimeError("run_live_loop requires LIVE mode with KiteLiveBroker.")

        signal.signal(signal.SIGINT, self.request_stop)
        signal.signal(signal.SIGTERM, self.request_stop)

        self.broker.refresh_instruments()
        warmup_bars = self.warmup_strategy(days=60)
        self.strategy.reset_session()
        self._candle_agg.reset()

        ticker: KiteTickerStream | None = None
        if self.cfg.execution.enable_websocket:
            ticker = KiteTickerStream(
                api_key=self.cfg.kite.api_key,
                access_token=self.cfg.kite.access_token,
            )
            ticker.start()

        from autotrader.data.instruments import exchange_fno_close_time

        configured_close = parse_hhmm(self.cfg.market.market_close)
        cycles = 0
        recorded_rows = 0

        try:
            while not self._stop_requested:
                if max_cycles is not None and cycles >= max_cycles:
                    break
                now = datetime.now(IST)
                effective_close = max(configured_close, exchange_fno_close_time(now.date()))
                if now.time().replace(second=0, microsecond=0) > effective_close:
                    break

                req_exps = {
                    leg.contract.expiry for s in self.engine.open_structures for leg in s.legs
                }
                chain = self.broker.get_option_chain(required_expiries=req_exps, num_expiries=2)
                live_vix = (
                    self.broker.last_vix
                    if self.broker.last_vix > 0
                    else (chain.atm_iv() or 0.14)
                )
                if self._recorder is not None:
                    recorded_rows += self._recorder.record(chain, vix=live_vix)

                if ticker is not None:
                    tokens = [
                        q.contract.instrument_token
                        for q in chain.quotes.values()
                        if q.contract.instrument_token > 0
                    ]
                    if tokens:
                        ticker.subscribe(tokens)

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

                atm_strike = chain.nearest_strike(chain.spot_price)
                atm_q = next(
                    (q for (k, _), q in chain.quotes.items() if k == atm_strike),
                    None,
                )
                vol = float(atm_q.volume) if atm_q and atm_q.volume > 0 else 1.0
                bar = self._candle_agg.update(chain.spot_price, vol, now, vix=live_vix)

                intents = self.strategy.evaluate(bar, chain, self.engine.open_structures)
                for intent in intents:
                    rep = self.engine.execute_intent(intent, chain=chain, now=now)
                    if rep.success and rep.opened_structure is not None:
                        self.strategy.on_entry_filled(rep.opened_structure)
                        self._persist_strategy_state()

                cycles += 1
                time.sleep(max(1, self.cfg.execution.poll_interval_seconds))
        finally:
            if ticker is not None:
                ticker.stop()

        return {
            "mode": "LIVE",
            "strategy": self.strategy.name,
            "warmup_daily_bars": warmup_bars,
            "cycles": cycles,
            "recorded_quote_rows": recorded_rows,
            "kill_switch": self.ledger.is_kill_switch_active(),
            "open_structures": len(self.engine.open_structures),
        }

    def close(self) -> None:
        self.ledger.close()
