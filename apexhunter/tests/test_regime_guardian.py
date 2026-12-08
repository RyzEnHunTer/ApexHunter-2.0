import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

from apexhunter.bot import ApexHunterBot
from apexhunter.config import ApexHunterConfig, RegimeConfig
from apexhunter.core.notifier import NotificationManager
from apexhunter.core.regime_guardian import MarketRegimeGuardian
from apexhunter.core.risk_guardian import RiskGuardian


def _make_m5_trend_df(bars: int = 400, slope: float = 0.5, noise: float = 0.05) -> pd.DataFrame:
    idx = pd.date_range("2026-10-01 00:00", periods=bars, freq="5min", tz="UTC")
    base = 2000.0 + np.arange(bars) * slope
    rng = np.sin(np.arange(bars) * 0.7) * noise
    close = base + rng
    high = close + abs(noise) + 0.15
    low = close - abs(noise) - 0.15
    open_p = np.roll(close, 1)
    open_p[0] = close[0]
    return pd.DataFrame(
        {"open": open_p, "high": high, "low": low, "close": close, "tick_volume": 100.0},
        index=idx,
    )


class TestRegimeGuardian(unittest.TestCase):
    def test_causal_1h_metrics_truncation_invariance(self):
        df = _make_m5_trend_df(bars=480, slope=0.4, noise=0.2)
        rg = MarketRegimeGuardian(RegimeConfig())
        m_full = rg.compute_1h_metrics(df)
        m_trunc = rg.compute_1h_metrics(df.iloc[:-24])  # Drop last 2 hours
        common = m_full.index.intersection(m_trunc.index)
        self.assertGreater(len(common), 5)
        pd.testing.assert_frame_equal(m_full.loc[common], m_trunc.loc[common])

    def test_prime_defensive_and_paused_exposure_tiers(self):
        rg = MarketRegimeGuardian(RegimeConfig())
        df_trend = _make_m5_trend_df(bars=400, slope=0.8, noise=0.01)

        # 1. Clean trend + at HWM + flat/positive daily PnL -> PRIME_EXPANSION (1.25x)
        res_prime = rg.evaluate(
            df_trend,
            balance=5200.0,
            equity=5200.0,
            day_start_anchor=5150.0,
            high_water_mark=5200.0,
            account_consec_losses=0,
        )
        self.assertEqual(res_prime.state, "PRIME_EXPANSION")
        self.assertAlmostEqual(res_prime.risk_multiplier, 1.25)

        # 2. Clean trend BUT in drawdown below HWM -> NORMAL (1.0x), never over-bets during drawdown
        res_dd = rg.evaluate(
            df_trend,
            balance=5050.0,
            equity=5050.0,
            day_start_anchor=5050.0,
            high_water_mark=5200.0,
            account_consec_losses=0,
        )
        self.assertEqual(res_dd.state, "NORMAL")
        self.assertAlmostEqual(res_dd.risk_multiplier, 1.0)

        # 3. Intraday DD >= 2.0% -> DEFENSIVE (0.50x)
        res_def = rg.evaluate(
            df_trend,
            balance=5000.0,
            equity=4895.0,
            day_start_anchor=5000.0,
            high_water_mark=5000.0,
            account_consec_losses=2,
        )
        self.assertEqual(res_def.state, "DEFENSIVE")
        self.assertAlmostEqual(res_def.risk_multiplier, 0.50)

        # 4. 3 consecutive account losses today -> PAUSED (0.00x)
        res_pause = rg.evaluate(
            df_trend,
            balance=4850.0,
            equity=4850.0,
            day_start_anchor=5000.0,
            high_water_mark=5000.0,
            account_consec_losses=3,
        )
        self.assertEqual(res_pause.state, "PAUSED")
        self.assertAlmostEqual(res_pause.risk_multiplier, 0.0)

    def test_risk_guardian_tracks_consec_losses_hwm_and_resets_on_win_or_new_day(self):
        rg = RiskGuardian()
        t0 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
        rg.reset_daily_if_new_day(t0, 5000.0, 5000.0)
        rg.record_trade_result("USDJPY", is_loss=True)
        rg.record_trade_result("GBPUSD", is_loss=True)
        self.assertEqual(rg.account_consec_daily_losses, 2)

        # 1 TP resets consecutive streak back to 0 (so 1 SL -> 1 TP -> 1 SL will NOT stop!)
        rg.record_trade_result("EURUSD", is_loss=False)
        self.assertEqual(rg.account_consec_daily_losses, 0)

        rg.record_trade_result("USDJPY", is_loss=True)
        rg.record_trade_result("EURUSD", is_loss=True)
        rg.record_trade_result("AUDUSD", is_loss=True)
        self.assertEqual(rg.account_consec_daily_losses, 3)

        # Persistence roundtrip preserves account_consec_daily_losses & high_water_mark
        snap = rg.to_dict()
        rg2 = RiskGuardian()
        rg2.load_from_dict(snap)
        self.assertEqual(rg2.account_consec_daily_losses, 3)

        # New server day resets account_consec_daily_losses
        rg2.reset_daily_if_new_day(t0 + timedelta(days=1), 4900.0, 4900.0)
        self.assertEqual(rg2.account_consec_daily_losses, 0)

    def test_notifier_regime_change_and_bot_halt_on_3_consec_losses(self):
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_open:
            nm = NotificationManager({
                "active_platform": "telegram",
                "telegram_bot_token": "111:AAA",
                "telegram_chat_id": "22222",
            })
            nm.notify_regime_change("PAUSED", 0.0, "3 consecutive account losses today")
            nm.close(timeout=2.0)
            self.assertEqual(mock_open.call_count, 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            bot = ApexHunterBot(
                config=ApexHunterConfig(),
                paper_mode=True,
                state_file=os.path.join(tmpdir, "state.json"),
                log_dir=tmpdir,
            )
            bot.risk_guardian.account_consec_daily_losses = 3
            df = _make_m5_trend_df(bars=250)
            assess = bot.regime_guardian.evaluate(
                df,
                balance=4850.0,
                equity=4850.0,
                day_start_anchor=5000.0,
                high_water_mark=5000.0,
                account_consec_losses=bot.risk_guardian.account_consec_daily_losses,
            )
            self.assertEqual(assess.state, "PAUSED")
            self.assertEqual(assess.risk_multiplier, 0.0)

    def test_bot_midday_hwm_and_daily_rollover_resets_paused_regime_label(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bot = ApexHunterBot(
                config=ApexHunterConfig(),
                paper_mode=True,
                state_file=os.path.join(tmpdir, "state.json"),
                log_dir=tmpdir,
                account_cfg={"high_water_mark": 5300.0},
            )
            self.assertEqual(bot.risk_guardian.high_water_mark, 5300.0)
            bot.notifier = MagicMock()
            bot.risk_guardian.reset_daily_if_new_day(datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc), 5300.0, 5300.0)
            bot.risk_guardian.account_consec_daily_losses = 3
            bot._update_surveillance_alerts(
                datetime(2026, 12, 7, 19, 0, tzinfo=timezone.utc),
                {"balance": 5150.0, "equity": 5150.0},
            )
            self.assertIn("PAUSED", bot._current_regime_label)

            # Next server day rollover (00:00 GMT+2 = 22:00 UTC) must clear PAUSED badge back to NORMAL
            bot.bridge.get_account_summary = MagicMock(return_value={"balance": 5150.0, "equity": 5150.0})
            bot.risk_guardian.reset_daily_if_new_day(datetime(2026, 12, 7, 22, 5, tzinfo=timezone.utc), 5150.0, 5150.0)
            bot._update_surveillance_alerts(
                datetime(2026, 12, 7, 22, 5, tzinfo=timezone.utc),
                {"balance": 5150.0, "equity": 5150.0},
            )
            self.assertEqual(bot._current_regime_label, "NORMAL 1.00x")


if __name__ == "__main__":
    unittest.main()
