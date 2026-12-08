"""MetaTrader 5 Live Bridge with explicit UTC+2 offset conversion and order execution."""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

NY_TZ = ZoneInfo("America/New_York")

try:
    import MetaTrader5 as mt5
    MT5_AVAILABLE = True
except ImportError:
    MT5_AVAILABLE = False
    mt5 = None


class MT5Bridge:
    """Thin, safe MT5 IPC wrapper with explicit broker UTC offset handling."""

    def __init__(self, broker_utc_offset_hours: Optional[int] = None, logger: Optional[logging.Logger] = None):
        self.broker_utc_offset_hours = broker_utc_offset_hours
        self.logger = logger or logging.getLogger("MT5Bridge")
        self.connected = False

    def get_effective_utc_offset(self, ref_utc: Optional[datetime] = None) -> int:
        """Return explicit offset if set, else auto-detect MT5 Server DST offset (GMT+2 winter / GMT+3 summer)."""
        if self.broker_utc_offset_hours is not None:
            return int(self.broker_utc_offset_hours)
        dt = ref_utc or datetime.now(timezone.utc)
        ny_off = dt.astimezone(NY_TZ).utcoffset()
        ny_hours = int(ny_off.total_seconds() // 3600) if ny_off is not None else -5
        return ny_hours + 7  # -5 + 7 = +2 (winter), -4 + 7 = +3 (summer)

    def broker_to_utc(self, dt_broker: datetime) -> datetime:
        """Convert naive or broker-offset datetime to timezone-aware UTC."""
        naive = dt_broker.replace(tzinfo=None)
        offset = self.get_effective_utc_offset(naive.replace(tzinfo=timezone.utc))
        return (naive - timedelta(hours=offset)).replace(tzinfo=timezone.utc)

    def connect(self, account: Optional[int] = None) -> bool:
        if not MT5_AVAILABLE:
            self.logger.warning("MetaTrader5 package not installed; running offline.")
            return False
        if not mt5.initialize():
            self.logger.error("mt5.initialize() failed: %s", mt5.last_error())
            return False
        if account is not None:
            info = mt5.account_info()
            if info is None or info.login != account:
                self.logger.error("Connected account mismatch (expected %s).", account)
                return False
        self.connected = True
        return True

    def shutdown(self) -> None:
        if MT5_AVAILABLE and self.connected:
            mt5.shutdown()
            self.connected = False

    def get_account_summary(self) -> Dict[str, float]:
        if not (MT5_AVAILABLE and self.connected):
            return {"balance": 5000.0, "equity": 5000.0}
        info = mt5.account_info()
        if info is None:
            return {"balance": 5000.0, "equity": 5000.0}
        return {"balance": float(info.balance), "equity": float(info.equity)}

    def list_symbol_names(self) -> List[str]:
        if not (MT5_AVAILABLE and self.connected):
            return []
        syms = mt5.symbols_get()
        return [s.name for s in syms] if syms else []

    def ensure_symbol_selected(self, broker_symbol: str) -> bool:
        """Activate resolved broker symbol in MT5 Market Watch so quotes/bars load reliably."""
        if not (MT5_AVAILABLE and self.connected):
            return False
        return bool(mt5.symbol_select(broker_symbol, True))

    def get_symbol_tick(self, broker_symbol: str) -> Optional[Tuple[float, float]]:
        if not (MT5_AVAILABLE and self.connected):
            return None
        tick = mt5.symbol_info_tick(broker_symbol)
        if tick is None:
            return None
        return float(tick.bid), float(tick.ask)

    def fetch_recent_spreads(self, broker_symbol: str, count: int = 60) -> List[Tuple[float, float]]:
        """Fetch most recent live broker (bid, ask) ticks for broker-agnostic spread calibration."""
        if not (MT5_AVAILABLE and self.connected):
            return []
        try:
            now = datetime.now(timezone.utc)
            ticks = mt5.copy_ticks_range(broker_symbol, now - timedelta(hours=6), now, mt5.COPY_TICKS_ALL)
            if ticks is None or len(ticks) < count:
                ticks = mt5.copy_ticks_range(broker_symbol, now - timedelta(days=4), now, mt5.COPY_TICKS_ALL)
            if ticks is None or len(ticks) == 0:
                return []
            return [(float(t["bid"]), float(t["ask"])) for t in ticks[-count:] if t["ask"] >= t["bid"]]
        except Exception:
            return []

    def get_symbol_specs(self, broker_symbol: str) -> Optional[Dict[str, Any]]:
        if not (MT5_AVAILABLE and self.connected):
            return None
        info = mt5.symbol_info(broker_symbol)
        if info is None:
            return None
        if not info.visible:
            mt5.symbol_select(broker_symbol, True)
        return {
            "digits": int(info.digits),
            "point": float(info.point),
            "tick_size": float(info.trade_tick_size or info.point),
            "tick_value": float(info.trade_tick_value),
            "volume_min": float(info.volume_min),
            "volume_step": float(info.volume_step),
            "volume_max": float(info.volume_max),
            "filling_mode": int(info.filling_mode),
        }

    def _resolve_filling_mode(self, broker_symbol: str) -> int:
        if not MT5_AVAILABLE:
            return 0
        info = mt5.symbol_info(broker_symbol)
        if info is None:
            return mt5.ORDER_FILLING_IOC
        if info.filling_mode & 2:
            return mt5.ORDER_FILLING_IOC
        if info.filling_mode & 1:
            return mt5.ORDER_FILLING_FOK
        return mt5.ORDER_FILLING_RETURN

    def server_unix_to_utc_index(self, unix_series: pd.Series) -> pd.DatetimeIndex:
        """Convert MT5 server unix timestamps to UTC, adjusting per-bar across DST transitions."""
        srv_naive = pd.to_datetime(unix_series, unit="s")
        if self.broker_utc_offset_hours is not None:
            dt_utc = srv_naive - pd.Timedelta(hours=int(self.broker_utc_offset_hours))
            return pd.DatetimeIndex(dt_utc).tz_localize("UTC")
        ny_approx = srv_naive - pd.Timedelta(hours=7)
        ny_aware = ny_approx.dt.tz_localize("America/New_York", ambiguous=True, nonexistent="shift_forward")
        return pd.DatetimeIndex(ny_aware.dt.tz_convert("UTC"))

    def fetch_m5_closed_bars(self, broker_symbol: str, count: int = 1500) -> Optional[pd.DataFrame]:
        """Fetch closed M5 bars (drops forming bar rates[-1]) converted to UTC index."""
        if not (MT5_AVAILABLE and self.connected):
            return None
        rates = mt5.copy_rates_from_pos(broker_symbol, mt5.TIMEFRAME_M5, 0, count)
        if rates is None or len(rates) < 2:
            return None
        df = pd.DataFrame(rates[:-1])  # Exclude live forming candle (anti-repaint)
        df.index = self.server_unix_to_utc_index(df["time"])
        return df[["open", "high", "low", "close", "tick_volume"]]

    def get_open_positions(self, magic_numbers: Optional[List[int]] = None) -> List[Any]:
        if not (MT5_AVAILABLE and self.connected):
            return []
        positions = mt5.positions_get()
        if not positions:
            return []
        if magic_numbers is None:
            return list(positions)
        return [p for p in positions if p.magic in magic_numbers]

    def place_market_order(
        self,
        broker_symbol: str,
        direction: int,
        volume: float,
        sl: float,
        tp: float,
        magic: int,
        comment: str = "ApexHunter2",
    ) -> Optional[int]:
        if not (MT5_AVAILABLE and self.connected):
            return None
        tick = self.get_symbol_tick(broker_symbol)
        specs = self.get_symbol_specs(broker_symbol)
        if tick is None or specs is None:
            return None
        bid, ask = tick
        digits = specs["digits"]
        vol_min = specs["volume_min"]
        vol_step = specs["volume_step"]
        vol_max = specs["volume_max"]
        snapped_vol = round(round(volume / vol_step) * vol_step, 2)
        snapped_vol = max(vol_min, min(snapped_vol, vol_max))
        price = ask if direction == 1 else bid
        order_type = mt5.ORDER_TYPE_BUY if direction == 1 else mt5.ORDER_TYPE_SELL

        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": broker_symbol,
            "volume": snapped_vol,
            "type": order_type,
            "price": round(price, digits),
            "sl": round(sl, digits),
            "tp": round(tp, digits),
            "deviation": 20,
            "magic": magic,
            "comment": comment[:31],
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._resolve_filling_mode(broker_symbol),
        }
        res = mt5.order_send(req)
        if res is None or res.retcode != mt5.TRADE_RETCODE_DONE:
            self.logger.error("order_send failed on %s: %s", broker_symbol, res)
            return None
        pos_id = int(getattr(res, "position", 0) or 0)
        if pos_id <= 0 and getattr(res, "deal", 0):
            try:
                deals = mt5.history_deals_get(ticket=res.deal)
                if deals:
                    pos_id = int(getattr(deals[0], "position_id", 0) or 0)
            except Exception:
                pass
        return pos_id if pos_id > 0 else int(res.order)

    def get_position_snapshot(self, ticket: int) -> Optional[Dict[str, float]]:
        """Return live open position open price, SL, TP, and volume if open on MT5."""
        if not (MT5_AVAILABLE and self.connected):
            return None
        pos = mt5.positions_get(ticket=ticket)
        if not pos:
            return None
        p = pos[0]
        return {
            "price_open": float(p.price_open),
            "sl": float(p.sl),
            "tp": float(p.tp),
            "volume": float(p.volume),
        }

    def modify_sl_tp(self, ticket: int, sl: float, tp: float) -> bool:
        if not (MT5_AVAILABLE and self.connected):
            return False
        pos = mt5.positions_get(ticket=ticket)
        if not pos:
            self.logger.warning("modify_sl_tp: ticket #%s not found in open positions.", ticket)
            return False
        p = pos[0]
        info = mt5.symbol_info(p.symbol)
        digits = int(info.digits) if info else 5
        point = float(info.point) if (info and info.point) else (10 ** (-digits))
        stops_pts = max(
            int(getattr(info, "trade_stops_level", 0) or 0) if info else 0,
            int(getattr(info, "trade_freeze_level", 0) or 0) if info else 0,
            1,
        )
        min_dist = stops_pts * point
        is_buy = (p.type == mt5.ORDER_TYPE_BUY)
        target_sl = float(sl)

        # Already protected at or better than target SL
        cur_sl = float(p.sl or 0.0)
        if is_buy and cur_sl > 0 and cur_sl >= target_sl - point and abs(float(p.tp or 0.0) - tp) <= point:
            return True
        if (not is_buy) and cur_sl > 0 and cur_sl <= target_sl + point and abs(float(p.tp or 0.0) - tp) <= point:
            return True

        tick = self.get_symbol_tick(p.symbol)
        if tick is not None:
            bid, ask = tick
            if is_buy and (bid - target_sl) < min_dist:
                clamped = bid - min_dist
                if cur_sl > 0 and clamped <= cur_sl:
                    self.logger.warning(
                        "modify_sl_tp deferred on BUY #%s (%s): bid=%.5f too close to target_sl=%.5f (min_dist=%.5f)",
                        ticket, p.symbol, bid, target_sl, min_dist,
                    )
                    return False
                target_sl = clamped
            elif (not is_buy) and (target_sl - ask) < min_dist:
                clamped = ask + min_dist
                if cur_sl > 0 and clamped >= cur_sl:
                    self.logger.warning(
                        "modify_sl_tp deferred on SELL #%s (%s): ask=%.5f too close to target_sl=%.5f (min_dist=%.5f)",
                        ticket, p.symbol, ask, target_sl, min_dist,
                    )
                    return False
                target_sl = clamped

        req = {
            "action": mt5.TRADE_ACTION_SLTP,
            "position": ticket,
            "symbol": p.symbol,
            "sl": round(target_sl, digits),
            "tp": round(tp, digits),
        }
        res = mt5.order_send(req)
        no_chg = getattr(mt5, "TRADE_RETCODE_NO_CHANGES", 10025)
        if res is not None and res.retcode in (mt5.TRADE_RETCODE_DONE, no_chg):
            return True
        self.logger.warning(
            "modify_sl_tp failed on #%s (%s) sl=%.5f tp=%.5f -> %s",
            ticket, p.symbol, round(target_sl, digits), round(tp, digits), res,
        )
        return False

    def get_ticket_closed_pnl(self, ticket: int) -> Optional[float]:
        """Return total closed profit + swap + commission for a position ticket, if available."""
        if not (MT5_AVAILABLE and self.connected):
            return None
        deals = mt5.history_deals_get(position=ticket)
        if not deals:
            return None
        return float(sum(d.profit + d.swap + d.commission for d in deals))

    def close_position_partial(self, ticket: int, broker_symbol: str, volume_to_close: float) -> bool:
        if not (MT5_AVAILABLE and self.connected):
            return False
        pos = mt5.positions_get(ticket=ticket)
        if not pos:
            return False
        p = pos[0]
        tick = self.get_symbol_tick(broker_symbol)
        specs = self.get_symbol_specs(broker_symbol)
        if tick is None:
            return False
        digits = specs["digits"] if specs else 5
        vol_min = specs["volume_min"] if specs else 0.01
        vol_step = specs["volume_step"] if specs else 0.01
        bid, ask = tick
        is_buy = p.type == mt5.ORDER_TYPE_BUY
        close_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
        price = round(bid if is_buy else ask, digits)
        raw_vol = min(volume_to_close, p.volume)
        snapped_vol = round(round(raw_vol / vol_step) * vol_step, 2)
        if snapped_vol < vol_min:
            return False
        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "position": ticket,
            "symbol": broker_symbol,
            "volume": snapped_vol,
            "type": close_type,
            "price": price,
            "deviation": 20,
            "magic": p.magic,
            "comment": "AH2_Partial",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._resolve_filling_mode(broker_symbol),
        }
        res = mt5.order_send(req)
        return res is not None and res.retcode == mt5.TRADE_RETCODE_DONE
