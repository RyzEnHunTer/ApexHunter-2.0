"""Institutional Control Center CLI & Live Surveillance UI for ApexHunter 2.0."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from apexhunter.core.account_config import AccountConfigManager
from apexhunter.core.news_guardian import NewsGuardian
from apexhunter.core.notifier import NotificationManager
from apexhunter.core.risk_guardian import RiskGuardian

SPINNER_FRAMES = ("|", "/", "-", "\\")


def _alert_badge(cfg: Dict[str, Any]) -> Tuple[str, str]:
    ncfg = cfg.get("notifications") or {}
    plat = str(ncfg.get("active_platform", "none")).strip().lower()
    if plat == "telegram":
        return "Telegram", "[bold bright_green]Telegram[/]"
    if plat == "discord":
        return "Discord", "[bold magenta]Discord[/]"
    return "Off", "[bright_black]Off[/]"


def render_control_menu(
    acc_id: str,
    server: str,
    cfg: Dict[str, Any],
    balance: float,
    equity: float,
    free_margin: float,
    console: Optional[Console] = None,
) -> None:
    """Render the 78-char Institutional Control Center dashboard & action palette."""
    con = console or Console()
    w = 78
    border_col = "bright_blue"

    # 1. Top Banner
    banner = Text()
    banner.append("APEXHUNTER 2.0 ", style="bold bright_white")
    banner.append("• ", style="bright_cyan")
    banner.append("INSTITUTIONAL CONTROL CENTER\n", style="bold bright_cyan")
    banner.append("DC Pure V2 (+0.4R BE) + LK Forex (WCRT MC3)  •  MetaTrader 5 Direct Bridge", style="bright_white")
    con.print()
    con.print(Panel(banner, box=box.ROUNDED, border_style=border_col, padding=(0, 2), width=w))

    # 2. Account Profile Card
    lifecycle = cfg.get("account_lifecycle", "challenge").upper()
    curr_phase = int(cfg.get("current_phase", 1))
    start_bal = float(cfg.get("phase_start_balance", balance))
    base_cap = float(cfg.get("baseline_capital", 5000.0))
    hwm = max(float(cfg.get("high_water_mark", equity)), equity)
    p1_tgt = float(cfg.get("phase_1_target_pct", 8.0))
    p2_tgt = float(cfg.get("phase_2_target_pct", 5.0))
    risk_pct = float(cfg.get("normal_risk_pct", 1.0))
    daily_cb = float(cfg.get("daily_cb_pct", 4.0))
    floor_cb = float(cfg.get("max_floor_cb_pct", 8.5))
    hard_floor = float(cfg.get("hard_floor_pct", 10.0))
    utc_off = cfg.get("utc_offset")
    offset_label = f"UTC+{utc_off}" if utc_off is not None else "AUTO-DST (GMT+2/3)"

    profit_dollar = balance - start_bal
    profit_pct = (profit_dollar / start_bal * 100.0) if start_bal > 0 else 0.0
    pnl_col = "bold bright_green" if profit_dollar >= 0 else "bold bright_red"
    pnl_sign = "+$" if profit_dollar >= 0 else "-$"
    pnl_str = f"[{pnl_col}]{pnl_sign}{abs(profit_dollar):,.2f} ({profit_pct:+.2f}%)[/]"
    phase_str = f"[bold yellow]CHALLENGE (Phase {curr_phase})[/]" if lifecycle == "CHALLENGE" else "[bold bright_green]FUNDED (Profit Share)[/]"

    acc_tbl = Table(box=box.ROUNDED, border_style=border_col, show_header=False, expand=True, width=w)
    acc_tbl.add_column("Col1", style="white", width=36)
    acc_tbl.add_column("Col2", style="white", width=36)
    acc_tbl.add_row(f"[bright_cyan]Account:[/] [bold white]{acc_id} ({server})[/]", f"[bright_cyan]Lifecycle:[/] {phase_str}")
    acc_tbl.add_row(
        f"[bright_cyan]Balance:[/] [bold white]${balance:,.2f}[/] (Free: ${free_margin:,.0f})",
        f"[bright_cyan]Equity:[/] [bold white]${equity:,.2f}[/] (HWM: ${hwm:,.0f})",
    )
    acc_tbl.add_row(f"[bright_cyan]Phase Start:[/] ${start_bal:,.2f}", f"[bright_cyan]Net Closed PnL:[/] {pnl_str}")
    con.print(acc_tbl)

    # 3. Prop Firm Milestone & Risk Guardrails Card
    daily_halt_eq = max(balance, equity) - base_cap * (daily_cb / 100.0)
    floor_halt_eq = base_cap * (1.0 - floor_cb / 100.0)
    hard_floor_eq = base_cap * (1.0 - hard_floor / 100.0)
    daily_buf = max(0.0, equity - daily_halt_eq)
    floor_buf = max(0.0, equity - floor_halt_eq)

    ms_tbl = Table(
        box=box.ROUNDED, border_style=border_col,
        title="[bold bright_white]PROP FIRM TARGET MILESTONE & RISK GUARDRAILS[/]",
        expand=True, width=w,
    )
    ms_tbl.add_column("Metric", style="bold white", width=14)
    ms_tbl.add_column("Configuration & Live Progress", style="white", width=44)
    ms_tbl.add_column("Safe Buffer", justify="right", style="bold", width=14)

    if lifecycle == "CHALLENGE":
        tgt_pct = p1_tgt if curr_phase == 1 else p2_tgt
        tgt_dollar = start_bal * (1.0 + tgt_pct / 100.0)
        rem_dollar = max(0.0, tgt_dollar - balance)
        ratio = min(1.0, max(0.0, profit_pct / tgt_pct)) if tgt_pct > 0 else 0.0
        filled = int(10 * ratio)
        p_bar = f"[bold bright_green]{'=' * 10}[/]" if balance >= tgt_dollar else f"[bright_cyan]{'=' * filled}[/][white]{'-' * (10 - filled)}[/]"
        tgt_badge = "[bold bright_green]PASSED![/]" if balance >= tgt_dollar else f"[bold bright_cyan]{ratio * 100:.0f}%[/] (${rem_dollar:,.0f} left)"
        ms_tbl.add_row("Target Goal", f"Phase {curr_phase}: +{tgt_pct:.1f}% (${tgt_dollar:,.0f})", tgt_badge)
        ms_tbl.add_row("Closed Prog", f"[{p_bar}] {pnl_str}", f"[cyan]+${rem_dollar:,.0f} left[/]")
    else:
        ms_tbl.add_row("Target Goal", "Bi-Weekly Payout Growth Target (80% Split)", "[bold bright_green]FUNDED[/]")
        ms_tbl.add_row("Closed Perf", f"Net Profit: {pnl_str}", "[bold green]Profit Share[/]")

    first_risk = balance * (risk_pct / 100.0)
    ms_tbl.add_row("Sizing Risk", f"{risk_pct:.2f}% (~${first_risk:,.2f}) | Dynamic Balance", "[white]Normal Mode[/]")
    ms_tbl.add_row("Daily CB", f"Stop: [bold yellow]-{daily_cb:.1f}%[/] (${daily_halt_eq:,.0f}) | Reset: {offset_label}", f"[bold bright_green]+${daily_buf:,.2f}[/]")
    ms_tbl.add_row("Max Floor", f"Hard: [bold red]-{hard_floor:.1f}%[/] (${hard_floor_eq:,.0f}) | CB: [yellow]-{floor_cb:.1f}%[/] (${floor_halt_eq:,.0f})", f"[bold bright_green]+${floor_buf:,.2f}[/]")
    con.print(ms_tbl)

    # 4. Engines & Shields Strip
    alert_label, alert_rich = _alert_badge(cfg)
    eng_tbl = Table(box=box.ROUNDED, border_style=border_col, show_header=True, header_style="bold bright_cyan", expand=True, width=w)
    eng_tbl.add_column("DC Pure V2 (M5)", justify="center")
    eng_tbl.add_column("LK Forex (M5/M15)", justify="center")
    eng_tbl.add_column("News & Spread", justify="center")
    eng_tbl.add_column("Regime Guardian", justify="center")
    eng_tbl.add_column("Alerts", justify="center")
    eng_tbl.add_row("XAU, NAS, US30", "6 Major FX Pairs", "15m + Dynamic", "0.5x/1.0x/1.25x", alert_rich)
    con.print(eng_tbl)

    # 5. Action Palette
    act_tbl = Table(
        box=box.ROUNDED, border_style=border_col,
        title="[bold bright_white]BOT CONTROL ACTION PALETTE[/]",
        expand=True, width=w,
    )
    act_tbl.add_column("Key", justify="center", width=6)
    act_tbl.add_column("Command Action & Controls", style="white")
    act_tbl.add_row("[bold bright_green][1][/]", "[bold bright_green]Start LIVE Trading[/]  — Real MT5 execution, News & Dynamic Spread shields")
    act_tbl.add_row("[bold bright_cyan][2][/]", "[bold bright_cyan]Start PAPER Trading[/] — Dry-run simulation (Zero risk / Live ticks)")
    act_tbl.add_section()
    act_tbl.add_row("[bold yellow][3][/]", "[bold yellow]Manage Lifecycle & Risk[/] — Phase (P1/P2/Funded) & Risk % per trade")
    act_tbl.add_row("[bold yellow][4][/]", "[bold yellow]Edit Drawdown & Circuit Breakers[/] — Daily CB % & Max Floor CB %")
    act_tbl.add_row("[bold magenta][5][/]", f"[bold magenta]Configure Remote Notifications[/] — Telegram / Discord Alerts ({alert_label})")
    act_tbl.add_row("[bold cyan][6][/]", "[bold cyan]View Economic Calendar[/] — High-Impact Forex Factory News (UTC + IST)")
    act_tbl.add_row("[bold cyan][7][/]", f"[bold cyan]Set Broker Offset[/] — Currently: {offset_label}")
    act_tbl.add_section()
    act_tbl.add_row("[bold bright_red][8][/]", "[bold bright_red]Exit Bot[/] — Shutdown MT5 connection & terminate session")
    con.print(act_tbl)


def build_live_status_line(
    tick_idx: int,
    paper_mode: bool,
    now_utc: datetime,
    equity: float,
    xau_quote: Optional[Tuple[float, float]] = None,
    nas_quote: Optional[Tuple[float, float]] = None,
    open_pos_labels: Optional[List[str]] = None,
    news_badge: Optional[str] = None,
    regime_badge: Optional[str] = None,
) -> Text:
    """Build the single-line Rich Live surveillance ticker matching DC Bot style."""
    frame = SPINNER_FRAMES[tick_idx % len(SPINNER_FRAMES)]
    now_ist = now_utc + timedelta(hours=5, minutes=30)
    secs_into = (now_utc.minute % 5) * 60 + now_utc.second
    secs_left = 300 - secs_into
    m_left, s_left = divmod(secs_left, 60)

    t = Text()
    t.append("[", style="bold cyan")
    t.append("APEXHUNTER 2.0 ", style="bold bright_white")
    t.append(frame, style="bold bright_green")
    t.append("] ", style="bold cyan")
    t.append("[PAPER] " if paper_mode else "[LIVE] ", style="bold magenta" if paper_mode else "bold bright_green")
    t.append(f"{now_utc.strftime('%H:%M:%S')} UTC ", style="bold white")
    t.append(f"({now_ist.strftime('%H:%M:%S')} IST)", style="bold bright_cyan")
    t.append(" | ", style="bright_black")

    if xau_quote:
        sp = xau_quote[1] - xau_quote[0]
        t.append(f"XAU: {xau_quote[0]:.2f}/{xau_quote[1]:.2f} (Sp:{sp:.2f})", style="bold yellow")
        t.append(" | ", style="bright_black")
    if nas_quote:
        sp = nas_quote[1] - nas_quote[0]
        t.append(f"NAS: {nas_quote[0]:.1f}/{nas_quote[1]:.1f} (Sp:{sp:.1f})", style="bold bright_blue")
        t.append(" | ", style="bright_black")

    cd_col = "bold green" if secs_left > 120 else ("bold yellow" if secs_left > 30 else "bold bright_red")
    t.append("Next 5M: ", style="white")
    t.append(f"{m_left:02d}m {s_left:02d}s", style=cd_col)
    t.append(" | ", style="bright_black")
    t.append(f"Eq: ${equity:,.2f}", style="bold bright_green")

    if news_badge:
        t.append(" | ", style="bright_black")
        t.append(f"[NEWS SHIELD: {news_badge}]", style="bold bright_red")
    if regime_badge:
        t.append(" | ", style="bright_black")
        r_style = "bold bright_red" if "PAUSED" in regime_badge else ("bold yellow" if "DEFENSIVE" in regime_badge else ("bold bright_green" if "PRIME" in regime_badge else "cyan"))
        t.append(f"[{regime_badge}]", style=r_style)

    is_weekend = (now_utc.weekday() in (5, 6)) or (now_utc.weekday() == 4 and now_utc.hour >= 21)
    if open_pos_labels:
        t.append(" | ", style="bright_black")
        t.append(f"[POS: {', '.join(open_pos_labels)}]", style="bold bright_green")
    elif is_weekend:
        t.append(" | ", style="bright_black")
        t.append("[WEEKEND - MARKET CLOSED]", style="bold bright_yellow")
    elif now_utc.weekday() == 4 and now_utc.day <= 7:
        t.append(" | ", style="bright_black")
        t.append("[NFP FRIDAY - DC PAUSED]", style="bold bright_yellow")
    return t


def _print_economic_calendar(con: Console) -> None:
    ng = NewsGuardian(auto_fetch=True)
    events = ng.get_upcoming_events(hours_ahead=72)
    tbl = Table(box=box.ROUNDED, border_style="bright_blue", title="[bold]UPCOMING HIGH-IMPACT NEWS (72H)[/]", width=78)
    tbl.add_column("UTC", width=17)
    tbl.add_column("IST", width=17)
    tbl.add_column("CCY", justify="center", width=5)
    tbl.add_column("Event", width=31)
    if not events:
        con.print("[yellow]No upcoming High-Impact events found in feed/cache.[/]")
        return
    for ev in events[:15]:
        ist = ev.date_utc + timedelta(hours=5, minutes=30)
        tbl.add_row(ev.date_utc.strftime("%Y-%m-%d %H:%M"), ist.strftime("%Y-%m-%d %H:%M"), ev.country, ev.title[:31])
    con.print(tbl)
    input("\nPress Enter to return to Control Center...")


def _configure_remote_notifications(
    acc_id: str,
    cfg: Dict[str, Any],
    acc_mgr: AccountConfigManager,
    con: Console,
) -> Dict[str, Any]:
    """Interactive Telegram / Discord notification setup with live connection test."""
    ncfg = acc_mgr.get_notification_config(acc_id)
    con.print("\n[bold magenta]REMOTE NOTIFICATION ENGINE[/]")
    con.print(f"Current Active Channel: [bold]{ncfg['active_platform'].upper()}[/]")
    con.print("  [1] Telegram Bot Alerts")
    con.print("  [2] Discord Webhook Alerts")
    con.print("  [3] Disable Notifications (Off)")
    con.print("  [4] Test Current Channel")
    con.print("  [0] Return to Control Center")

    sub = input("\nChoose notification option [0-4]: ").strip()
    if sub == "1":
        cur_tok = ncfg.get("telegram_bot_token", "")
        cur_cid = ncfg.get("telegram_chat_id", "")
        tok = input(f"Telegram Bot Token [{'set' if cur_tok else 'empty'}, Enter to keep]: ").strip() or cur_tok
        cid = input(f"Telegram Chat ID [{cur_cid or 'empty'}]: ").strip() or cur_cid
        if not tok or not cid:
            con.print("[red]Both Bot Token and Chat ID are required.[/]")
            return cfg
        if input("Send test alert now? [Y/n]: ").strip().lower() != "n":
            ok, msg = NotificationManager.test_connection("telegram", tok, cid)
            con.print(f"[bright_green]{msg}[/]" if ok else f"[red]{msg}[/]")
        cfg = acc_mgr.update_notification_settings(acc_id, platform="telegram", tg_token=tok, tg_chat_id=cid)
    elif sub == "2":
        cur_url = ncfg.get("discord_webhook_url", "")
        url = input(f"Discord Webhook URL [{'set' if cur_url else 'empty'}, Enter to keep]: ").strip() or cur_url
        if not url:
            con.print("[red]Discord Webhook URL is required.[/]")
            return cfg
        if input("Send test alert now? [Y/n]: ").strip().lower() != "n":
            ok, msg = NotificationManager.test_connection("discord", url)
            con.print(f"[bright_green]{msg}[/]" if ok else f"[red]{msg}[/]")
        cfg = acc_mgr.update_notification_settings(acc_id, platform="discord", discord_url=url)
    elif sub == "3":
        cfg = acc_mgr.update_notification_settings(acc_id, platform="none")
        con.print("[yellow]Remote notifications disabled.[/]")
    elif sub == "4":
        plat = ncfg.get("active_platform", "none")
        if plat == "telegram":
            ok, msg = NotificationManager.test_connection("telegram", ncfg.get("telegram_bot_token", ""), ncfg.get("telegram_chat_id", ""))
        elif plat == "discord":
            ok, msg = NotificationManager.test_connection("discord", ncfg.get("discord_webhook_url", ""))
        else:
            ok, msg = False, "No active notification platform configured."
        con.print(f"[bright_green]{msg}[/]" if ok else f"[red]{msg}[/]")
    return cfg


def show_interactive_menu(
    acc_id: str,
    server: str,
    balance: float,
    equity: float,
    free_margin: float,
    acc_mgr: AccountConfigManager,
    console: Optional[Console] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Interactive Control Center loop returning (mode, cfg)."""
    con = console or Console()
    cfg = acc_mgr.get_or_create(acc_id, balance=balance, server=server)

    while True:
        if equity > float(cfg.get("high_water_mark", 0.0)):
            cfg["high_water_mark"] = round(float(equity), 2)
            acc_mgr.save()

        render_control_menu(acc_id, server, cfg, balance, equity, free_margin, console=con)
        choice = input("\nSelect option [1-8] (Enter = [1] LIVE): ").strip()

        if not choice or choice == "1":
            return "live", cfg
        if choice == "2":
            return "paper", cfg
        if choice == "8":
            return "exit", cfg
        if choice == "3":
            ph = input("Phase ([1] P1, [2] P2, [3] Funded, Enter = skip): ").strip()
            phase_changed = False
            if ph in ("1", "2"):
                sb = input(f"Phase Start Balance [Enter = ${balance:,.2f}]: ").strip().lstrip("$").replace(",", "")
                cfg = acc_mgr.advance_phase(acc_id, ph, float(sb) if sb else balance)
                phase_changed = True
            elif ph == "3":
                cfg = acc_mgr.advance_phase(acc_id, "funded", balance)
                phase_changed = True
            rk = input(f"Risk % per trade [current {cfg['normal_risk_pct']:.2f}%]: ").strip().rstrip("%")
            if rk:
                try:
                    cfg = acc_mgr.update_risk_settings(acc_id, normal_risk_pct=float(rk))
                except ValueError:
                    con.print("[red]Invalid risk value.[/]")
            ncfg = acc_mgr.get_notification_config(acc_id)
            if phase_changed and ncfg.get("active_platform") in ("telegram", "discord"):
                nm = NotificationManager(ncfg)
                p_name = "Funded" if cfg.get("account_lifecycle") == "funded" else f"Phase {cfg.get('current_phase', 1)}"
                tgt_pct = 0.0 if p_name == "Funded" else float(cfg.get("phase_1_target_pct", 8.0) if cfg.get("current_phase") == 1 else cfg.get("phase_2_target_pct", 5.0))
                nm.notify_phase_transition(
                    acc_id, p_name, float(cfg.get("phase_start_balance", balance)),
                    tgt_pct, float(cfg.get("normal_risk_pct", 1.0)), server=server,
                )
                nm.close()
        elif choice == "4":
            d_val = input(f"Daily CB % [current {cfg['daily_cb_pct']:.1f}%]: ").strip().rstrip("%")
            f_val = input(f"Floor CB % [current {cfg['max_floor_cb_pct']:.1f}%]: ").strip().rstrip("%")
            try:
                cfg = acc_mgr.update_risk_settings(
                    acc_id,
                    daily_cb_pct=float(d_val) if d_val else None,
                    max_floor_cb_pct=float(f_val) if f_val else None,
                )
            except ValueError:
                con.print("[red]Invalid CB value.[/]")
        elif choice == "5":
            cfg = _configure_remote_notifications(acc_id, cfg, acc_mgr, con)
        elif choice == "6":
            _print_economic_calendar(con)
        elif choice == "7":
            off = input("Broker UTC Offset Hours (or 'auto' for GMT+2/3 DST): ").strip().lstrip("+")
            if off.lower() == "auto":
                cfg["utc_offset"] = None
                acc_mgr.save()
            elif off:
                try:
                    cfg = acc_mgr.update_risk_settings(acc_id, utc_offset=int(off))
                except ValueError:
                    con.print("[red]Invalid integer.[/]")
