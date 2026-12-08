"""DC Pure V2 (v2.0) Strategy Engine for Gold (XAUUSD) and Indices (NAS100, US30).

Zero-lookahead closed-bar implementation:
- 1H indicators shifted by 1 bar before backward-merging onto 5M bars.
- 1H Flip Age >= 6h, ADX in [20, 40], Stretch Ratio in [0.20, 2.00], Pull >= 3 bars.
- XAUUSD hours: (7, 11, 14, 15, 16, 17, 18) UTC; NAS100 & US30: (14, 15, 16, 17, 18) UTC.
- NFP first-Friday skip.
- SL = 0.9 * 1H ATR, TP1 = 1.2R (moves runner SL to +0.4R + spread), TP2 = 2.5R.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import numpy as np
import pandas as pd

from apexhunter.config import DCPureV2Config


@dataclass(frozen=True)
class DCPureSignal:
    symbol: str
    direction: int  # 1 = BUY, -1 = SELL
    bar_time: datetime
    close_price: float
    sl_distance: float
    tp1_distance: float
    be_lock_distance: float
    tp2_distance: float
    adx_1h: float
    stretch_ratio: float
    bars_since_1h_flip: int
    reason: str


class DCPureV2Engine:
    """Institutional DC Pure V2 (v2.0) signal engine."""

    def __init__(self, config: Optional[DCPureV2Config] = None):
        self.cfg = config or DCPureV2Config()

    @staticmethod
    def canonical_symbol(symbol: str) -> str:
        s = symbol.upper()
        if "XAU" in s or "GOLD" in s:
            return "XAUUSD"
        if "NAS" in s or "USTEC" in s or "US100" in s or "NDX" in s or "TECH100" in s:
            return "NAS100"
        if "US30" in s or "DJ30" in s or "DOW" in s or "WS30" in s:
            return "US30"
        return s

    def is_session_allowed(self, symbol: str, dt_utc: datetime) -> bool:
        """Symbol-native UTC session window & NFP first-Friday filter."""
        if self.cfg.skip_nfp_friday and dt_utc.weekday() == 4 and dt_utc.day <= 7:
            return False
        canonical = self.canonical_symbol(symbol)
        if canonical == "XAUUSD":
            return dt_utc.hour in self.cfg.xau_utc_hours
        return dt_utc.hour in self.cfg.index_utc_hours

    @staticmethod
    def _ema(series: pd.Series, period: int) -> pd.Series:
        return series.ewm(span=period, adjust=False).mean()

    @staticmethod
    def _atr(df: pd.DataFrame, period: int) -> pd.Series:
        high_low = df["high"] - df["low"]
        high_close = (df["high"] - df["close"].shift(1)).abs()
        low_close = (df["low"] - df["close"].shift(1)).abs()
        tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
        return tr.ewm(alpha=1.0 / period, adjust=False).mean()

    @staticmethod
    def _adx(df: pd.DataFrame, period: int) -> pd.Series:
        up_move = df["high"].diff()
        down_move = -df["low"].diff()
        plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

        high_low = df["high"] - df["low"]
        high_close = (df["high"] - df["close"].shift(1)).abs()
        low_close = (df["low"] - df["close"].shift(1)).abs()
        tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1.0 / period, adjust=False).mean()

        plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / (atr + 1e-12)
        minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / (atr + 1e-12)
        dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di + 1e-12)
        return dx.ewm(alpha=1.0 / period, adjust=False).mean()

    @staticmethod
    def _session_vwap(df_5m: pd.DataFrame) -> pd.Series:
        tp = (df_5m["high"] + df_5m["low"] + df_5m["close"]) / 3.0
        vol = df_5m["tick_volume"].replace(0, 1.0) if "tick_volume" in df_5m.columns else pd.Series(1.0, index=df_5m.index)
        dates = pd.Series(df_5m.index.date, index=df_5m.index)
        cum_pv = (tp * vol).groupby(dates).cumsum()
        cum_v = vol.groupby(dates).cumsum()
        return cum_pv / (cum_v + 1e-12)

    def prepare_data(self, df_5m_raw: pd.DataFrame) -> pd.DataFrame:
        """Compute 5M and strictly-causal shifted 1H indicators merged onto 5M bars."""
        df_5m = df_5m_raw.copy()
        df_5m.columns = [c.lower() for c in df_5m.columns]
        if df_5m.index.tz is None:
            df_5m.index = df_5m.index.tz_localize("UTC")
        else:
            df_5m.index = df_5m.index.tz_convert("UTC")
        df_5m = df_5m.sort_index()

        df_5m["ema9_5m"] = self._ema(df_5m["close"], self.cfg.ema_fast_period)
        df_5m["ema20_5m"] = self._ema(df_5m["close"], self.cfg.ema_slow_period)
        df_5m["vwap_5m"] = self._session_vwap(df_5m)

        df_1h = df_5m.resample("1h").agg({
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
        }).dropna()

        df_1h["ema9_1h"] = self._ema(df_1h["close"], self.cfg.ema_fast_period)
        df_1h["ema20_1h"] = self._ema(df_1h["close"], self.cfg.ema_slow_period)
        df_1h["adx_1h"] = self._adx(df_1h, self.cfg.adx_period)
        df_1h["atr_1h"] = self._atr(df_1h, self.cfg.atr_period)
        df_1h["bias_1h"] = np.where(
            df_1h["ema9_1h"] > df_1h["ema20_1h"], 1,
            np.where(df_1h["ema9_1h"] < df_1h["ema20_1h"], -1, 0),
        )

        flips_1h = (df_1h["bias_1h"] != df_1h["bias_1h"].shift(1)).values
        bars_since = np.zeros(len(df_1h), dtype=int)
        cnt = 999
        for k in range(len(df_1h)):
            cnt = 0 if flips_1h[k] else cnt + 1
            bars_since[k] = cnt
        df_1h["bars_since_1h_flip"] = bars_since

        # Causal shift(1): a 5M bar at 10:05 only sees the 09:00-09:55 1H bar (closed at 10:00)
        h1_cols = ["ema9_1h", "ema20_1h", "adx_1h", "atr_1h", "bias_1h", "bars_since_1h_flip"]
        df_5m = df_5m.drop(columns=[c for c in h1_cols if c in df_5m.columns])
        df_1h_shifted = df_1h[h1_cols].shift(1)
        merged = pd.merge_asof(df_5m, df_1h_shifted, left_index=True, right_index=True, direction="backward")
        merged["stretch_ratio"] = (merged["close"] - merged["ema20_1h"]).abs() / (merged["atr_1h"] + 1e-9)
        return merged

    def evaluate_latest_bar(self, symbol: str, df_prep: pd.DataFrame) -> Optional[DCPureSignal]:
        """Evaluate the latest closed 5M bar (df_prep.iloc[-1]) for a DC Pure V2 setup."""
        if len(df_prep) < 4:
            return None

        curr = df_prep.iloc[-1]
        prev1 = df_prep.iloc[-2]
        prev2 = df_prep.iloc[-3]
        prev3 = df_prep.iloc[-4]

        bar_time = curr.name.to_pydatetime() if hasattr(curr.name, "to_pydatetime") else curr.name
        exec_time = bar_time + timedelta(minutes=5)
        if not self.is_session_allowed(symbol, exec_time):
            return None

        if any(pd.isna(curr[col]) for col in ("bias_1h", "adx_1h", "atr_1h", "bars_since_1h_flip", "stretch_ratio", "vwap_5m", "ema20_1h")):
            return None

        bias = int(curr["bias_1h"])
        if bias == 0:
            return None

        adx = float(curr["adx_1h"])
        atr = float(curr["atr_1h"])
        flip_age = int(curr["bars_since_1h_flip"])
        stretch = float(curr["stretch_ratio"])
        if atr <= 0:
            return None

        if not (self.cfg.adx_min <= adx <= self.cfg.adx_max):
            return None
        if flip_age < self.cfg.min_1h_flip_age:
            return None
        if not (self.cfg.min_stretch_ratio <= stretch <= self.cfg.max_stretch_ratio):
            return None

        close_p = float(curr["close"])
        vwap = float(curr["vwap_5m"])
        h1_e20 = float(curr["ema20_1h"])

        curr_diff = float(curr["ema9_5m"] - curr["ema20_5m"])
        d1 = float(prev1["ema9_5m"] - prev1["ema20_5m"])
        d2 = float(prev2["ema9_5m"] - prev2["ema20_5m"])
        d3 = float(prev3["ema9_5m"] - prev3["ema20_5m"])

        if bias == 1:
            is_flip = (d1 <= 0) and (curr_diff > 0) and (d2 <= 0) and (d3 <= 0)
            if not is_flip or close_p <= vwap or close_p <= h1_e20:
                return None
            reason = "DC Pure V2 BUY: 1H Mature Bull + Pull>=3 + 5M Flip + VWAP + 1H EMA20"
        else:
            is_flip = (d1 >= 0) and (curr_diff < 0) and (d2 >= 0) and (d3 >= 0)
            if not is_flip or close_p >= vwap or close_p >= h1_e20:
                return None
            reason = "DC Pure V2 SELL: 1H Mature Bear + Pull>=3 + 5M Flip + VWAP + 1H EMA20"

        sl_dist = self.cfg.atr_sl_mult * atr
        return DCPureSignal(
            symbol=self.canonical_symbol(symbol),
            direction=bias,
            bar_time=bar_time,
            close_price=close_p,
            sl_distance=sl_dist,
            tp1_distance=self.cfg.tp1_rr * sl_dist,
            be_lock_distance=self.cfg.be_lock_rr * sl_dist,
            tp2_distance=self.cfg.tp2_rr * sl_dist,
            adx_1h=adx,
            stretch_ratio=stretch,
            bars_since_1h_flip=flip_age,
            reason=reason,
        )
