"""Unified typed data models for Fronius GEN24 inverters, BYD batteries, and Smart Meters."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


# Fronius Solar API v1 DeviceStatus.StatusCode mapping
INVERTER_STATUS_CODES: dict[int, str] = {
    0: "Startup",
    1: "Startup",
    2: "Startup",
    3: "Startup",
    4: "Startup",
    5: "Startup",
    6: "Startup",
    7: "Running",
    8: "Standby",
    9: "Bootloading",
    10: "Error",
    11: "Idle",
    12: "Sleeping",
    13: "Service",
}

# SunSpec Model 103/113 Operating State (St)
SUNSPEC_INVERTER_STATES: dict[int, str] = {
    1: "Off",
    2: "Sleeping",
    3: "Starting",
    4: "Running",
    5: "Throttled",
    6: "Shutting Down",
    7: "Fault",
    8: "Standby",
}

# SunSpec Model 124 Storage Operating State (ChaSt)
SUNSPEC_BATTERY_STATES: dict[int, str] = {
    1: "Off",
    2: "Empty",
    3: "Discharging",
    4: "Charging",
    5: "Full",
    6: "Holding",
    7: "Testing",
}

# Fronius Solar API Storage Status_BatteryCell (GEN24 + BYD)
BATTERY_CELL_STATUS_CODES: dict[int, str] = {
    0: "Off",
    1: "Initializing",
    2: "Warning",
    3: "Normal",
    4: "Fault",
}

# Fronius GEN24 /api/status/events severity mapping
EVENT_SEVERITIES: dict[int, str] = {
    1: "Error",
    2: "Warning",
    3: "Info",
}

# Fronius GEN24 /api/status/devices T_Device_Status enum
DEVICE_STATUS_CODES: dict[int, str] = {
    0: "Inactive",
    1: "Running",
    2: "Warning",
    3: "Error",
}

# Common Fronius GEN24 Device Type (DT) IDs (best-effort label when Model isn't exposed)
FRONIUS_DEVICE_TYPES: dict[int, str] = {
    1: "Fronius GEN24",
    242: "Fronius Symo GEN24 Plus",
    243: "Fronius Primo GEN24 Plus",
    10242: "Fronius Symo GEN24 Plus",
}


@dataclass
class MpptString:
    """Single DC PV string / MPPT tracker reading."""

    index: int
    name: str
    voltage_v: float | None = None
    current_a: float | None = None
    power_w: float | None = None
    rated_power_w: float | None = None
    energy_total_wh: float | None = None
    status: str | None = None

    @property
    def power_pct(self) -> float | None:
        if self.power_w is None or self.rated_power_w is None or self.rated_power_w <= 0:
            return None
        return (self.power_w / self.rated_power_w) * 100.0


@dataclass
class PhaseMetrics:
    """Per-phase AC measurements (L1, L2, L3)."""

    phase: str
    voltage_v: float | None = None
    current_a: float | None = None
    power_w: float | None = None


@dataclass
class PowerFlow:
    """Site-level live energy flow.

    Sign conventions:
    - pv_w: >= 0 (solar generation)
    - load_w: >= 0 (household consumption; converted from Fronius negative P_Load)
    - grid_w: > 0 importing from grid, < 0 exporting to grid
    - battery_w: < 0 charging battery, > 0 discharging battery (Fronius P_Akku convention)
    """

    pv_w: float | None = None
    grid_w: float | None = None
    load_w: float | None = None
    battery_w: float | None = None
    autonomy_pct: float | None = None
    self_consumption_pct: float | None = None
    mode: str | None = None
    backup_mode: bool | None = None

    @property
    def grid_import_w(self) -> float:
        return max(0.0, self.grid_w) if self.grid_w is not None else 0.0

    @property
    def grid_export_w(self) -> float:
        return max(0.0, -self.grid_w) if self.grid_w is not None else 0.0

    @property
    def battery_charge_w(self) -> float:
        return max(0.0, -self.battery_w) if self.battery_w is not None else 0.0

    @property
    def battery_discharge_w(self) -> float:
        return max(0.0, self.battery_w) if self.battery_w is not None else 0.0

    @property
    def grid_to_battery_w(self) -> float:
        """Estimated AC power drawn from grid to charge the battery."""
        if (
            self.battery_charge_w >= 30.0
            and self.load_w is not None
            and self.grid_import_w > self.load_w + 30.0
        ):
            return self.grid_import_w - self.load_w
        return 0.0


@dataclass
class InverterInfo:
    """Inverter identity, electrical telemetry, status, strings, and phases."""

    name: str | None = None
    model: str | None = None
    manufacturer: str | None = "Fronius"
    serial: str | None = None
    firmware: str | None = None
    device_type: int | None = None
    rated_power_w: float | None = None
    ac_power_w: float | None = None
    apparent_power_va: float | None = None
    reactive_power_var: float | None = None
    power_factor: float | None = None
    frequency_hz: float | None = None
    ac_voltage_v: float | None = None
    ac_current_a: float | None = None
    dc_power_w: float | None = None
    status_code: int | None = None
    status_text: str | None = None
    error_code: int | None = None
    cabinet_temp_c: float | None = None
    heatsink_temp_c: float | None = None
    ambient_temp_c: float | None = None
    insulation_resistance_ohms: float | None = None
    pv_conn: int | None = None
    storage_conn: int | None = None
    grid_conn: int | None = None
    power_limit_pct: float | None = None
    power_limit_enabled: bool | None = None
    energy_day_wh: float | None = None
    energy_year_wh: float | None = None
    energy_total_wh: float | None = None
    strings: list[MpptString] = field(default_factory=list)
    phases: list[PhaseMetrics] = field(default_factory=list)


@dataclass
class BatteryInfo:
    """Connected HV battery stack telemetry (e.g. BYD Battery-Box HVS+)."""

    manufacturer: str | None = None
    model: str | None = None
    serial: str | None = None
    soc_pct: float | None = None
    power_w: float | None = None  # < 0 charging, > 0 discharging
    voltage_dc_v: float | None = None
    current_dc_a: float | None = None
    temperature_c: float | None = None
    capacity_max_wh: float | None = None
    capacity_designed_wh: float | None = None
    mode: str | None = None
    state: str | None = None
    cell_status_code: int | None = None
    cell_status_text: str | None = None
    min_reserve_pct: float | None = None
    max_charge_power_w: float | None = None
    control_mode: str | None = None
    charge_rate_limit_pct: float | None = None
    discharge_rate_limit_pct: float | None = None
    grid_charging_allowed: bool | None = None
    energy_charged_total_wh: float | None = None
    energy_discharged_total_wh: float | None = None

    @property
    def usable_capacity_wh(self) -> float | None:
        return self.capacity_max_wh or self.capacity_designed_wh

    @property
    def stored_energy_wh(self) -> float | None:
        cap = self.usable_capacity_wh
        if cap is None or self.soc_pct is None:
            return None
        return cap * max(0.0, min(100.0, self.soc_pct)) / 100.0

    @property
    def usable_energy_wh(self) -> float | None:
        """Stored energy above the configured minimum reserve (requires min_reserve_pct)."""
        stored = self.stored_energy_wh
        cap = self.usable_capacity_wh
        if stored is None or cap is None or self.min_reserve_pct is None:
            return None
        reserve_wh = cap * max(0.0, min(100.0, self.min_reserve_pct)) / 100.0
        return max(0.0, stored - reserve_wh)

    @property
    def health_pct(self) -> float | None:
        if (
            self.capacity_max_wh is None
            or self.capacity_designed_wh is None
            or self.capacity_designed_wh <= 0
        ):
            return None
        return (self.capacity_max_wh / self.capacity_designed_wh) * 100.0

    @property
    def eta_info(self) -> tuple[str, int] | None:
        """Return (label, seconds) to full or to reserve when actively charging/discharging."""
        cap = self.usable_capacity_wh
        if cap is None or self.soc_pct is None or self.power_w is None:
            return None
        # Ignore small idle trickle (< 50 W)
        if abs(self.power_w) < 50.0:
            return None

        soc = max(0.0, min(100.0, self.soc_pct))
        if self.power_w < 0:  # Charging
            remaining_wh = cap * (100.0 - soc) / 100.0
            if remaining_wh <= 1.0:
                return None
            seconds = int((remaining_wh / abs(self.power_w)) * 3600)
            return ("to full", seconds)

        # Discharging
        reserve_pct = self.min_reserve_pct if self.min_reserve_pct is not None else 5.0
        usable_pct = max(0.0, soc - reserve_pct)
        usable_wh = cap * usable_pct / 100.0
        if usable_wh <= 1.0:
            return None
        seconds = int((usable_wh / self.power_w) * 3600)
        label = f"to {reserve_pct:.0f}% reserve" if reserve_pct > 0 else "to empty"
        return (label, seconds)

    def inferred_state(self) -> str:
        """Best human-readable battery activity state."""
        if self.power_w is not None:
            if self.power_w <= -30.0:
                return "Charging"
            if self.power_w >= 30.0:
                return "Discharging"
        if self.state:
            return self.state
        if self.soc_pct is not None:
            if self.soc_pct >= 99.5:
                return "Full"
            if self.min_reserve_pct is not None and self.soc_pct <= self.min_reserve_pct + 0.5:
                return "At Reserve"
        return "Idle"


@dataclass
class MeterInfo:
    """Fronius Smart Meter measurements."""

    manufacturer: str | None = None
    model: str | None = None
    serial: str | None = None
    location: str | None = None
    power_real_w: float | None = None  # + import, - export
    power_apparent_va: float | None = None
    power_reactive_var: float | None = None
    power_factor: float | None = None
    frequency_hz: float | None = None
    energy_import_total_wh: float | None = None
    energy_export_total_wh: float | None = None
    phases: list[PhaseMetrics] = field(default_factory=list)


@dataclass
class ServiceEvent:
    """Single service message / condition from GEN24 `/api/status/activeEvents` or `/api/status/events`."""

    code: str
    event_id: int
    prefix: str | None = None
    label: str | None = None
    severity: int | None = None
    source_id: int | None = None
    timestamp: datetime | None = None
    uuid: str | None = None
    active: bool = True
    active_until: datetime | None = None
    viewer: int | None = None

    @property
    def severity_text(self) -> str:
        if self.severity is None:
            return "Info"
        return EVENT_SEVERITIES.get(self.severity, f"Sev {self.severity}")


@dataclass
class DeviceStatus:
    """Subsystem health entry from GEN24 /api/status/devices."""

    device_type: str  # "inverter", "powermeter", "battery"
    status: int | None = None  # 0=Inactive, 1=Running, 2=Warning, 3=Error
    status_message: str | None = None
    device_id: str | None = None

    @property
    def status_text(self) -> str:
        if self.status is None:
            return self.status_message or "Unknown"
        return DEVICE_STATUS_CODES.get(self.status, f"Status {self.status}")


@dataclass
class SystemSnapshot:
    """Complete point-in-time snapshot of the PV + battery + meter installation."""

    host: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc).astimezone())
    sources: list[str] = field(default_factory=list)
    fallback_used: bool = False
    power_flow: PowerFlow = field(default_factory=PowerFlow)
    inverter: InverterInfo = field(default_factory=InverterInfo)
    battery: BatteryInfo | None = None
    meter: MeterInfo | None = None
    events: list[ServiceEvent] = field(default_factory=list)
    event_history: list[ServiceEvent] = field(default_factory=list)
    events_available: bool = False
    devices: list[DeviceStatus] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    timings_ms: dict[str, float] = field(default_factory=dict)

    def to_dict(self, *, include_timings: bool = False) -> dict[str, Any]:
        """Serialize snapshot to a clean JSON-compatible dictionary."""
        data = asdict(self)
        if not include_timings:
            data.pop("timings_ms", None)
        data["timestamp"] = self.timestamp.isoformat()
        for src_events, dst_key in ((self.events, "events"), (self.event_history, "event_history")):
            for ev, ev_dict in zip(src_events, data.get(dst_key, [])):
                ev_dict["timestamp"] = ev.timestamp.isoformat() if ev.timestamp is not None else None
                ev_dict["active_until"] = ev.active_until.isoformat() if ev.active_until is not None else None
                ev_dict["severity_text"] = ev.severity_text
        for dev, dev_dict in zip(self.devices, data.get("devices", [])):
            dev_dict["status_text"] = dev.status_text
        for s, s_dict in zip(self.inverter.strings, data["inverter"].get("strings", [])):
            pct = s.power_pct
            s_dict["power_pct"] = round(pct, 1) if pct is not None else None
        data["power_flow"]["grid_import_w"] = round(self.power_flow.grid_import_w, 2)
        data["power_flow"]["grid_export_w"] = round(self.power_flow.grid_export_w, 2)
        data["power_flow"]["battery_charge_w"] = round(self.power_flow.battery_charge_w, 2)
        data["power_flow"]["battery_discharge_w"] = round(self.power_flow.battery_discharge_w, 2)
        if self.battery is not None and data["battery"] is not None:
            data["battery"]["inferred_state"] = self.battery.inferred_state()
            stored = self.battery.stored_energy_wh
            data["battery"]["stored_energy_wh"] = round(stored, 1) if stored is not None else None
            health = self.battery.health_pct
            data["battery"]["health_pct"] = round(health, 1) if health is not None else None
            eta = self.battery.eta_info
            data["battery"]["eta"] = (
                {"target": eta[0], "seconds": eta[1]} if eta is not None else None
            )
        return data
