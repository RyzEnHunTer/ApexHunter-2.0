import csv
import os
import tempfile
import unittest
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

from apexhunter.core.audit_logger import MarketAuditLogger
from apexhunter.core.nightly_reconciler import ExpectedSignal, LiveDealRecord, NightlyReconciler


class TestAuditAndReconciler(unittest.TestCase):
    def test_audit_logger_writes_csv_and_file_log(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            al = MarketAuditLogger(log_dir=tmpdir)
            ts = datetime(2026, 12, 4, 14, 35, tzinfo=timezone.utc)
            al.log_evaluation(
                now_utc=ts,
                engine="DC_V2",
                symbol="XAUUSD",
                bar_time=datetime(2026, 12, 4, 14, 30, tzinfo=timezone.utc),
                decision="SKIPPED_NEWS_EMBARGO",
                reason="USD NFP 5m after",
                spread=0.35,
            )
            al.log_event("INFO", "Bot initialized cleanly", now_utc=ts)
            al.log_event("ERROR", "Sample MT5 order timeout", now_utc=ts)

            csv_path = os.path.join(tmpdir, "market_calculations_20261204.csv")
            log_path = os.path.join(tmpdir, "apexhunter_20261204.log")
            self.assertTrue(os.path.exists(csv_path))
            self.assertTrue(os.path.exists(log_path))

            with open(csv_path, "r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["decision"], "SKIPPED_NEWS_EMBARGO")
            self.assertEqual(rows[0]["symbol"], "XAUUSD")

    def test_nightly_reconciler_detects_matched_explained_missed_and_phantom(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            al = MarketAuditLogger(log_dir=tmpdir)
            d = date(2026, 12, 4)

            # Explained skip on NAS100 at 15:00 UTC due to Spread Shield
            al.log_evaluation(
                now_utc=datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc),
                engine="DC_V2",
                symbol="NAS100",
                bar_time=datetime(2026, 12, 4, 14, 55, tzinfo=timezone.utc),
                decision="SKIPPED_SPREAD_SHIELD",
                reason="Spread spike",
                spread=12.0,
            )
            # Log 1 error line
            al.log_event("ERROR", "Test transient disconnect", now_utc=datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc))

            expected = [
                # 1. Matched on XAUUSD at 14:35 UTC
                ExpectedSignal("DC_V2", "XAUUSD", 1, datetime(2026, 12, 4, 14, 35, tzinfo=timezone.utc), 2650.0, 2641.0, 2672.5),
                # 2. Explained skip on NAS100 at 15:00 UTC
                ExpectedSignal("DC_V2", "NAS100", -1, datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc), 20500.0, 20550.0, 20375.0),
                # 3. Missed bug on EURUSD at 15:30 UTC (no audit skip!)
                ExpectedSignal("LK_FX", "EURUSD", 1, datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc), 1.1000, 1.0980, 1.1150),
            ]
            live_deals = [
                # Matches XAUUSD
                LiveDealRecord(ticket=101, symbol="XAUUSD", direction=1, time_utc=datetime(2026, 12, 4, 14, 35, 1, tzinfo=timezone.utc), price=2650.1, volume=0.05, magic=202601),
                # Phantom trade on GBPUSD (not in expected!)
                LiveDealRecord(ticket=102, symbol="GBPUSD", direction=-1, time_utc=datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc), price=1.3000, volume=0.05, magic=202602),
            ]

            rec = NightlyReconciler(logs_dir=tmpdir)
            report = rec.reconcile(target_date=d, expected_signals=expected, live_deals=live_deals)

            self.assertEqual(report["status"], "BUG_DETECTED")
            self.assertEqual(report["counts"]["matched"], 1)
            self.assertEqual(report["counts"]["explained_skips"], 1)
            self.assertEqual(report["counts"]["missed_bugs"], 1)
            self.assertEqual(report["counts"]["phantom_bugs"], 1)
            self.assertEqual(report["counts"]["runtime_errors"], 1)
            self.assertTrue(os.path.exists(os.path.join(tmpdir, "reconcile_20261204.json")))
            self.assertTrue(os.path.exists(os.path.join(tmpdir, "reconcile_20261204.md")))

    def test_nightly_reconciler_green_when_all_matched_or_explained(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec = NightlyReconciler(logs_dir=tmpdir)
            d = date(2026, 12, 4)
            expected = [
                ExpectedSignal("DC_V2", "XAUUSD", 1, datetime(2026, 12, 4, 14, 35, tzinfo=timezone.utc), 2650.0, 2641.0, 2672.5),
            ]
            live_deals = [
                LiveDealRecord(ticket=101, symbol="XAUUSD", direction=1, time_utc=datetime(2026, 12, 4, 14, 35, 2, tzinfo=timezone.utc), price=2650.1, volume=0.05, magic=202601),
            ]
            report = rec.reconcile(target_date=d, expected_signals=expected, live_deals=live_deals)
            self.assertEqual(report["status"], "GREEN")
            self.assertEqual(report["counts"]["missed_bugs"], 0)
            self.assertEqual(report["counts"]["phantom_bugs"], 0)

    def test_replay_day_signals_on_synthetic_bars(self):
        idx = pd.date_range("2026-11-10 00:00", periods=450, freq="5min", tz="UTC")
        prices = 2650.0 + np.sin(np.arange(450) * 0.1) * 3.0
        df = pd.DataFrame({
            "open": prices - 0.3, "high": prices + 1.0,
            "low": prices - 1.0, "close": prices, "tick_volume": np.full(450, 100.0),
        }, index=idx)
        rec = NightlyReconciler()
        sigs = rec.replay_dc_day("XAUUSD", df, date(2026, 11, 11))
        self.assertIsInstance(sigs, list)


if __name__ == "__main__":
    unittest.main()
