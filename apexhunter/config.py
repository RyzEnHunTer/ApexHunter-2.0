"""Frozen production configuration for ApexHunter 2.0.

Combines:
- DC Pure V2 (v2.0): XAUUSD, NAS100, US30 on M5 + 1H with +0.4R BE profit-lock
- LK Forex Weekly-Trend (m5m15_wcrt_mc3): 6 major FX pairs on M5 + M15 with Synthetic DXY
- Shared Prop-Firm Risk Guardian (1.0% dynamic risk, 4.0% Daily CB, 8.5% Floor CB)
"""

from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple


@dataclass(frozen=True)
class DCPureV2Config:
    symbols: Tuple[str, ...] = ("XAUUSD", "NAS100", "US30")
    xau_utc_hours: Tuple[int, ...] = (7, 11, 14, 15, 16, 17, 18)
    index_utc_hours: Tuple[int, ...] = (14, 15, 16, 17, 18)
    skip_nfp_friday: bool = True
    ema_fast_period: int = 9
    ema_slow_period: int = 20
    adx_period: int = 14
    atr_period: int = 14
    adx_min: float = 20.0
    adx_max: float = 40.0
    min_1h_flip_age: int = 6
    min_stretch_ratio: float = 0.20
    max_stretch_ratio: float = 2.00
    min_pullback_bars: int = 3
    atr_sl_mult: float = 0.9
    tp1_rr: float = 1.2
    be_lock_rr: float = 0.4
    tp2_rr: float = 2.5
    eod_flatten_utc_hour: int = 20
    eod_flatten_utc_minute: int = 54
    magic_number: int = 202601


@dataclass(frozen=True)
class LKForexPairSpec:
    pip_size: float
    spread_pips: float
    min_risk_pips: float
    max_risk_pips: float
    target_sessions: Tuple[str, ...]


@dataclass(frozen=True)
class LKForexConfig:
    symbols: Tuple[str, ...] = ("EURUSD", "GBPUSD", "AUDUSD", "USDJPY", "USDCAD", "AUDJPY")
    swing_len: int = 3
    london_start_est: int = 2
    london_end_est: int = 6
    ny_start_est: int = 7
    ny_end_est: int = 12
    fvg_window_sec: int = 7200
    adr_mult: float = 1.30
    adr_base_cap_fx: float = 0.40
    adr_base_cap_jpy: float = 0.45
    tiers: Tuple[Tuple[float, float], ...] = ((2.5, 0.30), (4.5, 0.30), (7.5, 0.40))
    be_lock_r: float = 0.50
    max_open_trades: int = 3
    max_daily_trades_per_symbol: int = 2
    dxy_agree_risk_mult: float = 1.0
    dxy_oppose_risk_mult: float = 0.5
    use_dxy_sizing: bool = False  # False = uniform 1.0% dynamic risk (verified combined 0/9 breach)
    magic_number: int = 202602
    pair_specs: Dict[str, LKForexPairSpec] = field(default_factory=lambda: {
        "EURUSD": LKForexPairSpec(0.0001, 0.8, 8.0, 35.0, ("London", "NY")),
        "GBPUSD": LKForexPairSpec(0.0001, 1.2, 10.0, 40.0, ("London", "NY")),
        "AUDUSD": LKForexPairSpec(0.0001, 1.0, 8.0, 30.0, ("NY",)),
        "USDJPY": LKForexPairSpec(0.01, 1.2, 10.0, 45.0, ("NY",)),
        "USDCAD": LKForexPairSpec(0.0001, 1.5, 10.0, 35.0, ("NY",)),
        "AUDJPY": LKForexPairSpec(0.01, 2.2, 10.0, 45.0, ("NY",)),
    })


@dataclass(frozen=True)
class RiskConfig:
    baseline_capital: float = 5000.0
    normal_risk_pct: float = 0.010
    recovery_risk_pct: float = 0.002
    daily_cb_pct: float = 0.040
    max_floor_cb_pct: float = 0.085
    hard_floor_pct: float = 0.100
    max_consecutive_daily_losses: int = 2


@dataclass(frozen=True)
class NewsConfig:
    pre_minutes: int = 15
    post_minutes: int = 15
    close_lead_minutes: int = 10
    close_before_news: bool = False  # Entry embargo only preserves multi-day LK runners (+95R)
    cache_expiry_hours: float = 4.0
    enabled: bool = True


@dataclass(frozen=True)
class SpreadConfig:
    window_size: int = 60
    median_mult: float = 2.5
    atr_spread_mult: float = 0.25
    max_spread_sl_ratio: float = 0.30
    enabled: bool = True


@dataclass(frozen=True)
class RegimeConfig:
    enabled: bool = True
    prime_risk_mult: float = 1.25
    defensive_risk_mult: float = 0.50
    prime_ci_max: float = 46.0
    prime_er_min: float = 0.35
    prime_vr_min: float = 0.90
    daily_dd_throttle_pct: float = 0.020
    daily_consec_loss_halt: int = 3


@dataclass(frozen=True)
class ApexHunterConfig:
    dc: DCPureV2Config = field(default_factory=DCPureV2Config)
    fx: LKForexConfig = field(default_factory=LKForexConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    news: NewsConfig = field(default_factory=NewsConfig)
    spread: SpreadConfig = field(default_factory=SpreadConfig)
    regime: RegimeConfig = field(default_factory=RegimeConfig)
    broker_utc_offset_hours: Optional[int] = None  # None = auto DST (GMT+2 winter / GMT+3 summer)
    poll_interval_sec: float = 2.0
