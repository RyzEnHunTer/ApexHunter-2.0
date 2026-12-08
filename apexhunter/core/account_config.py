"""Account Configuration & Prop-Firm Lifecycle Manager for ApexHunter 2.0."""

import json
import os
import tempfile
from typing import Any, Dict, Optional


class AccountConfigManager:
    """Persists per-account prop-firm settings, phases, and risk parameters."""

    def __init__(self, config_path: Optional[str] = None):
        if config_path:
            self.config_path = os.path.abspath(config_path)
        else:
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            self.config_path = os.path.join(root, "logs", "bot_accounts_config.json")
        os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
        self.accounts: Dict[str, Dict[str, Any]] = self._load()

    def _load(self) -> Dict[str, Dict[str, Any]]:
        if not os.path.exists(self.config_path):
            return {}
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save(self) -> None:
        target_dir = os.path.dirname(self.config_path)
        os.makedirs(target_dir, exist_ok=True)
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=target_dir, delete=False, encoding="utf-8") as tf:
                json.dump(self.accounts, tf, indent=2)
                temp_name = tf.name
            os.replace(temp_name, self.config_path)
        except Exception:
            if temp_name and os.path.exists(temp_name):
                try:
                    os.remove(temp_name)
                except OSError:
                    pass

    def get_or_create(self, acc_id: str, balance: float = 5000.0, server: str = "Broker-Auto") -> Dict[str, Any]:
        acc_id = str(acc_id)
        if acc_id not in self.accounts:
            self.accounts[acc_id] = {
                "server": server,
                "account_lifecycle": "challenge",
                "current_phase": 1,
                "baseline_capital": round(float(balance), 2),
                "phase_start_balance": round(float(balance), 2),
                "phase_1_target_pct": 8.0,
                "phase_2_target_pct": 5.0,
                "normal_risk_pct": 1.0,
                "daily_cb_pct": 4.0,
                "max_floor_cb_pct": 8.5,
                "hard_floor_pct": 10.0,
                "high_water_mark": round(float(balance), 2),
                "utc_offset": None,
                "notifications": {
                    "active_platform": "none",
                    "telegram_bot_token": "",
                    "telegram_chat_id": "",
                    "discord_webhook_url": "",
                },
            }
            self.save()
        return self.accounts[acc_id]

    def update_risk_settings(
        self,
        acc_id: str,
        normal_risk_pct: Optional[float] = None,
        daily_cb_pct: Optional[float] = None,
        max_floor_cb_pct: Optional[float] = None,
        utc_offset: Optional[int] = None,
    ) -> Dict[str, Any]:
        acc = self.accounts[str(acc_id)]
        if normal_risk_pct is not None:
            acc["normal_risk_pct"] = round(float(normal_risk_pct), 2)
        if daily_cb_pct is not None:
            acc["daily_cb_pct"] = round(float(daily_cb_pct), 2)
        if max_floor_cb_pct is not None:
            acc["max_floor_cb_pct"] = round(float(max_floor_cb_pct), 2)
        if utc_offset is not None:
            acc["utc_offset"] = int(utc_offset)
        self.save()
        return acc

    def advance_phase(self, acc_id: str, phase: str, new_start_balance: Optional[float] = None) -> Dict[str, Any]:
        acc = self.accounts[str(acc_id)]
        if phase in ("1", "2"):
            acc["account_lifecycle"] = "challenge"
            acc["current_phase"] = int(phase)
        elif phase.lower() == "funded":
            acc["account_lifecycle"] = "funded"
            acc["current_phase"] = 3
        if new_start_balance is not None:
            acc["phase_start_balance"] = round(float(new_start_balance), 2)
        self.save()
        return acc

    def get_notification_config(self, acc_id: str) -> Dict[str, str]:
        acc = self.accounts.get(str(acc_id), {})
        defaults = {
            "active_platform": "none",
            "telegram_bot_token": "",
            "telegram_chat_id": "",
            "discord_webhook_url": "",
        }
        existing = acc.get("notifications")
        if isinstance(existing, dict):
            defaults.update({k: str(v) for k, v in existing.items()})
        return defaults

    def update_notification_settings(
        self,
        acc_id: str,
        platform: str,
        tg_token: Optional[str] = None,
        tg_chat_id: Optional[str] = None,
        discord_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        acc = self.accounts[str(acc_id)]
        notif = self.get_notification_config(acc_id)
        plat = platform.strip().lower()
        if plat not in ("none", "telegram", "discord"):
            raise ValueError(f"Unsupported notification platform: {platform}")
        notif["active_platform"] = plat
        if tg_token is not None:
            notif["telegram_bot_token"] = tg_token.strip()
        if tg_chat_id is not None:
            notif["telegram_chat_id"] = tg_chat_id.strip()
        if discord_url is not None:
            notif["discord_webhook_url"] = discord_url.strip()
        acc["notifications"] = notif
        self.save()
        return acc
