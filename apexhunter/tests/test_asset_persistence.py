import os
import tempfile
import unittest

from apexhunter.core.asset_handler import AssetHandler
from apexhunter.core.persistence import BotPersistenceManager


class TestAssetAndPersistence(unittest.TestCase):
    def test_fuzzy_symbol_resolution(self):
        broker_symbols = ["GOLD.m", "USTEC.cash", "US30.pro", "EURUSD.raw", "pro.GBPUSD", "USDJPY+"]
        handler = AssetHandler(canonical_targets=["XAUUSD", "NAS100", "US30", "EURUSD", "GBPUSD", "USDJPY", "AUDJPY"])
        results = handler.resolve_from_list(broker_symbols)

        self.assertEqual(results["XAUUSD"].broker_symbol, "GOLD.m")
        self.assertEqual(results["NAS100"].broker_symbol, "USTEC.cash")
        self.assertEqual(results["US30"].broker_symbol, "US30.pro")
        self.assertEqual(results["EURUSD"].broker_symbol, "EURUSD.raw")
        self.assertEqual(results["GBPUSD"].broker_symbol, "pro.GBPUSD")
        self.assertEqual(results["USDJPY"].broker_symbol, "USDJPY+")
        self.assertEqual(results["AUDJPY"].status, "DISABLED_BY_BROKER")

    def test_arbitrary_unknown_broker_suffixes_and_prefixes(self):
        """Any unknown prop-firm suffix/prefix (.sc, .stp, -ECN, _Z, #, .f, .zero) must resolve."""
        broker_symbols = [
            "XAUEUR",         # Must NOT map to XAUUSD
            "GOLD.f",
            "#USTEC.stp",
            "DJ30.zero",
            "EURUSD.sc",
            "GBPUSD-ECN",
            "AUDUSD_Z",
            "USDJPY.x",
            "USDCAD_micro",
            "AUDJPY.r",
        ]
        handler = AssetHandler()
        results = handler.resolve_from_list(broker_symbols)
        self.assertEqual(results["XAUUSD"].broker_symbol, "GOLD.f")
        self.assertEqual(results["NAS100"].broker_symbol, "#USTEC.stp")
        self.assertEqual(results["US30"].broker_symbol, "DJ30.zero")
        self.assertEqual(results["EURUSD"].broker_symbol, "EURUSD.sc")
        self.assertEqual(results["GBPUSD"].broker_symbol, "GBPUSD-ECN")
        self.assertEqual(results["AUDUSD"].broker_symbol, "AUDUSD_Z")
        self.assertEqual(results["USDJPY"].broker_symbol, "USDJPY.x")
        self.assertEqual(results["USDCAD"].broker_symbol, "USDCAD_micro")
        self.assertEqual(results["AUDJPY"].broker_symbol, "AUDJPY.r")

        # Verify XAUEUR alone does NOT falsely resolve to XAUUSD
        res_bad = AssetHandler(["XAUUSD"]).resolve_from_list(["XAUEUR", "XAUGBP"])
        self.assertEqual(res_bad["XAUUSD"].status, "DISABLED_BY_BROKER")

    def test_atomic_persistence_save_and_reload(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "state.json")
            pm = BotPersistenceManager(state_file_path=path)
            pm.save_position("DC_XAUUSD_1", {"symbol": "XAUUSD", "direction": "BUY", "sl": 2640.0})
            loaded = pm.load_state()
            self.assertIn("DC_XAUUSD_1", loaded["open_positions"])
            self.assertEqual(loaded["open_positions"]["DC_XAUUSD_1"]["direction"], "BUY")


if __name__ == "__main__":
    unittest.main()
