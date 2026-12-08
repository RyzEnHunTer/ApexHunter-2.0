import unittest
from datetime import datetime, timezone

from apexhunter.config import RiskConfig
from apexhunter.core.risk_guardian import RiskGuardian


class TestRiskGuardian(unittest.TestCase):
    def setUp(self):
        self.cfg = RiskConfig(baseline_capital=5000.0)
        self.rg = RiskGuardian(self.cfg)
        self.rg.reset_daily_if_new_day(datetime(2026, 11, 11, 0, 0, tzinfo=timezone.utc), 5000.0, 5000.0)

    def test_daily_anchor_uses_max_of_balance_and_equity(self):
        self.rg.reset_daily_if_new_day(datetime(2026, 11, 12, 0, 0, tzinfo=timezone.utc), 5100.0, 5250.0)
        self.assertEqual(self.rg.day_start_anchor, 5250.0)
        self.assertAlmostEqual(self.rg.daily_drawdown_floor, 5050.0, places=2)  # 5250 - 200 (4% of 5000)

    def test_daily_cb_triggers_at_4_pct(self):
        allowed, _ = self.rg.is_trading_allowed(4800.0, 4800.0)
        self.assertFalse(allowed)
        self.assertTrue(self.rg.daily_halt_active)

    def test_fitted_risk_clamps_to_daily_floor_and_recovery_mode(self):
        # Normal mode: 1% of 5000 = $50
        self.assertAlmostEqual(self.rg.calculate_fitted_risk_usd(5000.0, 5000.0), 50.0, places=2)
        # Near daily floor ($4815 -> $15 left before $4800 floor)
        self.assertAlmostEqual(self.rg.calculate_fitted_risk_usd(4815.0, 4815.0), 15.0, places=2)
        # Inside recovery buffer (below $4575 = 8.5% drop, above $4500 = 10% hard floor)
        self.rg.reset_daily_if_new_day(datetime(2026, 11, 12, 0, 0, tzinfo=timezone.utc), 4560.0, 4560.0)
        risk = self.rg.calculate_fitted_risk_usd(4560.0, 4560.0)
        self.assertAlmostEqual(risk, 4560.0 * 0.002, places=2)

    def test_consecutive_loss_halt_per_symbol(self):
        self.rg.record_trade_result("XAUUSD", is_loss=True)
        allowed, _ = self.rg.is_symbol_trading_allowed("XAUUSD", 4950.0, 4950.0)
        self.assertTrue(allowed)
        self.rg.record_trade_result("XAUUSD", is_loss=True)
        allowed, _ = self.rg.is_symbol_trading_allowed("XAUUSD", 4900.0, 4900.0)
        self.assertFalse(allowed)
        # Other symbol still allowed
        allowed_fx, _ = self.rg.is_symbol_trading_allowed("EURUSD", 4900.0, 4900.0)
        self.assertTrue(allowed_fx)

    def test_lot_sizing(self):
        lots = self.rg.calculate_lot_size(
            entry_price=2650.0, sl_price=2640.0, tick_size=0.01, tick_value=1.0,
            volume_min=0.01, volume_step=0.01, volume_max=100.0, risk_usd=50.0
        )
        self.assertAlmostEqual(lots, 0.05, places=2)


if __name__ == "__main__":
    unittest.main()
