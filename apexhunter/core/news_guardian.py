"""Forex Factory High-Impact Economic News Guardian for ApexHunter 2.0.

Rules:
- Fetches High-Impact events from Forex Factory (FairEconomy JSON feed) with 4h disk cache.
- Auto-maps affected currencies per instrument (XAUUSD/NAS100/US30 -> USD; 6-char FX -> base & quote).
- Entry Embargo: Pauses new entries 15m before to 15m after high-impact news on affected currencies.
- Option A Protection: Auto-closes open positions on affected currencies 10m before high-impact news.
"""

from __future__ import annotations

import json
import logging
import os
import re
import ssl
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


@dataclass(frozen=True)
class EconomicEvent:
    title: str
    country: str
    date_utc: datetime
    impact: str
    forecast: str = ""
    previous: str = ""


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    try:
        return ssl.create_default_context()
    except Exception:
        return ssl._create_unverified_context()


class NewsGuardian:
    """Automated Forex Factory high-impact news shield and pre-news closer."""

    INDEX_COMMODITY_MAP: Dict[str, List[str]] = {
        "XAUUSD": ["USD"],
        "GOLD": ["USD"],
        "NAS100": ["USD"],
        "USTEC": ["USD"],
        "US100": ["USD"],
        "US30": ["USD"],
        "DJ30": ["USD"],
        "SPX500": ["USD"],
        "GER40": ["EUR"],
        "UK100": ["GBP"],
    }

    SUFFIX_RE = re.compile(r"(\.m|\.raw|\.pro|\.ecn|\.std|\.c|\.a|\.s|\+|_i|_sb|\.cash|cash|_b)$", re.IGNORECASE)
    PREFIX_RE = re.compile(r"^(pro\.|ecn\.|ecn_|std\.|std_|r_|r\.|raw\.|raw_|sb\.|sb_|m\.|i\.)", re.IGNORECASE)

    def __init__(
        self,
        cache_dir: Optional[str] = None,
        pre_minutes: int = 15,
        post_minutes: int = 15,
        close_lead_minutes: int = 10,
        cache_expiry_hours: float = 4.0,
        feed_url: str = DEFAULT_FEED_URL,
        auto_fetch: bool = True,
        logger: Optional[logging.Logger] = None,
    ):
        self.logger = logger or logging.getLogger("NewsGuardian")
        if cache_dir is None:
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            cache_dir = os.path.join(root, "logs")
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self.cache_file = os.path.join(self.cache_dir, "news_calendar_cache.json")

        self.pre_minutes = pre_minutes
        self.post_minutes = post_minutes
        self.close_lead_minutes = close_lead_minutes
        self.cache_expiry_hours = cache_expiry_hours
        self.feed_url = feed_url

        self.events: List[EconomicEvent] = []
        self.last_refresh_utc: Optional[datetime] = None
        if auto_fetch:
            self.refresh_calendar(force=False)

    @classmethod
    def clean_symbol(cls, symbol: str) -> str:
        s = cls.PREFIX_RE.sub("", symbol.strip())
        s = cls.SUFFIX_RE.sub("", s)
        return s.replace("/", "").replace("-", "").upper()

    @classmethod
    def get_driving_currencies(cls, symbol: str) -> List[str]:
        """Auto-map any symbol to the currency codes whose news affects it."""
        clean = cls.clean_symbol(symbol)
        if clean in cls.INDEX_COMMODITY_MAP:
            return list(cls.INDEX_COMMODITY_MAP[clean])
        if "XAU" in clean or "GOLD" in clean or "NAS" in clean or "US30" in clean or "USTEC" in clean:
            return ["USD"]
        if len(clean) >= 6:
            return [clean[:3], clean[3:6]]
        return ["USD"]

    def _parse_events(self, raw_items: Any) -> None:
        parsed: List[EconomicEvent] = []
        if not isinstance(raw_items, list):
            self.events = []
            return
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            if str(item.get("impact", "")).strip().lower() != "high":
                continue
            date_str = item.get("date")
            if not date_str:
                continue
            try:
                dt = datetime.fromisoformat(str(date_str))
                dt_utc = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
            except Exception:
                continue
            parsed.append(EconomicEvent(
                title=str(item.get("title", "High-Impact News")),
                country=str(item.get("country", "")).strip().upper(),
                date_utc=dt_utc,
                impact="High",
                forecast=str(item.get("forecast", "")),
                previous=str(item.get("previous", "")),
            ))
        parsed.sort(key=lambda e: e.date_utc)
        self.events = parsed

    def load_from_cache(self) -> bool:
        if not os.path.exists(self.cache_file):
            return False
        try:
            with open(self.cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._parse_events(data)
            return True
        except Exception as exc:
            self.logger.warning("Failed to load news cache: %s", exc)
            return False

    def refresh_calendar(self, force: bool = False) -> bool:
        """Load fresh cache if valid, else fetch from Forex Factory feed."""
        now_utc = datetime.now(timezone.utc)
        if not force and self.last_refresh_utc is not None:
            if (now_utc - self.last_refresh_utc).total_seconds() < self.cache_expiry_hours * 3600.0:
                return True

        if not force and os.path.exists(self.cache_file):
            mtime = datetime.fromtimestamp(os.path.getmtime(self.cache_file), tz=timezone.utc)
            if (now_utc - mtime).total_seconds() < self.cache_expiry_hours * 3600.0:
                if self.load_from_cache():
                    self.last_refresh_utc = mtime
                    return True

        try:
            req = urllib.request.Request(
                self.feed_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ApexHunter/2.0"},
            )
            try:
                with urllib.request.urlopen(req, timeout=10, context=_ssl_context()) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
            except Exception as ssl_err:
                if "cert" in str(ssl_err).lower() or "ssl" in str(ssl_err).lower():
                    with urllib.request.urlopen(req, timeout=10, context=ssl._create_unverified_context()) as resp:
                        raw = json.loads(resp.read().decode("utf-8"))
                else:
                    raise
            with open(self.cache_file, "w", encoding="utf-8") as f:
                json.dump(raw, f, indent=2)
            self._parse_events(raw)
            self.last_refresh_utc = now_utc
            return True
        except Exception as exc:
            self.logger.warning("News calendar fetch failed (%s); using local cache.", exc)
            self.last_refresh_utc = now_utc - timedelta(hours=max(0.0, self.cache_expiry_hours - 1.0))
            return self.load_from_cache()

    def is_news_embargo(self, symbol: str, now_utc: datetime) -> Tuple[bool, str]:
        """Return (True, reason) if now_utc is within [-15m, +15m] of High-Impact news for symbol."""
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        else:
            now_utc = now_utc.astimezone(timezone.utc)

        currencies = self.get_driving_currencies(symbol)
        for ev in self.events:
            if ev.country not in currencies:
                continue
            diff_sec = (now_utc - ev.date_utc).total_seconds()
            if -(self.pre_minutes * 60) <= diff_sec <= (self.post_minutes * 60):
                mins = int(abs(diff_sec) // 60)
                phase = f"{mins}m before" if diff_sec < 0 else f"{mins}m after"
                return True, f"{ev.country} {ev.title} ({phase} @ {ev.date_utc.strftime('%H:%M')} UTC)"
        return False, ""

    def should_close_before_news(self, symbol: str, now_utc: datetime) -> Tuple[bool, str]:
        """Option A: Return (True, reason) if affected High-Impact news occurs within <= 10m."""
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        else:
            now_utc = now_utc.astimezone(timezone.utc)

        currencies = self.get_driving_currencies(symbol)
        for ev in self.events:
            if ev.country not in currencies:
                continue
            diff_sec = (ev.date_utc - now_utc).total_seconds()
            if 0 <= diff_sec <= (self.close_lead_minutes * 60):
                mins = int(diff_sec // 60)
                return True, f"Pre-News Close: {ev.country} {ev.title} in {mins}m"
        return False, ""

    def get_upcoming_events(self, now_utc: Optional[datetime] = None, hours_ahead: int = 48) -> List[EconomicEvent]:
        if now_utc is None:
            now = datetime.now(timezone.utc)
        elif now_utc.tzinfo is None:
            now = now_utc.replace(tzinfo=timezone.utc)
        else:
            now = now_utc.astimezone(timezone.utc)
        end = now + timedelta(hours=hours_ahead)
        start = now - timedelta(minutes=self.post_minutes)
        return [ev for ev in self.events if start <= ev.date_utc <= end]

    def get_active_shield_summary(self, symbols: List[str], now_utc: datetime) -> Optional[str]:
        """Return compact ticker summary if any monitored symbol is currently in news embargo."""
        for sym in symbols:
            blocked, desc = self.is_news_embargo(sym, now_utc)
            if blocked:
                return desc
        return None
