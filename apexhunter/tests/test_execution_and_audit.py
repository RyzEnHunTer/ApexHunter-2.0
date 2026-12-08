import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock

import numpy as np
import pandas as pd

from apexhunter.bot import ApexHunterBot
from apexhunter.config import ApexHunterConfig
from apexhunter.core.dc_pure_v2 import DCPureSignal, DCPureV2Engine
from apexhunter.core.lk_forex import LKForexEngine, LKForexSignal


class TestZeroLookaheadAndExecution(unittest.TestCase):
    def test_dc_pure_v2_truncation_invariance(self):
        """Truncating future bars must not alter any past prepared indicator or signal."""
        idx = pd.date_range("2026-11-09 00:00", periods=500, freq="5min", tz="UTC")
        rng = np.random.default_rng(42)
        prices = 2650.0 + np.cumsum(rng.normal(0, 0.8, size=500))
        df_full = pd.DataFrame({
            "open": prices - 0.3,
            "high": prices + 1.2,
            "low": prices - 1.2,
            "close": prices,
            "tick_volume": np.full(500, 120.0),
        }, index=idx)

        cut = 350
        df_trunc = df_full.iloc[:cut].copy()
        eng = DCPureV2Engine()
        p_full = eng.prepare_data(df_full).iloc[:cut]
        p_trunc = eng.prepare_data(df_trunc)

        for col in ("ema9_5m", "ema20_5m", "vwap_5m", "ema9_1h", "ema20_1h", "adx_1h", "atr_1h", "bias_1h", "bars_since_1h_flip", "stretch_ratio"):
            pd.testing.assert_series_equal(p_full[col], p_trunc[col], check_names=False, rtol=1e-9, atol=1e-9)

    def test_lk_forex_truncation_invariance(self):
        """LK Forex prepare_bars + causal ADR + Weekly CRT must be invariant to future truncation."""
        idx = pd.date_range("2026-10-19 00:00", periods=2500, freq="5min", tz="US/Eastern")
        rng = np.random.default_rng(7)
        prices = 1.1000 + np.cumsum(rng.normal(0, 0.0002, size=2500))
        df_full = pd.DataFrame({
            "Open": prices - 0.0001,
            "High": prices + 0.0004,
            "Low": prices - 0.0004,
            "Close": prices,
        }, index=idx)

        cut = 2200
        df_trunc = df_full.iloc[:cut].copy()
        eng = LKForexEngine()

        # Note: 3-candle swing pivot at i-3 looks 3 bars ahead in prepare_bars,
        # so up to cut-4 all values must be strictly identical!
        p_full = eng.prepare_bars(df_full, pip_size=0.0001).iloc[: cut - 4]
        p_trunc = eng.prepare_bars(df_trunc, pip_size=0.0001).iloc[: cut - 4]
        for col in ("Active_Session", "Trend", "In_Premium", "In_Discount", "Bullish_FVG", "Bearish_FVG"):
            pd.testing.assert_series_equal(p_full[col], p_trunc[col], check_names=False)

    def test_dc_v2_be_lock_04r_triggered_and_modified(self):
        """When price hits +1.2R (TP1), DC Pure V2 runner SL must move to +0.4R + spread."""
        cfg = ApexHunterConfig()
        bot = ApexHunterBot(config=cfg, paper_mode=True)
        bot.bridge.modify_sl_tp = MagicMock(return_value=True)

        pos_data = {
            "strategy": "DC_V2",
            "symbol": "XAUUSD",
            "broker_symbol": "XAUUSD",
            "ticket": 1001,
            "direction": 1,
            "entry_price": 2650.0,
            "sl_price": 2641.0,       # 9.0 risk
            "tp1_price": 2660.8,      # +1.2R
            "be_lock_price": 2653.9,  # +0.4R (3.6) + 0.3 spread
            "tp2_price": 2672.5,      # +2.5R
            "be_applied": False,
        }
        bot.persistence.save_position("DC_1001", pos_data)

        # Price below TP1 -> no modification
        bot.manage_position_tick("DC_1001", pos_data, current_bid=2659.0, current_ask=2659.3)
        bot.bridge.modify_sl_tp.assert_not_called()

        # Price hits TP1 (2660.8) -> SL moves to 2653.9
        bot.manage_position_tick("DC_1001", pos_data, current_bid=2661.0, current_ask=2661.3)
        bot.bridge.modify_sl_tp.assert_called_once_with(1001, 2653.9, 2672.5)
        self.assertTrue(bot.persistence.load_state()["open_positions"]["DC_1001"]["be_applied"])

    def test_lk_forex_partial_tp_and_be_lock_05r(self):
        """When LK Forex hits TP1 (2.5R), close 30% and move SL to +0.5R."""
        cfg = ApexHunterConfig()
        bot = ApexHunterBot(config=cfg, paper_mode=True)
        bot.bridge.close_position_partial = MagicMock(return_value=True)
        bot.bridge.modify_sl_tp = MagicMock(return_value=True)

        pos_data = {
            "strategy": "LK_FX",
            "symbol": "EURUSD",
            "broker_symbol": "EURUSD",
            "ticket": 2002,
            "direction": 1,
            "volume": 0.10,
            "entry_price": 1.1000,
            "sl_price": 1.0980,       # 20 pips risk
            "tp1_price": 1.1050,      # +2.5R
            "tp2_price": 1.1090,      # +4.5R
            "tp3_price": 1.1150,      # +7.5R
            "be_lock_price": 1.1010,  # +0.5R
            "tp1_hit": False,
            "tp2_hit": False,
        }
        bot.persistence.save_position("FX_2002", pos_data)

        # Hit TP1
        bot.manage_position_tick("FX_2002", pos_data, current_bid=1.1052, current_ask=1.1053)
        bot.bridge.close_position_partial.assert_called_once_with(2002, "EURUSD", 0.03)
        bot.bridge.modify_sl_tp.assert_called_once_with(2002, 1.1010, 1.1150)

        # Hit TP2
        bot.bridge.close_position_partial.reset_mock()
        bot.manage_position_tick("FX_2002", pos_data, current_bid=1.1091, current_ask=1.1092)
        bot.bridge.close_position_partial.assert_called_once_with(2002, "EURUSD", 0.03)


if __name__ == "__main__":
    unittest.main()
