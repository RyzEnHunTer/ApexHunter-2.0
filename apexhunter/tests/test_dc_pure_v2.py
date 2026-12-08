import unittest
from datetime import datetime, timezone
import numpy as np
import pandas as pd

from apexhunter.config import DCPureV2Config
from apexhunter.core.dc_pure_v2 import DCPureV2Engine


def _make_m5_bars(start_utc: str, periods: int, base_price: float = 2650.0, trend: float = 0.0) -> pd.DataFrame:
    idx = pd.date_range(start=start_utc, periods=periods, freq="5min", tz="UTC")
    prices = base_price + np.arange(periods) * trend + np.sin(np.arange(periods) * 0.2) * 1.5
    df = pd.DataFrame({
        "open": prices - 0.5,
        "high": prices + 1.5,
        "low": prices - 1.5,
        "close": prices,
        "tick_volume": np.full(periods, 100.0),
    }, index=idx)
    return df


class TestDCPureV2(unittest.TestCase):
    def setUp(self):
        self.cfg = DCPureV2Config()
        self.engine = DCPureV2Engine(self.cfg)

    def test_session_and_nfp_friday_filters(self):
        # XAUUSD allowed at 07, 11, 14..18 UTC; blocked at 08, 10, 12
        self.assertTrue(self.engine.is_session_allowed("XAUUSD", datetime(2026, 11, 11, 7, 15, tzinfo=timezone.utc)))
        self.assertTrue(self.engine.is_session_allowed("XAUUSD", datetime(2026, 11, 11, 11, 0, tzinfo=timezone.utc)))
        self.assertTrue(self.engine.is_session_allowed("XAUUSD", datetime(2026, 11, 11, 15, 30, tzinfo=timezone.utc)))
        self.assertFalse(self.engine.is_session_allowed("XAUUSD", datetime(2026, 11, 11, 8, 0, tzinfo=timezone.utc)))
        self.assertFalse(self.engine.is_session_allowed("XAUUSD", datetime(2026, 11, 11, 10, 0, tzinfo=timezone.utc)))
        self.assertFalse(self.engine.is_session_allowed("XAUUSD", datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)))

        # NAS100 & US30 allowed only 14..18 UTC
        self.assertFalse(self.engine.is_session_allowed("NAS100", datetime(2026, 11, 11, 11, 0, tzinfo=timezone.utc)))
        self.assertTrue(self.engine.is_session_allowed("US30", datetime(2026, 11, 11, 14, 5, tzinfo=timezone.utc)))

        # NFP First Friday of month (e.g., 2026-12-04 is first Friday) -> blocked for all
        self.assertFalse(self.engine.is_session_allowed("XAUUSD", datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)))
        self.assertFalse(self.engine.is_session_allowed("NAS100", datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)))

    def test_zero_lookahead_1h_shift(self):
        # Build 400 M5 bars (~33 hours) and verify 1H indicators at 10:05 do not change if future 10:00-10:55 bars spike
        df_base = _make_m5_bars("2026-11-10 00:00", 400, base_price=2650.0, trend=0.05)
        df_mod = df_base.copy()
        # Mutate bars inside the 10:00..10:55 hour
        mask = (df_mod.index >= pd.Timestamp("2026-11-11 08:00", tz="UTC"))
        df_mod.loc[mask, "close"] += 200.0
        df_mod.loc[mask, "high"] += 200.0

        prep_base = self.engine.prepare_data(df_base)
        prep_mod = self.engine.prepare_data(df_mod)

        # At 08:30 UTC, the 08:00 1H bar has NOT closed yet, so 1H indicators must be identical
        ts_check = pd.Timestamp("2026-11-11 08:30", tz="UTC")
        self.assertAlmostEqual(
            prep_base.loc[ts_check, "ema20_1h"],
            prep_mod.loc[ts_check, "ema20_1h"],
            places=6,
        )

    def test_quality_gates_and_be_profit_lock_04r(self):
        # Construct synthetic prepared bars to test exact gate enforcement and +0.4R BE lock
        idx = pd.date_range("2026-11-11 14:40", periods=5, freq="5min", tz="UTC")
        df = pd.DataFrame({
            "open": [2650.0] * 5,
            "high": [2652.0] * 5,
            "low": [2648.0] * 5,
            "close": [2655.0] * 5,
            "ema9_5m": [2648.0, 2648.0, 2648.0, 2649.0, 2652.0],
            "ema20_5m": [2650.0, 2650.0, 2650.0, 2650.0, 2651.0],
            "vwap_5m": [2650.0] * 5,
            "ema9_1h": [2655.0] * 5,
            "ema20_1h": [2645.0] * 5,
            "adx_1h": [28.0] * 5,
            "atr_1h": [10.0] * 5,
            "bias_1h": [1] * 5,
            "bars_since_1h_flip": [8] * 5,
            "stretch_ratio": [1.0] * 5,
        }, index=idx)

        sig = self.engine.evaluate_latest_bar("XAUUSD", df)
        self.assertIsNotNone(sig)
        self.assertEqual(sig.direction, 1)
        self.assertAlmostEqual(sig.sl_distance, 9.0, places=4)     # 0.9 * 10.0
        self.assertAlmostEqual(sig.tp1_distance, 10.8, places=4)   # 1.2 * 9.0
        self.assertAlmostEqual(sig.be_lock_distance, 3.6, places=4) # 0.4 * 9.0
        self.assertAlmostEqual(sig.tp2_distance, 22.5, places=4)   # 2.5 * 9.0

        # Failing gate: 1H flip age < 6
        df_young = df.copy()
        df_young["bars_since_1h_flip"] = 4
        self.assertIsNone(self.engine.evaluate_latest_bar("XAUUSD", df_young))

        # Failing gate: pullback < 3 bars (bar -3 was already > ema20)
        df_nopull = df.copy()
        df_nopull.iloc[1, df_nopull.columns.get_loc("ema9_5m")] = 2651.0
        self.assertIsNone(self.engine.evaluate_latest_bar("XAUUSD", df_nopull))


if __name__ == "__main__":
    unittest.main()
