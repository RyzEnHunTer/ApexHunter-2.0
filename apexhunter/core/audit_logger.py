"""Structured Persistent Audit Logger for ApexHunter 2.0.

Writes two daily files under `logs/`:
1. `market_calculations_YYYYMMDD.csv` — Every signal evaluation, shield rejection
   (News, Dynamic Spread, CB, Max FX), execution, and BE/partial exit event.
2. `apexhunter_YYYYMMDD.log` — Human-readable dual UTC/IST operational & error log.
"""

import csv
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional


class DailyFileLogHandler(logging.Handler):
    """Routes Python logger records into `logs/apexhunter_YYYYMMDD.log`."""

    def __init__(self, audit_logger: "MarketAuditLogger"):
        super().__init__()
        self.audit_logger = audit_logger

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.audit_logger.log_event(record.levelname, msg)
        except Exception:
            pass


class MarketAuditLogger:
    """Thread-safe CSV decision & text event logger."""

    CSV_HEADERS = [
        "timestamp_utc", "timestamp_ist", "engine", "symbol", "bar_time_utc",
        "decision", "reason", "entry_price", "sl_price", "tp_price", "spread",
    ]

    def __init__(self, log_dir: Optional[str] = None):
        if log_dir is None:
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            log_dir = os.path.join(root, "logs")
        self.log_dir = os.path.abspath(log_dir)
        os.makedirs(self.log_dir, exist_ok=True)
        self._lock = threading.Lock()

    @staticmethod
    def _day_tag(dt_utc: datetime) -> str:
        return dt_utc.astimezone(timezone.utc).strftime("%Y%m%d")

    def log_event(self, level: str, message: str, now_utc: Optional[datetime] = None) -> None:
        dt = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ist = dt + timedelta(hours=5, minutes=30)
        log_path = os.path.join(self.log_dir, f"apexhunter_{self._day_tag(dt)}.log")
        line = f"{dt.strftime('%Y-%m-%d %H:%M:%S')} UTC ({ist.strftime('%H:%M:%S')} IST) [{level.upper()}] {message}\n"
        with self._lock:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line)

    def log_evaluation(
        self,
        now_utc: datetime,
        engine: str,
        symbol: str,
        bar_time: Optional[datetime],
        decision: str,
        reason: str,
        entry_price: Optional[float] = None,
        sl_price: Optional[float] = None,
        tp_price: Optional[float] = None,
        spread: Optional[float] = None,
    ) -> None:
        dt = now_utc.astimezone(timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)
        ist = dt + timedelta(hours=5, minutes=30)
        csv_path = os.path.join(self.log_dir, f"market_calculations_{self._day_tag(dt)}.csv")
        bar_str = bar_time.astimezone(timezone.utc).isoformat() if (bar_time and bar_time.tzinfo) else str(bar_time or "")

        row = [
            dt.isoformat(),
            ist.strftime("%Y-%m-%d %H:%M:%S"),
            engine,
            symbol,
            bar_str,
            decision,
            reason,
            f"{entry_price:.5f}" if entry_price is not None else "",
            f"{sl_price:.5f}" if sl_price is not None else "",
            f"{tp_price:.5f}" if tp_price is not None else "",
            f"{spread:.5f}" if spread is not None else "",
        ]
        with self._lock:
            write_hdr = not os.path.exists(csv_path)
            with open(csv_path, "a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                if write_hdr:
                    writer.writerow(self.CSV_HEADERS)
                writer.writerow(row)
