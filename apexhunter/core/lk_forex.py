"""LK Forex Weekly-Trend Engine (m5m15_wcrt_mc3) for 6 Major Forex Pairs.

Pairs: EURUSD, GBPUSD, AUDUSD, USDJPY, USDCAD, AUDJPY (M5 & M15).
Rules (Zero Lookahead):
- Weekly CRT: Never trade against the previous completed week's CRT bias.
- Asia Range Filter: Skip if Asia range > 1.30 * (0.40 or 0.45 for JPY) * causal ADR.
- Liquidity Sweep + 3-candle Swing Market Structure + FVG within 2-hour (7200s) window.
- Targets: 2.5R (30% -> SL to +0.5R), 4.5R (30%), 7.5R (40%).
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from apexhunter.config import LKForexConfig, LKForexPairSpec


@dataclass(frozen=True)
class LKForexSignal:
    symbol: str
    direction: int  # 1 = BUY, -1 = SELL
    bar_time: datetime
    entry_price: float
    sl_price: float
    risk_distance: float
    tp1_price: float
    tp2_price: float
    tp3_price: float
    be_lock_price: float
    weekly_bias: str
    reason: str


class LKForexEngine:
    """Self-contained Lewis Kelly Weekly-Trend SMC Forex engine."""

    def __init__(self, config: Optional[LKForexConfig] = None):
        self.cfg = config or LKForexConfig()

    @staticmethod
    def _to_eastern(df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        col_map = {c: c.capitalize() for c in out.columns if c.lower() in ("open", "high", "low", "close")}
        out = out.rename(columns=col_map)
        if out.index.tz is None:
            out.index = out.index.tz_localize("UTC").tz_convert("US/Eastern")
        else:
            out.index = out.index.tz_convert("US/Eastern")
        return out.sort_index()

    def compute_weekly_crt_bias(self, df_raw: pd.DataFrame) -> Dict[Tuple[int, int], str]:
        """Compute causal Weekly CRT bias keyed by ISO (year, week) using 5PM EST rollover."""
        df_ny = self._to_eastern(df_raw)
        shifted = df_ny.index + pd.Timedelta(hours=7)
        iso = shifted.isocalendar()
        wk_key = pd.Series(list(zip(iso.year, iso.week)), index=df_ny.index)
        weekly = df_ny.groupby(wk_key, sort=True).agg(
            Open=("Open", "first"),
            High=("High", "max"),
            Low=("Low", "min"),
            Close=("Close", "last"),
        )
        w_bias: Dict[Tuple[int, int], str] = {}
        wks = list(weekly.index)
        for idx in range(2, len(wks)):
            c1 = weekly.iloc[idx - 1]
            c2 = weekly.iloc[idx - 2]
            wick_lo = c1["Low"] < c2["Low"] and c1["Close"] > c2["Low"]
            wick_hi = c1["High"] > c2["High"] and c1["Close"] < c2["High"]
            brk_up = c1["Close"] > c2["High"]
            brk_dn = c1["Close"] < c2["Low"]
            if wick_lo and not wick_hi:
                w_bias[wks[idx]] = "bullish"
            elif wick_hi and not wick_lo:
                w_bias[wks[idx]] = "bearish"
            elif brk_up:
                w_bias[wks[idx]] = "bullish"
            elif brk_dn:
                w_bias[wks[idx]] = "bearish"
            else:
                w_bias[wks[idx]] = "neutral"
        return w_bias

    def compute_causal_adr(self, df_raw: pd.DataFrame, pip_size: float) -> Tuple[Dict[date, float], float]:
        """Compute causal 5-day rolling ADR shifted by 1 day (5PM EST forex day)."""
        df_ny = self._to_eastern(df_raw)
        fx_dates = pd.Series((df_ny.index + pd.Timedelta(hours=7)).date, index=df_ny.index)
        d1 = pd.DataFrame({"High": df_ny["High"], "Low": df_ny["Low"], "fx_day": fx_dates})
        daily = d1.groupby("fx_day", sort=True).agg({"High": "max", "Low": "min"}).dropna()
        daily["Range"] = daily["High"] - daily["Low"]
        daily["ADR_exp"] = daily["Range"].expanding().mean().shift(1)
        daily["ADR_5"] = daily["Range"].rolling(5).mean().shift(1).fillna(daily["ADR_exp"])
        adr_map = {k: float(v) for k, v in daily["ADR_5"].items() if pd.notna(v) and v > 0}
        return adr_map, 70.0 * pip_size

    def prepare_bars(self, df_raw: pd.DataFrame, pip_size: float) -> pd.DataFrame:
        """Annotate bars with sessions, 3-candle swing structure, FVGs, and sweeps."""
        df = self._to_eastern(df_raw)
        n = len(df)
        h = df["High"].values
        l = df["Low"].values
        c = df["Close"].values
        idx = df.index

        # 1. Sessions (Asia 20:00-00:00 EST, London 02:00-06:00, NY 07:00-12:00)
        sessions = np.full(n, "Other", dtype=object)
        asia_hi = np.full(n, np.nan)
        asia_lo = np.full(n, np.nan)
        lon_hi = np.full(n, np.nan)
        lon_lo = np.full(n, np.nan)
        ny_hi = np.full(n, np.nan)
        ny_lo = np.full(n, np.nan)
        a_swept_h = np.zeros(n, dtype=bool)
        a_swept_l = np.zeros(n, dtype=bool)
        l_swept_h = np.zeros(n, dtype=bool)
        l_swept_l = np.zeros(n, dtype=bool)

        cur_fx_day = None
        ah = al = lh = ll = nh = nl = np.nan
        ash = asl = lsh = lsl = False

        for i in range(n):
            dt = idx[i]
            fx_d = (dt + pd.Timedelta(hours=4)).date()
            if fx_d != cur_fx_day:
                cur_fx_day = fx_d
                ah = al = lh = ll = nh = nl = np.nan
                ash = asl = lsh = lsl = False

            hr = dt.hour
            if hr >= 20 or hr < 0:
                sessions[i] = "Asia"
                ah = h[i] if np.isnan(ah) else max(ah, h[i])
                al = l[i] if np.isnan(al) else min(al, l[i])
            elif self.cfg.london_start_est <= hr < self.cfg.london_end_est:
                sessions[i] = "London"
                lh = h[i] if np.isnan(lh) else max(lh, h[i])
                ll = l[i] if np.isnan(ll) else min(ll, l[i])
            elif self.cfg.ny_start_est <= hr < self.cfg.ny_end_est:
                sessions[i] = "NY"
                nh = h[i] if np.isnan(nh) else max(nh, h[i])
                nl = l[i] if np.isnan(nl) else min(nl, l[i])

            if not np.isnan(ah) and h[i] > ah and sessions[i] != "Asia":
                ash = True
            if not np.isnan(al) and l[i] < al and sessions[i] != "Asia":
                asl = True
            if not np.isnan(lh) and h[i] > lh and sessions[i] == "NY":
                lsh = True
            if not np.isnan(ll) and l[i] < ll and sessions[i] == "NY":
                lsl = True

            asia_hi[i], asia_lo[i] = ah, al
            lon_hi[i], lon_lo[i] = lh, ll
            ny_hi[i], ny_lo[i] = nh, nl
            a_swept_h[i], a_swept_l[i] = ash, asl
            l_swept_h[i], l_swept_l[i] = lsh, lsl

        # 2. Causal 3-candle swing structure & BOS/CHoCH trend
        k = self.cfg.swing_len
        trend = np.full(n, "neutral", dtype=object)
        sweep_hi = np.zeros(n, dtype=bool)
        sweep_lo = np.zeros(n, dtype=bool)
        last_sh = np.nan
        last_sl = np.nan
        cur_tr = "neutral"
        in_prem = np.zeros(n, dtype=bool)
        in_disc = np.zeros(n, dtype=bool)

        for i in range(2 * k, n):
            piv = i - k
            if h[piv] == np.max(h[piv - k : piv + k + 1]):
                last_sh = h[piv]
            if l[piv] == np.min(l[piv - k : piv + k + 1]):
                last_sl = l[piv]

            if not np.isnan(last_sh) and h[i] > last_sh and c[i] <= last_sh:
                sweep_hi[i] = True
            if not np.isnan(last_sl) and l[i] < last_sl and c[i] >= last_sl:
                sweep_lo[i] = True

            if not np.isnan(last_sh) and c[i] > last_sh:
                cur_tr = "bullish"
            elif not np.isnan(last_sl) and c[i] < last_sl:
                cur_tr = "bearish"
            trend[i] = cur_tr

            if not np.isnan(last_sh) and not np.isnan(last_sl) and last_sh > last_sl:
                mid = 0.5 * (last_sh + last_sl)
                in_prem[i] = c[i] >= mid
                in_disc[i] = c[i] <= mid

        # 3. 3-candle FVG detection
        bull_fvg = np.zeros(n, dtype=bool)
        bear_fvg = np.zeros(n, dtype=bool)
        min_gap = 0.5 * pip_size
        for i in range(2, n):
            if l[i] - h[i - 2] >= min_gap:
                bull_fvg[i] = True
            if l[i - 2] - h[i] >= min_gap:
                bear_fvg[i] = True

        df["Active_Session"] = sessions
        df["Trend"] = trend
        df["In_Premium"] = in_prem
        df["In_Discount"] = in_disc
        df["Asia_High"] = asia_hi
        df["Asia_Low"] = asia_lo
        df["London_High"] = lon_hi
        df["London_Low"] = lon_lo
        df["NY_High"] = ny_hi
        df["NY_Low"] = ny_lo
        df["Asia_Ever_Swept_High"] = a_swept_h
        df["Asia_Ever_Swept_Low"] = a_swept_l
        df["London_Ever_Swept_High"] = l_swept_h
        df["London_Ever_Swept_Low"] = l_swept_l
        df["Sweep_High"] = sweep_hi
        df["Sweep_Low"] = sweep_lo
        df["Bullish_FVG"] = bull_fvg
        df["Bearish_FVG"] = bear_fvg
        return df

    @classmethod
    def resample_m15(cls, df_raw: pd.DataFrame) -> pd.DataFrame:
        """Resample closed M5 bars into completed M15 OHLC bars in US/Eastern."""
        df_ny = cls._to_eastern(df_raw)
        if df_ny.empty:
            return pd.DataFrame(columns=["Open", "High", "Low", "Close"])
        last_m5_close = df_ny.index[-1].tz_convert("UTC") + pd.Timedelta(minutes=5)
        agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last"}
        m15 = df_ny.resample("15min").agg(agg).dropna()
        if m15.empty:
            return m15
        m15_closes = m15.index.tz_convert("UTC") + pd.Timedelta(minutes=15)
        return m15[m15_closes <= last_m5_close]

    def evaluate_dual_timeframe(
        self,
        symbol: str,
        df_m5_raw: pd.DataFrame,
        live_spread: Optional[float] = None,
    ) -> Optional[LKForexSignal]:
        """Evaluate M5 (2h FVG window) first, then M15 (3h FVG window), matching m5m15_wcrt_mc3."""
        sig_m5 = self.evaluate_latest_bar(
            symbol, df_m5_raw, lookback_bars=96,
            fvg_window_sec=self.cfg.fvg_window_sec, live_spread=live_spread,
        )
        if sig_m5 is not None:
            return sig_m5
        if len(df_m5_raw) < 90:
            return None
        df_m15 = self.resample_m15(df_m5_raw)
        if df_m15.empty:
            return None
        last_m5_close = self._to_eastern(df_m5_raw.iloc[-1:]).index[0].tz_convert("UTC") + pd.Timedelta(minutes=5)
        last_m15_close = df_m15.index[-1].tz_convert("UTC") + pd.Timedelta(minutes=15)
        if last_m15_close != last_m5_close:
            return None
        return self.evaluate_latest_bar(
            symbol, df_m15, lookback_bars=48,
            fvg_window_sec=10800, live_spread=live_spread,
        )

    def scan_prepared_signals(
        self,
        symbol: str,
        df_raw: pd.DataFrame,
        lookback_bars: Optional[int] = None,
        fvg_window_sec: Optional[int] = None,
        live_spread: Optional[float] = None,
        target_date: Optional[date] = None,
    ) -> List[LKForexSignal]:
        """Causal single-pass scanner returning all LKForexSignals (or those on target_date)."""
        spec: Optional[LKForexPairSpec] = self.cfg.pair_specs.get(symbol)
        if spec is None or len(df_raw) < 30:
            return []

        w_sec = fvg_window_sec if fvg_window_sec is not None else self.cfg.fvg_window_sec
        ex = self.prepare_bars(df_raw, spec.pip_size)
        adr_d, def_adr = self.compute_causal_adr(df_raw, spec.pip_size)
        w_bias = self.compute_weekly_crt_bias(df_raw)

        spr = float(live_spread) if (live_spread is not None and live_spread >= 0) else (spec.spread_pips * spec.pip_size)
        min_r = spec.min_risk_pips * spec.pip_size
        max_r = spec.max_risk_pips * spec.pip_size
        adr_cap = (self.cfg.adr_base_cap_jpy if "JPY" in symbol else self.cfg.adr_base_cap_fx) * self.cfg.adr_mult

        start_idx = max(2, len(ex) - lookback_bars) if lookback_bars else 2
        aw = None
        swe = 0.0
        swt = None
        dfvg = None
        sk = None
        sh = np.nan
        sls = np.nan

        signals: List[LKForexSignal] = []
        idx = ex.index
        for i in range(start_idx, len(ex)):
            dt = idx[i]
            d = dt.date()
            sess = ex["Active_Session"].iloc[i]
            if sess not in spec.target_sessions:
                aw = None
                sk = None
                sh = np.nan
                sls = np.nan
                continue

            lh_v = ex["London_High"].iloc[i] if sess == "London" else ex["NY_High"].iloc[i]
            ll_v = ex["London_Low"].iloc[i] if sess == "London" else ex["NY_Low"].iloc[i]
            ch = max(ex["High"].iloc[i], lh_v) if np.isfinite(lh_v) else ex["High"].iloc[i]
            cl = min(ex["Low"].iloc[i], ll_v) if np.isfinite(ll_v) else ex["Low"].iloc[i]
            if sk != (d, sess):
                sk = (d, sess)
                sh, sls = ch, cl
            else:
                sh = max(sh, ch)
                sls = min(sls, cl)

            ah_v, al_v = ex["Asia_High"].iloc[i], ex["Asia_Low"].iloc[i]
            if np.isfinite(ah_v) and np.isfinite(al_v) and ah_v > al_v:
                ca = adr_d.get((dt + pd.Timedelta(hours=7)).date(), adr_d.get(d, def_adr))
                if ca > 0 and (ah_v - al_v) / ca > adr_cap:
                    aw = None
                    continue

            if sess == "London":
                swhi = bool(ex["Asia_Ever_Swept_High"].iloc[i] or ex["Sweep_High"].iloc[i])
                swlo = bool(ex["Asia_Ever_Swept_Low"].iloc[i] or ex["Sweep_Low"].iloc[i])
            else:
                swhi = bool(ex["London_Ever_Swept_High"].iloc[i] or ex["Asia_Ever_Swept_High"].iloc[i] or ex["Sweep_High"].iloc[i])
                swlo = bool(ex["London_Ever_Swept_Low"].iloc[i] or ex["Asia_Ever_Swept_Low"].iloc[i] or ex["Sweep_Low"].iloc[i])

            tr = ex["Trend"].iloc[i]
            if tr == "bearish" and ex["In_Premium"].iloc[i] and swhi:
                ahm = max(ex["High"].iloc[i], sh)
                if aw != "Short":
                    aw, swe, swt, dfvg = "Short", ahm, dt, None
                else:
                    swe = max(swe, ahm)
            elif tr == "bullish" and ex["In_Discount"].iloc[i] and swlo:
                alm = min(ex["Low"].iloc[i], sls)
                if aw != "Long":
                    aw, swe, swt, dfvg = "Long", alm, dt, None
                else:
                    swe = min(swe, alm)

            if aw is None or (dt - swt).total_seconds() > w_sec:
                aw = None
                continue

            is_s = aw == "Short"
            if is_s:
                swe = max(swe, ex["High"].iloc[i])
                dfvg = ex["Close"].iloc[i] if ex["Bearish_FVG"].iloc[i] else dfvg
                exp = "bearish"
            else:
                swe = min(swe, ex["Low"].iloc[i])
                dfvg = ex["Close"].iloc[i] if ex["Bullish_FVG"].iloc[i] else dfvg
                exp = "bullish"

            if not (tr == exp and dfvg is not None):
                continue

            iso = (dt + pd.Timedelta(hours=7)).isocalendar()
            wb = w_bias.get((iso.year, iso.week), "neutral")
            if wb not in (exp, "neutral"):
                continue

            c_p = float(ex["Close"].iloc[i])
            ep = (c_p - spr) if is_s else (c_p + spr)
            slv = max(swe + 2 * spec.pip_size, ep + min_r) if is_s else min(swe - 2 * spec.pip_size, ep - min_r)
            rk = abs(slv - ep)
            aw = None
            dfvg = None
            if rk < min_r - 1e-9 or rk > max_r + 1e-9:
                continue

            if target_date is not None and dt.tz_convert("UTC").date() != target_date:
                continue

            sign = -1 if is_s else 1
            signals.append(LKForexSignal(
                symbol=symbol,
                direction=sign,
                bar_time=dt.to_pydatetime(),
                entry_price=ep,
                sl_price=slv,
                risk_distance=rk,
                tp1_price=ep + sign * self.cfg.tiers[0][0] * rk,
                tp2_price=ep + sign * self.cfg.tiers[1][0] * rk,
                tp3_price=ep + sign * self.cfg.tiers[2][0] * rk,
                be_lock_price=ep + sign * self.cfg.be_lock_r * rk,
                weekly_bias=wb,
                reason=f"LK Forex {sess} {'SELL' if is_s else 'BUY'} (Weekly={wb})",
            ))
        return signals

    def evaluate_latest_bar(
        self,
        symbol: str,
        df_raw: pd.DataFrame,
        lookback_bars: int = 96,
        fvg_window_sec: Optional[int] = None,
        live_spread: Optional[float] = None,
    ) -> Optional[LKForexSignal]:
        """Evaluate recent closed bars for an active LK Forex setup on the latest bar."""
        sigs = self.scan_prepared_signals(
            symbol, df_raw, lookback_bars=lookback_bars,
            fvg_window_sec=fvg_window_sec, live_spread=live_spread,
        )
        if not sigs:
            return None
        last_raw_dt = self._to_eastern(df_raw.iloc[-1:]).index[0].to_pydatetime()
        return sigs[-1] if sigs[-1].bar_time == last_raw_dt else None
