"""Configuration loading and persistence for fronius-cli."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

VALID_SOURCES = ("auto", "solar-api", "modbus", "both")
VALID_SCHEMES = ("http", "https")


def default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "fronius-cli" / "config.toml"


@dataclass
class CliConfig:
    host: str | None = None
    source: str = "auto"
    modbus_port: int = 502
    inverter_unit_id: int = 1
    meter_unit_id: int = 200
    device_id: int = 1
    timeout: float = 4.0
    interval: float = 2.0
    scheme: str = "http"
    pragmatapro: bool = False

    @classmethod
    def load(cls, config_path: Path | None = None) -> CliConfig:
        """Load defaults, then TOML config file, then environment variables."""
        cfg = cls()
        path = config_path or default_config_path()
        if path.is_file():
            try:
                with path.open("rb") as f:
                    raw = tomllib.load(f)
            except (OSError, tomllib.TOMLDecodeError):
                raw = {}
            section = raw.get("fronius", raw)
            if isinstance(section, dict):
                if isinstance(section.get("host"), str) and section["host"].strip():
                    cfg.host = section["host"].strip()
                if section.get("source") in VALID_SOURCES:
                    cfg.source = str(section["source"])
                if section.get("scheme") in VALID_SCHEMES:
                    cfg.scheme = str(section["scheme"])
                for key in ("modbus_port", "inverter_unit_id", "meter_unit_id", "device_id"):
                    if isinstance(section.get(key), int) and not isinstance(section.get(key), bool):
                        setattr(cfg, key, section[key])
                for key in ("timeout", "interval"):
                    if isinstance(section.get(key), (int, float)) and not isinstance(section.get(key), bool):
                        setattr(cfg, key, float(section[key]))
                if isinstance(section.get("pragmatapro"), bool):
                    cfg.pragmatapro = section["pragmatapro"]

        # Environment variable overrides
        if env_host := os.environ.get("FRONIUS_HOST"):
            cfg.host = env_host.strip()
        if (env_src := os.environ.get("FRONIUS_SOURCE")) in VALID_SOURCES:
            cfg.source = env_src
        if (env_scheme := os.environ.get("FRONIUS_SCHEME")) in VALID_SCHEMES:
            cfg.scheme = env_scheme
        if (env_pp := os.environ.get("FRONIUS_PRAGMATAPRO")) is not None:
            low = env_pp.strip().lower()
            if low in ("1", "true", "yes", "on"):
                cfg.pragmatapro = True
            elif low in ("0", "false", "no", "off"):
                cfg.pragmatapro = False
        for env_key, attr, conv in (
            ("FRONIUS_MODBUS_PORT", "modbus_port", int),
            ("FRONIUS_TIMEOUT", "timeout", float),
            ("FRONIUS_INTERVAL", "interval", float),
        ):
            if val := os.environ.get(env_key):
                try:
                    setattr(cfg, attr, conv(val))
                except ValueError:
                    pass

        return cfg

    def save(self, config_path: Path | None = None) -> Path:
        """Persist configuration to TOML file."""
        path = config_path or default_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["# fronius-cli configuration", "[fronius]"]
        if self.host:
            escaped = self.host.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'host = "{escaped}"')
        lines.extend(
            [
                f'source = "{self.source}"',
                f'scheme = "{self.scheme}"',
                f"modbus_port = {self.modbus_port}",
                f"inverter_unit_id = {self.inverter_unit_id}",
                f"meter_unit_id = {self.meter_unit_id}",
                f"device_id = {self.device_id}",
                f"timeout = {self.timeout}",
                f"interval = {self.interval}",
                f"pragmatapro = {'true' if self.pragmatapro else 'false'}",
                "",
            ]
        )
        path.write_text("\n".join(lines), encoding="utf-8")
        return path
