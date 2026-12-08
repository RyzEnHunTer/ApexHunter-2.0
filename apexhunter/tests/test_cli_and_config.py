import os
import tempfile
import unittest
from io import StringIO

from datetime import datetime, timezone
from rich.console import Console

from apexhunter.cli import build_live_status_line, render_control_menu
from apexhunter.core.account_config import AccountConfigManager


class TestCliAndAccountConfig(unittest.TestCase):
    def test_account_config_create_update_and_reload(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "accounts.json")
            mgr = AccountConfigManager(config_path=cfg_path)
            acct = mgr.get_or_create("99001122", balance=5000.0, server="The5ers-Live")
            self.assertEqual(acct["server"], "The5ers-Live")
            self.assertEqual(acct["baseline_capital"], 5000.0)
            self.assertEqual(acct["normal_risk_pct"], 1.0)
            self.assertEqual(acct["daily_cb_pct"], 4.0)
            self.assertEqual(acct["max_floor_cb_pct"], 8.5)

            mgr.update_risk_settings("99001122", normal_risk_pct=1.25, daily_cb_pct=4.5, max_floor_cb_pct=9.0)
            mgr.advance_phase("99001122", phase="2", new_start_balance=5400.0)

            mgr2 = AccountConfigManager(config_path=cfg_path)
            reloaded = mgr2.accounts["99001122"]
            self.assertEqual(reloaded["normal_risk_pct"], 1.25)
            self.assertEqual(reloaded["daily_cb_pct"], 4.5)
            self.assertEqual(reloaded["max_floor_cb_pct"], 9.0)
            self.assertEqual(reloaded["current_phase"], 2)
            self.assertEqual(reloaded["phase_start_balance"], 5400.0)

    def test_render_control_menu_outputs_dashboard(self):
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
            "high_water_mark": 5911.0,
            "utc_offset": 2,
        }
        render_control_menu(
            acc_id="99001122",
            server="PropFirm-Server",
            cfg=cfg,
            balance=5911.0,
            equity=5911.0,
            free_margin=5911.0,
            console=con,
        )
        out = buf.getvalue()
        self.assertIn("APEXHUNTER 2.0", out)
        self.assertIn("99001122", out)
        self.assertIn("PropFirm-Server", out)
        self.assertIn("DC Pure V2", out)
        self.assertIn("LK Forex", out)
        self.assertIn("PROP FIRM TARGET MILESTONE", out)

    def test_build_live_status_line(self):
        line = build_live_status_line(
            tick_idx=1,
            paper_mode=False,
            now_utc=datetime(2026, 11, 11, 14, 32, 10, tzinfo=timezone.utc),
            equity=5911.0,
            xau_quote=(2650.0, 2650.25),
            nas_quote=(20500.0, 20501.5),
            open_pos_labels=["XAUUSD BUY"],
        )
        txt = line.plain
        self.assertIn("APEXHUNTER 2.0", txt)
        self.assertIn("[LIVE]", txt)
        self.assertIn("14:32:10 UTC", txt)
        self.assertIn("Eq: $5,911.00", txt)
        self.assertIn("[POS: XAUUSD BUY]", txt)


if __name__ == "__main__":
    unittest.main()
