"""Dynamic 4-Stage Broker Symbol Auto-Resolver for ApexHunter 2.0.

Handles any retail or prop-firm broker naming convention (prefixes, suffixes,
slashes, hashtags, cash/spot markers, index aliases) without hardcoding:
1. Exact case-insensitive match
2. Canonical alias dictionary lookup
3. Prefix/suffix stripped match
4. Universal semantic discovery (shortest clean match for Gold, NAS100, US30, and 6-char FX)
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class SymbolMatchResult:
    canonical: str
    broker_symbol: Optional[str] = None
    status: str = "DISABLED_BY_BROKER"
    specs: Dict[str, Any] = field(default_factory=dict)


class AssetHandler:
    """Multi-stage fuzzy broker symbol resolver for MT5."""

    DEFAULT_TARGETS = [
        "XAUUSD", "NAS100", "US30",
        "EURUSD", "GBPUSD", "AUDUSD", "USDJPY", "USDCAD", "AUDJPY",
    ]

    CANONICAL_ALIASES: Dict[str, List[str]] = {
        "XAUUSD": ["XAUUSD", "GOLD", "XAU/USD", "XAUUSD.m", "GOLD.m", "XAUUSD.pro", "GOLD.pro", "XAUUSD.raw", "XAUUSD+"],
        "NAS100": ["NAS100", "USTEC", "US100", "NDX", "NDX100", "NQ100", "USA100", "USATECH", "TECH100", "NAS100.cash", "USTEC.cash", "US100.cash"],
        "US30": ["US30", "DJ30", "WS30", "DOW30", "USA30", "WALLST30", "US30.cash", "DJ30.cash"],
        "EURUSD": ["EURUSD", "EUR/USD"],
        "GBPUSD": ["GBPUSD", "GBP/USD"],
        "AUDUSD": ["AUDUSD", "AUD/USD"],
        "USDJPY": ["USDJPY", "USD/JPY"],
        "USDCAD": ["USDCAD", "USD/CAD"],
        "AUDJPY": ["AUDJPY", "AUD/JPY"],
    }

    PREFIX_RE = re.compile(r"^[#]*(pro\.|ecn\.|ecn_|std\.|std_|r_|r\.|raw\.|raw_|sb\.|sb_|m\.|i\.)", re.IGNORECASE)
    SUFFIX_RE = re.compile(
        r"(\.m|\.r|\.raw|\.pro|\.ecn|\.std|\.sc|\.stp|\.zero|\.micro|\.c|\.a|\.s|\.f|\.x|\.z|\+|_i|_sb|_z|_micro|\.cash|cash|_b|-ecn)$",
        re.IGNORECASE,
    )
    NON_USD_FIATS = ("EUR", "AUD", "GBP", "CHF", "JPY", "NZD", "CAD")

    def __init__(self, canonical_targets: Optional[List[str]] = None, logger: Optional[logging.Logger] = None):
        self.canonical_targets = canonical_targets or list(self.DEFAULT_TARGETS)
        self.logger = logger or logging.getLogger("AssetHandler")
        self.resolved_symbols: Dict[str, SymbolMatchResult] = {}
        self.broker_to_canonical: Dict[str, str] = {}

    @classmethod
    def _strip_delims(cls, sym: str) -> str:
        return re.sub(r"[/._\-+#\s]+", "", sym.strip()).upper()

    @classmethod
    def _normalize(cls, sym: str) -> str:
        s = sym.strip().lstrip("#")
        s = cls.PREFIX_RE.sub("", s)
        s = cls.SUFFIX_RE.sub("", s)
        return cls._strip_delims(s)

    @classmethod
    def _is_gold(cls, sym: str) -> bool:
        upper = cls._strip_delims(sym)
        if "XAU" not in upper and "GOLD" not in upper:
            return False
        if any(f in upper for f in cls.NON_USD_FIATS) and "USD" not in upper:
            return False
        return True

    @classmethod
    def _is_nasdaq(cls, sym: str) -> bool:
        upper = sym.upper()
        stripped = cls._strip_delims(sym)
        if any(tok in stripped for tok in ("NAS100", "USTEC", "US100", "NDX", "USA100", "USATECH", "TECH100", "NQ100")):
            return True
        return bool(re.search(r"(^|[#._\-])(NQ|TECH)(\d+|[._\-]|CASH|$)", upper))

    @classmethod
    def _is_us30(cls, sym: str) -> bool:
        upper = sym.upper()
        stripped = cls._strip_delims(sym)
        if any(tok in stripped for tok in ("US30", "DJ30", "WS30", "DOW30", "USA30", "WALLST30")):
            return True
        return bool(re.search(r"(^|[#._\-])(DOW|YM)(\d+|[._\-]|CASH|$)", upper))

    def _semantic_match(self, canonical: str, candidates: List[str]) -> Optional[str]:
        canon_u = canonical.upper()
        # Sort shortest first so clean spot symbols beat verbose futures/CFD contracts
        ordered = sorted(candidates, key=len)
        if canon_u == "XAUUSD":
            for s in ordered:
                if self._is_gold(s):
                    return s
        elif canon_u == "NAS100":
            for s in ordered:
                if self._is_nasdaq(s):
                    return s
        elif canon_u == "US30":
            for s in ordered:
                if self._is_us30(s):
                    return s
        else:
            for s in ordered:
                if canon_u in self._strip_delims(s):
                    return s
        return None

    def resolve_symbol(self, canonical: str, available_symbols: List[str]) -> Optional[str]:
        """Resolve a single canonical symbol through all 4 matching stages."""
        if not available_symbols:
            return None

        exact_map = {s.upper(): s for s in available_symbols}
        # Stage 1: Exact case-insensitive match
        if canonical.upper() in exact_map:
            return exact_map[canonical.upper()]

        # Stage 2: Known alias match
        aliases = self.CANONICAL_ALIASES.get(canonical, [canonical])
        for alias in aliases:
            if alias.upper() in exact_map:
                return exact_map[alias.upper()]

        # Stage 3: Prefix/suffix stripped match
        norm_map: Dict[str, str] = {}
        for s in sorted(available_symbols, key=len):
            norm_map.setdefault(self._normalize(s), s)
        for cand in [canonical] + aliases:
            nc = self._normalize(cand)
            if nc in norm_map:
                return norm_map[nc]

        # Stage 4: Universal fuzzy semantic discovery (arbitrary unknown suffixes/prefixes)
        return self._semantic_match(canonical, available_symbols)

    def resolve_from_list(self, available_broker_symbols: List[str]) -> Dict[str, SymbolMatchResult]:
        """Resolve all canonical targets against a list of broker symbol names."""
        self.resolved_symbols.clear()
        self.broker_to_canonical.clear()

        for target in self.canonical_targets:
            matched = self.resolve_symbol(target, available_broker_symbols)
            if matched:
                self.resolved_symbols[target] = SymbolMatchResult(canonical=target, broker_symbol=matched, status="ACTIVE")
                self.broker_to_canonical[matched] = target
            else:
                self.resolved_symbols[target] = SymbolMatchResult(canonical=target, broker_symbol=None, status="DISABLED_BY_BROKER")
        return self.resolved_symbols
