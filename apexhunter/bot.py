"""Unified ApexHunter 2.0 Orchestrator.

Runs DC Pure V2 (XAUUSD, NAS100, US30) and LK Forex Weekly-Trend (6 FX pairs)
in parallel under a single shared Prop-Firm Risk Guardian, Forex Factory
NewsGuardian (15m/15m embargo), DynamicSpreadGuardian, MarketAuditLogger,
and automated 21:05 UTC NightlyReconciler.
"""

import logging
import os
import threading
import time
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from apexhunter.config import ApexHunterConfig
from apexhunter.core.asset_handler import AssetHandler
from apexhunter.core.audit_logger import DailyFileLogHandler, MarketAuditLogger
from apexhunter.core.dc_pure_v2 import DCPureSignal, DCPureV2Engine
from apexhunter.core.dxy_engine import SyntheticDXYEngine
from apexhunter.core.lk_forex import LKForexEngine, LKForexSignal
from apexhunter.core.mt5_bridge import MT5Bridge
from apexhunter.core.nightly_reconciler import NightlyReconciler
from apexhunter.core.news_guardian import NewsGuardian
from apexhunter.core.notifier import NotificationManager
from apexhunter.core.persistence import BotPersistenceManager
from apexhunter.core.regime_guardian import MarketRegimeGuardian
from apexhunter.core.risk_guardian import RiskGuardian
from apexhunter.core.spread_guardian import DynamicSpreadGuardian


def split_fx_order_tiers(
    total_lots: float,
    tp_prices: List[float],
    tiers: Tuple[Tuple[float, float], ...],
    volume_min: float = 0.01,
    volume_step: float = 0.01,
) -> List[Tuple[float, float]]:
    """Split total FX volume across 3 server-side TP orders (30/30/40) with micro-lot fallbacks."""
    step = volume_step if volume_step > 0 else 0.01
    vmin = volume_min if volume_min > 0 else 0.01
    total = round(round(float(total_lots) / step) * step, 2)
    if total < vmin:
        total = vmin

    tp1 = tp_prices[0]
    tp_last = tp_prices[-1]
    if total < (vmin * 2.0) - 1e-9:
        return [(total, tp1)]
    if total < (vmin * 3.0) - 1e-9 or len(tp_prices) < 3:
        v1 = vmin
        v2 = round(total - v1, 2)
        return [(v1, tp1), (v2, tp_last)]

    w1 = tiers[0][1] if len(tiers) > 0 else 0.30
    w2 = tiers[1][1] if len(tiers) > 1 else 0.30
    v1 = max(vmin, round(round((total * w1) / step) * step, 2))
    v2 = max(vmin, round(round((total * w2) / step) * step, 2))
    v3 = round(total - v1 - v2, 2)
    while v3 < vmin - 1e-9:
        if v2 - step >= vmin - 1e-9:
            v2 = round(v2 - step, 2)
        elif v1 - step >= vmin - 1e-9:
            v1 = round(v1 - step, 2)
        else:
            break
        v3 = round(total - v1 - v2, 2)
    if v3 < vmin - 1e-9:
        return [(v1, tp1), (round(total - v1, 2), tp_last)]
    return [(v1, tp_prices[0]), (v2, tp_prices[1]), (v3, tp_prices[2])]


