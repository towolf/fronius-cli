"""Orchestrates Solar API v1 and SunSpec Modbus TCP collection."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from fronius_cli.cache import DiskCache
from fronius_cli.config import CliConfig
from fronius_cli.modbus_client import ModbusError, SunSpecModbusClient
from fronius_cli.models import SystemSnapshot
from fronius_cli.solar_api import SolarApiClient, SolarApiError

_INVERTER_FILL_FIELDS = (
    "firmware",
    "serial",
    "ac_power_w",
    "ac_voltage_v",
    "ac_current_a",
    "dc_power_w",
    "apparent_power_va",
    "reactive_power_var",
    "power_factor",
    "frequency_hz",
    "energy_total_wh",
    "cabinet_temp_c",
    "heatsink_temp_c",
    "insulation_resistance_ohms",
    "pv_conn",
    "storage_conn",
    "grid_conn",
    "power_limit_pct",
    "power_limit_enabled",
)

_BATTERY_FILL_FIELDS = (
    "soc_pct",
    "power_w",
    "voltage_dc_v",
    "current_dc_a",
    "state",
)

_BATTERY_MODBUS_FIELDS = (
    "min_reserve_pct",
    "max_charge_power_w",
    "control_mode",
    "charge_rate_limit_pct",
    "discharge_rate_limit_pct",
    "grid_charging_allowed",
    "energy_charged_total_wh",
    "energy_discharged_total_wh",
)

_METER_FILL_FIELDS = (
    "energy_import_total_wh",
    "energy_export_total_wh",
    "power_factor",
    "frequency_hz",
)


def _fill_missing(dst: object, src: object, fields: tuple[str, ...]) -> None:
    for name in fields:
        if getattr(dst, name) is None:
            val = getattr(src, name)
            if val is not None:
                setattr(dst, name, val)


def _prefer_non_none(dst: object, src: object, fields: tuple[str, ...]) -> None:
    for name in fields:
        val = getattr(src, name)
        if val is not None:
            setattr(dst, name, val)


class CollectionError(Exception):
    """Raised when all configured data sources fail."""

    def __init__(self, message: str, *, solar_error: str | None = None, modbus_error: str | None = None):
        super().__init__(message)
        self.solar_error = solar_error
        self.modbus_error = modbus_error


def merge_snapshots(primary: SystemSnapshot, modbus: SystemSnapshot) -> SystemSnapshot:
    """Merge Modbus TCP SunSpec details into a primary Solar API snapshot."""
    primary.sources = ["solar_api", "modbus"]

    # Inverter enrichment
    p_inv, m_inv = primary.inverter, modbus.inverter
    if m_inv.model:
        p_inv.model = m_inv.model
    _fill_missing(p_inv, m_inv, _INVERTER_FILL_FIELDS)
    if p_inv.status_code is None and m_inv.status_code is not None:
        p_inv.status_code = m_inv.status_code
        p_inv.status_text = m_inv.status_text
    if not p_inv.phases and m_inv.phases:
        p_inv.phases = list(m_inv.phases)

    if not p_inv.strings and m_inv.strings:
        p_inv.strings = list(m_inv.strings)
    elif p_inv.strings and m_inv.strings:
        m_by_idx = {s.index: s for s in m_inv.strings}
        for i, p_str in enumerate(p_inv.strings):
            m_str = m_by_idx.get(p_str.index) or (m_inv.strings[i] if i < len(m_inv.strings) else None)
            if m_str is not None:
                if m_str.energy_total_wh is not None:
                    p_str.energy_total_wh = m_str.energy_total_wh
                _fill_missing(p_str, m_str, ("power_w", "voltage_v", "current_a"))

    # Battery enrichment
    if primary.battery is None and modbus.battery is not None:
        primary.battery = modbus.battery
    elif primary.battery is not None and modbus.battery is not None:
        _fill_missing(primary.battery, modbus.battery, _BATTERY_FILL_FIELDS)
        _prefer_non_none(primary.battery, modbus.battery, _BATTERY_MODBUS_FIELDS)

    # Smart Meter enrichment
    if primary.meter is None and modbus.meter is not None:
        primary.meter = modbus.meter
    elif primary.meter is not None and modbus.meter is not None:
        _fill_missing(primary.meter, modbus.meter, _METER_FILL_FIELDS)

    if not primary.events_available and modbus.events_available:
        primary.events_available = True
        primary.events = list(modbus.events)
        primary.event_history = list(modbus.event_history)
    if not primary.devices and modbus.devices:
        primary.devices = list(modbus.devices)

    for w in modbus.warnings:
        if w not in primary.warnings:
            primary.warnings.append(w)

    primary.timings_ms.update(modbus.timings_ms)
    return primary


class Collector:
    """Reusable snapshot collector that keeps TCP/HTTP sockets open in `--watch` mode."""

    def __init__(
        self,
        cfg: CliConfig,
        *,
        compact: bool = False,
        use_cache: bool = True,
        keep_alive: bool = False,
        cache: DiskCache | None = None,
    ) -> None:
        if not cfg.host:
            raise CollectionError("No inverter host configured.")
        self.cfg = cfg
        self.compact = compact
        self.cache = cache if cache is not None else DiskCache(enabled=use_cache)
        self.solar_client = SolarApiClient(
            cfg.host,
            device_id=cfg.device_id,
            timeout=cfg.timeout,
            scheme=cfg.scheme,
            cache=self.cache,
            keep_alive=keep_alive,
        )
        self.modbus_client = SunSpecModbusClient(
            cfg.host,
            port=cfg.modbus_port,
            inverter_unit_id=cfg.inverter_unit_id,
            meter_unit_id=cfg.meter_unit_id,
            timeout=cfg.timeout,
            cache=self.cache,
            keep_alive=keep_alive,
        )

    def __enter__(self) -> Collector:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self.solar_client.close()
        self.modbus_client.close()

    def fetch_snapshot(self) -> SystemSnapshot:
        t_all = time.perf_counter()
        source = self.cfg.source

        if source == "solar-api":
            try:
                return self.solar_client.fetch_snapshot(compact=self.compact)
            except SolarApiError as exc:
                raise CollectionError(str(exc), solar_error=str(exc)) from exc

        if source == "modbus":
            try:
                return self.modbus_client.fetch_snapshot()
            except ModbusError as exc:
                raise CollectionError(str(exc), modbus_error=str(exc)) from exc

        if source == "both":
            solar_snap: SystemSnapshot | None = None
            modbus_snap: SystemSnapshot | None = None
            solar_err: str | None = None
            modbus_err: str | None = None

            # Skip slow redundant Solar API CGI calls; Modbus supplies inverter/MPPT/3P/meter
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_solar = pool.submit(
                    self.solar_client.fetch_snapshot,
                    compact=True,
                    include_events=not self.compact,
                )
                f_modbus = pool.submit(self.modbus_client.fetch_snapshot)
                try:
                    solar_snap = f_solar.result()
                except SolarApiError as exc:
                    solar_err = str(exc)
                try:
                    modbus_snap = f_modbus.result()
                except ModbusError as exc:
                    modbus_err = str(exc)

            if solar_snap is not None and modbus_snap is not None:
                merged = merge_snapshots(solar_snap, modbus_snap)
                merged.timings_ms["collect.total"] = round((time.perf_counter() - t_all) * 1000.0, 1)
                return merged
            if solar_snap is not None:
                if not self.compact:
                    try:
                        solar_snap = self.solar_client.fetch_snapshot(compact=False)
                    except SolarApiError:
                        pass
                if modbus_err:
                    solar_snap.warnings.append(f"Modbus enrichment unavailable: {modbus_err}")
                return solar_snap
            if modbus_snap is not None:
                modbus_snap.fallback_used = True
                if solar_err:
                    modbus_snap.warnings.append(f"Solar API unavailable (using Modbus): {solar_err}")
                return modbus_snap

            raise CollectionError(
                f"Both Solar API and Modbus TCP failed for {self.cfg.host}",
                solar_error=solar_err,
                modbus_error=modbus_err,
            )

        # Default: "auto" -> Solar API primary, automatic fallback to Modbus TCP
        try:
            return self.solar_client.fetch_snapshot(compact=self.compact)
        except SolarApiError as solar_exc:
            try:
                modbus_snap = self.modbus_client.fetch_snapshot()
                modbus_snap.fallback_used = True
                modbus_snap.warnings.insert(
                    0, f"Solar API unavailable ({solar_exc}); fell back to Modbus TCP"
                )
                return modbus_snap
            except ModbusError as modbus_exc:
                raise CollectionError(
                    f"Could not reach {self.cfg.host} via Solar API or Modbus TCP",
                    solar_error=str(solar_exc),
                    modbus_error=str(modbus_exc),
                ) from modbus_exc


def collect_snapshot(
    cfg: CliConfig, *, compact: bool = False, use_cache: bool = True
) -> SystemSnapshot:
    """One-shot helper to collect a SystemSnapshot."""
    with Collector(cfg, compact=compact, use_cache=use_cache, keep_alive=False) as collector:
        return collector.fetch_snapshot()
