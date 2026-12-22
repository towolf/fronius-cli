"""Orchestrates Solar API v1 and SunSpec Modbus TCP collection."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from fronius_cli.cache import DiskCache
from fronius_cli.config import CliConfig
from fronius_cli.modbus_client import ModbusError, SunSpecModbusClient
from fronius_cli.models import SystemSnapshot
from fronius_cli.solar_api import SolarApiClient, SolarApiError

_POWER_FLOW_META_FIELDS = (
    "mode",
    "backup_mode",
)

_POWER_FLOW_FALLBACK_FIELDS = (
    "pv_w",
    "grid_w",
    "load_w",
    "battery_w",
    "autonomy_pct",
)

_INVERTER_SOLAR_FIELDS = (
    "name",
    "model",
    "manufacturer",
    "serial",
    "firmware",
    "device_type",
    "rated_power_w",
    "error_code",
    "ambient_temp_c",
    "energy_day_wh",
    "energy_year_wh",
    "energy_total_wh",
    "ac_power_w",
    "ac_voltage_v",
    "ac_current_a",
    "dc_power_w",
    "apparent_power_va",
    "reactive_power_var",
    "power_factor",
    "frequency_hz",
)

_BATTERY_SOLAR_FIELDS = (
    "manufacturer",
    "model",
    "serial",
    "temperature_c",
    "capacity_max_wh",
    "capacity_designed_wh",
    "mode",
    "cell_status_code",
    "cell_status_text",
    "soc_pct",
    "power_w",
    "voltage_dc_v",
    "current_dc_a",
    "state",
)

_METER_SOLAR_FIELDS = (
    "manufacturer",
    "model",
    "serial",
    "location",
    "power_real_w",
    "power_apparent_va",
    "power_reactive_var",
    "power_factor",
    "frequency_hz",
    "energy_import_total_wh",
    "energy_export_total_wh",
)


def _fill_missing(dst: object, src: object, fields: tuple[str, ...]) -> None:
    for name in fields:
        if getattr(dst, name) is None:
            val = getattr(src, name)
            if val is not None:
                setattr(dst, name, val)


class CollectionError(Exception):
    """Raised when all configured data sources fail."""

    def __init__(self, message: str, *, solar_error: str | None = None, modbus_error: str | None = None):
        super().__init__(message)
        self.solar_error = solar_error
        self.modbus_error = modbus_error


def merge_snapshots(
    solar: SystemSnapshot,
    modbus: SystemSnapshot,
    *,
    solar_cached: bool = False,
) -> SystemSnapshot:
    """Enrich a primary live Modbus snapshot with Solar API metadata, slow telemetry, and events.

    Leaves `solar` unmodified so it can be safely reused across ticks when Solar API
    is polled on a slower cadence than Modbus TCP.
    """
    modbus.sources = ["solar_api", "modbus"]

    # Power flow: Modbus live metrics are primary; Solar API supplies mode/backup_mode
    # and fills any gaps (e.g. when Smart Meter on Modbus unit 200 is absent).
    _fill_missing(modbus.power_flow, solar.power_flow, _POWER_FLOW_META_FIELDS)
    _fill_missing(modbus.power_flow, solar.power_flow, _POWER_FLOW_FALLBACK_FIELDS)
    if (
        modbus.power_flow.self_consumption_pct is None
        and solar.power_flow.self_consumption_pct is not None
        and (modbus.power_flow.pv_w is None or modbus.power_flow.pv_w > 1.0)
    ):
        modbus.power_flow.self_consumption_pct = solar.power_flow.self_consumption_pct

    # Inverter enrichment (custom name, rated power, DT, day/year energy, error code)
    m_inv, s_inv = modbus.inverter, solar.inverter
    _fill_missing(m_inv, s_inv, _INVERTER_SOLAR_FIELDS)
    if m_inv.status_code is None and s_inv.status_code is not None:
        m_inv.status_code = s_inv.status_code
        m_inv.status_text = s_inv.status_text
    elif m_inv.status_text is None and s_inv.status_text is not None:
        m_inv.status_text = s_inv.status_text
    if not m_inv.phases and s_inv.phases:
        m_inv.phases = [replace(p) for p in s_inv.phases]

    if not m_inv.strings and s_inv.strings:
        m_inv.strings = [replace(s) for s in s_inv.strings]
    elif m_inv.strings and s_inv.strings:
        s_by_idx = {s.index: s for s in s_inv.strings}
        for i, m_str in enumerate(m_inv.strings):
            s_str = s_by_idx.get(m_str.index) or (s_inv.strings[i] if i < len(s_inv.strings) else None)
            if s_str is not None:
                _fill_missing(m_str, s_str, ("power_w", "voltage_v", "current_a"))

    # Battery enrichment (BYD identity, cell temp, capacity/health, BMS mode/cell status)
    if modbus.battery is None and solar.battery is not None:
        modbus.battery = replace(solar.battery)
    elif modbus.battery is not None and solar.battery is not None:
        _fill_missing(modbus.battery, solar.battery, _BATTERY_SOLAR_FIELDS)

    # Smart Meter enrichment
    if modbus.meter is None and solar.meter is not None:
        modbus.meter = replace(solar.meter, phases=[replace(p) for p in solar.meter.phases])
    elif modbus.meter is not None and solar.meter is not None:
        _fill_missing(modbus.meter, solar.meter, _METER_SOLAR_FIELDS)
        if not modbus.meter.phases and solar.meter.phases:
            modbus.meter.phases = [replace(p) for p in solar.meter.phases]

    # GEN24 service events & subsystem status (Solar API / HTTP only)
    if not modbus.events_available and solar.events_available:
        modbus.events_available = True
        modbus.events = list(solar.events)
        modbus.event_history = list(solar.event_history)
    if not modbus.devices and solar.devices:
        modbus.devices = list(solar.devices)

    for w in solar.warnings:
        if w not in modbus.warnings:
            modbus.warnings.append(w)

    if solar_cached:
        modbus.timings_ms["solar.cached"] = 0.0
    else:
        modbus.timings_ms.update(solar.timings_ms)
    return modbus


class Collector:
    """Reusable snapshot collector that keeps TCP/HTTP sockets open in `--watch` mode.

    In `--source both` mode, Modbus TCP is polled on every tick for high-frequency live
    telemetry while Solar API v1 / GEN24 HTTP metadata & events are refreshed every
    `cfg.solar_interval` seconds (default: 60s).
    """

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
        solar_keep_alive = keep_alive and not (cfg.source == "both" and cfg.solar_interval >= 15.0)
        self.solar_client = SolarApiClient(
            cfg.host,
            device_id=cfg.device_id,
            timeout=cfg.timeout,
            scheme=cfg.scheme,
            cache=self.cache,
            keep_alive=solar_keep_alive,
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
        self._cached_solar_snap: SystemSnapshot | None = None
        self._last_solar_attempt: float | None = None

    def __enter__(self) -> Collector:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self.solar_client.close()
        self.modbus_client.close()

    def _is_solar_refresh_due(self) -> bool:
        if self._last_solar_attempt is None:
            return True
        if self.cfg.solar_interval <= 0:
            return True
        return (time.monotonic() - self._last_solar_attempt) >= self.cfg.solar_interval

    def _fetch_both(self, t_all: float) -> SystemSnapshot:
        if not self._is_solar_refresh_due():
            # Fast Modbus-only tick enriched with cached Solar API metadata/events
            try:
                modbus_snap = self.modbus_client.fetch_snapshot()
            except ModbusError as modbus_exc:
                # Modbus failed mid-window: immediately fall back to Solar API
                try:
                    solar_snap = self.solar_client.fetch_snapshot(compact=self.compact)
                    self._cached_solar_snap = solar_snap
                    self._last_solar_attempt = time.monotonic()
                    solar_snap.warnings.append(f"Modbus enrichment unavailable: {modbus_exc}")
                    solar_snap.timings_ms["collect.total"] = round((time.perf_counter() - t_all) * 1000.0, 1)
                    return solar_snap
                except SolarApiError as solar_exc:
                    self._last_solar_attempt = time.monotonic()
                    raise CollectionError(
                        f"Both Solar API and Modbus TCP failed for {self.cfg.host}",
                        solar_error=str(solar_exc),
                        modbus_error=str(modbus_exc),
                    ) from solar_exc

            if self._cached_solar_snap is not None:
                merged = merge_snapshots(self._cached_solar_snap, modbus_snap, solar_cached=True)
                merged.timings_ms["collect.total"] = round((time.perf_counter() - t_all) * 1000.0, 1)
                return merged

            modbus_snap.fallback_used = True
            modbus_snap.timings_ms["collect.total"] = round((time.perf_counter() - t_all) * 1000.0, 1)
            return modbus_snap

        # Scheduled Solar API refresh (initial tick or >= solar_interval elapsed): run in parallel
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

        self._last_solar_attempt = time.monotonic()
        if solar_snap is not None:
            self._cached_solar_snap = solar_snap

        if solar_snap is not None and modbus_snap is not None:
            merged = merge_snapshots(solar_snap, modbus_snap, solar_cached=False)
            merged.timings_ms["collect.total"] = round((time.perf_counter() - t_all) * 1000.0, 1)
            return merged
        if solar_snap is not None:
            if not self.compact:
                try:
                    solar_snap = self.solar_client.fetch_snapshot(compact=False)
                    self._cached_solar_snap = solar_snap
                except SolarApiError:
                    pass
            if modbus_err:
                solar_snap.warnings.append(f"Modbus enrichment unavailable: {modbus_err}")
            solar_snap.timings_ms["collect.total"] = round((time.perf_counter() - t_all) * 1000.0, 1)
            return solar_snap
        if modbus_snap is not None:
            if self._cached_solar_snap is not None:
                merged = merge_snapshots(self._cached_solar_snap, modbus_snap, solar_cached=True)
                if solar_err:
                    merged.warnings.append(f"Solar API refresh unavailable (using cached metadata): {solar_err}")
                merged.timings_ms["collect.total"] = round((time.perf_counter() - t_all) * 1000.0, 1)
                return merged
            modbus_snap.fallback_used = True
            if solar_err:
                modbus_snap.warnings.append(f"Solar API unavailable (using Modbus): {solar_err}")
            modbus_snap.timings_ms["collect.total"] = round((time.perf_counter() - t_all) * 1000.0, 1)
            return modbus_snap

        raise CollectionError(
            f"Both Solar API and Modbus TCP failed for {self.cfg.host}",
            solar_error=solar_err,
            modbus_error=modbus_err,
        )

    def _apply_config(self, snapshot: SystemSnapshot) -> SystemSnapshot:
        """Populate configured per-MPPT kWp ratings onto snapshot strings."""
        if not self.cfg.mppt_kwp:
            return snapshot
        for s in snapshot.inverter.strings:
            idx = s.index - 1
            if 0 <= idx < len(self.cfg.mppt_kwp):
                kwp = self.cfg.mppt_kwp[idx]
                if kwp > 0 and s.rated_power_w is None:
                    s.rated_power_w = round(kwp * 1000.0, 1)
        if snapshot.inverter.rated_power_w is None:
            total_kwp = sum(v for v in self.cfg.mppt_kwp if v > 0)
            if total_kwp > 0:
                snapshot.inverter.rated_power_w = round(total_kwp * 1000.0, 1)
        return snapshot

    def fetch_snapshot(self) -> SystemSnapshot:
        return self._apply_config(self._fetch_raw_snapshot())

    def _fetch_raw_snapshot(self) -> SystemSnapshot:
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
            return self._fetch_both(t_all)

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
