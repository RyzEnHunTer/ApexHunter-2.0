"""Shared Prop-Firm Risk Guardian for ApexHunter 2.0.

Enforces:
- 4.0% Daily Circuit Breaker anchored at 00:00 server time using max(balance, equity).
- 8.5% Floor Circuit Breaker with 0.20% Recovery Mode inside [8.5%, 10.0%).
- 10.0% Hard Floor liquidation guard.
- Max 2 consecutive daily losses per symbol.
- Dynamic 1.0% risk sizing and universal broker lot-size calculation.
"""

from datetime import date, datetime, timedelta, timezone
from typing import Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from apexhunter.config import RiskConfig

NY_TZ = ZoneInfo("America/New_York")


class RiskGuardian:
    """Account-wide prop-firm drawdown guardian and lot sizer."""

    def __init__(self, config: Optional[RiskConfig] = None):
        self.cfg = config or RiskConfig()
        self.baseline_capital = self.cfg.baseline_capital
        self.daily_cb_pct = self.cfg.daily_cb_pct
        self.max_floor_cb_pct = self.cfg.max_floor_cb_pct
        self.hard_floor_pct = self.cfg.hard_floor_pct
        self.normal_risk_pct = self.cfg.normal_risk_pct
        self.recovery_risk_pct = self.cfg.recovery_risk_pct
        self.max_consecutive_daily_losses = self.cfg.max_consecutive_daily_losses

        self.current_utc_date: Optional[date] = None
        self.day_start_balance: float = self.baseline_capital
        self.day_start_equity: float = self.baseline_capital
        self.day_start_anchor: float = self.baseline_capital
        self.daily_drawdown_floor: float = self.baseline_capital * (1.0 - self.daily_cb_pct)
        self.daily_halt_active: bool = False
        self.hard_floor_breached: bool = False
        self.high_water_mark: float = self.baseline_capital
        self.account_consec_daily_losses: int = 0
        self.symbol_consecutive_losses: Dict[str, int] = {}
        self.symbol_daily_halted: Dict[str, bool] = {}

    @staticmethod
    def get_the5ers_server_date(current_time_utc: datetime) -> date:
        """Return MT5 Server date (GMT+2 winter / GMT+3 summer via NY+7h DST sync)."""
        if current_time_utc.tzinfo is None:
            utc_dt = current_time_utc.replace(tzinfo=timezone.utc)
        else:
            utc_dt = current_time_utc.astimezone(timezone.utc)
        server_dt = utc_dt.astimezone(NY_TZ) + timedelta(hours=7)
        return server_dt.date()

    def reset_daily_if_new_day(
        self,
        current_time_utc: datetime,
        current_balance: float,
        current_equity: Optional[float] = None,
    ) -> bool:
        """Reset daily anchor at 00:00 The5ers MT5 Server Time (GMT+2 winter / GMT+3 summer)."""
        now_date = self.get_the5ers_server_date(current_time_utc)
        if self.current_utc_date is None or now_date > self.current_utc_date:
            eq = current_equity if current_equity is not None else current_balance
            self.current_utc_date = now_date
            self.day_start_balance = current_balance
            self.day_start_equity = eq
            self.day_start_anchor = max(current_balance, eq)
            self.daily_drawdown_floor = self.day_start_anchor - (self.baseline_capital * self.daily_cb_pct)
            self.daily_halt_active = False
            self.account_consec_daily_losses = 0
            self.high_water_mark = max(self.high_water_mark, current_balance, eq)
            self.symbol_consecutive_losses.clear()
            self.symbol_daily_halted.clear()
            return True
        return False

    def record_trade_result(self, symbol: str, is_loss: bool) -> None:
        if is_loss:
            self.account_consec_daily_losses += 1
            cnt = self.symbol_consecutive_losses.get(symbol, 0) + 1
            self.symbol_consecutive_losses[symbol] = cnt
            if cnt >= self.max_consecutive_daily_losses:
                self.symbol_daily_halted[symbol] = True
        else:
            self.account_consec_daily_losses = 0
            self.symbol_consecutive_losses[symbol] = 0

    def is_trading_allowed(self, current_balance: float, current_equity: float) -> Tuple[bool, str]:
        floor_drop = max(0.0, self.baseline_capital - current_equity)
        if floor_drop >= (self.baseline_capital * self.hard_floor_pct):
            self.hard_floor_breached = True
            return False, f"Hard Floor Breached: ${floor_drop:.2f}"

        daily_loss = max(0.0, self.day_start_anchor - min(current_balance, current_equity))
        daily_limit = self.baseline_capital * self.daily_cb_pct
        if (
            current_equity <= self.daily_drawdown_floor
            or current_balance <= self.daily_drawdown_floor
            or daily_loss >= daily_limit
            or self.daily_halt_active
        ):
            self.daily_halt_active = True
            return False, f"Daily CB Triggered: Loss ${daily_loss:.2f} >= ${daily_limit:.2f}"

        return True, "Trading Allowed"

    def is_symbol_trading_allowed(
        self, symbol: str, current_balance: float, current_equity: float
    ) -> Tuple[bool, str]:
        allowed, reason = self.is_trading_allowed(current_balance, current_equity)
        if not allowed:
            return False, reason
        if self.symbol_daily_halted.get(symbol, False):
            losses = self.symbol_consecutive_losses.get(symbol, 0)
            return False, f"Symbol {symbol} halted after {losses} consecutive losses"
        return True, "Allowed"

    def calculate_fitted_risk_usd(
        self,
        current_balance: float,
        current_equity: float,
        regime_mult: float = 1.0,
    ) -> float:
        allowed, _ = self.is_trading_allowed(current_balance, current_equity)
        if not allowed:
            return 0.0

        rem_daily = max(0.0, min(current_balance, current_equity) - self.daily_drawdown_floor)
        if rem_daily < 2.0:
            self.daily_halt_active = True
            return 0.0

        floor_drop = max(0.0, self.baseline_capital - current_equity)
        floor_cb_limit = self.baseline_capital * self.max_floor_cb_pct
        hard_floor_limit = self.baseline_capital * self.hard_floor_pct

        if floor_drop < floor_cb_limit:
            rem_to_cb = floor_cb_limit - floor_drop
            normal_risk = current_balance * self.normal_risk_pct * max(0.0, float(regime_mult))
            if rem_to_cb >= 20.0:
                target_risk = min(normal_risk, rem_to_cb)
            else:
                target_risk = min(current_balance * self.recovery_risk_pct, rem_to_cb)
            return max(0.0, min(target_risk, rem_daily))

        recovery_risk = current_balance * self.recovery_risk_pct
        rem_to_hard = max(0.0, hard_floor_limit - floor_drop)
        return max(0.0, min(recovery_risk, rem_to_hard, rem_daily))

    @staticmethod
    def calculate_lot_size(
        entry_price: float,
        sl_price: float,
        tick_size: float,
        tick_value: float,
        volume_min: float = 0.01,
        volume_step: float = 0.01,
        volume_max: float = 100.0,
        risk_usd: float = 50.0,
    ) -> float:
        sl_dist = abs(entry_price - sl_price)
        if sl_dist <= 0 or tick_size <= 0 or tick_value <= 0:
            return volume_min
        risk_per_lot = (sl_dist / tick_size) * tick_value
        if risk_per_lot <= 0:
            return volume_min
        raw_lots = risk_usd / risk_per_lot
        clamped = round(raw_lots / volume_step) * volume_step
        return max(volume_min, min(clamped, volume_max))

    def to_dict(self) -> Dict[str, object]:
        """Serialize daily risk state for atomic persistence across restarts."""
        return {
            "current_utc_date": self.current_utc_date.isoformat() if self.current_utc_date else None,
            "day_start_balance": self.day_start_balance,
            "day_start_equity": self.day_start_equity,
            "day_start_anchor": self.day_start_anchor,
            "daily_drawdown_floor": self.daily_drawdown_floor,
            "daily_halt_active": self.daily_halt_active,
            "hard_floor_breached": self.hard_floor_breached,
            "high_water_mark": self.high_water_mark,
            "account_consec_daily_losses": self.account_consec_daily_losses,
            "symbol_consecutive_losses": dict(self.symbol_consecutive_losses),
            "symbol_daily_halted": dict(self.symbol_daily_halted),
        }

    def load_from_dict(self, data: Optional[Dict[str, object]]) -> None:
        """Restore daily risk state if matching or previously persisted."""
        if not data or not isinstance(data, dict):
            return
        d_str = data.get("current_utc_date")
        if isinstance(d_str, str):
            try:
                self.current_utc_date = date.fromisoformat(d_str)
            except ValueError:
                self.current_utc_date = None
        self.day_start_balance = float(data.get("day_start_balance", self.day_start_balance))
        self.day_start_equity = float(data.get("day_start_equity", self.day_start_equity))
        self.day_start_anchor = float(data.get("day_start_anchor", self.day_start_anchor))
        self.daily_drawdown_floor = float(data.get("daily_drawdown_floor", self.daily_drawdown_floor))
        self.daily_halt_active = bool(data.get("daily_halt_active", False))
        self.hard_floor_breached = bool(data.get("hard_floor_breached", False))
        self.high_water_mark = float(data.get("high_water_mark", self.high_water_mark))
        self.account_consec_daily_losses = int(data.get("account_consec_daily_losses", 0))
        losses = data.get("symbol_consecutive_losses")
        if isinstance(losses, dict):
            self.symbol_consecutive_losses = {str(k): int(v) for k, v in losses.items()}
        halted = data.get("symbol_daily_halted")
        if isinstance(halted, dict):
            self.symbol_daily_halted = {str(k): bool(v) for k, v in halted.items()}
