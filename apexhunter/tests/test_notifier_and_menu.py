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


if __name__ == "__main__":
    unittest.main()
