import unittest
from datetime import datetime, timezone

from apexhunter.config import ApexHunterConfig
from apexhunter.bot import ApexHunterBot


class TestUnifiedBot(unittest.TestCase):
    def test_broker_time_to_utc_and_eastern(self):
        cfg = ApexHunterConfig(broker_utc_offset_hours=2)
        bot = ApexHunterBot(config=cfg, paper_mode=True)
        # Broker time 16:00 (UTC+2) -> 14:00 UTC
        broker_dt = datetime(2026, 11, 11, 16, 0)
        utc_dt = bot.broker_to_utc(broker_dt)
        self.assertEqual(utc_dt.hour, 14)
        self.assertEqual(utc_dt.tzinfo, timezone.utc)

    def test_fx_max_open_trades_gate(self):
        cfg = ApexHunterConfig()
        bot = ApexHunterBot(config=cfg, paper_mode=True)
        self.assertTrue(bot.can_open_fx_trade(current_fx_open_count=2))
        self.assertFalse(bot.can_open_fx_trade(current_fx_open_count=3))


if __name__ == "__main__":
    unittest.main()
