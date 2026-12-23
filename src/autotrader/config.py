"""Configuration loader with strict LIVE-mode safety interlocks."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from autotrader.models import TradingMode

LIVE_CONFIRM_PHRASE = "I_UNDERSTAND_LIVE_OPTIONS_RISK"


@dataclass
class GeneralConfig:
    mode: TradingMode = TradingMode.PAPER
    db_path: Path = Path("data/autotrader.db")
    audit_log_path: Path = Path("logs/audit.jsonl")
    instruments_cache_path: Path = Path("data/instruments_cache.csv")
    participant_oi_csv_path: Path = Path("data/nse_participant_oi_2024_2026.csv")
    timezone: str = "Asia/Kolkata"


@dataclass
class MarketConfig:
    underlying: str = "NIFTY"
    exchange: str = "NFO"
    lot_size: int = 65
    strike_step: int = 50
    market_open: str = "09:15"
    entry_start: str = "09:25"
    entry_cutoff: str = "14:15"
    square_off_time: str = "15:15"
    market_close: str = "15:45"


@dataclass
class CapitalConfig:
    initial_capital: float = 200_000.0
    max_risk_per_trade_pct: float = 18.0
    max_stop_loss_per_trade_pct: float = 4.0
    max_tail_wing_loss_pct: float = 18.0
    max_daily_loss_pct: float = 2.5


@dataclass
class RiskConfig:
    max_daily_loss_inr: float = 5_000.0
    max_risk_per_trade_inr: float = 36_000.0
    max_stop_loss_per_trade_inr: float = 8_000.0
    max_tail_wing_loss_inr: float = 36_000.0
    max_order_value_inr: float = 150_000.0
    max_lots_per_trade: int = 3
    max_open_positions: int = 2
    max_trades_per_day: int = 4
    require_defined_risk: bool = True
    max_bid_ask_spread_pct: float = 3.5
    max_orders_per_second: int = 5
    max_orders_per_minute: int = 120
    limit_price_buffer_pct: float = 0.75
    market_protection_pct: int = -1
    enable_event_blackout: bool = True
    event_blackout_buffer_days: int = 1
    blackout_dates: list[str] = field(default_factory=list)


@dataclass
class StrategyConfig:
    name: str = "multi_sleeve_portfolio"
    lots: int = 1
    product: str = "NRML"
    params: dict[str, dict[str, Any]] = field(default_factory=dict)

    def params_for(self, strategy_name: str | None = None) -> dict[str, Any]:
        target = strategy_name or self.name
        return dict(self.params.get(target, {}))


@dataclass
class ExecutionConfig:
    poll_interval_seconds: int = 5
    leg_fill_timeout_seconds: int = 10
    max_limit_retries: int = 2
    paper_slippage_bps: float = 15.0
    place_broker_disaster_sl: bool = True
    disaster_sl_multiple: float = 2.5
    enable_basket_margin_check: bool = True
    enable_websocket: bool = True
    record_live_quotes: bool = True
    recorder_dir: str = "data/recorded"


@dataclass
class KiteCredentials:
    api_key: str = ""
    api_secret: str = ""
    access_token: str = ""
    expected_static_ip: str = ""
    alert_webhook_url: str = ""


@dataclass
class AppConfig:
    repo_root: Path
    general: GeneralConfig = field(default_factory=GeneralConfig)
    market: MarketConfig = field(default_factory=MarketConfig)
    capital: CapitalConfig = field(default_factory=CapitalConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    kite: KiteCredentials = field(default_factory=KiteCredentials)
    live_confirm: str = ""

    def effective_max_daily_loss(self) -> float:
        pct_cap = self.capital.initial_capital * (self.capital.max_daily_loss_pct / 100.0)
        return min(pct_cap, self.risk.max_daily_loss_inr)

    def effective_max_risk_per_trade(self) -> float:
        """Structural tail-wing cap per position (backward-compatible alias for tail-wing cap)."""
        return self.effective_max_tail_wing_loss()

    def effective_max_tail_wing_loss(self) -> float:
        pct_cap = self.capital.initial_capital * (self.capital.max_tail_wing_loss_pct / 100.0)
        return min(pct_cap, self.risk.max_tail_wing_loss_inr)

    def effective_max_stop_loss_per_trade(self) -> float:
        pct_cap = self.capital.initial_capital * (self.capital.max_stop_loss_per_trade_pct / 100.0)
        return min(pct_cap, self.risk.max_stop_loss_per_trade_inr)

    def validate_live_interlocks(self) -> list[str]:
        """Return a list of blocking errors if LIVE trading is not safely configured."""
        errors: list[str] = []
        if self.general.mode != TradingMode.LIVE:
            return errors
        if self.live_confirm != LIVE_CONFIRM_PHRASE:
            errors.append(
                f"AUTOTRADER_LIVE_CONFIRM must equal '{LIVE_CONFIRM_PHRASE}' for LIVE mode."
            )
        if not self.kite.api_key:
            errors.append("KITE_API_KEY is missing.")
        if not self.kite.access_token:
            errors.append(
                "KITE_ACCESS_TOKEN is missing (tokens expire daily ~06:00 IST; run auth-exchange)."
            )
        if not self.kite.expected_static_ip:
            errors.append(
                "AUTOTRADER_EXPECTED_STATIC_IP is missing (SEBI April 2026 static IP requirement)."
            )
        if self.risk.max_orders_per_second >= 10:
            errors.append(
                "max_orders_per_second must be < 10 to stay under SEBI unregistered retail algo cap."
            )
        if self.risk.market_protection_pct == 0:
            errors.append(
                "market_protection_pct cannot be 0 (rejected by Zerodha/SEBI since April 1, 2026)."
            )
        return errors


def _load_dotenv(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        values[key] = val
    return values


def _resolve_path(repo_root: Path, raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (repo_root / p)


def find_repo_root(start: Path | None = None) -> Path:
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / "pyproject.toml").exists() or (candidate / "config" / "default.toml").exists():
            return candidate
    return cur


def load_config(
    config_path: str | Path | None = None,
    env_path: str | Path | None = None,
    mode_override: str | None = None,
) -> AppConfig:
    repo_root = find_repo_root()
    cfg_file = Path(config_path) if config_path else (repo_root / "config" / "default.toml")
    data: dict[str, Any] = {}
    if cfg_file.exists():
        with cfg_file.open("rb") as fh:
            data = tomllib.load(fh)

    dotenv = _load_dotenv(Path(env_path) if env_path else (repo_root / ".env"))

    def get_env(name: str, default: str = "") -> str:
        return os.environ.get(name, dotenv.get(name, default))

    gen_raw = data.get("general", {})
    raw_mode = (mode_override or get_env("AUTOTRADER_MODE") or gen_raw.get("mode", "PAPER")).upper()
    mode = TradingMode(raw_mode)

    general = GeneralConfig(
        mode=mode,
        db_path=_resolve_path(repo_root, gen_raw.get("db_path", "data/autotrader.db")),
        audit_log_path=_resolve_path(repo_root, gen_raw.get("audit_log_path", "logs/audit.jsonl")),
        instruments_cache_path=_resolve_path(
            repo_root, gen_raw.get("instruments_cache_path", "data/instruments_cache.csv")
        ),
        participant_oi_csv_path=_resolve_path(
            repo_root, gen_raw.get("participant_oi_csv_path", "data/nse_participant_oi_2024_2026.csv")
        ),
        timezone=gen_raw.get("timezone", "Asia/Kolkata"),
    )

    mkt_raw = data.get("market", {})
    market = MarketConfig(
        underlying=mkt_raw.get("underlying", "NIFTY"),
        exchange=mkt_raw.get("exchange", "NFO"),
        lot_size=int(mkt_raw.get("lot_size", 65)),
        strike_step=int(mkt_raw.get("strike_step", 50)),
        market_open=mkt_raw.get("market_open", "09:15"),
        entry_start=mkt_raw.get("entry_start", "09:25"),
        entry_cutoff=mkt_raw.get("entry_cutoff", "14:15"),
        square_off_time=mkt_raw.get("square_off_time", "15:15"),
        market_close=mkt_raw.get("market_close", "15:45"),
    )

    cap_raw = data.get("capital", {})
    legacy_risk_pct = float(cap_raw.get("max_risk_per_trade_pct", 18.0))
    capital = CapitalConfig(
        initial_capital=float(cap_raw.get("initial_capital", 200_000.0)),
        max_risk_per_trade_pct=legacy_risk_pct,
        max_stop_loss_per_trade_pct=float(cap_raw.get("max_stop_loss_per_trade_pct", 4.0)),
        max_tail_wing_loss_pct=float(cap_raw.get("max_tail_wing_loss_pct", legacy_risk_pct)),
        max_daily_loss_pct=float(cap_raw.get("max_daily_loss_pct", 2.5)),
    )

    risk_raw = data.get("risk", {})
    legacy_risk_inr = float(risk_raw.get("max_risk_per_trade_inr", 36_000.0))
    risk = RiskConfig(
        max_daily_loss_inr=float(risk_raw.get("max_daily_loss_inr", 5_000.0)),
        max_risk_per_trade_inr=legacy_risk_inr,
        max_stop_loss_per_trade_inr=float(risk_raw.get("max_stop_loss_per_trade_inr", 8_000.0)),
        max_tail_wing_loss_inr=float(risk_raw.get("max_tail_wing_loss_inr", legacy_risk_inr)),
        max_order_value_inr=float(risk_raw.get("max_order_value_inr", 150_000.0)),
        max_lots_per_trade=int(risk_raw.get("max_lots_per_trade", 3)),
        max_open_positions=int(risk_raw.get("max_open_positions", 2)),
        max_trades_per_day=int(risk_raw.get("max_trades_per_day", 4)),
        require_defined_risk=bool(risk_raw.get("require_defined_risk", True)),
        max_bid_ask_spread_pct=float(risk_raw.get("max_bid_ask_spread_pct", 3.5)),
        max_orders_per_second=int(risk_raw.get("max_orders_per_second", 5)),
        max_orders_per_minute=int(risk_raw.get("max_orders_per_minute", 120)),
        limit_price_buffer_pct=float(risk_raw.get("limit_price_buffer_pct", 0.75)),
        market_protection_pct=int(risk_raw.get("market_protection_pct", -1)),
        enable_event_blackout=bool(risk_raw.get("enable_event_blackout", True)),
        event_blackout_buffer_days=int(risk_raw.get("event_blackout_buffer_days", 1)),
        blackout_dates=[str(x) for x in risk_raw.get("blackout_dates", [])],
    )

    strat_raw = data.get("strategy", {})
    strat_params = {
        k: v for k, v in strat_raw.items() if isinstance(v, dict)
    }
    strategy = StrategyConfig(
        name=strat_raw.get("name", "multi_sleeve_portfolio"),
        lots=int(strat_raw.get("lots", 1)),
        product=strat_raw.get("product", "NRML"),
        params=strat_params,
    )

    exec_raw = data.get("execution", {})
    execution = ExecutionConfig(
        poll_interval_seconds=int(exec_raw.get("poll_interval_seconds", 5)),
        leg_fill_timeout_seconds=int(exec_raw.get("leg_fill_timeout_seconds", 10)),
        max_limit_retries=int(exec_raw.get("max_limit_retries", 2)),
        paper_slippage_bps=float(exec_raw.get("paper_slippage_bps", 15.0)),
        place_broker_disaster_sl=bool(exec_raw.get("place_broker_disaster_sl", True)),
        disaster_sl_multiple=float(exec_raw.get("disaster_sl_multiple", 2.5)),
        enable_basket_margin_check=bool(exec_raw.get("enable_basket_margin_check", True)),
        enable_websocket=bool(exec_raw.get("enable_websocket", True)),
        record_live_quotes=bool(exec_raw.get("record_live_quotes", True)),
        recorder_dir=str(exec_raw.get("recorder_dir", "data/recorded")),
    )

    kite = KiteCredentials(
        api_key=get_env("KITE_API_KEY"),
        api_secret=get_env("KITE_API_SECRET"),
        access_token=get_env("KITE_ACCESS_TOKEN"),
        expected_static_ip=get_env("AUTOTRADER_EXPECTED_STATIC_IP"),
        alert_webhook_url=get_env("AUTOTRADER_ALERT_WEBHOOK_URL"),
    )

    return AppConfig(
        repo_root=repo_root,
        general=general,
        market=market,
        capital=capital,
        risk=risk,
        strategy=strategy,
        execution=execution,
        kite=kite,
        live_confirm=get_env("AUTOTRADER_LIVE_CONFIRM"),
    )
