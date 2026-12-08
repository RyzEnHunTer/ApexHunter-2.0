"""Nightly End-of-Day Reconciler & Live Bot Bug Detector for ApexHunter 2.0.

Runs at market close (21:05 UTC) or on-demand via `--reconcile [YYYY-MM-DD]`:
1. Replays both DC Pure V2 and LK Forex (M5+M15) from closed MT5 bars for target_date.
2. Compares expected signals against actual MT5 live entry deals + `market_calculations_YYYYMMDD.csv`.
3. Flags BUG_MISSED_SIGNAL, BUG_PHANTOM_TRADE, and ERROR_LOG_DETECTED entries.
4. Saves forensic reports to `logs/reconcile_YYYYMMDD.json` and `logs/reconcile_YYYYMMDD.md`.
"""

import csv
import json
import os
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pandas as pd

from apexhunter.config import ApexHunterConfig
from apexhunter.core.asset_handler import AssetHandler
from apexhunter.core.dc_pure_v2 import DCPureV2Engine
from apexhunter.core.lk_forex import LKForexEngine
from apexhunter.core.mt5_bridge import MT5_AVAILABLE, MT5Bridge, mt5


@dataclass(frozen=True)
class ExpectedSignal:
    engine: str
    symbol: str
    direction: int
    exec_time_utc: datetime
    entry_price: float
    sl_price: float
    tp_price: float


@dataclass(frozen=True)
class LiveDealRecord:
    ticket: int
    symbol: str
    direction: int
    time_utc: datetime
    price: float
    volume: float
    magic: int


