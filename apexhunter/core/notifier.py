"""
Non-blocking Remote Notification Engine (Telegram & Discord Webhook) for ApexHunter 2.0.
Uses Python stdlib urllib + background queue thread so MT5 tick execution never blocks.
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


def format_dual_time(dt_utc: Optional[datetime] = None, include_date: bool = False) -> str:
    """Format timestamp in both UTC and IST (UTC+5:30)."""
    now = dt_utc or datetime.now(timezone.utc)
    ist = now + timedelta(hours=5, minutes=30)
    if include_date:
        return f"{now.strftime('%Y-%m-%d %H:%M:%S')} UTC / {ist.strftime('%H:%M:%S')} IST"
    return f"{now.strftime('%H:%M:%S')} UTC / {ist.strftime('%H:%M:%S')} IST"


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
        self.msg_queue: "queue.Queue[Optional[Tuple[str, Dict[str, Any]]]]" = queue.Queue(maxsize=100)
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

    def _enqueue(self, text: str, title: str, color: int = 0x00FFAA, fields: Optional[List[Dict[str, Any]]] = None) -> None:
        platform = self.active_platform
        if platform == "telegram":
            payload: Dict[str, Any] = {"text": text}
        elif platform == "discord":
            embed: Dict[str, Any] = {
                "title": title,
                "description": self._strip_html_tags(text),
                "color": color,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "footer": {"text": f"ApexHunter 2.0 | {format_dual_time()}"},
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

    def notify_startup(
        self, account_id: str, mode: str, balance: float, equity: float, risk_pct: float, symbols: List[str]
    ) -> None:
        sym_str = ", ".join(symbols) if symbols else "None"
        text = (
            f"<b>[APEXHUNTER 2.0 STARTED - {html.escape(mode.upper())}]</b>\n"
            f"Account: <code>{html.escape(str(account_id))}</code>\n"
            f"Balance: <b>${balance:,.2f}</b> | Equity: <b>${equity:,.2f}</b>\n"
            f"Risk/Trade: <b>{risk_pct:.2f}%</b>\n"
            f"Pairs: {html.escape(sym_str)}\n"
            f"Time: {format_dual_time(include_date=True)}"
        )
        self._enqueue(text, f"ApexHunter 2.0 Started ({mode.upper()})", color=0x00C853)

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
    ) -> None:
        text = (
            f"<b>[ENTRY] {html.escape(strategy)} | {html.escape(symbol)} ({html.escape(broker_symbol)})</b>\n"
            f"Side: <b>{html.escape(direction)}</b> | Lots: <b>{lots:.2f}</b> | Ticket: <code>{ticket}</code>\n"
            f"Entry: <code>{entry:.5f}</code> | SL: <code>{sl:.5f}</code> | TP: <code>{tp:.5f}</code>\n"
            f"Risk: <b>${risk_usd:,.2f}</b> ({risk_pct:.2f}%)\n"
            f"Time: {format_dual_time()}"
        )
        color = 0x2979FF if direction.upper() == "BUY" else 0xFF6D00
        self._enqueue(text, f"TRADE ENTRY: {direction} {symbol} ({strategy})", color=color)

    def notify_trade_update(self, symbol: str, strategy: str, event: str, details: str) -> None:
        text = (
            f"<b>[{html.escape(event)}] {html.escape(strategy)} | {html.escape(symbol)}</b>\n"
            f"{html.escape(details)}\n"
            f"Time: {format_dual_time()}"
        )
        color = 0xFF1744 if "CLOSE" in event.upper() or "CB" in event.upper() else 0xFFD600
        self._enqueue(text, f"{event}: {symbol} ({strategy})", color=color)

    def notify_nightly_reconcile(self, report: Any) -> None:
        if isinstance(report, dict):
            status = report.get("status", "UNKNOWN")
            session_date = report.get("date") or report.get("session_date", "")
            counts = report.get("counts", {})
            live_c = counts.get("live_entries", 0)
            bt_c = counts.get("expected", 0)
            disc_c = int(counts.get("missed_bugs", 0)) + int(counts.get("phantom_bugs", 0))
            err_c = counts.get("runtime_errors", 0)
        else:
            status = getattr(report, "status", "UNKNOWN")
            session_date = getattr(report, "session_date", "")
            live_c = getattr(report, "live_count", 0)
            bt_c = getattr(report, "backtest_count", 0)
            disc_c = len(getattr(report, "discrepancies", []) or [])
            err_c = getattr(report, "runtime_error_count", 0)
        text = (
            f"<b>[NIGHTLY RECONCILIATION - {html.escape(str(status))}]</b>\n"
            f"Session: <code>{html.escape(str(session_date))}</code>\n"
            f"Live Trades: <b>{live_c}</b> | Backtest Expected: <b>{bt_c}</b>\n"
            f"Discrepancies: <b>{disc_c}</b> | Runtime Errors: <b>{err_c}</b>\n"
            f"Time: {format_dual_time(include_date=True)}"
        )
        color = 0x00E676 if status == "PASS" else 0xFF1744
        self._enqueue(text, f"Nightly Reconciliation: {status} ({session_date})", color=color)

    def notify_shutdown(self, reason: str, equity: float) -> None:
        text = (
            f"<b>[APEXHUNTER 2.0 STOPPED]</b>\n"
            f"Reason: {html.escape(reason)}\n"
            f"Last Equity: <b>${equity:,.2f}</b>\n"
            f"Time: {format_dual_time(include_date=True)}"
        )
        self._enqueue(text, "ApexHunter 2.0 Stopped", color=0x90A4AE)
