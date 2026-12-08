"""CLI & Institutional Control Center Launcher for ApexHunter 2.0."""

import argparse
from datetime import date, datetime, timezone
import logging
import sys
from typing import Optional

from apexhunter.bot import ApexHunterBot
from apexhunter.cli import show_interactive_menu
from apexhunter.config import ApexHunterConfig, RiskConfig
from apexhunter.core.account_config import AccountConfigManager
from apexhunter.core.asset_handler import AssetHandler
from apexhunter.core.mt5_bridge import MT5Bridge
from apexhunter.core.nightly_reconciler import NightlyReconciler

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ApexHunter 2.0 — Unified Multi-Asset Prop Bot")
    parser.add_argument("--auto", action="store_true", help="Skip interactive menu and run with saved config.")
    parser.add_argument("--live", action="store_true", help="Run in LIVE MT5 execution mode.")
    parser.add_argument("--account", type=int, default=None, help="Expected MT5 account login ID.")
    parser.add_argument("--risk", type=float, default=None, help="Override risk %% per trade.")
    parser.add_argument("--daily-cb", type=float, default=None, help="Override daily circuit breaker %%.")
    parser.add_argument("--floor-cb", type=float, default=None, help="Override floor circuit breaker %%.")
    parser.add_argument("--baseline", type=float, default=None, help="Override baseline capital.")
    parser.add_argument("--utc-offset", type=int, default=None, help="Override broker server UTC offset.")
    parser.add_argument("--reconcile", nargs="?", const="TODAY", default=None, help="Run Nightly Reconciliation for YYYY-MM-DD (default: today).")
    return parser.parse_args()


def _run_cli_reconcile(date_arg: str, account: Optional[int], utc_offset: Optional[int]) -> None:
    target = datetime.now(timezone.utc).date() if date_arg == "TODAY" else date.fromisoformat(date_arg)
    cfg = ApexHunterConfig(broker_utc_offset_hours=utc_offset)
    bridge = MT5Bridge(broker_utc_offset_hours=utc_offset)
    if not bridge.connect(account=account):
        raise RuntimeError("MT5 connection required to run Nightly Reconciliation.")
    try:
        ah = AssetHandler(list(cfg.dc.symbols) + list(cfg.fx.symbols))
        ah.resolve_from_list(bridge.list_symbol_names())
        for m in ah.resolved_symbols.values():
            if m.status == "ACTIVE" and m.broker_symbol:
                bridge.ensure_symbol_selected(m.broker_symbol)
        report = NightlyReconciler(cfg).run_for_date(target, bridge, ah)
        print(f"\n[RECONCILE {report['date']}] Status: {report['status']}")
        print(f"  Counts: {report['counts']}")
        if report["missed_bugs"] or report["phantom_bugs"] or report["runtime_errors"]:
            print("  ISSUES DETECTED:")
            for item in report["missed_bugs"] + report["phantom_bugs"]:
                print("   -", item)
            for err in report["runtime_errors"][:5]:
                print("   - ERR:", err)
    finally:
        bridge.shutdown()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    args = parse_args()
    if args.reconcile is not None:
        _run_cli_reconcile(args.reconcile, args.account, args.utc_offset)
        return
    acc_mgr = AccountConfigManager()

    probe = MT5Bridge()
    acc_id = str(args.account or "OFFLINE")
    server_name = "MT5-Disconnected"
    balance = equity = free_margin = 5000.0
    if probe.connect(account=args.account):
        try:
            import MetaTrader5 as mt5
            info = mt5.account_info()
            if info:
                acc_id = str(info.login)
                server_name = str(info.server)
                balance = float(info.balance)
                equity = float(info.equity)
                free_margin = float(info.margin_free)
        finally:
            probe.shutdown()

    if args.auto or args.live:
        acct_cfg = acc_mgr.get_or_create(acc_id, balance=balance, server=server_name)
        mode = "live" if args.live else "paper"
    else:
        mode, acct_cfg = show_interactive_menu(
            acc_id=acc_id, server=server_name, balance=balance,
            equity=equity, free_margin=free_margin, acc_mgr=acc_mgr,
        )
        if mode == "exit":
            return

    utc_off = args.utc_offset if args.utc_offset is not None else acct_cfg.get("utc_offset", None)
    cfg = ApexHunterConfig(
        risk=RiskConfig(
            baseline_capital=args.baseline if args.baseline is not None else float(acct_cfg.get("baseline_capital", 5000.0)),
            normal_risk_pct=(args.risk if args.risk is not None else float(acct_cfg.get("normal_risk_pct", 1.0))) / 100.0,
            daily_cb_pct=(args.daily_cb if args.daily_cb is not None else float(acct_cfg.get("daily_cb_pct", 4.0))) / 100.0,
            max_floor_cb_pct=(args.floor_cb if args.floor_cb is not None else float(acct_cfg.get("max_floor_cb_pct", 8.5))) / 100.0,
        ),
        broker_utc_offset_hours=int(utc_off) if utc_off is not None else None,
    )
    bot = ApexHunterBot(
        config=cfg,
        paper_mode=(mode != "live"),
        auto_fetch_news=True,
        notif_config=acct_cfg.get("notifications"),
        account_id=acc_id,
        account_cfg=acct_cfg,
    )
    bot.run_forever(account=int(acc_id) if mode == "live" else None)


if __name__ == "__main__":
    main()
