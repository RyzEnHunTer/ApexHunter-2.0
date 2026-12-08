import unittest
import numpy as np
import pandas as pd

from apexhunter.config import LKForexConfig
from apexhunter.core.dxy_engine import SyntheticDXYEngine
from apexhunter.core.lk_forex import LKForexEngine


def _make_fx_m5(start_est: str, periods: int, base: float = 1.1000, step: float = 0.00005) -> pd.DataFrame:
    idx = pd.date_range(start=start_est, periods=periods, freq="5min", tz="US/Eastern")
    close = base + np.arange(periods) * step
    return pd.DataFrame({
        "Open": close - 0.0002,
        "High": close + 0.0005,
        "Low": close - 0.0005,
        "Close": close,
    }, index=idx)


class TestLKForexAndDXY(unittest.TestCase):
    def test_synthetic_dxy_formula_and_trend(self):
        idx = pd.date_range("2026-11-10 00:00", periods=30, freq="15min", tz="UTC")
        # Rising USD -> EURUSD falls, GBPUSD falls, USDJPY rises, USDCAD rises
        eurusd = pd.Series(np.linspace(1.1000, 1.0800, 30), index=idx)
        usdjpy = pd.Series(np.linspace(150.0, 152.0, 30), index=idx)
        gbpusd = pd.Series(np.linspace(1.3000, 1.2800, 30), index=idx)
        usdcad = pd.Series(np.linspace(1.3500, 1.3700, 30), index=idx)

        dxy = SyntheticDXYEngine()
        series = dxy.compute_series(eurusd, usdjpy, gbpusd, usdcad)
        self.assertEqual(len(series), 30)
        self.assertGreater(series.iloc[-1], series.iloc[0])
        self.assertEqual(dxy.get_trend(series), "bullish")

    def test_weekly_crt_bias_causal(self):
        # 3 weeks of M5 data: Week 1 [1.10..1.12], Week 2 sweeps low 1.095 and closes 1.110 (bullish wick)
        w1 = _make_fx_m5("2026-10-19 00:00", 5 * 288, base=1.1050, step=0.0)
        w1.iloc[0, w1.columns.get_loc("Low")] = 1.1000
        w1.iloc[-1, w1.columns.get_loc("High")] = 1.1200

        w2 = _make_fx_m5("2026-10-26 00:00", 5 * 288, base=1.1100, step=0.0)
        w2.iloc[10, w2.columns.get_loc("Low")] = 1.0950  # sweeps W1 low
        w2.iloc[-1, w2.columns.get_loc("Close")] = 1.1100  # closes above W1 low

        w3 = _make_fx_m5("2026-11-02 00:00", 100, base=1.1100, step=0.0)
        df = pd.concat([w1, w2, w3])

        eng = LKForexEngine(LKForexConfig())
        w_bias = eng.compute_weekly_crt_bias(df)
        iso_w3 = pd.Timestamp("2026-11-02 10:00", tz="US/Eastern").isocalendar()
        self.assertEqual(w_bias.get((iso_w3.year, iso_w3.week)), "bullish")

    def test_causal_adr_does_not_include_today(self):
        d1 = _make_fx_m5("2026-11-09 00:00", 288, base=1.1000, step=0.0)
        d1["High"] = 1.1050
        d1["Low"] = 1.0950  # range 0.0100
        d2 = _make_fx_m5("2026-11-10 00:00", 288, base=1.1000, step=0.0)
        d2["High"] = 1.2000
        d2["Low"] = 1.0000  # huge range on day 2 must NOT affect day 2's own ADR
        df = pd.concat([d1, d2])

        eng = LKForexEngine(LKForexConfig())
        adr_map, _ = eng.compute_causal_adr(df, pip_size=0.0001)
        day2_key = (pd.Timestamp("2026-11-10 10:00", tz="US/Eastern") + pd.Timedelta(hours=7)).date()
        self.assertAlmostEqual(adr_map[day2_key], 0.0100, places=4)


if __name__ == "__main__":
    unittest.main()