class NightlyReconciler:
    """Compares expected strategy signals vs live MT5 executions to detect bot bugs."""

    def __init__(self, config: Optional[ApexHunterConfig] = None, logs_dir: Optional[str] = None):
        self.cfg = config or ApexHunterConfig()
        if logs_dir is None:
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            logs_dir = os.path.join(root, "logs")
        self.logs_dir = os.path.abspath(logs_dir)
        os.makedirs(self.logs_dir, exist_ok=True)
        self.dc_engine = DCPureV2Engine(self.cfg.dc)
        self.fx_engine = LKForexEngine(self.cfg.fx)

    def replay_dc_day(self, symbol: str, df_m5_utc: pd.DataFrame, target_date: date) -> List[ExpectedSignal]:
        """Replay closed-bar DC Pure V2 signals whose exec_time falls on target_date in O(N)."""
        if df_m5_utc is None or len(df_m5_utc) < 60:
            return []
        prep = self.dc_engine.prepare_data(df_m5_utc)
        out: List[ExpectedSignal] = []
        for idx in range(4, len(prep) + 1):
            bar_t = prep.index[idx - 1].to_pydatetime()
            exec_t = bar_t + timedelta(minutes=5)
            if exec_t.date() != target_date:
                continue
            sig = self.dc_engine.evaluate_latest_bar(symbol, prep.iloc[idx - 4 : idx])
            if sig is not None:
                sl_p = sig.close_price - sig.sl_distance if sig.direction == 1 else sig.close_price + sig.sl_distance
                tp_p = sig.close_price + sig.tp2_distance if sig.direction == 1 else sig.close_price - sig.tp2_distance
                out.append(ExpectedSignal(
                    engine="DC_V2",
                    symbol=sig.symbol,
                    direction=sig.direction,
                    exec_time_utc=exec_t,
                    entry_price=sig.close_price,
                    sl_price=sl_p,
                    tp_price=tp_p,
                ))
        return out

    def replay_fx_day(self, symbol: str, df_m5_utc: pd.DataFrame, target_date: date) -> List[ExpectedSignal]:
        """Replay LK Forex dual-TF signals on target_date in a single O(N) pass."""
        if df_m5_utc is None or len(df_m5_utc) < 120:
            return []
        sigs_m5 = self.fx_engine.scan_prepared_signals(
            symbol, df_m5_utc, fvg_window_sec=self.cfg.fx.fvg_window_sec, target_date=target_date,
        )
        df_m15 = self.fx_engine.resample_m15(df_m5_utc)
        sigs_m15 = self.fx_engine.scan_prepared_signals(
            symbol, df_m15, fvg_window_sec=10800, target_date=target_date,
        )

        combined = sorted(
            [(s, 5) for s in sigs_m5] + [(s, 15) for s in sigs_m15],
            key=lambda x: (x[0].bar_time, x[1]),
        )
        out: List[ExpectedSignal] = []
        last_entry: Optional[datetime] = None
        for sig, tf_min in combined:
            sig_utc = sig.bar_time.astimezone(timezone.utc)
            if last_entry is not None and (sig_utc - last_entry).total_seconds() < 3600:
                continue
            last_entry = sig_utc
            out.append(ExpectedSignal(
                engine="LK_FX",
                symbol=symbol,
                direction=sig.direction,
                exec_time_utc=sig_utc + timedelta(minutes=tf_min),
                entry_price=sig.entry_price,
                sl_price=sig.sl_price,
                tp_price=sig.tp3_price,
            ))
        return out

    def _load_audit_skips(self, target_date: date) -> List[Dict[str, str]]:
        csv_path = os.path.join(self.logs_dir, f"market_calculations_{target_date.strftime('%Y%m%d')}.csv")
        if not os.path.exists(csv_path):
            return []
        with open(csv_path, "r", encoding="utf-8") as f:
            return [r for r in csv.DictReader(f) if str(r.get("decision", "")).startswith("SKIPPED_")]

    def _load_runtime_errors(self, target_date: date) -> List[str]:
        log_path = os.path.join(self.logs_dir, f"apexhunter_{target_date.strftime('%Y%m%d')}.log")
        if not os.path.exists(log_path):
            return []
        with open(log_path, "r", encoding="utf-8") as f:
            return [line.strip() for line in f if "[ERROR]" in line]

    @staticmethod
    def _is_explained_by_audit(exp: ExpectedSignal, skips: List[Dict[str, str]], asset_handler: Optional[AssetHandler]) -> Optional[str]:
        for row in skips:
            r_sym = row.get("symbol", "")
            canon_r = asset_handler.broker_to_canonical.get(r_sym, r_sym) if asset_handler else r_sym
            if canon_r != exp.symbol and r_sym != exp.symbol:
                continue
            try:
                r_dt = datetime.fromisoformat(row["timestamp_utc"]).astimezone(timezone.utc)
            except Exception:
                continue
            if abs((r_dt - exp.exec_time_utc).total_seconds()) <= 600:
                return f"{row.get('decision')}: {row.get('reason')}"
        return None

    def fetch_live_deals_for_date(
        self,
        bridge: MT5Bridge,
        target_date: date,
        asset_handler: Optional[AssetHandler] = None,
    ) -> List[LiveDealRecord]:
        if not (MT5_AVAILABLE and bridge.connected):
            return []
        t0 = datetime(target_date.year, target_date.month, target_date.day, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(days=1)
        offset_h = bridge.get_effective_utc_offset(ref_utc=t0)
        deals = mt5.history_deals_get(t0 + timedelta(hours=offset_h), t1 + timedelta(hours=offset_h))
        if not deals:
            return []

        valid_magics = {self.cfg.dc.magic_number, self.cfg.fx.magic_number}
        out: List[LiveDealRecord] = []
        for d in deals:
            if d.magic not in valid_magics or d.entry != 0:  # DEAL_ENTRY_IN only
                continue
            dt_utc = datetime.fromtimestamp(d.time, tz=timezone.utc) - timedelta(hours=offset_h)
            canon = asset_handler.broker_to_canonical.get(d.symbol, d.symbol) if asset_handler else d.symbol
            out.append(LiveDealRecord(
                ticket=int(d.position_id or d.ticket),
                symbol=canon,
                direction=1 if d.type == 0 else -1,
                time_utc=dt_utc,
                price=float(d.price),
                volume=float(d.volume),
                magic=int(d.magic),
            ))
        return out

    @staticmethod
    def condense_split_deals(live_deals: List[LiveDealRecord], window_sec: float = 60.0) -> List[LiveDealRecord]:
        """Group split server-side tickets (e.g., 3-way LK FX) from the same signal into 1 logical trade."""
        ordered = sorted(live_deals, key=lambda d: d.time_utc)
        grouped: List[LiveDealRecord] = []
        for deal in ordered:
            merged = False
            for i, prev in enumerate(grouped):
                if (
                    prev.symbol == deal.symbol
                    and prev.direction == deal.direction
                    and prev.magic == deal.magic
                    and abs((deal.time_utc - prev.time_utc).total_seconds()) <= window_sec
                ):
                    grouped[i] = LiveDealRecord(
                        ticket=prev.ticket,
                        symbol=prev.symbol,
                        direction=prev.direction,
                        time_utc=prev.time_utc,
                        price=prev.price,
                        volume=round(prev.volume + deal.volume, 4),
                        magic=prev.magic,
                    )
                    merged = True
                    break
            if not merged:
                grouped.append(deal)
        return grouped

    def reconcile(
        self,
        target_date: date,
        expected_signals: List[ExpectedSignal],
        live_deals: List[LiveDealRecord],
        asset_handler: Optional[AssetHandler] = None,
    ) -> Dict[str, Any]:
        """Compare expected strategy signals vs live MT5 deals and emit forensic report."""
        live_deals = self.condense_split_deals(live_deals)
        skips = self._load_audit_skips(target_date)
        runtime_errors = self._load_runtime_errors(target_date)

        matched: List[Dict[str, Any]] = []
        explained_skips: List[Dict[str, Any]] = []
        missed_bugs: List[Dict[str, Any]] = []
        used_deals = set()

        for exp in expected_signals:
            found_idx = None
            for idx, deal in enumerate(live_deals):
                if idx in used_deals:
                    continue
                if deal.symbol == exp.symbol and deal.direction == exp.direction:
                    if abs((deal.time_utc - exp.exec_time_utc).total_seconds()) <= 600:
                        found_idx = idx
                        break
            if found_idx is not None:
                used_deals.add(found_idx)
                d_rec = live_deals[found_idx]
                matched.append({
                    "engine": exp.engine, "symbol": exp.symbol, "direction": exp.direction,
                    "expected_time": exp.exec_time_utc.isoformat(), "live_time": d_rec.time_utc.isoformat(),
                    "ticket": d_rec.ticket, "live_price": d_rec.price,
                })
            else:
                skip_reason = self._is_explained_by_audit(exp, skips, asset_handler)
                if skip_reason:
                    explained_skips.append({
                        "engine": exp.engine, "symbol": exp.symbol,
                        "expected_time": exp.exec_time_utc.isoformat(), "skip_reason": skip_reason,
                    })
                else:
                    missed_bugs.append({
                        "type": "BUG_MISSED_SIGNAL", "engine": exp.engine, "symbol": exp.symbol,
                        "direction": exp.direction, "expected_time": exp.exec_time_utc.isoformat(),
                    })

        phantom_bugs = [
            {
                "type": "BUG_PHANTOM_TRADE", "ticket": d.ticket, "symbol": d.symbol,
                "direction": d.direction, "live_time": d.time_utc.isoformat(), "price": d.price,
            }
            for idx, d in enumerate(live_deals) if idx not in used_deals
        ]

        has_bug = bool(missed_bugs or phantom_bugs or runtime_errors)
        report = {
            "date": target_date.isoformat(),
            "status": "BUG_DETECTED" if has_bug else "GREEN",
            "counts": {
                "expected": len(expected_signals),
                "live_entries": len(live_deals),
                "matched": len(matched),
                "explained_skips": len(explained_skips),
                "missed_bugs": len(missed_bugs),
                "phantom_bugs": len(phantom_bugs),
                "runtime_errors": len(runtime_errors),
            },
            "matched": matched,
            "explained_skips": explained_skips,
            "missed_bugs": missed_bugs,
            "phantom_bugs": phantom_bugs,
            "runtime_errors": runtime_errors,
        }

        tag = target_date.strftime("%Y%m%d")
        json_path = os.path.join(self.logs_dir, f"reconcile_{tag}.json")
        md_path = os.path.join(self.logs_dir, f"reconcile_{tag}.md")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, default=str)
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(f"# ApexHunter 2.0 Nightly Reconciliation — {target_date.isoformat()}\n\n")
            f.write(f"**Status:** `{report['status']}`\n\n")
            f.write(f"- Expected Signals: {report['counts']['expected']}\n")
            f.write(f"- Live Entries: {report['counts']['live_entries']}\n")
            f.write(f"- Matched: {report['counts']['matched']}\n")
            f.write(f"- Explained Shield Skips: {report['counts']['explained_skips']}\n")
            f.write(f"- **Missed Signal Bugs:** {report['counts']['missed_bugs']}\n")
            f.write(f"- **Phantom Trade Bugs:** {report['counts']['phantom_bugs']}\n")
            f.write(f"- **Runtime Errors:** {report['counts']['runtime_errors']}\n")
        return report

    def run_for_date(
        self, target_date: date, bridge: MT5Bridge, asset_handler: AssetHandler
    ) -> Dict[str, Any]:
        """Fetch MT5 bars & deals for target_date and run full reconciliation."""
        expected: List[ExpectedSignal] = []
        for sym in self.cfg.dc.symbols:
            m = asset_handler.resolved_symbols.get(sym)
            if m and m.status == "ACTIVE" and m.broker_symbol:
                df = bridge.fetch_m5_closed_bars(m.broker_symbol, count=2000)
                expected.extend(self.replay_dc_day(sym, df, target_date))

        for sym in self.cfg.fx.symbols:
            m = asset_handler.resolved_symbols.get(sym)
            if m and m.status == "ACTIVE" and m.broker_symbol:
                df = bridge.fetch_m5_closed_bars(m.broker_symbol, count=7500)
                expected.extend(self.replay_fx_day(sym, df, target_date))

        live_deals = self.fetch_live_deals_for_date(bridge, target_date, asset_handler)
        return self.reconcile(target_date, expected, live_deals, asset_handler)
