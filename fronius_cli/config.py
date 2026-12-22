"""Configuration loading and persistence for fronius-cli."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

VALID_SOURCES = ("auto", "solar-api", "modbus", "both")
VALID_SCHEMES = ("http", "https")


def parse_mppt_kwp(raw: str) -> list[float]:
    """Parse a comma-separated list of per-MPPT peak powers in kWp (e.g. '5.915,5.005')."""
    text = raw.strip()
    if not text:
        return []
    values: list[float] = []
    for part in text.split(","):
        item = part.strip()
        if not item:
            raise ValueError("empty entry in mppt_kwp")
        val = float(item)
        if val < 0:
            raise ValueError("mppt_kwp values must be >= 0")
        values.append(val)
    return values


def _coerce_mppt_kwp_list(raw: object) -> list[float] | None:
    if not isinstance(raw, list):
        return None
    values: list[float] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        val = float(item)
        if val < 0:
            return None
        values.append(val)
    return values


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
    solar_interval: float = 60.0
    scheme: str = "http"
    pragmatapro: bool = False
    mppt_kwp: list[float] = field(default_factory=list)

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
                for key in ("timeout", "interval", "solar_interval"):
                    if isinstance(section.get(key), (int, float)) and not isinstance(section.get(key), bool):
                        setattr(cfg, key, float(section[key]))
                if isinstance(section.get("pragmatapro"), bool):
                    cfg.pragmatapro = section["pragmatapro"]
                if (parsed_mppt := _coerce_mppt_kwp_list(section.get("mppt_kwp"))) is not None:
                    cfg.mppt_kwp = parsed_mppt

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
            ("FRONIUS_SOLAR_INTERVAL", "solar_interval", float),
        ):
            if val := os.environ.get(env_key):
                try:
                    setattr(cfg, attr, conv(val))
                except ValueError:
                    pass
        if (env_mppt := os.environ.get("FRONIUS_MPPT_KWP")) is not None:
            try:
                cfg.mppt_kwp = parse_mppt_kwp(env_mppt)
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
                f"solar_interval = {self.solar_interval}",
                f"pragmatapro = {'true' if self.pragmatapro else 'false'}",
            ]
        )
        if self.mppt_kwp:
            vals = ", ".join(str(v) for v in self.mppt_kwp)
            lines.append(f"mppt_kwp = [{vals}]")
        lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")
        return path
