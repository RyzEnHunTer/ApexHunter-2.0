import os
import tempfile
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from rich.console import Console

from apexhunter.cli import render_control_menu
from apexhunter.core.account_config import AccountConfigManager
from apexhunter.core.notifier import NotificationManager


class TestNotifierAndMenu(unittest.TestCase):
    def test_account_config_notification_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = AccountConfigManager(config_path=os.path.join(tmpdir, "accounts.json"))
            mgr.get_or_create("10001", balance=5000.0, server="Prop-Demo")
            mgr.update_notification_settings(
                "10001", platform="telegram", tg_token="123:ABC", tg_chat_id="987654"
            )
            mgr2 = AccountConfigManager(config_path=os.path.join(tmpdir, "accounts.json"))
            ncfg = mgr2.accounts["10001"]["notifications"]
            self.assertEqual(ncfg["active_platform"], "telegram")
            self.assertEqual(ncfg["telegram_bot_token"], "123:ABC")
            self.assertEqual(ncfg["telegram_chat_id"], "987654")

    def test_notification_manager_telegram_and_discord_payloads(self):
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_open:
            ok_tg, _ = NotificationManager.test_connection("telegram", "123:ABC", "987654")
            self.assertTrue(ok_tg)
            req_tg = mock_open.call_args[0][0]
            self.assertIn("api.telegram.org/bot123:ABC/sendMessage", req_tg.full_url)

            ok_dc, _ = NotificationManager.test_connection("discord", "https://discord.com/api/webhooks/1/abc")
            self.assertTrue(ok_dc)
            req_dc = mock_open.call_args[0][0]
            self.assertEqual(req_dc.full_url, "https://discord.com/api/webhooks/1/abc")

    def test_control_menu_displays_notification_option_and_status(self):
        buf = StringIO()
        con = Console(file=buf, force_terminal=False, width=100)
        cfg = {
            "account_lifecycle": "challenge",
            "current_phase": 1,
            "baseline_capital": 5000.0,
            "phase_start_balance": 5000.0,
            "phase_1_target_pct": 8.0,
            "phase_2_target_pct": 5.0,
            "normal_risk_pct": 1.0,
            "daily_cb_pct": 4.0,
            "max_floor_cb_pct": 8.5,
            "high_water_mark": 5000.0,
            "utc_offset": None,
            "notifications": {"active_platform": "telegram"},
        }
        render_control_menu("10001", "Prop-Server", cfg, 5000.0, 5000.0, 5000.0, console=con)
        out = buf.getvalue()
        self.assertIn("Configure Remote Notifications", out)
        self.assertIn("Telegram", out)

    def test_institutional_alert_methods_and_bot_surveillance_hooks(self):
        sent_urls = []
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        def fake_open(req, timeout=5, context=None):
            sent_urls.append(req.full_url)
            return mock_resp

        with patch("urllib.request.urlopen", side_effect=fake_open):
            nm = NotificationManager({
                "active_platform": "telegram",
                "telegram_bot_token": "999:XYZ",
                "telegram_chat_id": "55555",
            })
            nm.notify_startup("10001", "LIVE", 5000.0, 5000.0, 1.0, ["XAUUSD", "EURUSD"], server="The5ers")
            nm.notify_trade_entry("DC_V2", "XAUUSD", "XAUUSD.sc", "BUY", 0.1, 2650.0, 2640.0, 2675.0, 50.0, 1.0, 123, spread=0.2)
            nm.notify_trade_closed("DC_V2", "XAUUSD", 123, "TAKE PROFIT", 125.0, day_pnl=125.0, day_pnl_pct=2.5, daily_dd_pct=0.0, remaining_cushion=200.0, daily_cb_pct=4.0)
            nm.notify_circuit_breaker("daily", 4790.0, 4.0, 210.0, hard_limit_pct=5.0)
            nm.notify_challenge_passed("10001", 1, 8.0, 5410.0, 410.0, 8.2, is_final=False, server="The5ers")
            nm.notify_phase_transition("10001", "Phase 2", 5410.0, 5.0, 1.0, server="The5ers")
            nm.notify_news_shield_activated("USD NFP (10m before)")
            nm.notify_news_shield_lifted("USD NFP")
            nm.notify_daily_summary("2026-10-15", 5000.0, 5125.0, 5125.0, 125.0, 2.5, 0.0, 200.0, "PASS")
            nm.notify_nightly_reconcile({
                "status": "PASS",
                "date": "2026-10-15",
                "counts": {"expected": 2, "live_entries": 2, "matched": 2, "explained_skips": 0, "missed_bugs": 0, "phantom_bugs": 0, "runtime_errors": 0},
            })
            nm.notify_trading_paused("WEEKEND", "Market Close", "Sunday 22:05 UTC")
            nm.notify_trading_resumed("MARKET OPEN", "Resumed")
            nm.notify_weekend_close(0, 0.0)
            nm.notify_shutdown("User Stopped", 5125.0)
            nm.close(timeout=3.0)

        self.assertEqual(len(sent_urls), 14)

    def test_bot_surveillance_triggers_cb_news_and_milestone_once(self):
        from datetime import datetime, timedelta, timezone
        from apexhunter.bot import ApexHunterBot
        from apexhunter.core.news_guardian import EconomicEvent

        with tempfile.TemporaryDirectory() as tmpdir:
            bot = ApexHunterBot(
                paper_mode=True,
                state_file=os.path.join(tmpdir, "state.json"),
                log_dir=tmpdir,
                account_id="10001",
                account_cfg={
                    "server": "Prop-Server",
                    "account_lifecycle": "challenge",
                    "current_phase": 1,
                    "phase_start_balance": 5000.0,
                    "phase_1_target_pct": 8.0,
                },
            )
            bot.notifier = MagicMock()
            now_utc = datetime(2026, 10, 15, 12, 20, tzinfo=timezone.utc)
            bot.risk_guardian.reset_daily_if_new_day(now_utc, 5000.0, 5000.0)
            bot.news_guardian.events = [
                EconomicEvent(title="CPI m/m", country="USD", date_utc=now_utc + timedelta(minutes=10), impact="High")
            ]

            acct_pass = {"balance": 5450.0, "equity": 5450.0, "free_margin": 5450.0}
            bot._update_surveillance_alerts(now_utc, acct_pass)
            bot._update_surveillance_alerts(now_utc, acct_pass)
            bot.notifier.notify_news_shield_activated.assert_called_once()
            bot.notifier.notify_challenge_passed.assert_called_once()

            bot._update_surveillance_alerts(now_utc + timedelta(minutes=30), acct_pass)
            bot.notifier.notify_news_shield_lifted.assert_called_once()

            acct_cb = {"balance": 4700.0, "equity": 4700.0, "free_margin": 4700.0}
            bot._update_surveillance_alerts(now_utc + timedelta(minutes=31), acct_cb)
            bot._update_surveillance_alerts(now_utc + timedelta(minutes=32), acct_cb)
            bot.notifier.notify_circuit_breaker.assert_called_once()

    def test_bot_dispatches_session_active_and_pause_alerts(self):
        from datetime import datetime, timezone
        from apexhunter.bot import ApexHunterBot

        with tempfile.TemporaryDirectory() as tmpdir:
            bot = ApexHunterBot(
                paper_mode=True,
                state_file=os.path.join(tmpdir, "state.json"),
                log_dir=tmpdir,
            )
            bot.notifier = MagicMock()

            # Startup at 11:05 UTC (Tuesday) -> immediate ACTIVE session alert
            t_start = datetime(2026, 12, 8, 11, 5, tzinfo=timezone.utc)
            bot._update_session_notifications(t_start, is_startup=True)
            bot.notifier.notify_session.assert_called_once()

            # Repeated tick inside same 11:00 hour must not spam
            bot.notifier.reset_mock()
            bot._update_session_notifications(datetime(2026, 12, 8, 11, 40, tzinfo=timezone.utc))
            bot.notifier.notify_session.assert_not_called()

            # Crossing 12:00 UTC (NY FX Open) -> notifies ACTIVE NY FX session
            bot._update_session_notifications(datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc))
            bot.notifier.notify_session.assert_called_once()

            # Crossing 21:00 UTC -> PAUSED EOD / Asian session notification
            bot.notifier.reset_mock()
            bot._update_session_notifications(datetime(2026, 12, 8, 21, 0, tzinfo=timezone.utc))
            bot.notifier.notify_trading_paused.assert_called_once()


if __name__ == "__main__":
    unittest.main()
