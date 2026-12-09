"""Broker-Agnostic Dynamic Spread Golden Number Guardian for ApexHunter 2.0.

Adapts 100% automatically to ANY broker/prop-firm feed (Raw ECN, Zero-Commission, etc.)
with zero hardcoded broker spreads:
1. Rolling Median Spread Baseline (2.5x rolling median of live broker quotes/ticks).
2. Volatility-Normalized ATR Cap (spread <= 25% of current 5M ATR).
3. Relative Spread-to-SL Ratio (spread <= 30% of trade SL distance).
"""

from collections import deque
import math
import statistics
from typing import Deque, Dict, Optional, Tuple


class DynamicSpreadGuardian:
    """Broker-agnostic, market-adaptive spread filter."""

    def __init__(
        self,
        window_size: int = 60,
        min_samples: int = 10,
        median_mult: float = 2.5,
        atr_spread_mult: float = 0.25,
        max_spread_sl_ratio: float = 0.30,
    ):
        self.window_size = window_size
        self.min_samples = min_samples
        self.median_mult = median_mult
        self.atr_spread_mult = atr_spread_mult
        self.max_spread_sl_ratio = max_spread_sl_ratio
        self._history: Dict[str, Deque[float]] = {}

    @staticmethod
    def canonical_symbol(symbol: str) -> str:
        s = symbol.upper()
        if "XAU" in s or "GOLD" in s:
            return "XAUUSD"
        if "NAS" in s or "USTEC" in s or "US100" in s or "NDX" in s:
            return "NAS100"
        if "US30" in s or "DJ30" in s or "DOW" in s or "WS30" in s:
            return "US30"
        for fx in ("EURUSD", "GBPUSD", "AUDUSD", "USDJPY", "USDCAD", "AUDJPY"):
            if fx in s:
                return fx
        return s

    def record_spread(self, symbol: str, bid: float, ask: float) -> float:
        raw = max(0.0, ask - bid)
        key = self.canonical_symbol(symbol)
        buf = self._history.setdefault(key, deque(maxlen=self.window_size))
        buf.append(raw)
        return raw

    def get_dynamic_golden_cap(
        self,
        symbol: str,
        sl_distance: Optional[float] = None,
        atr_5m: Optional[float] = None,
        point_size: Optional[float] = None,
    ) -> float:
        """Compute the broker-native adaptive spread ceiling in raw price units."""
        caps = []
        med_cap_floor = 0.0
        key = self.canonical_symbol(symbol)
        buf = self._history.get(key)
        if buf and len(buf) >= self.min_samples:
            med = statistics.median(buf)
            # Protect zero-spread ECN feeds from a 0.0 median cap
            micro_floor = (point_size * 5.0) if (point_size and point_size > 0) else 0.0
            med_cap_floor = max(med * 1.35, micro_floor)
            caps.append(max(med * self.median_mult, micro_floor))

        if atr_5m is not None and atr_5m > 0:
            caps.append(max(atr_5m * self.atr_spread_mult, med_cap_floor))

        if sl_distance is not None and sl_distance > 0:
            caps.append(sl_distance * self.max_spread_sl_ratio)

        return min(caps) if caps else math.inf

    def is_spread_acceptable(
        self,
        symbol: str,
        bid: float,
        ask: float,
        sl_distance: Optional[float] = None,
        atr_5m: Optional[float] = None,
        point_size: Optional[float] = None,
    ) -> Tuple[bool, str]:
        """Validate live spread against the dynamic golden number."""
        raw_spread = ask - bid
        if raw_spread < 0:
            return False, f"Invalid negative spread ({raw_spread})"

        golden_cap = self.get_dynamic_golden_cap(
            symbol, sl_distance=sl_distance, atr_5m=atr_5m, point_size=point_size,
        )
        if raw_spread > golden_cap:
            return (
                False,
                f"Dynamic Spread Block ({symbol}): {raw_spread:.5f} > Dynamic Golden Cap {golden_cap:.5f}",
            )
        return True, f"Spread OK ({raw_spread:.5f} <= {golden_cap:.5f})"
