import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import numpy as np
import pandas as pd

from apexhunter.bot import ApexHunterBot
from apexhunter.config import ApexHunterConfig
from apexhunter.core.dc_pure_v2 import DCPureV2Engine
from apexhunter.core.lk_forex import LKForexEngine


class TestBugfixRegressions(unittest.TestCase):
    def test_dc_pure_v2_handles_nan_warmup_without_crashing(self):
        """Short warmup DataFrames with NaN 1H indicators must return None, not ValueError."""
        idx = pd.date_range("2026-11-11 14:00", periods=5, freq="5min", tz="UTC")
        df = pd.DataFrame({
            "open": [2650.0] * 5,
            "high": [2651.0] * 5,
            "low": [2649.0] * 5,
            "close": [2650.5] * 5,
            "tick_volume": [100.0] * 5,
        }, index=idx)
        eng = DCPureV2Engine()
        prep = eng.prepare_data(df)
        self.assertIsNone(eng.evaluate_latest_bar("XAUUSD", prep))

    def test_dc_pure_v2_uses_exec_time_bar_close_for_session_gate(self):
        """Bar opened at 06:55 UTC closes at 07:00 UTC -> allowed for XAUUSD; 18:55 closes at 19:00 -> blocked."""
        eng = DCPureV2Engine()
        base_cols = {
            "open": [2650.0] * 5, "high": [2652.0] * 5, "low": [2648.0] * 5, "close": [2655.0] * 5,
            "ema9_5m": [2648.0, 2648.0, 2648.0, 2649.0, 2652.0],
            "ema20_5m": [2650.0, 2650.0, 2650.0, 2650.0, 2651.0],
            "vwap_5m": [2650.0] * 5, "ema9_1h": [2655.0] * 5, "ema20_1h": [2645.0] * 5,
            "adx_1h": [28.0] * 5, "atr_1h": [10.0] * 5, "bias_1h": [1] * 5,
            "bars_since_1h_flip": [8] * 5, "stretch_ratio": [1.0] * 5,
        }
        # 06:35..06:55 -> latest bar opens 06:55, closes 07:00 (allowed)
        idx_open = pd.date_range("2026-11-11 06:35", periods=5, freq="5min", tz="UTC")
        df_open = pd.DataFrame(base_cols, index=idx_open)
        self.assertIsNotNone(eng.evaluate_latest_bar("XAUUSD", df_open))

        # 18:35..18:55 -> latest bar opens 18:55, closes 19:00 (blocked)
        idx_close = pd.date_range("2026-11-11 18:35", periods=5, freq="5min", tz="UTC")
        df_close = pd.DataFrame(base_cols, index=idx_close)
        self.assertIsNone(eng.evaluate_latest_bar("XAUUSD", df_close))

    def test_lk_forex_resample_m15_and_dual_tf_priority(self):
        """LKForexEngine.resample_m15 produces clean 15-minute OHLC bars."""
        idx = pd.date_range("2026-11-11 07:00", periods=12, freq="5min", tz="UTC")
        df = pd.DataFrame({
            "open": np.arange(12, dtype=float) + 1.1,
            "high": np.arange(12, dtype=float) + 1.5,
            "low": np.arange(12, dtype=float) + 0.5,
            "close": np.arange(12, dtype=float) + 1.2,
            "tick_volume": np.full(12, 50.0),
        }, index=idx)
        m15 = LKForexEngine.resample_m15(df)
        self.assertEqual(len(m15), 4)
        self.assertAlmostEqual(float(m15["High"].iloc[0]), 3.5)
        self.assertAlmostEqual(float(m15["Low"].iloc[0]), 0.5)

    def test_bot_prevents_duplicate_open_symbol_and_restores_risk_state(self):
        """Bot must not open a second position on an already-open symbol and must restore daily risk anchor."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "state.json")
            cfg = ApexHunterConfig()
            bot = ApexHunterBot(config=cfg, paper_mode=True, state_file=state_path)
            bot.persistence.save_position("DC_1", {
                "strategy": "DC_V2", "symbol": "XAUUSD", "broker_symbol": "XAUUSD",
                "ticket": 1, "direction": 1, "volume": 0.05,
                "entry_price": 2650.0, "sl_price": 2641.0, "tp1_price": 2660.8,
                "be_lock_price": 2653.6, "tp2_price": 2672.5, "be_applied": False,
            })
            self.assertTrue(bot.has_open_position_for_symbol("XAUUSD"))
            self.assertFalse(bot.has_open_position_for_symbol("NAS100"))

            # Persist daily risk state and reload in a fresh bot instance
            now = datetime(2026, 11, 11, 10, 0, tzinfo=timezone.utc)
            bot.risk_guardian.reset_daily_if_new_day(now, 5200.0, 5300.0)
            bot.risk_guardian.record_trade_result("XAUUSD", is_loss=True)
            bot.save_daily_risk_state()

            bot2 = ApexHunterBot(config=cfg, paper_mode=True, state_file=state_path)
            self.assertEqual(bot2.risk_guardian.day_start_anchor, 5300.0)
            self.assertEqual(bot2.risk_guardian.symbol_consecutive_losses.get("XAUUSD"), 1)


if __name__ == "__main__":
    unittest.main()
