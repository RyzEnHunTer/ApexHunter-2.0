"""Atomic JSON State Persistence Manager for ApexHunter 2.0."""

import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from typing import Any, Dict, Optional


class BotPersistenceManager:
    """Atomic temp-file-swap state persistence for crash recovery."""

    def __init__(self, state_file_path: Optional[str] = None, logger: Optional[logging.Logger] = None):
        self.logger = logger or logging.getLogger("BotPersistenceManager")
        if state_file_path:
            self.state_file_path = os.path.abspath(state_file_path)
        else:
            root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            self.state_file_path = os.path.abspath(os.path.join(root_dir, "logs", "bot_runtime_state.json"))
            legacy_path = os.path.abspath(
                os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs", "bot_runtime_state.json")
            )
            if not os.path.exists(self.state_file_path) and os.path.exists(legacy_path):
                os.makedirs(os.path.dirname(self.state_file_path), exist_ok=True)
                try:
                    import shutil
                    shutil.copy2(legacy_path, self.state_file_path)
                except OSError:
                    pass
        os.makedirs(os.path.dirname(self.state_file_path), exist_ok=True)

    def load_state(self) -> Dict[str, Any]:
        if not os.path.exists(self.state_file_path):
            return {"open_positions": {}, "daily_risk_state": None, "last_updated": None}
        try:
            with open(self.state_file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {"open_positions": {}, "daily_risk_state": None, "last_updated": None}
            data.setdefault("open_positions", {})
            data.setdefault("daily_risk_state", None)
            return data
        except Exception as exc:
            self.logger.warning("Failed to read state (%s); returning empty state.", exc)
            return {"open_positions": {}, "daily_risk_state": None, "last_updated": None}

    def save_state(self, state: Dict[str, Any]) -> bool:
        state["last_updated"] = datetime.now(timezone.utc).isoformat()
        target_dir = os.path.dirname(self.state_file_path)
        os.makedirs(target_dir, exist_ok=True)
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=target_dir, delete=False, encoding="utf-8") as tf:
                json.dump(state, tf, indent=2, default=str)
                temp_name = tf.name
            os.replace(temp_name, self.state_file_path)
            return True
        except Exception as exc:
            self.logger.error("Atomic state write failed: %s", exc)
            if temp_name and os.path.exists(temp_name):
                try:
                    os.remove(temp_name)
                except OSError:
                    pass
            return False

    def save_position(self, group_id: str, pos_data: Dict[str, Any]) -> bool:
        state = self.load_state()
        state["open_positions"][group_id] = pos_data
        return self.save_state(state)

    def remove_position(self, group_id: str) -> bool:
        state = self.load_state()
        if group_id in state["open_positions"]:
            del state["open_positions"][group_id]
            return self.save_state(state)
        return True
