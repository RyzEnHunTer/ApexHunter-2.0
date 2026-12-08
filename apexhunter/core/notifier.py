"""
Full Institutional Non-Blocking Notification Engine (Telegram & Discord Webhook)
for ApexHunter 2.0.
Uses Python stdlib urllib + background queue daemon so MT5 execution never blocks.
"""
from __future__ import annotations

import html
import json
import logging
import queue
import ssl
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

try:
    import certifi  # type: ignore
except ImportError:
    certifi = None

logger = logging.getLogger("apexhunter.notifier")


def _get_ssl_context() -> ssl.SSLContext:
    if certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


def format_dual_time(dt_utc: Optional[datetime] = None, include_date: bool = True) -> str:
    """Format timestamp in both UTC and IST (UTC+5:30)."""
    now = dt_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    ist = now + timedelta(hours=5, minutes=30)
    if include_date:
        return f"{now.strftime('%Y-%m-%d %H:%M:%S')} UTC / {ist.strftime('%H:%M:%S')} IST"
    return f"{now.strftime('%H:%M:%S')} UTC / {ist.strftime('%H:%M:%S')} IST"


def format_dollar(val: float, force_sign: bool = True) -> str:
    if force_sign:
        return f"+${abs(val):,.2f}" if val >= 0 else f"-${abs(val):,.2f}"
    return f"${val:,.2f}"


