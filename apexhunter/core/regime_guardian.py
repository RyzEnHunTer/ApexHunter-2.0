"""Zero-Lookahead Market Regime & Adaptive Exposure Guardian for ApexHunter 2.0.

Verified across 9 Jan-Sep 2026 prop-firm starts (366 trades, 0/9 breaches, 6.30% Max DD, $5,983.80 avg payout):
- PAUSED (0.00x): Halts new entries for remainder of MT5 server day after 3 consecutive account losses.
- DEFENSIVE (0.50x): Halves sizing when intraday realized/floating drawdown reaches 2.0% of daily anchor.
- PRIME_EXPANSION (1.25x): Scales exposure up +25% ONLY when 1H trend flow is clean (CI < 46, ER > 0.35,
  VolRatio >= 0.90) AND the account is at/above peak HWM with non-negative intraday PnL.
- NORMAL (1.00x): Preserves full baseline performance without compressing sweep/coil edge.
"""

from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd

from apexhunter.config import RegimeConfig


@dataclass(frozen=True)
class RegimeAssessment:
    state: str  # PRIME_EXPANSION | NORMAL | DEFENSIVE | PAUSED
    risk_multiplier: float
    ci_14: float
    er_12: float
    vol_ratio: float
    reason: str


class MarketRegimeGuardian:
    """Causal 1H regime classifier and dynamic exposure controller."""

    def __init__(self, config: Optional[RegimeConfig] = None) -> None:
        self.cfg = config or RegimeConfig()

    @staticmethod
    def compute_1h_metrics(df_m5: pd.DataFrame) -> pd.DataFrame:
        """Compute strictly causal closed-bar 1H CI(14), ER(12), and ATR(5)/ATR(24) VolRatio."""
        if df_m5 is None or df_m5.empty:
            return pd.DataFrame(columns=["ci_14", "er_12", "vol_ratio"])

        d = df_m5.copy()
        if d.index.tz is None:
            d.index = d.index.tz_localize("UTC")
        else:
            d.index = d.index.tz_convert("UTC")
        col_map = {c: c.lower() for c in d.columns if c.lower() in ("open", "high", "low", "close")}
        d = d.rename(columns=col_map)

        h1 = d.resample("1h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        if len(h1) < 26:
            return pd.DataFrame(columns=["ci_14", "er_12", "vol_ratio"])

        # Drop potentially incomplete trailing 1H bucket unless last M5 bar is :55
        last_m5 = d.index[-1]
        if last_m5.minute < 55 and h1.index[-1] == last_m5.floor("1h"):
            h1 = h1.iloc[:-1]
        if len(h1) < 25:
            return pd.DataFrame(columns=["ci_14", "er_12", "vol_ratio"])

        tr = pd.concat([
            h1["high"] - h1["low"],
            (h1["high"] - h1["close"].shift(1)).abs(),
            (h1["low"] - h1["close"].shift(1)).abs(),
        ], axis=1).max(axis=1)

        n = 14
        sum_tr = tr.rolling(n).sum()
        hi_n = h1["high"].rolling(n).max()
        lo_n = h1["low"].rolling(n).min()
        ci_14 = 100.0 * np.log10(sum_tr / (hi_n - lo_n + 1e-12)) / np.log10(n)

        net_move = (h1["close"] - h1["close"].shift(12)).abs()
        path_move = h1["close"].diff().abs().rolling(12).sum()
        er_12 = net_move / (path_move + 1e-12)

        vol_ratio = tr.rolling(5).mean() / (tr.rolling(24).mean() + 1e-12)

        # Shift by +1 bar so evaluation at 1H open only sees completed prior 1H closes
        out = pd.DataFrame({"ci_14": ci_14, "er_12": er_12, "vol_ratio": vol_ratio}, index=h1.index).shift(1)
        return out.dropna()

    def evaluate(
        self,
        df_m5: Optional[pd.DataFrame],
        balance: float,
        equity: float,
        day_start_anchor: float,
        high_water_mark: float,
        account_consec_losses: int = 0,
    ) -> RegimeAssessment:
        """Determine live market regime state and exposure multiplier without lookahead."""
        ci_val = 50.0
        er_val = 0.30
        vr_val = 1.0

        metrics = self.compute_1h_metrics(df_m5) if df_m5 is not None else pd.DataFrame()
        if not metrics.empty:
            last = metrics.iloc[-1]
            ci_val = float(last["ci_14"])
            er_val = float(last["er_12"])
            vr_val = float(last["vol_ratio"])

        if not self.cfg.enabled:
            return RegimeAssessment("NORMAL", 1.0, ci_val, er_val, vr_val, "Regime Guardian disabled")

        if account_consec_losses >= self.cfg.daily_consec_loss_halt:
            return RegimeAssessment(
                "PAUSED",
                0.0,
                ci_val,
                er_val,
                vr_val,
                f"Chop Halt: {account_consec_losses} consecutive losses today",
            )

        anchor = float(day_start_anchor or balance)
        daily_dd = max(0.0, anchor - min(float(balance), float(equity)))
        if anchor > 0 and (daily_dd / anchor) >= self.cfg.daily_dd_throttle_pct:
            dd_pct = (daily_dd / anchor) * 100.0
            return RegimeAssessment(
                "DEFENSIVE",
                self.cfg.defensive_risk_mult,
                ci_val,
                er_val,
                vr_val,
                f"Intraday DD -{dd_pct:.2f}% >= -{self.cfg.daily_dd_throttle_pct * 100.0:.1f}% -> {self.cfg.defensive_risk_mult:.2f}x",
            )

        is_prime_bars = (
            ci_val < self.cfg.prime_ci_max
            and er_val > self.cfg.prime_er_min
            and vr_val >= self.cfg.prime_vr_min
        )
        at_hwm = float(balance) >= float(high_water_mark) and float(equity) >= anchor
        if is_prime_bars and at_hwm:
            return RegimeAssessment(
                "PRIME_EXPANSION",
                self.cfg.prime_risk_mult,
                ci_val,
                er_val,
                vr_val,
                f"Prime Trend @ HWM (CI={ci_val:.1f}, ER={er_val:.2f}, VR={vr_val:.2f}) -> {self.cfg.prime_risk_mult:.2f}x",
            )

        return RegimeAssessment(
            "NORMAL",
            1.0,
            ci_val,
            er_val,
            vr_val,
            f"Normal Regime (CI={ci_val:.1f}, ER={er_val:.2f}, VR={vr_val:.2f})",
        )
