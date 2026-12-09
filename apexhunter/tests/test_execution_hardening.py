import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pandas as pd

from apexhunter.bot import ApexHunterBot, split_fx_order_tiers
from apexhunter.config import ApexHunterConfig
from apexhunter.core.lk_forex import LKForexSignal
from apexhunter.core.mt5_bridge import MT5Bridge
from apexhunter.core.nightly_reconciler import ExpectedSignal, LiveDealRecord, NightlyReconciler


def _dummy_m5_df(bars: int = 350, price: float = 1.1000, step: float = 0.0001, range_pad: float = 0.0003) -> pd.DataFrame:
    idx = pd.date_range("2026-10-01 00:00", periods=bars, freq="5min", tz="UTC")
    close = price + np.arange(bars) * step
    return pd.DataFrame(
        {
            "open": close - step,
            "high": close + range_pad,
            "low": close - range_pad,
            "close": close,
            "tick_volume": 100.0,
        },
        index=idx,
    )


class TestExecutionHardening(unittest.TestCase):
    def test_split_fx_order_tiers_handles_micro_and_standard_lots(self):
        tiers = ((2.5, 0.30), (4.5, 0.30), (7.5, 0.40))
        tp_prices = [1.1025, 1.1045, 1.1075]

        # 0.01 lot -> single ticket at TP1
        s1 = split_fx_order_tiers(0.01, tp_prices, tiers, volume_min=0.01, volume_step=0.01)
        self.assertEqual(len(s1), 1)
        self.assertAlmostEqual(s1[0][0], 0.01)
        self.assertAlmostEqual(s1[0][1], 1.1025)

        # 0.02 lots -> 2 tickets (TP1 + TP3)
        s2 = split_fx_order_tiers(0.02, tp_prices, tiers, volume_min=0.01, volume_step=0.01)
        self.assertEqual(len(s2), 2)
        self.assertAlmostEqual(sum(v for v, _ in s2), 0.02)
        self.assertAlmostEqual(s2[1][1], 1.1075)

        # 0.10 lots -> 3 tickets summing exactly to 0.10
        s3 = split_fx_order_tiers(0.10, tp_prices, tiers, volume_min=0.01, volume_step=0.01)
        self.assertEqual(len(s3), 3)
        self.assertAlmostEqual(sum(v for v, _ in s3), 0.10)
        self.assertEqual([tp for _, tp in s3], tp_prices)

    def test_lk_fx_3_split_places_3_tickets_moves_be_on_t1_close_and_counts_1_loss(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bot = ApexHunterBot(
                config=ApexHunterConfig(),
                paper_mode=False,
                state_file=os.path.join(tmpdir, "state.json"),
                log_dir=tmpdir,
            )
            bot.cfg = ApexHunterConfig()
            now_utc = datetime(2026, 12, 8, 12, 5, tzinfo=timezone.utc)
            bot.risk_guardian.reset_daily_if_new_day(now_utc, 5000.0, 5000.0)
            bot.bridge.get_account_summary = MagicMock(return_value={"balance": 5000.0, "equity": 5000.0})
            bot.bridge.get_symbol_tick = MagicMock(return_value=(1.1000, 1.1001))
            bot.bridge.get_symbol_specs = MagicMock(return_value={
                "digits": 5, "point": 0.00001, "tick_size": 0.00001, "tick_value": 1.0,
                "volume_min": 0.01, "volume_step": 0.01, "volume_max": 100.0,
            })
            bot.bridge.place_market_order = MagicMock(side_effect=[701, 702, 703])
            bot.bridge.modify_sl_tp = MagicMock(return_value=True)
            bot.notifier = MagicMock()

            sig = LKForexSignal(
                symbol="EURUSD", direction=1, bar_time=now_utc, entry_price=1.1001,
                sl_price=1.0951, risk_distance=0.0050, tp1_price=1.1126,
                tp2_price=1.1226, tp3_price=1.1376, be_lock_price=1.1026,
                weekly_bias="bullish", reason="Test 3-split",
            )
            bot._execute_fx_signal(now_utc, sig, "EURUSD", {"balance": 5000.0, "equity": 5000.0}, _dummy_m5_df())

            self.assertEqual(bot.bridge.place_market_order.call_count, 3)
            st = bot.persistence.load_state()["open_positions"]
            self.assertEqual(len(st), 1)
            gid, pos = next(iter(st.items()))
            self.assertEqual(pos["tickets"], [701, 702, 703])

            # 1) Simulate TP1 (#701) filled on broker server -> #702 & #703 must move SL to be_lock_price
            bot.bridge.get_open_positions = MagicMock(return_value=[
                SimpleNamespace(ticket=702, symbol="EURUSD", magic=bot.cfg.fx.magic_number),
                SimpleNamespace(ticket=703, symbol="EURUSD", magic=bot.cfg.fx.magic_number),
            ])
            bot.bridge.get_ticket_closed_pnl = MagicMock(return_value=37.50)
            bot._manage_active_positions(now_utc)

            self.assertEqual(bot.bridge.modify_sl_tp.call_count, 2)
            modified_tickets = {c.args[0] for c in bot.bridge.modify_sl_tp.call_args_list}
            self.assertEqual(modified_tickets, {702, 703})
            self.assertTrue(bot.persistence.load_state()["open_positions"][gid]["be_applied"])
            self.assertEqual(bot.risk_guardian.account_consec_daily_losses, 0)

            # 2) Simulate separate full-SL stop out of a fresh 3-split group -> counts as ONLY 1 loss
            bot.persistence.save_position("FX_801", {
                "strategy": "LK_FX", "symbol": "GBPUSD", "broker_symbol": "GBPUSD",
                "ticket": 801, "tickets": [801, 802, 803],
                "ticket_tps": [1.26, 1.27, 1.28], "ticket_vols": [0.03, 0.03, 0.04],
                "direction": 1, "volume": 0.10, "entry_price": 1.25, "sl_price": 1.245,
                "tp1_price": 1.26, "tp2_price": 1.27, "tp3_price": 1.28,
                "be_lock_price": 1.2525, "be_applied": False,
                "closed_tickets": [], "closed_pnl_accum": 0.0,
            })
            bot.bridge.get_ticket_closed_pnl = MagicMock(side_effect=lambda tk: {801: -15.0, 802: -15.0, 803: -20.0}[tk])
            bot._manage_active_positions(now_utc)
            self.assertEqual(bot.risk_guardian.account_consec_daily_losses, 1)
            self.assertEqual(bot.risk_guardian.symbol_consecutive_losses.get("GBPUSD"), 1)

    def test_dc_be_retry_latch_recovers_after_failed_modify_even_on_pullback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bot = ApexHunterBot(
                config=ApexHunterConfig(),
                paper_mode=False,
                state_file=os.path.join(tmpdir, "state.json"),
                log_dir=tmpdir,
            )
            bot.persistence.save_position("DC_901", {
                "strategy": "DC_V2", "symbol": "XAUUSD", "broker_symbol": "XAUUSD",
                "ticket": 901, "tickets": [901], "direction": 1, "volume": 0.10,
                "entry_price": 2650.0, "sl_price": 2640.0, "tp1_price": 2662.0,
                "be_lock_price": 2654.2, "tp2_price": 2675.0, "be_applied": False,
            })
            pos = bot.persistence.load_state()["open_positions"]["DC_901"]

            # 1) Price hits TP1 (2662.5 >= 2662.0), modify_sl_tp fails transiently -> latches be_triggered=True
            bot.bridge.modify_sl_tp = MagicMock(return_value=False)
            bot.manage_position_tick("DC_901", pos, current_bid=2662.5, current_ask=2662.7)
            saved = bot.persistence.load_state()["open_positions"]["DC_901"]
            self.assertFalse(saved["be_applied"])
            self.assertTrue(saved["be_triggered"])

            # 2) Next tick pulls back slightly to 2660.0 (below TP1, still above be_lock), retry succeeds!
            bot.bridge.modify_sl_tp = MagicMock(return_value=True)
            bot.manage_position_tick("DC_901", saved, current_bid=2660.0, current_ask=2660.2)
            saved2 = bot.persistence.load_state()["open_positions"]["DC_901"]
            self.assertTrue(saved2["be_applied"])
            bot.bridge.modify_sl_tp.assert_called_once_with(901, 2654.2, 2675.0)

    def test_nightly_reconciler_deduplicates_split_fx_entry_deals(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec = NightlyReconciler(logs_dir=tmpdir)
            t0 = datetime(2026, 12, 8, 12, 5, tzinfo=timezone.utc)
            raw_deals = [
                LiveDealRecord(701, "EURUSD", 1, t0, 1.1001, 0.03, 202602),
                LiveDealRecord(702, "EURUSD", 1, t0, 1.1001, 0.03, 202602),
                LiveDealRecord(703, "EURUSD", 1, t0, 1.1001, 0.04, 202602),
            ]
            grouped = NightlyReconciler.condense_split_deals(raw_deals)
            self.assertEqual(len(grouped), 1)
            self.assertAlmostEqual(grouped[0].volume, 0.10)

            exp = [ExpectedSignal("LK_FX", "EURUSD", 1, t0, 1.1001, 1.0951, 1.1376)]
            report = rec.reconcile(date(2026, 12, 8), exp, raw_deals)
            self.assertEqual(report["status"], "GREEN")
            self.assertEqual(report["counts"]["phantom_bugs"], 0)
            self.assertEqual(report["counts"]["matched"], 1)

    def test_3_split_eurusd_counts_as_1_open_fx_slot_not_3(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bot = ApexHunterBot(
                config=ApexHunterConfig(),
                paper_mode=False,
                state_file=os.path.join(tmpdir, "state.json"),
                log_dir=tmpdir,
            )
            bot.persistence.save_position("FX_701", {
                "strategy": "LK_FX", "symbol": "EURUSD", "broker_symbol": "EURUSD",
                "ticket": 701, "tickets": [701, 702, 703], "is_split_group": True,
                "direction": 1, "volume": 0.10, "entry_price": 1.10, "sl_price": 1.095,
                "tp1_price": 1.1125, "tp2_price": 1.1225, "tp3_price": 1.1375,
                "be_lock_price": 1.1025,
            })
            bot.bridge.get_open_positions = MagicMock(return_value=[
                SimpleNamespace(ticket=701, symbol="EURUSD", magic=bot.cfg.fx.magic_number),
                SimpleNamespace(ticket=702, symbol="EURUSD", magic=bot.cfg.fx.magic_number),
                SimpleNamespace(ticket=703, symbol="EURUSD", magic=bot.cfg.fx.magic_number),
            ])
            open_fx_count = bot._count_open_fx_groups()
            self.assertEqual(open_fx_count, 1)
            self.assertTrue(bot.can_open_fx_trade(open_fx_count))

    def test_dc_v2_actual_fill_calibration_syncs_server_tp2(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bot = ApexHunterBot(
                config=ApexHunterConfig(),
                paper_mode=False,
                state_file=os.path.join(tmpdir, "state.json"),
                log_dir=tmpdir,
            )
            from apexhunter.core.dc_pure_v2 import DCPureSignal
            now_utc = datetime(2026, 12, 8, 14, 5, tzinfo=timezone.utc)
            bot.risk_guardian.reset_daily_if_new_day(now_utc, 5000.0, 5000.0)
            bot.bridge.get_symbol_tick = MagicMock(return_value=(2650.0, 2650.2))
            bot.bridge.get_symbol_specs = MagicMock(return_value={
                "digits": 2, "point": 0.01, "tick_size": 0.01, "tick_value": 1.0,
                "volume_min": 0.01, "volume_step": 0.01, "volume_max": 100.0,
            })
            bot.bridge.place_market_order = MagicMock(return_value=991)
            # Simulated +2.00 positive/negative fill slippage vs quote 2650.20
            bot.bridge.get_position_snapshot = MagicMock(return_value={
                "price_open": 2652.20, "sl": 2640.20, "tp": 2675.20, "volume": 0.05,
            })
            bot.bridge.modify_sl_tp = MagicMock(return_value=True)
            sig = DCPureSignal(
                symbol="XAUUSD", direction=1, bar_time=now_utc, close_price=2650.0,
                sl_distance=10.0, tp1_distance=12.0, be_lock_distance=4.0, tp2_distance=25.0,
                adx_1h=25.0, stretch_ratio=0.8, bars_since_1h_flip=8, reason="Test slippage sync",
            )
            bot._execute_dc_signal(
                now_utc, sig, "XAUUSD", {"balance": 5000.0, "equity": 5000.0},
                _dummy_m5_df(price=2650.0, step=0.5, range_pad=2.0),
            )
            pos = bot.persistence.load_state()["open_positions"]["DC_991"]
            self.assertAlmostEqual(pos["tp2_price"], 2677.20)
            bot.bridge.modify_sl_tp.assert_called_once_with(991, 2640.20, 2677.20)

    def test_default_logs_dir_aligned_between_bot_reconciler_and_news_naive_dt(self):
        from apexhunter.core.account_config import AccountConfigManager
        from apexhunter.core.news_guardian import EconomicEvent, NewsGuardian
        from apexhunter.core.persistence import BotPersistenceManager

        pm = BotPersistenceManager()
        rec = NightlyReconciler()
        am = AccountConfigManager()
        self.assertEqual(os.path.dirname(pm.state_file_path), rec.logs_dir)
        self.assertEqual(os.path.dirname(am.config_path), rec.logs_dir)

        with tempfile.TemporaryDirectory() as tmpdir:
            ng = NewsGuardian(cache_dir=tmpdir, auto_fetch=False)
            ev_t = datetime(2026, 12, 8, 13, 30, tzinfo=timezone.utc)
            ng.events = [EconomicEvent("US CPI", "USD", ev_t, "High")]
            upcoming = ng.get_upcoming_events(now_utc=datetime(2026, 12, 8, 13, 0), hours_ahead=1)
            self.assertEqual(len(upcoming), 1)

    def test_resample_m15_excludes_incomplete_trailing_bar_and_dual_tf_waits_for_close(self):
        from unittest.mock import patch
        from apexhunter.core.lk_forex import LKForexEngine

        eng = LKForexEngine()
        # 12 bars (07:00..07:55) -> 4 complete M15 bars
        df12 = _dummy_m5_df(bars=12)
        self.assertEqual(len(LKForexEngine.resample_m15(df12)), 4)

        # 13 bars (07:00..08:00) & 14 bars (07:00..08:05) -> 08:00 M15 is incomplete -> still 4
        df13 = _dummy_m5_df(bars=13)
        df14 = _dummy_m5_df(bars=14)
        self.assertEqual(len(LKForexEngine.resample_m15(df13)), 4)
        self.assertEqual(len(LKForexEngine.resample_m15(df14)), 4)

        # 15 bars (07:00..08:10) -> 08:00..08:15 completed -> 5 M15 bars
        df15 = _dummy_m5_df(bars=15)
        self.assertEqual(len(LKForexEngine.resample_m15(df15)), 5)

        # Dual-TF must NOT evaluate M15 when latest closed M5 bar is :00 or :05 (incomplete M15)
        df100 = _dummy_m5_df(bars=97)  # 00:00..08:00 -> ends at :00 (incomplete M15)
        with patch.object(eng, "evaluate_latest_bar", return_value=None) as spy_eval:
            eng.evaluate_dual_timeframe("USDCAD", df100)
            self.assertEqual(spy_eval.call_count, 1)  # M5 only, M15 skipped

        df99 = _dummy_m5_df(bars=99)  # 00:00..08:10 -> ends at :10 (completes 08:00 M15)
        with patch.object(eng, "evaluate_latest_bar", return_value=None) as spy_eval:
            eng.evaluate_dual_timeframe("USDCAD", df99)
            self.assertEqual(spy_eval.call_count, 2)  # Both M5 and completed M15 evaluated

    def test_spread_guardian_respects_broker_fx_baseline_while_blocking_spikes(self):
        from apexhunter.core.spread_guardian import DynamicSpreadGuardian

        sg = DynamicSpreadGuardian()
        for _ in range(25):
            sg.record_spread("USDJPY", bid=160.700, ask=160.725)
            sg.record_spread("GBPUSD", bid=1.29850, ask=1.29866)

        # Normal broker spreads from VPS Dec 8 must PASS despite tight 5M ATR
        ok_jpy, _ = sg.is_spread_acceptable(
            "USDJPY", bid=160.700, ask=160.726, sl_distance=0.160, atr_5m=0.040, point_size=0.001,
        )
        ok_gbp, _ = sg.is_spread_acceptable(
            "GBPUSD", bid=1.29850, ask=1.29867, sl_distance=0.00205, atr_5m=0.00048, point_size=0.00001,
        )
        self.assertTrue(ok_jpy)
        self.assertTrue(ok_gbp)

        # Genuine spread spikes (>2.5x median) or tight SL ratio (>30% SL) must still BLOCK
        spike_jpy, _ = sg.is_spread_acceptable(
            "USDJPY", bid=160.700, ask=160.765, sl_distance=0.400, atr_5m=0.040, point_size=0.001,
        )
        tight_sl_jpy, _ = sg.is_spread_acceptable(
            "USDJPY", bid=160.700, ask=160.726, sl_distance=0.050, atr_5m=0.040, point_size=0.001,
        )
        self.assertFalse(spike_jpy)
        self.assertFalse(tight_sl_jpy)

    def test_log_skip_once_preserves_explicit_bar_time(self):
        import csv

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "state.json")
            log_dir = os.path.join(tmpdir, "logs")
            bot = ApexHunterBot(config=ApexHunterConfig(), paper_mode=True, state_file=state_path, log_dir=log_dir)
            sig_bar = datetime(2026, 12, 8, 16, 40, tzinfo=timezone.utc)
            now_utc = datetime(2026, 12, 8, 16, 45, 4, tzinfo=timezone.utc)
            bot._log_skip_once(now_utc, "LK_FX", "USDJPY", "SKIPPED_SPREAD_SHIELD", "Test", bar_time=sig_bar)

            csv_path = os.path.join(log_dir, "market_calculations_20261208.csv")
            with open(csv_path, "r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["bar_time_utc"], sig_bar.isoformat())


if __name__ == "__main__":
    unittest.main()
