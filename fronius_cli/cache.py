"""Lightweight JSON disk cache for static inverter metadata and SunSpec register maps."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

CACHE_SCHEMA_VERSION = 1
DEFAULT_INFO_TTL_SECONDS = 24 * 3600  # 24 hours for static InverterInfo (name, DT, rated W)
DEFAULT_NEGATIVE_METER_TTL_SECONDS = 300  # 5 minutes if Smart Meter unit was absent


def default_cache_path() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "fronius-cli" / "cache.json"


class DiskCache:
    """Best-effort JSON cache on disk; silently tolerates permission or I/O errors."""

    def __init__(self, path: Path | None = None, *, enabled: bool = True) -> None:
        self.path = path or default_cache_path()
        self.enabled = enabled
        self._data: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any]:
        if not self.enabled:
            return {"version": CACHE_SCHEMA_VERSION, "entries": {}}
        if self._data is not None:
            return self._data
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if (
                    isinstance(raw, dict)
                    and raw.get("version") == CACHE_SCHEMA_VERSION
                    and isinstance(raw.get("entries"), dict)
                ):
                    self._data = raw
                    return self._data
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                pass
        self._data = {"version": CACHE_SCHEMA_VERSION, "entries": {}}
        return self._data

    def _save(self) -> None:
        if not self.enabled or self._data is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    def get(self, key: str, *, ttl: float | None = None) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        entries = self._load()["entries"]
        record = entries.get(key)
        if not isinstance(record, dict):
            return None
        if ttl is not None:
            saved_at = record.get("saved_at")
            if not isinstance(saved_at, (int, float)) or (time.time() - saved_at) > ttl:
                return None
        val = record.get("value")
        return val if isinstance(val, dict) else None

    def set(self, key: str, value: dict[str, Any]) -> None:
        if not self.enabled:
            return
        data = self._load()
        data["entries"][key] = {
            "saved_at": time.time(),
            "value": value,
        }
        self._save()

    def delete(self, key: str) -> None:
        if not self.enabled:
            return
        data = self._load()
        if key in data["entries"]:
            del data["entries"][key]
            self._save()
