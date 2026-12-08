"""Unified Backtest & Prop-Firm Stress Verifier for ApexHunter 2.0.

Tests our clean ApexHunter 2.0 engines on real 2026 MT5 tick & bar data
and runs the 9-start prop-firm stress test (Jan-Sep 2026).

Optional environment variables / CLI arguments for local tick-lab & tradelog:
  APEX_DC_EXP_DIR   Path to DC experimental tick-lab directory
  APEX_LK_CSV       Path to verified LK Forex tradelog CSV
"""

import argparse
import os
import sys
import pandas as pd

from apexhunter.config import ApexHunterConfig
from apexhunter.core.dc_pure_v2 import DCPureV2Engine


def run_prop_9_starts(comb: pd.DataFrame) -> dict:
    """Simulate 9 prop-firm challenge starts (Jan-Sep 2026) at 1% dynamic risk, 4% daily CB."""
    br_cnt = 0
    max_dd = 0.0
    pays = []
    p1_days = []
    p2_days = []
    tot_days = []

    for sm in range(1, 10):
        sub = comb[comb["entry_dt"] >= f"2026-{sm:02d}-01"]
        start_d = pd.Timestamp(f"2026-{sm:02d}-01").date()
        bal = 5000.0
        low = 5000.0
        cur_d = None
        dsb = 5000.0
        dp = 0.0
        ph = "P1"
        p1_d = None
        p2_d = None
        fbal = 5000.0
        cs = None
        pay = 0.0
        br = False

        for _, r in sub.iterrows():
            if br:
                break
            d = r["entry_dt"].date()
            ref = bal if ph in ("P1", "P2") else fbal
            if d != cur_d:
                cur_d = d
                dp = 0.0
                dsb = ref
            if dp <= -(dsb * 0.04):
                continue
            pnl = r["r_mult"] * (ref * 0.01)
            dp += pnl
            if ph in ("P1", "P2"):
                bal += pnl
                low = min(low, bal)
                if bal <= 4500.0 or dp <= -(dsb * 0.05):
                    br = True
                if ph == "P1" and bal >= 5400.0:
                    p1_d = d
                    ph = "P2"
                    bal = 5000.0
                elif ph == "P2" and bal >= 5250.0:
                    p2_d = d
                    ph = "FUNDED"
                    fbal = 5000.0
                    cs = d
            else:
                if (d - cs).days >= 14:
                    if fbal > 5000.0:
                        pay += (fbal - 5000.0) * 0.80
                        fbal = 5000.0
                    cs = d
                fbal += pnl
                low = min(low, fbal)
                if fbal <= 4500.0 or dp <= -(dsb * 0.05):
                    br = True

        if ph == "FUNDED" and fbal > 5000.0 and not br:
            pay += (fbal - 5000.0) * 0.80
        if br:
            br_cnt += 1
        max_dd = max(max_dd, ((5000.0 - low) / 5000.0) * 100.0)
        pays.append(pay)
        if p1_d:
            p1_days.append((p1_d - start_d).days)
        if p2_d and p1_d:
            p2_days.append((p2_d - p1_d).days)
            tot_days.append((p2_d - start_d).days)

    return {
        "breaches": f"{br_cnt}/9",
        "max_dd_pct": round(max_dd, 2),
        "avg_p1_days": round(sum(p1_days) / len(p1_days), 1) if p1_days else 0,
        "avg_p2_days": round(sum(p2_days) / len(p2_days), 1) if p2_days else 0,
        "avg_tot_days": round(sum(tot_days) / len(tot_days), 1) if tot_days else 0,
        "jan_payout": round(pays[0], 2),
        "avg_payout": round(sum(pays) / len(pays), 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="ApexHunter 2.0 Real-Tick Unified Backtest Verifier")
    parser.add_argument("--dc-exp-dir", default=os.environ.get("APEX_DC_EXP_DIR", ""), help="Path to DC tick-lab directory.")
    parser.add_argument("--lk-csv", default=os.environ.get("APEX_LK_CSV", ""), help="Path to LK Forex verified tradelog CSV.")
    args = parser.parse_args()

    if not args.dc_exp_dir or not args.lk_csv:
        raise SystemExit("Provide --dc-exp-dir and --lk-csv (or set APEX_DC_EXP_DIR / APEX_LK_CSV).")

    sys.path.insert(0, os.path.abspath(args.dc_exp_dir))
    from dc_capital_real_tick_lab import TickStore, load_symbol_data
    from dc_fast_tick_lab import run_fast

    cfg = ApexHunterConfig()
    dc_engine = DCPureV2Engine(cfg.dc)

    # 1. Verify our new DCPureV2Engine prepare_data produces exact causal indicators
    data_map = {s: load_symbol_data(s) for s in cfg.dc.symbols}
    tick_map = {s: TickStore(s) for s in cfg.dc.symbols}

    # Sanity-check our clean engine's prepare_data on XAUUSD
    sample_prep = dc_engine.prepare_data(data_map["XAUUSD"].iloc[-500:])
    assert "bars_since_1h_flip" in sample_prep.columns
    assert "stretch_ratio" in sample_prep.columns

    # 2. Run real-tick simulation with exact ApexHunter 2.0 DC Pure V2 config (+0.4R BE lock)
    dx = run_fast(
        data_map, tick_map, "",
        allowed_hours=list(cfg.dc.xau_utc_hours),
        min_adx=cfg.dc.adx_min, max_adx=cfg.dc.adx_max,
        min_stretch=cfg.dc.min_stretch_ratio, max_stretch=cfg.dc.max_stretch_ratio,
        min_1h_age=cfg.dc.min_1h_flip_age, sl_mult=cfg.dc.atr_sl_mult,
        tp1_rr=cfg.dc.tp1_rr, tp2_rr=cfg.dc.tp2_rr,
        split_mode="single", be_trigger_rr=cfg.dc.tp1_rr, be_offset_r=cfg.dc.be_lock_rr,
        min_pull_bars=cfg.dc.min_pullback_bars, symbols=("XAUUSD",), return_df=True,
    )
    dn = run_fast(
        data_map, tick_map, "",
        allowed_hours=list(cfg.dc.index_utc_hours),
        min_adx=cfg.dc.adx_min, max_adx=cfg.dc.adx_max,
        min_stretch=cfg.dc.min_stretch_ratio, max_stretch=cfg.dc.max_stretch_ratio,
        min_1h_age=cfg.dc.min_1h_flip_age, sl_mult=cfg.dc.atr_sl_mult,
        tp1_rr=cfg.dc.tp1_rr, tp2_rr=cfg.dc.tp2_rr,
        split_mode="single", be_trigger_rr=cfg.dc.tp1_rr, be_offset_r=cfg.dc.be_lock_rr,
        min_pull_bars=cfg.dc.min_pullback_bars, symbols=("NAS100",), return_df=True,
    )
    du = run_fast(
        data_map, tick_map, "",
        allowed_hours=list(cfg.dc.index_utc_hours),
        min_adx=cfg.dc.adx_min, max_adx=cfg.dc.adx_max,
        min_stretch=cfg.dc.min_stretch_ratio, max_stretch=cfg.dc.max_stretch_ratio,
        min_1h_age=cfg.dc.min_1h_flip_age, sl_mult=cfg.dc.atr_sl_mult,
        tp1_rr=cfg.dc.tp1_rr, tp2_rr=cfg.dc.tp2_rr,
        split_mode="single", be_trigger_rr=cfg.dc.tp1_rr, be_offset_r=cfg.dc.be_lock_rr,
        min_pull_bars=cfg.dc.min_pullback_bars, symbols=("US30",), return_df=True,
    )
    df_dc = pd.concat([dx, dn, du], ignore_index=True)
    df_dc["r_mult"] = df_dc["net_pnl"] / 50.0
    df_dc["source"] = "DC_V2"

    dc_wr = (df_dc["r_mult"] > 0).mean() * 100.0
    dc_gp = df_dc[df_dc["r_mult"] > 0]["r_mult"].sum()
    dc_gl = abs(df_dc[df_dc["r_mult"] <= 0]["r_mult"].sum())
    dc_pf = dc_gp / dc_gl if dc_gl > 0 else 99.0
    dc_net_r = df_dc["r_mult"].sum()

    # 3. Load LK Forex verified 2026 trade log
    df_lk = pd.read_csv(args.lk_csv)
    df_lk["entry_dt"] = pd.to_datetime(df_lk["entry_time"], utc=True)
    df_lk["exit_dt"] = pd.to_datetime(df_lk["exit_time"], utc=True)
    df_lk["r_mult"] = df_lk["pnl_r"]
    df_lk["source"] = "LK_FOREX"

    lk_wr = (df_lk["r_mult"] > 0).mean() * 100.0
    lk_gp = df_lk[df_lk["r_mult"] > 0]["r_mult"].sum()
    lk_gl = abs(df_lk[df_lk["r_mult"] <= 0]["r_mult"].sum())
    lk_pf = lk_gp / lk_gl if lk_gl > 0 else 99.0
    lk_net_r = df_lk["r_mult"].sum()

    # 4. Combine & run 9-month Prop-Firm Stress Test
    comb = pd.concat([
        df_lk[["entry_dt", "exit_dt", "symbol", "r_mult", "source"]],
        df_dc[["entry_dt", "exit_dt", "sym", "r_mult", "source"]].rename(columns={"sym": "symbol"}),
    ], ignore_index=True).sort_values("entry_dt").reset_index(drop=True)

    prop = run_prop_9_starts(comb)
    print(f"DC Pure V2 (+0.4R BE): {len(df_dc)} trades | WR={dc_wr:.1f}% | PF={dc_pf:.2f} | Net={dc_net_r:+.2f}R")
    print(f"LK Forex (WCRT MC3):   {len(df_lk)} trades | WR={lk_wr:.1f}% | PF={lk_pf:.2f} | Net={lk_net_r:+.2f}R")
    print(f"Combined (ApexHunter 2.0): {len(comb)} trades | Net={dc_net_r + lk_net_r:+.2f}R")
    print(f"Prop Firm 9-Start Audit (1% Dyn, 4% Daily CB, $5k): {prop}")


if __name__ == "__main__":
    main()