class NotificationManager:
    """Asynchronous Telegram / Discord dispatcher backed by a daemon Queue worker."""

    @staticmethod
    def default_config() -> Dict[str, str]:
        return {
            "active_platform": "none",
            "telegram_bot_token": "",
            "telegram_chat_id": "",
            "discord_webhook_url": "",
        }

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config: Dict[str, Any] = dict(self.default_config())
        if config:
            self.config.update(config)
        self.msg_queue: "queue.Queue[Optional[Tuple[str, Dict[str, Any]]]]" = queue.Queue(maxsize=200)
        self._stop_event = threading.Event()
        self.worker_thread = threading.Thread(
            target=self._worker_loop, name="apexhunter-notifier", daemon=True
        )
        self.worker_thread.start()

    def update_config(self, config: Dict[str, Any]) -> None:
        merged = dict(self.default_config())
        merged.update(config or {})
        self.config = merged

    @property
    def active_platform(self) -> str:
        return str(self.config.get("active_platform", "none")).strip().lower()

    def close(self, timeout: float = 2.0) -> None:
        if not self._stop_event.is_set():
            self._stop_event.set()
            try:
                self.msg_queue.put_nowait(None)
            except queue.Full:
                pass
            if self.worker_thread.is_alive():
                self.worker_thread.join(timeout=timeout)

    def _worker_loop(self) -> None:
        while True:
            try:
                item = self.msg_queue.get(timeout=0.5)
            except queue.Empty:
                if self._stop_event.is_set():
                    break
                continue
            try:
                if item is None:
                    break
                platform, payload = item
                if platform == "telegram":
                    token = str(self.config.get("telegram_bot_token", "")).strip()
                    chat_id = str(self.config.get("telegram_chat_id", "")).strip()
                    if token and chat_id:
                        ok, msg = self._send_telegram_http(token, chat_id, payload.get("text", ""))
                        if not ok:
                            logger.warning("Telegram delivery failed: %s", msg)
                elif platform == "discord":
                    url = str(self.config.get("discord_webhook_url", "")).strip()
                    if url:
                        ok, msg = self._send_discord_http(url, payload.get("content", ""), payload.get("embed"))
                        if not ok:
                            logger.warning("Discord delivery failed: %s", msg)
            except Exception as exc:
                logger.warning("Notifier worker exception: %s", exc)
            finally:
                self.msg_queue.task_done()

    def _enqueue(
        self,
        text: str,
        title: str,
        color: int = 0x00FFAA,
        fields: Optional[List[Dict[str, Any]]] = None,
        description: Optional[str] = None,
        footer_text: Optional[str] = None,
    ) -> None:
        platform = self.active_platform
        if platform == "telegram":
            payload: Dict[str, Any] = {"text": text}
        elif platform == "discord":
            embed: Dict[str, Any] = {
                "title": title,
                "description": description if description is not None else self._strip_html_tags(text),
                "color": color,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "footer": {"text": footer_text or f"ApexHunter 2.0 | {format_dual_time()}"},
            }
            if fields:
                embed["fields"] = fields
            payload = {"content": "", "embed": embed}
        else:
            return

        try:
            self.msg_queue.put_nowait((platform, payload))
        except queue.Full:
            logger.warning("Notification queue full; dropping alert to protect tick loop.")

    @staticmethod
    def _strip_html_tags(text: str) -> str:
        return (
            text.replace("<b>", "**")
            .replace("</b>", "**")
            .replace("<i>", "*")
            .replace("</i>", "*")
            .replace("<code>", "`")
            .replace("</code>", "`")
        )

    @staticmethod
    def _post_json(
        url: str,
        body: Dict[str, Any],
        ok_statuses: Tuple[int, ...],
        label: str,
        timeout: int = 5,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[bool, str]:
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")

        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_get_ssl_context()) as resp:
                if resp.status in ok_statuses:
                    return True, f"{label} notification sent."
                return False, f"{label} HTTP {resp.status}"
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="ignore")
            return False, f"{label} HTTPError {err.code}: {err_body}"
        except Exception as exc:
            err_str = str(exc)
            if "CERTIFICATE_VERIFY_FAILED" in err_str or "certificate verify failed" in err_str.lower():
                try:
                    fallback_ctx = ssl._create_unverified_context()
                    with urllib.request.urlopen(req, timeout=timeout, context=fallback_ctx) as resp:
                        if resp.status in ok_statuses:
                            return True, f"{label} notification sent (fallback SSL)."
                        return False, f"{label} HTTP {resp.status}"
                except Exception as retry_err:
                    return False, f"{label} SSL Error: {retry_err}"
            return False, f"{label} Error: {exc}"

    @classmethod
    def _send_telegram_http(cls, token: str, chat_id: str, text: str, timeout: int = 5) -> Tuple[bool, str]:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        body = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        return cls._post_json(url, body, (200,), "Telegram", timeout=timeout)

    @classmethod
    def _send_discord_http(
        cls, webhook_url: str, content: str, embed: Optional[Dict[str, Any]] = None, timeout: int = 5
    ) -> Tuple[bool, str]:
        body: Dict[str, Any] = {"content": content}
        if embed:
            body["embeds"] = [embed]
        return cls._post_json(
            webhook_url,
            body,
            (200, 204),
            "Discord",
            timeout=timeout,
            extra_headers={"User-Agent": "ApexHunter-Bot/2.0"},
        )

    @classmethod
    def test_connection(cls, platform: str, token_or_url: str, chat_id: Optional[str] = None) -> Tuple[bool, str]:
        """Synchronously send a test ping from the interactive Control Center."""
        plat = platform.strip().lower()
        now_str = format_dual_time(include_date=True)
        if plat == "telegram":
            if not token_or_url or not chat_id:
                return False, "Telegram Bot Token and Chat ID are required."
            msg = (
                "<b>[APEXHUNTER 2.0 CONNECTION TEST]</b>\n"
                "Remote Telegram alerts are active and operational.\n"
                f"Time: {now_str}"
            )
            return cls._send_telegram_http(token_or_url.strip(), chat_id.strip(), msg, timeout=8)
        if plat == "discord":
            if not token_or_url:
                return False, "Discord Webhook URL is required."
            embed = {
                "title": "APEXHUNTER 2.0 CONNECTION TEST",
                "description": "Remote Discord webhook alerts are active and operational.",
                "color": 0x00FFAA,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "footer": {"text": f"Tested at {now_str}"},
            }
            return cls._send_discord_http(token_or_url.strip(), "", embed=embed, timeout=8)
        return False, f"Unsupported platform: {platform}"

    # -------------------------------------------------------------------------
    # Institutional Lifecycle & Session Notifications
    # -------------------------------------------------------------------------
    def notify_startup(
        self,
        account_id: str,
        mode: str,
        balance: float,
        equity: float,
        risk_pct: float,
        symbols: List[str],
        server: str = "MT5",
        daily_cb_pct: float = 4.0,
        max_floor_cb_pct: float = 8.5,
        hard_floor_pct: float = 10.0,
    ) -> None:
        mode_tag = "DRY RUN (PAPER)" if mode.upper() == "PAPER" else "LIVE EXECUTION"
        sym_str = ", ".join(symbols) if symbols else "None"
        now_str = format_dual_time(include_date=True)
        tg_text = (
            f"<b>[APEXHUNTER 2.0 STARTED - {html.escape(mode_tag)}]</b>\n\n"
            f"• <b>Account:</b> <code>{html.escape(str(account_id))}</code> ({html.escape(server)})\n"
            f"• <b>Equity:</b> ${equity:,.2f} | <b>Balance:</b> ${balance:,.2f}\n"
            f"• <b>Risk / Trade:</b> {risk_pct:.2f}%\n"
            f"• <b>Daily CB:</b> -{daily_cb_pct:.1f}% | <b>Floor CB:</b> -{max_floor_cb_pct:.1f}% (Hard: -{hard_floor_pct:.1f}%)\n"
            f"• <b>Monitored Assets:</b> {html.escape(sym_str)}\n"
            f"• <b>Started:</b> {now_str}"
        )
        fields = [
            {"name": "Account", "value": f"`{account_id}` ({server})", "inline": True},
            {"name": "Equity / Balance", "value": f"${equity:,.2f} / ${balance:,.2f}", "inline": True},
            {"name": "Risk / Trade", "value": f"{risk_pct:.2f}%", "inline": True},
            {"name": "Daily CB / Floor CB", "value": f"-{daily_cb_pct:.1f}% / -{max_floor_cb_pct:.1f}%", "inline": True},
            {"name": "Hard Floor", "value": f"-{hard_floor_pct:.1f}%", "inline": True},
            {"name": "Assets", "value": sym_str, "inline": False},
        ]
        self._enqueue(
            tg_text,
            f"APEXHUNTER 2.0 STARTED [{mode_tag}]",
            color=0x00C853 if mode.upper() == "LIVE" else 0xFFAA00,
            fields=fields,
            description="",
        )

    def notify_shutdown(self, reason: str, equity: float) -> None:
        now_str = format_dual_time(include_date=True)
        tg_text = (
            f"<b>[APEXHUNTER 2.0 SHUTDOWN]</b>\n\n"
            f"• <b>Reason:</b> {html.escape(reason)}\n"
            f"• <b>Last Equity:</b> ${equity:,.2f}\n"
            f"• <b>Time:</b> {now_str}"
        )
        self._enqueue(
            tg_text,
            "APEXHUNTER 2.0 SHUTDOWN",
            color=0xFF5555,
            fields=[
                {"name": "Reason", "value": reason, "inline": True},
                {"name": "Last Equity", "value": f"${equity:,.2f}", "inline": True},
            ],
            description="",
        )

    def notify_session(self, session_name: str, status: str) -> None:
        now_str = format_dual_time(include_date=False)
        tg_text = f"<b>[SESSION UPDATE] {html.escape(session_name)} {html.escape(status)}</b>\nTime: {now_str}"
        self._enqueue(tg_text, f"SESSION UPDATE: {session_name} {status}", color=0x3399FF, description="")

    def notify_trading_paused(self, zone_title: str, reason: str, resume_time_str: str) -> None:
        now_str = format_dual_time(include_date=False)
        tg_text = (
            f"<b>[TRADING PAUSED] {html.escape(zone_title)}</b>\n\n"
            f"• <b>Reason:</b> {html.escape(reason)}\n"
            f"• <b>Resumes:</b> {html.escape(resume_time_str)}\n"
            f"• <b>Time:</b> {now_str}"
        )
        self._enqueue(
            tg_text,
            f"TRADING PAUSED: {zone_title}",
            color=0xFFAA00,
            fields=[
                {"name": "Reason", "value": reason, "inline": False},
                {"name": "Resumes", "value": resume_time_str, "inline": True},
            ],
            description="",
        )

    def notify_trading_resumed(self, zone_title: str, details: str = "Active surveillance & execution restored.") -> None:
        now_str = format_dual_time(include_date=False)
        tg_text = (
            f"<b>[TRADING RESUMED] {html.escape(zone_title)}</b>\n\n"
            f"• <b>Details:</b> {html.escape(details)}\n"
            f"• <b>Time:</b> {now_str}"
        )
        self._enqueue(tg_text, f"TRADING RESUMED: {zone_title}", color=0x00FF88)

    # -------------------------------------------------------------------------
    # Trade Execution, BE Lock, Partials & Realized Close Alerts
    # -------------------------------------------------------------------------
    def notify_trade_entry(
        self,
        strategy: str,
        symbol: str,
        broker_symbol: str,
        direction: str,
        lots: float,
        entry: float,
        sl: float,
        tp: float,
        risk_usd: float,
        risk_pct: float,
        ticket: int,
        spread: float = 0.0,
    ) -> None:
        now_str = format_dual_time(include_date=False)
        tg_text = (
            f"<b>[TRADE OPENED] {html.escape(strategy)} | {html.escape(symbol)} ({html.escape(broker_symbol)})</b>\n\n"
            f"• <b>Side:</b> {html.escape(direction)} | <b>Lots:</b> {lots:.2f} | <b>Ticket:</b> <code>#{ticket}</code>\n"
            f"• <b>Entry:</b> <code>{entry:.5f}</code> | <b>Spread:</b> <code>{spread:.5f}</code>\n"
            f"• <b>SL:</b> <code>{sl:.5f}</code> | <b>Final TP:</b> <code>{tp:.5f}</code>\n"
            f"• <b>Risk:</b> <b>${risk_usd:,.2f}</b> ({risk_pct:.2f}%)\n"
            f"• <b>Time:</b> {now_str}"
        )
        fields = [
            {"name": "Strategy", "value": strategy, "inline": True},
            {"name": "Side / Lots", "value": f"{direction} ({lots:.2f}L)", "inline": True},
            {"name": "Ticket", "value": f"`#{ticket}`", "inline": True},
            {"name": "Entry / Spread", "value": f"`{entry:.5f}` (`{spread:.5f}`)", "inline": True},
            {"name": "SL / Final TP", "value": f"`{sl:.5f}` / `{tp:.5f}`", "inline": True},
            {"name": "Risk", "value": f"${risk_usd:,.2f} ({risk_pct:.2f}%)", "inline": True},
        ]
        color = 0x2979FF if direction.upper() == "BUY" else 0xFF6D00
        self._enqueue(
            tg_text, f"TRADE OPENED: {direction} {symbol} ({strategy})", color=color, fields=fields, description=""
        )

    def notify_trade_update(self, symbol: str, strategy: str, event: str, details: str) -> None:
        now_str = format_dual_time(include_date=False)
        tg_text = (
            f"<b>[{html.escape(event)}] {html.escape(strategy)} | {html.escape(symbol)}</b>\n"
            f"{html.escape(details)}\n"
            f"• <b>Time:</b> {now_str}"
        )
        color = 0xFF1744 if "CLOSE" in event.upper() or "CB" in event.upper() else 0x00D4FF
        self._enqueue(tg_text, f"{event}: {symbol} ({strategy})", color=color)

    def notify_trade_closed(
        self,
        strategy: str,
        symbol: str,
        ticket: int,
        exit_reason: str,
        pnl: float,
        day_pnl: Optional[float] = None,
        day_pnl_pct: Optional[float] = None,
        daily_dd_pct: Optional[float] = None,
        remaining_cushion: Optional[float] = None,
        daily_cb_pct: Optional[float] = None,
    ) -> None:
        now_str = format_dual_time(include_date=False)
        clean_reason = exit_reason.upper()
        if "TP" in clean_reason or pnl > 0:
            header_status = "WINNER CLOSED"
            color = 0x00FF88
        elif "BREAKEVEN" in clean_reason or "BE" in clean_reason or abs(pnl) < 1.0:
            header_status = "BREAKEVEN / FLAT"
            color = 0x00D4FF
        else:
            header_status = "STOP LOSS / LOSS"
            color = 0xFF4444

        daily_lines: List[str] = []
        fields: List[Dict[str, Any]] = [
            {"name": "Strategy", "value": strategy, "inline": True},
            {"name": "Ticket", "value": f"`#{ticket}`", "inline": True},
            {"name": "Total PnL", "value": f"**{format_dollar(pnl)}**", "inline": True},
            {"name": "Outcome", "value": exit_reason, "inline": False},
        ]
        if day_pnl is not None:
            pct_str = f" ({day_pnl_pct:+.2f}%)" if day_pnl_pct is not None else ""
            daily_lines.append(f"• <b>Today's Net PnL:</b> {format_dollar(day_pnl)}{pct_str}")
            fields.append({"name": "Today's Net PnL", "value": f"{format_dollar(day_pnl)}{pct_str}", "inline": True})
        if daily_dd_pct is not None:
            daily_lines.append(f"• <b>Daily Drawdown:</b> -{daily_dd_pct:.2f}%")
            fields.append({"name": "Daily Drawdown", "value": f"-{daily_dd_pct:.2f}%", "inline": True})
        if remaining_cushion is not None:
            cb_lbl = f"{daily_cb_pct:.1f}% CB" if daily_cb_pct else "Daily CB"
            daily_lines.append(f"• <b>Remaining {cb_lbl} Cushion:</b> ${remaining_cushion:,.2f}")
            fields.append({"name": "CB Cushion", "value": f"${remaining_cushion:,.2f}", "inline": True})

        daily_block = ("\n<b>Daily Risk Snapshot:</b>\n" + "\n".join(daily_lines) + "\n") if daily_lines else ""
        tg_text = (
            f"<b>[TRADE CLOSED: {html.escape(symbol)} — {header_status}]</b>\n\n"
            f"• <b>Strategy:</b> {html.escape(strategy)} | <b>Ticket:</b> <code>#{ticket}</code>\n"
            f"• <b>Outcome:</b> {html.escape(exit_reason)}\n"
            f"• <b>Trade PnL:</b> <b>{format_dollar(pnl)}</b>\n"
            f"{daily_block}"
            f"• <b>Closed:</b> {now_str}"
        )
        self._enqueue(tg_text, f"TRADE CLOSED: {symbol} — {header_status}", color=color, fields=fields, description="")

    # -------------------------------------------------------------------------
    # Prop-Firm Risk CB, Milestones, News Shield & EOD Reports
    # -------------------------------------------------------------------------
    def notify_circuit_breaker(
        self,
        cb_type: str,
        current_equity: float,
        limit_pct: float,
        loss_amount: float,
        hard_limit_pct: Optional[float] = None,
    ) -> None:
        now_str = format_dual_time(include_date=True)
        hard_note = f" (Hard Limit: -{hard_limit_pct:.1f}%)" if hard_limit_pct is not None else ""
        if cb_type == "daily":
            title = f"DAILY CIRCUIT BREAKER TRIGGERED (-{limit_pct:.1f}%){hard_note}"
            action = "Trading HALTED for remainder of server day. Account protected."
            color = 0xFF9900
        elif cb_type == "recovery":
            title = f"FLOOR CB RECOVERY MODE (-{limit_pct:.1f}%){hard_note}"
            action = "Sizing automatically reduced to 0.20% Recovery Mode."
            color = 0xFF9900
        else:
            title = f"EMERGENCY HARD/MAX FLOOR CIRCUIT BREAKER (-{limit_pct:.1f}%){hard_note}"
            action = "All open positions liquidated. Bot permanently halted to protect prop account."
            color = 0xFF0000

        tg_text = (
            f"<b>[{html.escape(title)}]</b>\n\n"
            f"• <b>Current Equity:</b> ${current_equity:,.2f}\n"
            f"• <b>Loss Drawn:</b> -${abs(loss_amount):,.2f}\n"
            f"• <b>Action:</b> {html.escape(action)}\n"
            f"• <b>Time:</b> {now_str}"
        )
        self._enqueue(
            tg_text,
            title,
            color=color,
            fields=[
                {"name": "Current Equity", "value": f"${current_equity:,.2f}", "inline": True},
                {"name": "Drawdown", "value": f"-${abs(loss_amount):,.2f} (-{limit_pct:.1f}%)", "inline": True},
                {"name": "Action", "value": action, "inline": False},
            ],
            description="",
        )

    def notify_challenge_passed(
        self,
        account_id: str,
        phase: Any,
        target_pct: float,
        current_balance: float,
        profit_dollar: float,
        profit_pct: float,
        is_final: bool = False,
        server: str = "MT5",
    ) -> None:
        now_str = format_dual_time(include_date=True)
        title = "PROP FIRM CHALLENGE FULLY PASSED!" if is_final else f"PHASE {phase} TARGET REACHED (+{target_pct:.1f}%)!"
        tg_text = (
            f"<b>[{title}]</b>\n\n"
            f"• <b>Account:</b> <code>{html.escape(str(account_id))}</code> ({html.escape(server)})\n"
            f"• <b>Closed Balance:</b> <b>${current_balance:,.2f}</b>\n"
            f"• <b>Profit Gained:</b> +${profit_dollar:,.2f} (+{profit_pct:.2f}%)\n"
            f"• <b>Time:</b> {now_str}"
        )
        self._enqueue(
            tg_text,
            title,
            color=0xFFD700 if is_final else 0x00D084,
            fields=[
                {"name": "Account", "value": f"`{account_id}` ({server})", "inline": True},
                {"name": "Closed Balance", "value": f"${current_balance:,.2f}", "inline": True},
                {"name": "Profit", "value": f"+${profit_dollar:,.2f} (+{profit_pct:.2f}%)", "inline": True},
            ],
            description="",
        )

    def notify_phase_transition(
        self,
        account_id: str,
        new_phase_name: str,
        start_balance: float,
        target_pct: float,
        active_risk_pct: float,
        server: str = "MT5",
    ) -> None:
        now_str = format_dual_time(include_date=True)
        target_str = f"+{target_pct:.1f}% Target" if target_pct > 0 else "Bi-Weekly Funded Payouts"
        tg_text = (
            f"<b>[ACCOUNT LIFECYCLE UPDATED: {html.escape(new_phase_name.upper())}]</b>\n\n"
            f"• <b>Account:</b> <code>{html.escape(str(account_id))}</code> ({html.escape(server)})\n"
            f"• <b>Phase Start Balance:</b> ${start_balance:,.2f}\n"
            f"• <b>Target Milestone:</b> {target_str}\n"
            f"• <b>Active Sizing Risk:</b> {active_risk_pct:.2f}%\n"
            f"• <b>Time:</b> {now_str}"
        )
        self._enqueue(
            tg_text,
            f"LIFECYCLE UPDATED: {new_phase_name.upper()}",
            color=0x3498DB,
            fields=[
                {"name": "Account", "value": f"`{account_id}` ({server})", "inline": True},
                {"name": "Start Balance", "value": f"${start_balance:,.2f}", "inline": True},
                {"name": "Risk / Target", "value": f"{active_risk_pct:.2f}% | {target_str}", "inline": True},
            ],
            description="",
        )

    def notify_news_shield_activated(self, summary: str) -> None:
        now_str = format_dual_time(include_date=False)
        tg_text = (
            f"<b>[HIGH-IMPACT NEWS SHIELD ACTIVATED]</b>\n\n"
            f"• <b>Event Window:</b> {html.escape(summary)}\n"
            f"• <b>Status:</b> New entries on affected currency paused (15m before / 15m after).\n"
            f"• <b>Time:</b> {now_str}"
        )
        self._enqueue(tg_text, "HIGH-IMPACT NEWS SHIELD ACTIVATED", color=0xFFAA00)

    def notify_news_shield_lifted(self, summary: str) -> None:
        now_str = format_dual_time(include_date=False)
        tg_text = (
            f"<b>[HIGH-IMPACT NEWS SHIELD LIFTED]</b>\n\n"
            f"• <b>Cleared Event:</b> {html.escape(summary)}\n"
            f"• <b>Status:</b> Normal surveillance & execution restored.\n"
            f"• <b>Time:</b> {now_str}"
        )
        self._enqueue(tg_text, "HIGH-IMPACT NEWS SHIELD LIFTED", color=0x00FF88)

    def notify_regime_change(self, state: str, multiplier: float, reason: str) -> None:
        now_str = format_dual_time(include_date=False)
        color_map = {
            "PAUSED": 0xFF1744,
            "DEFENSIVE": 0xFFAA00,
            "PRIME_EXPANSION": 0x00E676,
            "NORMAL": 0x3399FF,
        }
        tg_text = (
            f"<b>[REGIME GUARDIAN: {html.escape(state)} ({multiplier:.2f}x)]</b>\n\n"
            f"• <b>Exposure Multiplier:</b> <b>{multiplier:.2f}x</b>\n"
            f"• <b>Reason:</b> {html.escape(reason)}\n"
            f"• <b>Time:</b> {now_str}"
        )
        self._enqueue(
            tg_text,
            f"REGIME GUARDIAN: {state} ({multiplier:.2f}x)",
            color=color_map.get(state, 0x3399FF),
            fields=[
                {"name": "Regime State", "value": f"`{state}`", "inline": True},
                {"name": "Exposure", "value": f"**{multiplier:.2f}x**", "inline": True},
                {"name": "Reason", "value": reason, "inline": False},
            ],
            description="",
        )

    def notify_daily_summary(
        self,
        date_str: str,
        starting_equity: float,
        closing_equity: float,
        balance: float,
        daily_pnl: float,
        daily_pnl_pct: float,
        daily_dd_pct: float,
        cushion_remaining: float,
        reconcile_status: str = "PENDING",
    ) -> None:
        now_str = format_dual_time(include_date=True)
        pnl_str = format_dollar(daily_pnl, force_sign=True)
        status_label = "PROFITABLE" if daily_pnl > 0 else ("DRAWDOWN PROTECTED" if daily_pnl < 0 else "FLAT")
        color = 0x00FF88 if daily_pnl > 0 else (0xFF4444 if daily_pnl < 0 else 0x3399FF)
        tg_text = (
            f"<b>[DAILY PERFORMANCE SUMMARY - {html.escape(date_str)}]</b>\n"
            f"<b>Session Status:</b> {status_label}\n\n"
            f"• <b>Net Session PnL:</b> {pnl_str} ({daily_pnl_pct:+.2f}%)\n"
            f"• <b>Daily Peak DD:</b> -{daily_dd_pct:.2f}% | <b>CB Cushion:</b> ${cushion_remaining:,.2f}\n"
            f"• <b>Start Anchor:</b> ${starting_equity:,.2f} | <b>Closing Eq:</b> ${closing_equity:,.2f}\n"
            f"• <b>Account Balance:</b> ${balance:,.2f} | <b>Recon:</b> {html.escape(reconcile_status)}\n"
            f"• <b>Time:</b> {now_str}"
        )
        fields = [
            {"name": "Session PnL", "value": f"{pnl_str} ({daily_pnl_pct:+.2f}%)", "inline": True},
            {"name": "Daily DD / Cushion", "value": f"-{daily_dd_pct:.2f}% / ${cushion_remaining:,.2f}", "inline": True},
            {"name": "Balance / Equity", "value": f"${balance:,.2f} / ${closing_equity:,.2f}", "inline": True},
        ]
        self._enqueue(
            tg_text, f"DAILY PERFORMANCE SUMMARY ({date_str})", color=color, fields=fields, description=""
        )

    def notify_weekend_close(self, closed_count: int, total_pnl: float) -> None:
        now_str = format_dual_time(include_date=True)
        tg_text = (
            f"<b>[WEEKEND FLATTEN COMPLETED]</b>\n\n"
            f"• <b>Positions Flattened:</b> {closed_count}\n"
            f"• <b>Realized Flatten PnL:</b> {format_dollar(total_pnl)}\n"
            f"• <b>Time:</b> {now_str}"
        )
        self._enqueue(tg_text, "WEEKEND FLATTEN COMPLETED", color=0x90A4AE)

    def notify_nightly_reconcile(self, report: Any) -> None:
        if isinstance(report, dict):
            status = report.get("status", "UNKNOWN")
            session_date = report.get("date") or report.get("session_date", "")
            counts = report.get("counts", {})
            live_c = counts.get("live_entries", 0)
            bt_c = counts.get("expected", 0)
            matched_c = counts.get("matched", 0)
            skips_c = counts.get("explained_skips", 0)
            missed_c = int(counts.get("missed_bugs", 0))
            phantom_c = int(counts.get("phantom_bugs", 0))
            disc_c = missed_c + phantom_c
            err_c = counts.get("runtime_errors", 0)
        else:
            status = getattr(report, "status", "UNKNOWN")
            session_date = getattr(report, "session_date", "")
            live_c = getattr(report, "live_count", 0)
            bt_c = getattr(report, "backtest_count", 0)
            matched_c = getattr(report, "matched_count", 0)
            skips_c = getattr(report, "explained_skips", 0)
            missed_c = getattr(report, "missed_bugs", 0)
            phantom_c = getattr(report, "phantom_bugs", 0)
            disc_c = len(getattr(report, "discrepancies", []) or [])
            err_c = getattr(report, "runtime_error_count", 0)
        tg_text = (
            f"<b>[NIGHTLY RECONCILIATION - {html.escape(str(status))}]</b>\n\n"
            f"• <b>Session:</b> <code>{html.escape(str(session_date))}</code>\n"
            f"• <b>Expected Backtest Signals:</b> {bt_c} | <b>Live Entries:</b> {live_c}\n"
            f"• <b>Matched:</b> {matched_c} | <b>Shield Skips:</b> {skips_c}\n"
            f"• <b>Missed Bugs:</b> {missed_c} | <b>Phantom Bugs:</b> {phantom_c} | <b>Errors:</b> {err_c}\n"
            f"• <b>Time:</b> {format_dual_time(include_date=True)}"
        )
        fields = [
            {"name": "Status", "value": f"`{status}`", "inline": True},
            {"name": "Expected / Live", "value": f"{bt_c} / {live_c}", "inline": True},
            {"name": "Matched / Skips", "value": f"{matched_c} / {skips_c}", "inline": True},
            {"name": "Discrepancies / Errors", "value": f"{disc_c} / {err_c}", "inline": True},
        ]
        color = 0x00E676 if str(status).upper() in ("GREEN", "PASS") else 0xFF1744
        self._enqueue(
            tg_text,
            f"Nightly Reconciliation: {status} ({session_date})",
            color=color,
            fields=fields,
            description="",
        )
