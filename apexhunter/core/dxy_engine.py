"""Causal Synthetic US Dollar Index (DXY) Engine.

Computes 15-minute Synthetic DXY from the 4 major MT5 USD pairs:
    Synthetic DXY = EURUSD^-0.625 * USDJPY^0.147 * GBPUSD^-0.129 * USDCAD^0.099
"""

import pandas as pd


class SyntheticDXYEngine:
    """Computes Synthetic DXY series and directional 15M trend."""

    WEIGHTS = {
        "EURUSD": -0.625,
        "USDJPY": 0.147,
        "GBPUSD": -0.129,
        "USDCAD": 0.099,
    }

    def compute_series(
        self,
        eurusd: pd.Series,
        usdjpy: pd.Series,
        gbpusd: pd.Series,
        usdcad: pd.Series,
    ) -> pd.Series:
        """Compute aligned Synthetic DXY index scaled to ~100."""
        df = pd.concat(
            {
                "EURUSD": eurusd,
                "USDJPY": usdjpy,
                "GBPUSD": gbpusd,
                "USDCAD": usdcad,
            },
            axis=1,
        ).dropna()
        if df.empty:
            return pd.Series(dtype=float)

        raw = (
            (df["EURUSD"] ** self.WEIGHTS["EURUSD"])
            * (df["USDJPY"] ** self.WEIGHTS["USDJPY"])
            * (df["GBPUSD"] ** self.WEIGHTS["GBPUSD"])
            * (df["USDCAD"] ** self.WEIGHTS["USDCAD"])
        )
        return raw * 100.0 / float(raw.iloc[0])

    @staticmethod
    def get_trend(dxy_series: pd.Series, fast_span: int = 9, slow_span: int = 20) -> str:
        """Return 'bullish', 'bearish', or 'neutral' from EMA crossover on closed DXY bars."""
        if len(dxy_series) < slow_span:
            return "neutral"
        ema_fast = dxy_series.ewm(span=fast_span, adjust=False).mean().iloc[-1]
        ema_slow = dxy_series.ewm(span=slow_span, adjust=False).mean().iloc[-1]
        if ema_fast > ema_slow:
            return "bullish"
        if ema_fast < ema_slow:
            return "bearish"
        return "neutral"
