import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from apexhunter.bot import ApexHunterBot
from apexhunter.config import ApexHunterConfig
from apexhunter.core.mt5_bridge import MT5Bridge
from apexhunter.core.news_guardian import NewsGuardian
from apexhunter.core.risk_guardian import RiskGuardian
from apexhunter.core.spread_guardian import DynamicSpreadGuardian


SAMPLE_FF_EVENTS = [
    {
        "title": "Non-Farm Employment Change",
        "country": "USD",
        "date": "2026-12-04T08:30:00-05:00",  # 13:30 UTC
        "impact": "High",
        "forecast": "180K",
        "previous": "150K",
    },
    {
        "title": "ECB Press Conference",
        "country": "EUR",
        "date": "2026-12-04T08:45:00-05:00",  # 13:45 UTC
        "impact": "High",
        "forecast": "",
        "previous": "",
    },
    {
        "title": "Minor Speech",
        "country": "JPY",
        "date": "2026-12-04T10:00:00-05:00",
        "impact": "Low",
        "forecast": "",
        "previous": "",
    },
]


class TestNewsAndShields(unittest.TestCase):
    def test_news_guardian_auto_currency_15m_window_and_10m_close(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = os.path.join(tmpdir, "news_calendar_cache.json")
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(SAMPLE_FF_EVENTS, f)

            ng = NewsGuardian(cache_dir=tmpdir, pre_minutes=15, post_minutes=15, close_lead_minutes=10, auto_fetch=False)
            ng.load_from_cache()

            # Auto-mapping check
            self.assertEqual(ng.get_driving_currencies("XAUUSD"), ["USD"])
            self.assertEqual(ng.get_driving_currencies("NAS100"), ["USD"])
            self.assertEqual(ng.get_driving_currencies("AUDJPY"), ["AUD", "JPY"])
            self.assertEqual(ng.get_driving_currencies("EURUSD"), ["EUR", "USD"])

            # 13:14 UTC -> 16m before USD NFP (13:30) -> NOT blocked
            blocked, _ = ng.is_news_embargo("XAUUSD", datetime(2026, 12, 4, 13, 14, tzinfo=timezone.utc))
            self.assertFalse(blocked)

            # 13:16 UTC -> 14m before USD NFP -> blocked for XAUUSD, NOT blocked for AUDJPY (USD not in AUDJPY, JPY is Low impact)
            blocked_xau, _ = ng.is_news_embargo("XAUUSD", datetime(2026, 12, 4, 13, 16, tzinfo=timezone.utc))
            blocked_aj, _ = ng.is_news_embargo("AUDJPY", datetime(2026, 12, 4, 13, 16, tzinfo=timezone.utc))
            self.assertTrue(blocked_xau)
            self.assertFalse(blocked_aj)

            # 13:44 UTC -> 14m after USD NFP -> still blocked; 13:46 UTC -> resumed for XAUUSD
            self.assertTrue(ng.is_news_embargo("XAUUSD", datetime(2026, 12, 4, 13, 44, tzinfo=timezone.utc))[0])
            self.assertFalse(ng.is_news_embargo("XAUUSD", datetime(2026, 12, 4, 13, 46, tzinfo=timezone.utc))[0])
            # EURUSD still blocked at 13:46 due to EUR ECB at 13:45
            self.assertTrue(ng.is_news_embargo("EURUSD", datetime(2026, 12, 4, 13, 46, tzinfo=timezone.utc))[0])

            # Pre-news auto-close at <= 10m before (13:21 UTC -> 9m before 13:30)
            close_xau, _ = ng.should_close_before_news("XAUUSD", datetime(2026, 12, 4, 13, 21, tzinfo=timezone.utc))
            close_early, _ = ng.should_close_before_news("XAUUSD", datetime(2026, 12, 4, 13, 18, tzinfo=timezone.utc))
            self.assertTrue(close_xau)
            self.assertFalse(close_early)

    def test_dynamic_spread_golden_number_adapts_and_blocks_spikes(self):
        sg = DynamicSpreadGuardian()
        # Broker A (tight raw ECN: $0.10 Gold spread) -> cap adapts to ~$0.25
        for _ in range(25):
            sg.record_spread("XAUUSD", bid=2650.00, ask=2650.10)
        ok_tight, _ = sg.is_spread_acceptable("XAUUSD", bid=2650.00, ask=2650.18, sl_distance=10.0, atr_5m=3.0)
        self.assertTrue(ok_tight)
        ok_spike_a, reason = sg.is_spread_acceptable("XAUUSD", bid=2650.00, ask=2650.45, sl_distance=10.0, atr_5m=3.0)
        self.assertFalse(ok_spike_a)
        self.assertIn("dynamic", reason.lower())

        # Broker B (standard zero-commission: $0.45 Gold spread) -> adapts cleanly to that broker's $0.45 baseline
        sg_b = DynamicSpreadGuardian()
        for _ in range(25):
            sg_b.record_spread("XAUUSD", bid=2650.00, ask=2650.45)
        ok_b, _ = sg_b.is_spread_acceptable("XAUUSD", bid=2650.00, ask=2650.55, sl_distance=10.0, atr_5m=3.0)
        self.assertTrue(ok_b)

        # Tight SL ratio check: $0.50 spread on $1.50 SL (33.3% > 30%) -> BLOCKED even without tick history
        sg_fresh = DynamicSpreadGuardian()
        ok_sl, _ = sg_fresh.is_spread_acceptable("XAUUSD", bid=2650.00, ask=2650.50, sl_distance=1.50, atr_5m=3.0)
        self.assertFalse(ok_sl)

    def test_the5ers_server_clock_gmt2_winter_vs_gmt3_summer(self):
        # Winter (Dec 4): NY is UTC-5 -> Server Time = UTC+2 -> 21:59 UTC is Dec 4, 22:00 UTC is Dec 5!
        d_before_winter = RiskGuardian.get_the5ers_server_date(datetime(2026, 12, 4, 21, 59, tzinfo=timezone.utc))
        d_after_winter = RiskGuardian.get_the5ers_server_date(datetime(2026, 12, 4, 22, 0, tzinfo=timezone.utc))
        self.assertEqual(str(d_before_winter), "2026-12-04")
        self.assertEqual(str(d_after_winter), "2026-12-05")

        # Summer (Jul 15): NY is UTC-4 -> Server Time = UTC+3 -> 20:59 UTC is Jul 15, 21:00 UTC is Jul 16!
        d_before_summer = RiskGuardian.get_the5ers_server_date(datetime(2026, 7, 15, 20, 59, tzinfo=timezone.utc))
        d_after_summer = RiskGuardian.get_the5ers_server_date(datetime(2026, 7, 15, 21, 0, tzinfo=timezone.utc))
        self.assertEqual(str(d_before_summer), "2026-07-15")
        self.assertEqual(str(d_after_summer), "2026-07-16")

    def test_mt5_bridge_per_bar_dst_series_conversion(self):
        """Per-bar server timestamps across winter (GMT+2) and summer (GMT+3) convert accurately."""
        import pandas as pd
        bridge = MT5Bridge(broker_utc_offset_hours=None)
        # 2026-12-08 06:25 server (winter GMT+2 -> 04:25 UTC), 2026-07-15 07:25 server (summer GMT+3 -> 04:25 UTC)
        srv_unix = pd.Series([
            int(datetime(2026, 12, 8, 6, 25, tzinfo=timezone.utc).timestamp()),
            int(datetime(2026, 7, 15, 7, 25, tzinfo=timezone.utc).timestamp()),
        ])
        utc_idx = bridge.server_unix_to_utc_index(srv_unix)
        self.assertEqual(utc_idx[0], pd.Timestamp("2026-12-08 04:25:00+00:00"))
        self.assertEqual(utc_idx[1], pd.Timestamp("2026-07-15 04:25:00+00:00"))

    def test_bot_auto_closes_before_news_and_emergency_cb_flattens(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = os.path.join(tmpdir, "news_calendar_cache.json")
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(SAMPLE_FF_EVENTS, f)

            state_path = os.path.join(tmpdir, "state.json")
            cfg = ApexHunterConfig()
            bot = ApexHunterBot(config=cfg, paper_mode=False, state_file=state_path)
            bot.news_guardian = NewsGuardian(cache_dir=tmpdir, pre_minutes=15, post_minutes=15, close_lead_minutes=10, auto_fetch=False)
            bot.news_guardian.load_from_cache()

            bot.bridge.get_open_positions = MagicMock(return_value=[MagicMock(ticket=501, symbol="XAUUSD", volume=0.05)])
            bot.bridge.close_position_partial = MagicMock(return_value=True)
            bot.bridge.get_ticket_closed_pnl = MagicMock(return_value=25.0)
            bot.persistence.save_position("DC_501", {
                "strategy": "DC_V2", "symbol": "XAUUSD", "broker_symbol": "XAUUSD",
                "ticket": 501, "direction": 1, "volume": 0.05,
                "entry_price": 2650.0, "sl_price": 2641.0, "tp1_price": 2660.8,
                "be_lock_price": 2653.6, "tp2_price": 2672.5, "be_applied": False,
            })

            # At 13:22 UTC (8 min before USD NFP at 13:30):
            # Default (close_before_news=False) must NOT kill open runners, while is_news_embargo blocks new entries
            bot.bridge.get_account_summary = MagicMock(return_value={"balance": 5000.0, "equity": 5025.0})
            bot._manage_active_positions(datetime(2026, 12, 4, 13, 22, tzinfo=timezone.utc), acct={"balance": 5000.0, "equity": 5025.0})
            bot.bridge.close_position_partial.assert_not_called()
            self.assertTrue(bot.news_guardian.is_news_embargo("XAUUSD", datetime(2026, 12, 4, 13, 22, tzinfo=timezone.utc))[0])

            # When close_before_news=True is explicitly enabled, it closes XAUUSD ticket 501
            from dataclasses import replace
            bot.cfg = replace(bot.cfg, news=replace(bot.cfg.news, close_before_news=True))
            bot._manage_active_positions(datetime(2026, 12, 4, 13, 22, tzinfo=timezone.utc), acct={"balance": 5000.0, "equity": 5025.0})
            bot.bridge.close_position_partial.assert_called_once_with(501, "XAUUSD", 0.05)

            # Now test Emergency Daily CB Flatten (-4.0% = $4,800 equity on $5,000 anchor)
            bot.persistence.save_position("FX_601", {
                "strategy": "LK_FX", "symbol": "EURUSD", "broker_symbol": "EURUSD",
                "ticket": 601, "direction": 1, "volume": 0.10,
                "entry_price": 1.1000, "sl_price": 1.0980,
                "tp1_price": 1.1050, "tp2_price": 1.1090, "tp3_price": 1.1150,
                "be_lock_price": 1.1010, "tp1_hit": False, "tp2_hit": False,
            })
            bot.bridge.get_open_positions = MagicMock(return_value=[MagicMock(ticket=601, symbol="EURUSD", volume=0.10)])
            bot.bridge.close_position_partial.reset_mock()
            bot.risk_guardian.reset_daily_if_new_day(datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc), 5000.0, 5000.0)
            bot._manage_active_positions(datetime(2026, 12, 4, 14, 0, tzinfo=timezone.utc), acct={"balance": 5000.0, "equity": 4795.0})
            bot.bridge.close_position_partial.assert_called_once_with(601, "EURUSD", 0.10)


if __name__ == "__main__":
    unittest.main()