class ApexHunterBot:
    """Unified multi-asset ApexHunter 2.0 trading engine."""

    def __init__(
        self,
        config: Optional[ApexHunterConfig] = None,
        paper_mode: bool = True,
        state_file: Optional[str] = None,
        auto_fetch_news: bool = False,
        log_dir: Optional[str] = None,
        logger: Optional[logging.Logger] = None,
        notif_config: Optional[Dict[str, Any]] = None,
        account_id: Optional[str] = None,
        account_cfg: Optional[Dict[str, Any]] = None,
    ):
        self.cfg = config or ApexHunterConfig()
        self.paper_mode = paper_mode
        self.logger = logger or logging.getLogger("ApexHunter2")
        self.account_id = str(account_id or "OFFLINE")
        self.account_cfg: Dict[str, Any] = dict(account_cfg or {})
        self.notifier = NotificationManager(notif_config or self.account_cfg.get("notifications"))

        self.persistence = BotPersistenceManager(state_file_path=state_file, logger=self.logger)
        resolved_log_dir = log_dir or os.path.dirname(self.persistence.state_file_path)
        self.audit_logger = MarketAuditLogger(log_dir=resolved_log_dir)
        if not any(isinstance(h, DailyFileLogHandler) for h in self.logger.handlers):
            self.logger.addHandler(DailyFileLogHandler(self.audit_logger))

        self.dc_engine = DCPureV2Engine(self.cfg.dc)
        self.fx_engine = LKForexEngine(self.cfg.fx)
        self.dxy_engine = SyntheticDXYEngine()
        self.risk_guardian = RiskGuardian(self.cfg.risk)
        self.asset_handler = AssetHandler(
            canonical_targets=list(self.cfg.dc.symbols) + list(self.cfg.fx.symbols),
            logger=self.logger,
        )
        self.bridge = MT5Bridge(
            broker_utc_offset_hours=self.cfg.broker_utc_offset_hours,
            logger=self.logger,
        )
        self.news_guardian = NewsGuardian(
            cache_dir=resolved_log_dir,
            pre_minutes=self.cfg.news.pre_minutes,
            post_minutes=self.cfg.news.post_minutes,
            close_lead_minutes=self.cfg.news.close_lead_minutes,
            cache_expiry_hours=self.cfg.news.cache_expiry_hours,
            auto_fetch=auto_fetch_news,
            logger=self.logger,
        )
        self.spread_guardian = DynamicSpreadGuardian(
            window_size=self.cfg.spread.window_size,
            median_mult=self.cfg.spread.median_mult,
            atr_spread_mult=self.cfg.spread.atr_spread_mult,
            max_spread_sl_ratio=self.cfg.spread.max_spread_sl_ratio,
        )
        self.regime_guardian = MarketRegimeGuardian(self.cfg.regime)
        self.reconciler = NightlyReconciler(config=self.cfg, logs_dir=resolved_log_dir)

        self._last_dc_bar_time: Dict[str, datetime] = {}
        self._last_fx_bar_time: Dict[str, datetime] = {}
        self._last_fx_entry_time: Dict[str, datetime] = {}
        self._logged_skip_buckets: Dict[str, Tuple[datetime, str]] = {}
        self._nightly_reconciled_date: Optional[date] = None
        self._active_news_shield_summary: Optional[str] = None
        self._last_cb_alert_state: Optional[str] = None
        self._challenge_notified_phase: Optional[int] = None
        self._last_session_state: Optional[str] = None
        self._current_regime_label: str = "NORMAL 1.00x"
        self._last_notified_regime_state: Optional[str] = None

        saved_state = self.persistence.load_state()
        self.risk_guardian.load_from_dict(saved_state.get("daily_risk_state"))
        if self.account_cfg.get("high_water_mark") is not None:
            self.risk_guardian.high_water_mark = max(
                self.risk_guardian.high_water_mark, float(self.account_cfg["high_water_mark"])
            )

    _SESSION_META = {
        "PAUSED_WEEKEND": (True, "Weekend Market Closed", "Weekly FX/Index market close reached.", "Sunday 22:05 UTC"),
        "PAUSED_EOD_ASIA": (True, "Asian Range / EOD Session (20:55-07:00 UTC)", "Entries paused while Asian liquidity range forms.", "07:00 UTC (12:30 IST) London Open"),
        "PAUSED_LATE_EVENING": (True, "Late NY Session (19:00-20:54 UTC)", "New entries paused; managing open runners until EOD flatten.", "07:00 UTC (12:30 IST) London Open"),
        "ACTIVE_LONDON": (False, "London Session (07:00-11:00 UTC)", "ACTIVE — DC XAUUSD & LK London Killzone (EURUSD/GBPUSD)", ""),
        "ACTIVE_PRE_NY": (False, "Pre-NY Gold Session (11:00-12:00 UTC)", "ACTIVE — DC XAUUSD Live | LK NY Opens 12:00 UTC", ""),
        "ACTIVE_NY_FX": (False, "New York FX Session (12:00-14:00 UTC)", "ACTIVE — LK 6 FX Pairs Live | US Indices Open 14:00 UTC", ""),
        "ACTIVE_NY_FULL": (False, "New York Prime Overlap (14:00-17:00 UTC)", "ACTIVE — DC (XAU/NAS/US30) & LK (6 FX Pairs) All Live", ""),
        "ACTIVE_NY_CLOSE": (False, "NY Afternoon Window (17:00-19:00 UTC)", "ACTIVE — DC (XAU/NAS/US30) Live Until 19:00 UTC", ""),
    }

    @staticmethod
    def get_session_state(now_utc: datetime) -> str:
        """Classify current UTC timestamp into active trading or paused session window."""
        wd, hr, mn = now_utc.weekday(), now_utc.hour, now_utc.minute
        if wd in (5, 6) or (wd == 4 and hr >= 21) or (wd == 6 and hr < 22):
            if not (wd == 6 and (hr > 22 or (hr == 22 and mn >= 5))):
                return "PAUSED_WEEKEND"
        if hr >= 21 or (hr == 20 and mn >= 55) or hr < 7:
            return "PAUSED_EOD_ASIA"
        if hr in (7, 8, 9, 10):
            return "ACTIVE_LONDON"
        if hr == 11:
            return "ACTIVE_PRE_NY"
        if hr in (12, 13):
            return "ACTIVE_NY_FX"
        if hr in (14, 15, 16):
            return "ACTIVE_NY_FULL"
        if hr in (17, 18):
            return "ACTIVE_NY_CLOSE"
        return "PAUSED_LATE_EVENING"

    def _update_session_notifications(self, now_utc: datetime, is_startup: bool = False) -> None:
        state = self.get_session_state(now_utc)
        prev = self._last_session_state
        if not is_startup and state == prev:
            return
        self._last_session_state = state
        is_paused, title, detail, resume_str = self._SESSION_META[state]
        nfp_note = " [NFP FRIDAY: DC PAUSED]" if (now_utc.weekday() == 4 and now_utc.day <= 7) else ""
        if is_paused:
            self.notifier.notify_trading_paused(title, f"{detail}{nfp_note}", resume_str)
        else:
            if not is_startup and prev and prev.startswith("PAUSED_"):
                self.notifier.notify_trading_resumed(title, f"{detail}{nfp_note}")
            self.notifier.notify_session(title, f"{detail}{nfp_note}")

    def _compute_daily_metrics(self, acct: Dict[str, float]) -> Tuple[float, float, float, float]:
        anchor = float(self.risk_guardian.day_start_anchor or self.cfg.risk.baseline_capital)
        eq = float(acct.get("equity", anchor))
        day_pnl = eq - anchor
        day_pnl_pct = (day_pnl / anchor * 100.0) if anchor > 0 else 0.0
        cur_loss = max(0.0, -day_pnl)
        daily_dd_pct = (cur_loss / anchor * 100.0) if anchor > 0 else 0.0
        max_loss = self.cfg.risk.baseline_capital * self.cfg.risk.daily_cb_pct
        cushion = max(0.0, max_loss - cur_loss)
        return day_pnl, day_pnl_pct, daily_dd_pct, cushion

    def _update_surveillance_alerts(self, now_utc: datetime, acct: Dict[str, float]) -> None:
        cb_ok, _ = self.risk_guardian.is_trading_allowed(acct["balance"], acct["equity"])
        day_pnl, _, daily_dd_pct, _ = self._compute_daily_metrics(acct)
        if not cb_ok:
            if self.risk_guardian.hard_floor_breached and self._last_cb_alert_state != "hard":
                self._last_cb_alert_state = "hard"
                loss_amt = max(0.0, self.cfg.risk.baseline_capital - acct["equity"])
                self.notifier.notify_circuit_breaker(
                    "max_total", acct["equity"], self.cfg.risk.hard_floor_pct * 100.0, loss_amt,
                    hard_limit_pct=self.cfg.risk.hard_floor_pct * 100.0,
                )
            elif self._last_cb_alert_state is None:
                self._last_cb_alert_state = "daily"
                self.notifier.notify_circuit_breaker(
                    "daily", acct["equity"], self.cfg.risk.daily_cb_pct * 100.0, abs(min(0.0, day_pnl)),
                    hard_limit_pct=5.0,
                )
        elif self.risk_guardian.calculate_fitted_risk_usd(acct["balance"], acct["equity"]) > 0:
            floor_drop = max(0.0, self.cfg.risk.baseline_capital - acct["equity"])
            if floor_drop >= (self.cfg.risk.baseline_capital * self.cfg.risk.max_floor_cb_pct) and self._last_cb_alert_state != "recovery":
                self._last_cb_alert_state = "recovery"
                self.notifier.notify_circuit_breaker(
                    "recovery", acct["equity"], self.cfg.risk.max_floor_cb_pct * 100.0, floor_drop,
                    hard_limit_pct=self.cfg.risk.hard_floor_pct * 100.0,
                )

        if self.cfg.news.enabled:
            all_syms = list(self.cfg.dc.symbols) + list(self.cfg.fx.symbols)
            summary = self.news_guardian.get_active_shield_summary(all_syms, now_utc)
            if summary and summary != self._active_news_shield_summary:
                self._active_news_shield_summary = summary
                self.notifier.notify_news_shield_activated(summary)
            elif not summary and self._active_news_shield_summary is not None:
                prev = self._active_news_shield_summary
                self._active_news_shield_summary = None
                self.notifier.notify_news_shield_lifted(prev)

        if self.cfg.regime.enabled:
            reg_quick = self.regime_guardian.evaluate(
                None,
                balance=acct["balance"],
                equity=acct["equity"],
                day_start_anchor=self.risk_guardian.day_start_anchor,
                high_water_mark=self.risk_guardian.high_water_mark,
                account_consec_losses=self.risk_guardian.account_consec_daily_losses,
            )
            if reg_quick.state in ("PAUSED", "DEFENSIVE"):
                self._current_regime_label = f"{reg_quick.state} {reg_quick.risk_multiplier:.2f}x"
                if reg_quick.state != self._last_notified_regime_state:
                    self._last_notified_regime_state = reg_quick.state
                    self.notifier.notify_regime_change(reg_quick.state, reg_quick.risk_multiplier, reg_quick.reason)
            elif self._current_regime_label.startswith(("PAUSED", "DEFENSIVE")):
                self._current_regime_label = "NORMAL 1.00x"
                if self._last_notified_regime_state in ("PAUSED", "DEFENSIVE"):
                    self._last_notified_regime_state = "NORMAL"
                    self.notifier.notify_regime_change("NORMAL", 1.0, "Regime recovered to normal exposure")

        self._update_session_notifications(now_utc, is_startup=False)

        if self.account_cfg.get("account_lifecycle", "").lower() == "challenge":
            phase = int(self.account_cfg.get("current_phase", 1))
            tgt_pct = float(self.account_cfg.get("phase_1_target_pct", 8.0) if phase == 1 else self.account_cfg.get("phase_2_target_pct", 5.0))
            s_bal = float(self.account_cfg.get("phase_start_balance", self.cfg.risk.baseline_capital))
            target_val = s_bal * (1.0 + tgt_pct / 100.0)
            if acct["balance"] >= target_val and self._challenge_notified_phase != phase:
                self._challenge_notified_phase = phase
                p_dollar = acct["balance"] - s_bal
                p_pct = (p_dollar / s_bal * 100.0) if s_bal > 0 else 0.0
                self.notifier.notify_challenge_passed(
                    account_id=self.account_id,
                    phase=phase,
                    target_pct=tgt_pct,
                    current_balance=acct["balance"],
                    profit_dollar=p_dollar,
                    profit_pct=p_pct,
                    is_final=(phase >= 2),
                    server=str(self.account_cfg.get("server", "MT5")),
                )

    def _log_skip_once(
        self,
        now_utc: datetime,
        engine: str,
        sym: str,
        decision: str,
        reason: str,
        spread: Optional[float] = None,
        bar_time: Optional[datetime] = None,
    ) -> None:
        bucket = now_utc.replace(minute=(now_utc.minute // 5) * 5, second=0, microsecond=0)
        log_bar = bar_time if bar_time is not None else bucket
        key = f"{engine}:{sym}"
        if self._logged_skip_buckets.get(key) == (log_bar, decision):
            return
        self._logged_skip_buckets[key] = (log_bar, decision)
        self.audit_logger.log_evaluation(
            now_utc=now_utc, engine=engine, symbol=sym, bar_time=log_bar,
            decision=decision, reason=reason, spread=spread,
        )

    def seed_broker_spreads(self) -> None:
        """Select active symbols in MT5 Market Watch and calibrate spreads from recent ticks."""
        for sym, match in self.asset_handler.resolved_symbols.items():
            if match.status == "ACTIVE" and match.broker_symbol:
                self.bridge.ensure_symbol_selected(match.broker_symbol)
                for bid, ask in self.bridge.fetch_recent_spreads(match.broker_symbol, count=60):
                    self.spread_guardian.record_spread(sym, bid, ask)

    def save_daily_risk_state(self) -> None:
        state = self.persistence.load_state()
        state["daily_risk_state"] = self.risk_guardian.to_dict()
        self.persistence.save_state(state)

    def broker_to_utc(self, dt_broker: datetime) -> datetime:
        return self.bridge.broker_to_utc(dt_broker)

    def can_open_fx_trade(self, current_fx_open_count: int) -> bool:
        return current_fx_open_count < self.cfg.fx.max_open_trades

    def _count_open_fx_groups(self) -> int:
        """Count distinct open FX trade groups (3 split tickets for 1 signal = 1 open slot)."""
        state = self.persistence.load_state()
        open_positions = state.get("open_positions", {})
        tracked_tickets = set()
        fx_groups = 0
        for pos in open_positions.values():
            tks = [int(t) for t in (pos.get("tickets") or [pos.get("ticket", 0)]) if t]
            tracked_tickets.update(tks)
            if pos.get("strategy") == "LK_FX":
                fx_groups += 1

        unmanaged_syms = set()
        for p in self.bridge.get_open_positions([self.cfg.fx.magic_number]):
            if int(p.ticket) not in tracked_tickets:
                unmanaged_syms.add(self.asset_handler.broker_to_canonical.get(p.symbol, p.symbol))
        return fx_groups + len(unmanaged_syms)

    def has_open_position_for_symbol(self, symbol: str) -> bool:
        state = self.persistence.load_state()
        for pos in state.get("open_positions", {}).values():
            if pos.get("symbol") == symbol:
                return True
        if not self.paper_mode:
            match = self.asset_handler.resolved_symbols.get(symbol)
            broker_sym = match.broker_symbol if match else symbol
            for p in self.bridge.get_open_positions([self.cfg.dc.magic_number, self.cfg.fx.magic_number]):
                if p.symbol in (symbol, broker_sym):
                    return True
        return False

    def evaluate_dc_symbol(self, symbol: str, df_m5_utc: pd.DataFrame) -> Optional[DCPureSignal]:
        if df_m5_utc is None or df_m5_utc.empty:
            return None
        prep = self.dc_engine.prepare_data(df_m5_utc)
        sig = self.dc_engine.evaluate_latest_bar(symbol, prep)
        if sig is None:
            return None
        if self._last_dc_bar_time.get(symbol) == sig.bar_time:
            return None
        self._last_dc_bar_time[symbol] = sig.bar_time
        return sig

    def evaluate_fx_symbol(
        self, symbol: str, df_m5_utc: pd.DataFrame, live_spread: Optional[float] = None
    ) -> Optional[LKForexSignal]:
        if df_m5_utc is None or df_m5_utc.empty:
            return None
        sig = self.fx_engine.evaluate_dual_timeframe(symbol, df_m5_utc, live_spread=live_spread)
        if sig is None:
            return None
        if self._last_fx_bar_time.get(symbol) == sig.bar_time:
            return None
        prev_entry = self._last_fx_entry_time.get(symbol)
        if prev_entry is not None and (sig.bar_time - prev_entry).total_seconds() < 3600:
            return None
        self._last_fx_bar_time[symbol] = sig.bar_time
        return sig

    def _compute_recent_atr_5m(self, df: pd.DataFrame, period: int = 14) -> Optional[float]:
        if df is None or len(df) < period + 2:
            return None
        cols = {c.lower(): c for c in df.columns}
        h = df[cols["high"]].astype(float)
        l = df[cols["low"]].astype(float)
        c = df[cols["close"]].astype(float)
        tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
        val = float(tr.rolling(period).mean().iloc[-1])
        return val if pd.notna(val) and val > 0 else None

    def manage_position_tick(
        self,
        group_id: str,
        pos_data: Dict[str, Any],
        current_bid: float,
        current_ask: float,
    ) -> None:
        direction = int(pos_data["direction"])
        ticket = int(pos_data["ticket"])
        strat = pos_data["strategy"]
        check_price = current_bid if direction == 1 else current_ask
        now_utc = datetime.now(timezone.utc)

        if strat == "DC_V2":
            if pos_data.get("be_applied"):
                return
            tp1 = float(pos_data["tp1_price"])
            hit_tp1 = (check_price >= tp1) if direction == 1 else (check_price <= tp1)
            if hit_tp1 and not pos_data.get("be_triggered"):
                pos_data["be_triggered"] = True
                self.persistence.save_position(group_id, pos_data)
            if pos_data.get("be_triggered"):
                if self.bridge.modify_sl_tp(ticket, float(pos_data["be_lock_price"]), float(pos_data["tp2_price"])):
                    pos_data["be_applied"] = True
                    self.persistence.save_position(group_id, pos_data)
                    self.audit_logger.log_evaluation(
                        now_utc, "DC_V2", pos_data["symbol"], None, "BE_LOCKED", "TP1 1.2R hit -> SL moved to +0.4R",
                        sl_price=float(pos_data["be_lock_price"]),
                    )
                    self.notifier.notify_trade_update(
                        pos_data["symbol"], "DC_V2", "BE LOCKED (+0.4R)",
                        f"Ticket #{ticket} SL moved to {float(pos_data['be_lock_price']):.2f}",
                    )
            return

        if strat == "LK_FX":
            tickets = [int(t) for t in (pos_data.get("tickets") or [ticket])]
            if len(tickets) > 1 or pos_data.get("is_split_group"):
                if not pos_data.get("be_applied"):
                    tp1 = float(pos_data["tp1_price"])
                    hit_tp1 = (check_price >= tp1) if direction == 1 else (check_price <= tp1)
                    if hit_tp1 and not pos_data.get("be_triggered"):
                        pos_data["be_triggered"] = True
                        self.persistence.save_position(group_id, pos_data)
                    if pos_data.get("be_triggered"):
                        live_set = {p.ticket for p in self.bridge.get_open_positions()}
                        open_tks = [t for t in tickets if t in live_set]
                        if open_tks:
                            self._apply_fx_group_be(group_id, pos_data, open_tks, now_utc)
                return

            vol = float(pos_data["volume"])
            broker_sym = pos_data["broker_symbol"]
            if not pos_data.get("tp1_hit"):
                tp1 = float(pos_data["tp1_price"])
                if (check_price >= tp1) if direction == 1 else (check_price <= tp1):
                    close_vol = round(vol * self.cfg.fx.tiers[0][1], 2)
                    if close_vol >= 0.01:
                        self.bridge.close_position_partial(ticket, broker_sym, close_vol)
                    if self.bridge.modify_sl_tp(ticket, float(pos_data["be_lock_price"]), float(pos_data["tp3_price"])):
                        pos_data["tp1_hit"] = True
                        pos_data["be_applied"] = True
                        self.persistence.save_position(group_id, pos_data)
                        self.audit_logger.log_evaluation(
                            now_utc, "LK_FX", pos_data["symbol"], None, "TP1_PARTIAL", "TP1 2.5R partial + BE +0.5R",
                            sl_price=float(pos_data["be_lock_price"]),
                        )
                        self.notifier.notify_trade_update(
                            pos_data["symbol"], "LK_FX", "TP1 PARTIAL + BE (+0.5R)",
                            f"Ticket #{ticket} partial {close_vol:.2f} lots | SL -> {float(pos_data['be_lock_price']):.5f}",
                        )
            elif not pos_data.get("tp2_hit"):
                tp2 = float(pos_data["tp2_price"])
                if (check_price >= tp2) if direction == 1 else (check_price <= tp2):
                    close_vol = round(vol * self.cfg.fx.tiers[1][1], 2)
                    if close_vol >= 0.01:
                        self.bridge.close_position_partial(ticket, broker_sym, close_vol)
                    pos_data["tp2_hit"] = True
                    self.persistence.save_position(group_id, pos_data)
                    self.audit_logger.log_evaluation(
                        now_utc, "LK_FX", pos_data["symbol"], None, "TP2_PARTIAL", "TP2 4.5R partial closed",
                    )
                    self.notifier.notify_trade_update(
                        pos_data["symbol"], "LK_FX", "TP2 PARTIAL",
                        f"Ticket #{ticket} partial {close_vol:.2f} lots closed at 4.5R",
                    )

    def _apply_fx_group_be(
        self, gid: str, pos: Dict[str, Any], open_tks: List[int], now_utc: datetime
    ) -> None:
        tickets = [int(t) for t in (pos.get("tickets") or [pos["ticket"]])]
        tps = [float(x) for x in (pos.get("ticket_tps") or [pos["tp3_price"]] * len(tickets))]
        tp_map = {tickets[i]: tps[i] if i < len(tps) else float(pos["tp3_price"]) for i in range(len(tickets))}
        be_sl = float(pos["be_lock_price"])
        all_ok = True
        for tk in open_tks:
            if not self.bridge.modify_sl_tp(tk, be_sl, tp_map.get(tk, float(pos["tp3_price"]))):
                all_ok = False
        if all_ok and open_tks:
            pos["be_applied"] = True
            pos["tp1_hit"] = True
            self.persistence.save_position(gid, pos)
            self.audit_logger.log_evaluation(
                now_utc, "LK_FX", pos["symbol"], None, "TP1_PARTIAL", f"BE +0.5R locked on {open_tks}",
                sl_price=be_sl,
            )
            self.notifier.notify_trade_update(
                pos["symbol"], "LK_FX", "TP1 FILLED + BE (+0.5R)",
                f"Runners {open_tks} SL moved to {be_sl:.5f}",
            )

    def _close_and_record(self, gid: str, pos: Dict[str, Any], reason: str) -> None:
        tickets = [int(t) for t in (pos.get("tickets") or [pos["ticket"]])]
        vols = [float(v) for v in (pos.get("ticket_vols") or [pos["volume"]])]
        already_closed = set(int(t) for t in pos.get("closed_tickets", []))
        live_map = {p.ticket: p for p in self.bridge.get_open_positions()}
        self.logger.warning("[%s] Closing %s (%s)", reason, pos["symbol"], tickets)

        total_pnl: Optional[float] = float(pos.get("closed_pnl_accum", 0.0)) if already_closed else None
        for idx, tk in enumerate(tickets):
            if tk in already_closed:
                continue
            if tk in live_map or not live_map:
                v = float(live_map[tk].volume) if tk in live_map else (vols[idx] if idx < len(vols) else float(pos["volume"]))
                self.bridge.close_position_partial(tk, pos["broker_symbol"], v)
            p_tk = self.bridge.get_ticket_closed_pnl(tk)
            if p_tk is not None:
                total_pnl = (total_pnl or 0.0) + p_tk

        if total_pnl is not None:
            self.risk_guardian.record_trade_result(pos["symbol"], is_loss=(total_pnl < 0))
            self.save_daily_risk_state()
        self.audit_logger.log_evaluation(
            datetime.now(timezone.utc), pos["strategy"], pos["symbol"], None, "FORCE_CLOSED", reason,
        )
        pnl_note = f" | PnL: ${total_pnl:,.2f}" if total_pnl is not None else ""
        if total_pnl is not None:
            acct = self.bridge.get_account_summary()
            day_pnl, day_pnl_pct, daily_dd_pct, cushion = self._compute_daily_metrics(acct)
            self.notifier.notify_trade_closed(
                pos["strategy"], pos["symbol"], tickets[0], reason, total_pnl,
                day_pnl=day_pnl, day_pnl_pct=day_pnl_pct, daily_dd_pct=daily_dd_pct,
                remaining_cushion=cushion, daily_cb_pct=self.cfg.risk.daily_cb_pct * 100.0,
            )
        else:
            self.notifier.notify_trade_update(
                pos["symbol"], pos["strategy"], "FORCE CLOSED", f"Tickets {tickets} ({reason}){pnl_note}",
            )
        self.persistence.remove_position(gid)

    def _manage_active_positions(self, now_utc: datetime, acct: Optional[Dict[str, float]] = None) -> None:
        state = self.persistence.load_state()
        open_positions = state.get("open_positions", {})
        if not open_positions:
            return

        acct = acct or self.bridge.get_account_summary()
        cb_ok, cb_reason = self.risk_guardian.is_trading_allowed(acct["balance"], acct["equity"])
        live_tickets = {p.ticket for p in self.bridge.get_open_positions()} if not self.paper_mode else set()
        eod_now = (
            now_utc.hour > self.cfg.dc.eod_flatten_utc_hour
            or (now_utc.hour == self.cfg.dc.eod_flatten_utc_hour and now_utc.minute >= self.cfg.dc.eod_flatten_utc_minute)
        )

        for gid, pos in list(open_positions.items()):
            tickets = [int(t) for t in (pos.get("tickets") or [pos["ticket"]])]
            if not self.paper_mode:
                closed_set = set(int(t) for t in pos.get("closed_tickets", []))
                newly_closed = [t for t in tickets if t not in live_tickets and t not in closed_set]
                open_tks = [t for t in tickets if t in live_tickets]
                if newly_closed:
                    accum = float(pos.get("closed_pnl_accum", 0.0))
                    has_pnl = bool(closed_set)
                    for tk in newly_closed:
                        p_tk = self.bridge.get_ticket_closed_pnl(tk)
                        if p_tk is not None:
                            accum += p_tk
                            has_pnl = True
                        closed_set.add(tk)
                    pos["closed_tickets"] = sorted(closed_set)
                    pos["closed_pnl_accum"] = accum
                    if open_tks:
                        tp1_tk = pos.get("tp1_ticket", tickets[0] if len(tickets) > 1 else None)
                        if tp1_tk is not None and int(tp1_tk) in newly_closed:
                            pos["be_triggered"] = True
                        self.persistence.save_position(gid, pos)
                        if pos.get("be_triggered") and not pos.get("be_applied"):
                            self._apply_fx_group_be(gid, pos, open_tks, now_utc)
                    else:
                        if has_pnl:
                            self.risk_guardian.record_trade_result(pos["symbol"], is_loss=(accum < 0))
                            self.save_daily_risk_state()
                            day_pnl, day_pnl_pct, daily_dd_pct, cushion = self._compute_daily_metrics(acct)
                            exit_lbl = "TAKE PROFIT / TARGET HIT" if accum > 0 else ("BREAKEVEN" if abs(accum) < 1.0 else "STOP LOSS HIT")
                            self.notifier.notify_trade_closed(
                                pos["strategy"], pos["symbol"], tickets[0], exit_lbl, accum,
                                day_pnl=day_pnl, day_pnl_pct=day_pnl_pct, daily_dd_pct=daily_dd_pct,
                                remaining_cushion=cushion, daily_cb_pct=self.cfg.risk.daily_cb_pct * 100.0,
                            )
                        self.persistence.remove_position(gid)
                        continue

            if not self.paper_mode:
                if not cb_ok:
                    self._close_and_record(gid, pos, f"EMERGENCY_CB: {cb_reason}")
                    self.save_daily_risk_state()
                    continue
                if self.cfg.news.enabled and self.cfg.news.close_before_news:
                    close_news, news_desc = self.news_guardian.should_close_before_news(pos["symbol"], now_utc)
                    if close_news:
                        self._close_and_record(gid, pos, news_desc)
                        continue
                if pos["strategy"] == "DC_V2" and eod_now:
                    self._close_and_record(gid, pos, "DC_EOD_FLATTEN")
                    continue

            tick = self.bridge.get_symbol_tick(pos["broker_symbol"])
            if tick is not None:
                self.manage_position_tick(gid, pos, tick[0], tick[1])

    def _passes_spread_shield(
        self,
        now_utc: datetime,
        engine: str,
        symbol: str,
        broker_sym: str,
        sl_distance: float,
        df: pd.DataFrame,
        bar_time: Optional[datetime] = None,
    ) -> Optional[Tuple[float, float]]:
        tick = self.bridge.get_symbol_tick(broker_sym)
        if tick is None:
            return None
        bid, ask = tick
        spr = self.spread_guardian.record_spread(symbol, bid, ask)
        if not self.cfg.spread.enabled:
            return bid, ask
        atr_5m = self._compute_recent_atr_5m(df)
        specs = self.bridge.get_symbol_specs(broker_sym)
        pt = specs["point"] if specs else None
        ok, reason = self.spread_guardian.is_spread_acceptable(
            symbol, bid=bid, ask=ask, sl_distance=sl_distance, atr_5m=atr_5m, point_size=pt,
        )
        if not ok:
            self.logger.info("[SPREAD_SHIELD] %s", reason)
            self._log_skip_once(now_utc, engine, symbol, "SKIPPED_SPREAD_SHIELD", reason, spread=spr, bar_time=bar_time)
            return None
        return bid, ask

    def _size_with_regime(
        self,
        now_utc: datetime,
        engine: str,
        sym: str,
        df: pd.DataFrame,
        acct: Dict[str, float],
        spread: float,
        bar_time: Optional[datetime] = None,
    ) -> Optional[Tuple[float, float]]:
        assess = self.regime_guardian.evaluate(
            df,
            balance=acct["balance"],
            equity=acct["equity"],
            day_start_anchor=self.risk_guardian.day_start_anchor,
            high_water_mark=self.risk_guardian.high_water_mark,
            account_consec_losses=self.risk_guardian.account_consec_daily_losses,
        )
        self._current_regime_label = f"{assess.state.split('_')[0]} {assess.risk_multiplier:.2f}x"
        if assess.state != self._last_notified_regime_state:
            if self._last_notified_regime_state is not None or assess.state in ("PAUSED", "DEFENSIVE", "PRIME_EXPANSION"):
                self.notifier.notify_regime_change(assess.state, assess.risk_multiplier, assess.reason)
            self._last_notified_regime_state = assess.state

        if assess.risk_multiplier <= 0.0:
            self._log_skip_once(now_utc, engine, sym, "SKIPPED_REGIME_HALT", assess.reason, spread=spread, bar_time=bar_time)
            return None

        risk_usd = self.risk_guardian.calculate_fitted_risk_usd(
            acct["balance"], acct["equity"], regime_mult=assess.risk_multiplier,
        )
        if risk_usd <= 0:
            self._log_skip_once(now_utc, engine, sym, "SKIPPED_RISK_CB", "Fitted risk USD <= 0", spread=spread, bar_time=bar_time)
            return None
        return risk_usd, assess.risk_multiplier

    def _execute_dc_signal(
        self, now_utc: datetime, sig: DCPureSignal, broker_sym: str, acct: Dict[str, float], df: pd.DataFrame
    ) -> None:
        if self.paper_mode:
            self.audit_logger.log_evaluation(
                now_utc, "DC_V2", sig.symbol, sig.bar_time, "PAPER_SIGNAL", sig.reason, entry_price=sig.close_price,
            )
            return
        quote = self._passes_spread_shield(now_utc, "DC_V2", sig.symbol, broker_sym, sig.sl_distance, df, bar_time=sig.bar_time)
        specs = self.bridge.get_symbol_specs(broker_sym)
        if quote is None or specs is None:
            return
        bid, ask = quote
        spread = max(0.0, ask - bid)
        entry = ask if sig.direction == 1 else bid
        sl = entry - sig.sl_distance if sig.direction == 1 else entry + sig.sl_distance
        tp1 = entry + sig.tp1_distance if sig.direction == 1 else entry - sig.tp1_distance
        tp2 = entry + sig.tp2_distance if sig.direction == 1 else entry - sig.tp2_distance
        be_lock = entry + sig.be_lock_distance + spread if sig.direction == 1 else entry - sig.be_lock_distance - spread

        sized = self._size_with_regime(now_utc, "DC_V2", sig.symbol, df, acct, spread, bar_time=sig.bar_time)
        if sized is None:
            return
        risk_usd, reg_mult = sized
        lots = self.risk_guardian.calculate_lot_size(
            entry, sl, specs["tick_size"], specs["tick_value"],
            specs["volume_min"], specs["volume_step"], specs["volume_max"], risk_usd,
        )
        ticket = self.bridge.place_market_order(
            broker_sym, sig.direction, lots, sl, tp2, self.cfg.dc.magic_number, "AH2_DC_V2",
        )
        if ticket:
            snap = self.bridge.get_position_snapshot(ticket)
            if snap and snap.get("price_open", 0.0) > 0:
                entry = float(snap["price_open"])
                tp1 = entry + sig.tp1_distance if sig.direction == 1 else entry - sig.tp1_distance
                tp2 = entry + sig.tp2_distance if sig.direction == 1 else entry - sig.tp2_distance
                be_lock = entry + sig.be_lock_distance + spread if sig.direction == 1 else entry - sig.be_lock_distance - spread
                if snap.get("sl", 0.0) > 0:
                    sl = float(snap["sl"])
                if abs(float(snap.get("tp", tp2)) - tp2) > float(specs.get("point", 0.0)):
                    self.bridge.modify_sl_tp(ticket, sl, tp2)
            self.audit_logger.log_evaluation(
                now_utc, "DC_V2", sig.symbol, sig.bar_time, "EXECUTED", f"Ticket #{ticket} lots={lots}",
                entry_price=entry, sl_price=sl, tp_price=tp2, spread=spread,
            )
            self.persistence.save_position(f"DC_{ticket}", {
                "strategy": "DC_V2", "symbol": sig.symbol, "broker_symbol": broker_sym,
                "ticket": ticket, "tickets": [ticket], "direction": sig.direction, "volume": lots,
                "entry_price": entry, "sl_price": sl, "tp1_price": tp1,
                "be_lock_price": be_lock, "tp2_price": tp2, "be_triggered": False, "be_applied": False,
                "closed_tickets": [], "closed_pnl_accum": 0.0,
            })
            self.notifier.notify_trade_entry(
                "DC_V2", sig.symbol, broker_sym, "BUY" if sig.direction == 1 else "SELL",
                lots, entry, sl, tp2, risk_usd, self.cfg.risk.normal_risk_pct * 100.0 * reg_mult, ticket, spread=spread,
            )

    def _execute_fx_signal(
        self, now_utc: datetime, sig: LKForexSignal, broker_sym: str, acct: Dict[str, float], df: pd.DataFrame
    ) -> bool:
        if self.paper_mode:
            self.audit_logger.log_evaluation(
                now_utc, "LK_FX", sig.symbol, sig.bar_time, "PAPER_SIGNAL", sig.reason, entry_price=sig.entry_price,
            )
            return True
        quote = self._passes_spread_shield(now_utc, "LK_FX", sig.symbol, broker_sym, sig.risk_distance, df, bar_time=sig.bar_time)
        specs = self.bridge.get_symbol_specs(broker_sym)
        if quote is None or specs is None:
            return False
        spread = max(0.0, quote[1] - quote[0])
        sized = self._size_with_regime(now_utc, "LK_FX", sig.symbol, df, acct, spread, bar_time=sig.bar_time)
        if sized is None:
            return False
        risk_usd, reg_mult = sized
        lots = self.risk_guardian.calculate_lot_size(
            sig.entry_price, sig.sl_price, specs["tick_size"], specs["tick_value"],
            specs["volume_min"], specs["volume_step"], specs["volume_max"], risk_usd,
        )
        splits = split_fx_order_tiers(
            lots,
            [sig.tp1_price, sig.tp2_price, sig.tp3_price],
            self.cfg.fx.tiers,
            specs["volume_min"],
            specs["volume_step"],
        )
        opened_tickets: List[int] = []
        opened_vols: List[float] = []
        opened_tps: List[float] = []
        tp1_tk: Optional[int] = None
        for idx, (s_vol, s_tp) in enumerate(splits):
            tk = self.bridge.place_market_order(
                broker_sym, sig.direction, s_vol, sig.sl_price, s_tp, self.cfg.fx.magic_number, f"AH2_LK_FX_T{idx + 1}",
            )
            if tk:
                opened_tickets.append(tk)
                opened_vols.append(s_vol)
                opened_tps.append(s_tp)
                if idx == 0 and len(splits) > 1:
                    tp1_tk = tk

        if opened_tickets:
            total_filled = round(sum(opened_vols), 2)
            self._last_fx_entry_time[sig.symbol] = sig.bar_time
            self.audit_logger.log_evaluation(
                now_utc, "LK_FX", sig.symbol, sig.bar_time, "EXECUTED",
                f"Tickets {opened_tickets} lots={total_filled}",
                entry_price=sig.entry_price, sl_price=sig.sl_price, tp_price=sig.tp3_price, spread=spread,
            )
            self.persistence.save_position(f"FX_{opened_tickets[0]}", {
                "strategy": "LK_FX", "symbol": sig.symbol, "broker_symbol": broker_sym,
                "ticket": opened_tickets[0], "tickets": opened_tickets,
                "tp1_ticket": tp1_tk, "is_split_group": len(opened_tickets) > 1,
                "ticket_vols": opened_vols, "ticket_tps": opened_tps,
                "direction": sig.direction, "volume": total_filled,
                "entry_price": sig.entry_price, "sl_price": sig.sl_price,
                "tp1_price": sig.tp1_price, "tp2_price": sig.tp2_price,
                "tp3_price": sig.tp3_price, "be_lock_price": sig.be_lock_price,
                "tp1_hit": False, "tp2_hit": False, "be_triggered": False, "be_applied": False,
                "closed_tickets": [], "closed_pnl_accum": 0.0,
            })
            self.notifier.notify_trade_entry(
                "LK_FX", sig.symbol, broker_sym, "BUY" if sig.direction == 1 else "SELL",
                total_filled, sig.entry_price, sig.sl_price, sig.tp3_price, risk_usd,
                self.cfg.risk.normal_risk_pct * 100.0 * reg_mult, opened_tickets[0], spread=spread,
            )
            return True
        return False

    def _run_nightly_audit_async(self, audit_date: date) -> None:
        def _worker() -> None:
            try:
                report = self.reconciler.run_for_date(audit_date, self.bridge, self.asset_handler)
                self.logger.info(
                    "[NIGHTLY_RECON] %s -> status=%s matched=%s missed_bugs=%s phantom_bugs=%s errors=%s",
                    audit_date.isoformat(),
                    report["status"],
                    report["counts"]["matched"],
                    report["counts"]["missed_bugs"],
                    report["counts"]["phantom_bugs"],
                    report["counts"]["runtime_errors"],
                )
                self.notifier.notify_nightly_reconcile(report)
                acct = self.bridge.get_account_summary()
                day_pnl, day_pnl_pct, daily_dd_pct, cushion = self._compute_daily_metrics(acct)
                self.notifier.notify_daily_summary(
                    date_str=audit_date.isoformat(),
                    starting_equity=self.risk_guardian.day_start_anchor,
                    closing_equity=acct["equity"],
                    balance=acct["balance"],
                    daily_pnl=day_pnl,
                    daily_pnl_pct=day_pnl_pct,
                    daily_dd_pct=daily_dd_pct,
                    cushion_remaining=cushion,
                    reconcile_status=str(report.get("status", "DONE")),
                )
            except Exception as exc:
                self.logger.error("[NIGHTLY_RECON] Failed for %s: %s", audit_date.isoformat(), exc)

        threading.Thread(target=_worker, daemon=True).start()

    def step_once(self, now_utc: Optional[datetime] = None) -> Dict[str, int]:
        """Execute one polling cycle across DC Pure V2 and LK Forex."""
        fixed_now = now_utc is not None
        now_utc = now_utc or datetime.now(timezone.utc)
        if self.cfg.news.enabled:
            self.news_guardian.refresh_calendar(force=False)

        acct = self.bridge.get_account_summary()
        if acct["balance"] > self.risk_guardian.high_water_mark:
            self.risk_guardian.high_water_mark = acct["balance"]
        if self.risk_guardian.reset_daily_if_new_day(now_utc, acct["balance"], acct["equity"]):
            self._last_cb_alert_state = None
            self._current_regime_label = "NORMAL 1.00x"
            if self._last_notified_regime_state in ("PAUSED", "DEFENSIVE"):
                self._last_notified_regime_state = "NORMAL"
                self.notifier.notify_regime_change("NORMAL", 1.0, "New MT5 server day — exposure reset to 1.00x")
            self.save_daily_risk_state()

        self._update_surveillance_alerts(now_utc, acct)
        self._manage_active_positions(now_utc, acct=acct)

        # Trigger automatic Nightly Reconciliation after market close (21:05 UTC Mon-Fri)
        if (
            not self.paper_mode
            and now_utc.weekday() < 5
            and now_utc.hour == 21
            and now_utc.minute >= 5
            and self._nightly_reconciled_date != now_utc.date()
        ):
            self._nightly_reconciled_date = now_utc.date()
            self._run_nightly_audit_async(now_utc.date())

        dc_signals = 0
        fx_signals = 0

        for sym in self.cfg.dc.symbols:
            match = self.asset_handler.resolved_symbols.get(sym)
            if not match or match.status != "ACTIVE" or not match.broker_symbol:
                continue
            sym_now = now_utc if fixed_now else datetime.now(timezone.utc)
            q = self.bridge.get_symbol_tick(match.broker_symbol)
            live_spr = self.spread_guardian.record_spread(sym, q[0], q[1]) if q is not None else None

            allowed, cb_reason = self.risk_guardian.is_symbol_trading_allowed(sym, acct["balance"], acct["equity"])
            if not allowed:
                self._log_skip_once(sym_now, "DC_V2", sym, "SKIPPED_RISK_CB", cb_reason, spread=live_spr)
                continue
            if self.cfg.news.enabled:
                embargo, n_reason = self.news_guardian.is_news_embargo(sym, sym_now)
                if embargo:
                    self._log_skip_once(sym_now, "DC_V2", sym, "SKIPPED_NEWS_EMBARGO", n_reason, spread=live_spr)
                    continue
            df = self.bridge.fetch_m5_closed_bars(match.broker_symbol, count=1500)
            sig = self.evaluate_dc_symbol(sym, df)
            if sig is not None:
                exec_now = now_utc if fixed_now else datetime.now(timezone.utc)
                if self.has_open_position_for_symbol(sym):
                    self._log_skip_once(exec_now, "DC_V2", sym, "SKIPPED_DUPLICATE_POS", "Position already open", spread=live_spr, bar_time=sig.bar_time)
                    continue
                dc_signals += 1
                self.logger.info("[DC_V2] %s", sig)
                self._execute_dc_signal(exec_now, sig, match.broker_symbol, acct, df)
                acct = self.bridge.get_account_summary()

        open_fx = self._count_open_fx_groups()
        for sym in self.cfg.fx.symbols:
            sym_now = now_utc if fixed_now else datetime.now(timezone.utc)
            if not self.can_open_fx_trade(open_fx):
                self._log_skip_once(sym_now, "LK_FX", sym, "SKIPPED_MAX_FX_OPEN", f"open_fx={open_fx}")
                break
            match = self.asset_handler.resolved_symbols.get(sym)
            if not match or match.status != "ACTIVE" or not match.broker_symbol:
                continue
            q = self.bridge.get_symbol_tick(match.broker_symbol)
            live_spr = self.spread_guardian.record_spread(sym, q[0], q[1]) if q is not None else None

            allowed, cb_reason = self.risk_guardian.is_symbol_trading_allowed(sym, acct["balance"], acct["equity"])
            if not allowed:
                self._log_skip_once(sym_now, "LK_FX", sym, "SKIPPED_RISK_CB", cb_reason, spread=live_spr)
                continue
            if self.cfg.news.enabled:
                embargo, n_reason = self.news_guardian.is_news_embargo(sym, sym_now)
                if embargo:
                    self._log_skip_once(sym_now, "LK_FX", sym, "SKIPPED_NEWS_EMBARGO", n_reason, spread=live_spr)
                    continue
            df = self.bridge.fetch_m5_closed_bars(match.broker_symbol, count=7500)
            sig = self.evaluate_fx_symbol(sym, df, live_spread=live_spr)
            if sig is not None:
                exec_now = now_utc if fixed_now else datetime.now(timezone.utc)
                if self.has_open_position_for_symbol(sym):
                    self._log_skip_once(exec_now, "LK_FX", sym, "SKIPPED_DUPLICATE_POS", "Position already open", spread=live_spr, bar_time=sig.bar_time)
                    continue
                fx_signals += 1
                self.logger.info("[LK_FX] %s", sig)
                if self._execute_fx_signal(exec_now, sig, match.broker_symbol, acct, df):
                    open_fx += 1
                acct = self.bridge.get_account_summary()

        return {"dc_signals": dc_signals, "fx_signals": fx_signals}

    def run_forever(self, account: Optional[int] = None) -> None:
        try:
            import ctypes
            if hasattr(ctypes, "windll"):
                handle = ctypes.windll.kernel32.GetCurrentProcess()
                ctypes.windll.kernel32.SetPriorityClass(handle, 0x00000080)  # HIGH_PRIORITY_CLASS
        except Exception:
            pass

        if self.cfg.news.enabled:
            self.news_guardian.refresh_calendar(force=False)

        if not self.paper_mode:
            if not self.bridge.connect(account=account):
                raise RuntimeError("Failed to connect to MetaTrader 5.")
            self.asset_handler.resolve_from_list(self.bridge.list_symbol_names())
            self.seed_broker_spreads()
        else:
            self.asset_handler.resolve_from_list(
                list(self.cfg.dc.symbols) + list(self.cfg.fx.symbols)
            )

        self.logger.info(
            "ApexHunter 2.0 started (mode=%s, server_offset=+%dh).",
            "PAPER" if self.paper_mode else "LIVE",
            self.bridge.get_effective_utc_offset(),
        )
        from rich.console import Console
        from rich.live import Live
        from apexhunter.cli import build_live_status_line

        con = Console()
        tick_idx = 0
        all_syms = list(self.cfg.dc.symbols) + list(self.cfg.fx.symbols)
        acct_init = self.bridge.get_account_summary()
        last_equity = acct_init["equity"]
        self.notifier.notify_startup(
            str(account or self.account_id or "PAPER"),
            "PAPER" if self.paper_mode else "LIVE",
            acct_init["balance"],
            acct_init["equity"],
            self.cfg.risk.normal_risk_pct * 100.0,
            all_syms,
            server=str(self.account_cfg.get("server", "MT5")),
            daily_cb_pct=self.cfg.risk.daily_cb_pct * 100.0,
            max_floor_cb_pct=self.cfg.risk.max_floor_cb_pct * 100.0,
            hard_floor_pct=self.cfg.risk.hard_floor_pct * 100.0,
        )
        self._update_session_notifications(datetime.now(timezone.utc), is_startup=True)
        with Live(console=con, refresh_per_second=4, transient=False) as live:
            shutdown_reason = "Terminated"
            try:
                while True:
                    now_utc = datetime.now(timezone.utc)
                    try:
                        self.step_once(now_utc=now_utc)
                        acct = self.bridge.get_account_summary()
                        last_equity = acct["equity"]
                        xau_sym = self.asset_handler.resolved_symbols.get("XAUUSD")
                        nas_sym = self.asset_handler.resolved_symbols.get("NAS100")
                        xau_q = self.bridge.get_symbol_tick(xau_sym.broker_symbol) if (xau_sym and xau_sym.broker_symbol) else None
                        nas_q = self.bridge.get_symbol_tick(nas_sym.broker_symbol) if (nas_sym and nas_sym.broker_symbol) else None
                        state = self.persistence.load_state()
                        pos_labels = [
                            f"{p.get('symbol', '?')} {'BUY' if p.get('direction') == 1 else 'SELL'}"
                            for p in state.get("open_positions", {}).values()
                        ]
                        news_badge = self.news_guardian.get_active_shield_summary(all_syms, now_utc) if self.cfg.news.enabled else None
                        live.update(build_live_status_line(
                            tick_idx=tick_idx, paper_mode=self.paper_mode, now_utc=now_utc,
                            equity=acct["equity"], xau_quote=xau_q, nas_quote=nas_q,
                            open_pos_labels=pos_labels, news_badge=news_badge,
                            regime_badge=self._current_regime_label,
                        ))
                    except Exception as exc:
                        self.logger.error("Polling cycle error: %s", exc)
                    tick_idx += 1
                    time.sleep(self.cfg.poll_interval_sec)
            except KeyboardInterrupt:
                shutdown_reason = "User requested shutdown (Ctrl+C)"
                self.logger.info("Shutdown requested by user.")
            finally:
                self.notifier.notify_shutdown(shutdown_reason, last_equity)
                self.notifier.close()
                self.bridge.shutdown()
