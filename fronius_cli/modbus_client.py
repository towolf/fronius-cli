"""Pure-Python SunSpec Modbus TCP client for Fronius GEN24 + BYD HV + Smart Meter.

Uses only Python's standard library (`socket`, `struct`) to implement Modbus TCP
Function Code 0x03 (Read Holding Registers) and dynamically walks the SunSpec
model chain starting at register 40001 (wire address 40000).

Performance optimizations:
- Discovered SunSpec model offsets and static Model 1 metadata are cached on disk
  and self-validated on every read via the 2-register `(model_id, length)` header
  (zero extra round-trips; automatic rescan if the map ever changes).
- Only the prefix registers actually decoded are fetched per model, keeping every
  read within a single Modbus TCP packet (4 reads total for inverter + meter).
- Optional persistent TCP socket with `TCP_NODELAY` across `--watch` ticks.
"""

from __future__ import annotations

import math
import socket
import struct
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from fronius_cli.cache import DEFAULT_NEGATIVE_METER_TTL_SECONDS, DiskCache
from fronius_cli.models import (
    SUNSPEC_BATTERY_STATES,
    SUNSPEC_INVERTER_STATES,
    BatteryInfo,
    InverterInfo,
    MeterInfo,
    MpptString,
    PhaseMetrics,
    PowerFlow,
    SystemSnapshot,
)

SUNSPEC_BASE_ADDR = 40000  # 0-based wire address for holding register 40001
SUNSPEC_MAGIC = (0x5375, 0x6E53)  # "SunS"
SUNSPEC_END_MODEL = 0xFFFF
MAX_REGS_PER_READ = 120
CACHE_SCHEMA_VERSION = 2

INTERESTING_MODELS = frozenset({1, 101, 102, 103, 111, 112, 113, 122, 123, 124, 160, 201, 203, 211, 213})

# Max data registers (excluding 2-reg header) needed for each model we decode.
# Keeps every model read inside a single Modbus TCP FC03 packet.
MODEL_READ_LIMITS: dict[int, int] = {
    101: 38,
    102: 38,
    103: 38,
    111: 48,
    112: 48,
    113: 48,
    122: 44,
    123: 24,
    124: 24,
    201: 53,
    203: 53,
    211: 68,
    213: 68,
}

MODBUS_EXCEPTIONS: dict[int, str] = {
    1: "Illegal Function",
    2: "Illegal Data Address",
    3: "Illegal Data Value",
    4: "Server Device Failure",
    5: "Acknowledge",
    6: "Server Device Busy",
    10: "Gateway Path Unavailable",
    11: "Gateway Target Device Failed to Respond",
}

STOR_CTL_MODES: dict[int, str] = {
    0: "Auto",
    1: "Charge Limit Active",
    2: "Discharge Limit Active",
    3: "Charge & Discharge Limits Active",
}


class ModbusError(Exception):
    """Raised when Modbus TCP communication or SunSpec discovery fails."""


class _ModbusProtocolError(ModbusError):
    """Raised when the Modbus device explicitly returns an exception PDU (e.g. Illegal Address)."""


class _CacheStaleError(Exception):
    """Internal signal that a cached SunSpec header no longer matches the device."""


def _extract_hostname(host: str) -> str:
    raw = host.strip()
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        return parsed.hostname or raw
    if raw.count(":") == 1 and not raw.startswith("["):
        return raw.split(":", 1)[0]
    return raw


def _u16(regs: list[int], idx: int) -> int | None:
    if idx >= len(regs):
        return None
    v = regs[idx]
    return None if v == 0xFFFF else v


def _i16(regs: list[int], idx: int) -> int | None:
    if idx >= len(regs):
        return None
    v = regs[idx]
    if v == 0x8000:
        return None
    return v - 0x10000 if v >= 0x8000 else v


def _u32(regs: list[int], idx: int) -> int | None:
    if idx + 1 >= len(regs):
        return None
    v = (regs[idx] << 16) | regs[idx + 1]
    return None if v == 0xFFFFFFFF else v


def _u64(regs: list[int], idx: int) -> int | None:
    if idx + 3 >= len(regs):
        return None
    v = (
        (regs[idx] << 48)
        | (regs[idx + 1] << 32)
        | (regs[idx + 2] << 16)
        | regs[idx + 3]
    )
    return None if v == 0xFFFFFFFFFFFFFFFF else v


def _f32(regs: list[int], idx: int) -> float | None:
    if idx + 1 >= len(regs):
        return None
    raw = struct.pack(">HH", regs[idx], regs[idx + 1])
    val = struct.unpack(">f", raw)[0]
    if math.isnan(val) or math.isinf(val):
        return None
    return 0.0 if abs(val) < 1e-9 else float(val)


def _scale(val: int | None, sf: int | None) -> float | None:
    if val is None or sf is None:
        return None
    if sf < -10 or sf > 10:
        return None
    res = float(val) * (10.0**sf)
    return 0.0 if abs(res) < 1e-9 else res


def _string(regs: list[int], idx: int, count: int) -> str | None:
    if idx + count > len(regs):
        return None
    buf = bytearray()
    for r in regs[idx : idx + count]:
        buf.append((r >> 8) & 0xFF)
        buf.append(r & 0xFF)
    text = buf.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
    return text or None


class SunSpecModbusClient:
    """Dependency-free Modbus TCP client with cached SunSpec discovery & persistent socket."""

    def __init__(
        self,
        host: str,
        *,
        port: int = 502,
        inverter_unit_id: int = 1,
        meter_unit_id: int = 200,
        timeout: float = 4.0,
        cache: DiskCache | None = None,
        keep_alive: bool = False,
    ) -> None:
        self.display_host = host.strip()
        self.hostname = _extract_hostname(host)
        self.port = port
        self.inverter_unit_id = inverter_unit_id
        self.meter_unit_id = meter_unit_id
        self.timeout = timeout
        self.cache = cache if cache is not None else DiskCache(enabled=True)
        self.keep_alive = keep_alive
        self._tx_id = 0
        self._sock: socket.socket | None = None

    def __enter__(self) -> SunSpecModbusClient:
        self.keep_alive = True
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _connect(self) -> tuple[socket.socket, float]:
        if self._sock is not None:
            return self._sock, 0.0
        t0 = time.perf_counter()
        try:
            sock = socket.create_connection((self.hostname, self.port), timeout=self.timeout)
            sock.settimeout(self.timeout)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        except OSError as exc:
            raise ModbusError(
                f"Cannot connect to Modbus TCP at {self.hostname}:{self.port}: {exc}"
            ) from exc
        self._sock = sock
        return sock, (time.perf_counter() - t0) * 1000.0

    def _next_tx_id(self) -> int:
        self._tx_id = (self._tx_id + 1) & 0xFFFF
        if self._tx_id == 0:
            self._tx_id = 1
        return self._tx_id

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < n:
            chunk = sock.recv(n - len(chunks))
            if not chunk:
                raise ModbusError("Modbus TCP connection closed unexpectedly")
            chunks.extend(chunk)
        return bytes(chunks)

    def _read_registers_chunk(
        self, sock: socket.socket, unit_id: int, start_addr: int, count: int
    ) -> list[int]:
        tx_id = self._next_tx_id()
        req = struct.pack(">HHHBBHH", tx_id, 0, 6, unit_id, 3, start_addr, count)
        sock.sendall(req)

        header = self._recv_exact(sock, 7)
        r_tx_id, r_proto, r_len, _r_unit = struct.unpack(">HHHB", header)
        if r_tx_id != tx_id or r_proto != 0:
            raise ModbusError(f"Mismatched MBAP header (tx={r_tx_id}, expected={tx_id})")
        if r_len < 2:
            raise ModbusError(f"Invalid Modbus PDU length: {r_len}")

        pdu = self._recv_exact(sock, r_len - 1)
        fc = pdu[0]
        if fc & 0x80:
            exc_code = pdu[1] if len(pdu) > 1 else 0
            reason = MODBUS_EXCEPTIONS.get(exc_code, f"Exception code {exc_code}")
            raise _ModbusProtocolError(f"Modbus exception on unit {unit_id} @ {start_addr}: {reason}")
        if fc != 3:
            raise ModbusError(f"Unexpected function code {fc}")

        byte_count = pdu[1]
        expected_bytes = count * 2
        if byte_count != expected_bytes or len(pdu) < 2 + expected_bytes:
            raise ModbusError(f"Expected {expected_bytes} bytes, got {byte_count}")

        return list(struct.unpack(f">{count}H", pdu[2 : 2 + expected_bytes]))

    def _read_registers(
        self, sock: socket.socket, unit_id: int, start_addr: int, count: int
    ) -> list[int]:
        out: list[int] = []
        offset = 0
        while offset < count:
            chunk_len = min(MAX_REGS_PER_READ, count - offset)
            out.extend(self._read_registers_chunk(sock, unit_id, start_addr + offset, chunk_len))
            offset += chunk_len
        return out

    def _cache_key(self, unit_id: int) -> str:
        return f"modbus:{self.hostname}:{self.port}:u{unit_id}"

    def _scan_sunspec_models(
        self, sock: socket.socket, unit_id: int
    ) -> tuple[dict[int, list[int]], dict[str, Any]]:
        """Walk the SunSpec model chain and return `(models_data, cache_record)`."""
        magic = self._read_registers(sock, unit_id, SUNSPEC_BASE_ADDR, 2)
        if tuple(magic) != SUNSPEC_MAGIC:
            raise ModbusError(
                f"Unit {unit_id} at {self.hostname}:{self.port} does not expose a SunSpec map "
                f"(got 0x{magic[0]:04x}{magic[1]:04x}, expected 'SunS')"
            )

        models: dict[int, list[int]] = {}
        layout: dict[str, list[int]] = {}
        common_meta: dict[str, str | None] = {}

        addr = SUNSPEC_BASE_ADDR + 2
        for _ in range(40):
            header = self._read_registers(sock, unit_id, addr, 2)
            model_id, length = header[0], header[1]
            if model_id == SUNSPEC_END_MODEL or length == 0:
                break
            if model_id in INTERESTING_MODELS:
                read_len = min(length, MODEL_READ_LIMITS.get(model_id, length))
                data = self._read_registers(sock, unit_id, addr + 2, read_len)
                models[model_id] = data
                if model_id == 1:
                    mn, md, vr, sn = _decode_common_model(data)
                    common_meta = {
                        "manufacturer": mn,
                        "model": md,
                        "firmware": vr,
                        "serial": sn,
                    }
                else:
                    layout[str(model_id)] = [addr, length]
            addr += 2 + length
            if addr > 46000:
                break

        cache_record: dict[str, Any] = {
            "schema": CACHE_SCHEMA_VERSION,
            "present": True,
            "common": common_meta,
            "models": layout,
        }
        return models, cache_record

    def _read_cached_models(
        self, sock: socket.socket, unit_id: int, cached: dict[str, Any]
    ) -> tuple[dict[int, list[int]], dict[str, str | None]]:
        """Read only dynamic models at cached offsets, validating every (model_id, length) header."""
        if cached.get("schema") != CACHE_SCHEMA_VERSION:
            raise _CacheStaleError("cache schema upgraded")
        layout = cached.get("models")
        if not isinstance(layout, dict) or not layout:
            raise _CacheStaleError("empty layout")

        models: dict[int, list[int]] = {}
        for mid_str, span in layout.items():
            if not (isinstance(span, list) and len(span) == 2):
                raise _CacheStaleError("malformed span")
            model_id = int(mid_str)
            addr, length = int(span[0]), int(span[1])
            read_len = min(length, MODEL_READ_LIMITS.get(model_id, length))
            raw = self._read_registers(sock, unit_id, addr, 2 + read_len)
            if raw[0] != model_id or raw[1] != length:
                raise _CacheStaleError(
                    f"expected ({model_id}, {length}) at {addr}, got ({raw[0]}, {raw[1]})"
                )
            models[model_id] = raw[2:]

        common = cached.get("common")
        common_meta = common if isinstance(common, dict) else {}
        return models, common_meta

    def _read_unit(
        self, sock: socket.socket, unit_id: int, *, negative_ttl: float | None = None
    ) -> tuple[dict[int, list[int]] | None, dict[str, str | None], str]:
        """Read a SunSpec unit using disk cache when valid, falling back to full scan.

        Returns `(models_or_none, common_meta, mode_label)`.
        """
        key = self._cache_key(unit_id)
        cached = self.cache.get(key)
        if cached is not None:
            if cached.get("present") is False:
                # Re-check TTL for negative cache entries
                if negative_ttl is None or self.cache.get(key, ttl=negative_ttl) is not None:
                    return None, {}, "cached_absent"
            else:
                try:
                    models, common_meta = self._read_cached_models(sock, unit_id, cached)
                    return models, common_meta, "cached"
                except (_CacheStaleError, _ModbusProtocolError):
                    self.cache.delete(key)

        models, record = self._scan_sunspec_models(sock, unit_id)
        self.cache.set(key, record)
        return models, record.get("common", {}), "scan"

    def _fetch_once(self) -> SystemSnapshot:
        t_start = time.perf_counter()
        timings: dict[str, float] = {}
        sock, conn_ms = self._connect()
        if conn_ms > 0:
            timings["modbus.connect"] = round(conn_ms, 1)

        warnings: list[str] = []

        t_inv = time.perf_counter()
        try:
            inv_models, inv_common, inv_mode = self._read_unit(sock, self.inverter_unit_id)
        except OSError as exc:
            raise ModbusError(f"Modbus read failed on {self.hostname}:{self.port}: {exc}") from exc
        timings[f"modbus.inverter_{inv_mode}"] = round((time.perf_counter() - t_inv) * 1000.0, 1)

        if inv_models is None:
            raise ModbusError(f"Inverter unit {self.inverter_unit_id} did not respond")

        meter_models: dict[int, list[int]] | None = None
        meter_common: dict[str, str | None] = {}
        if self.meter_unit_id > 0:
            t_meter = time.perf_counter()
            try:
                meter_models, meter_common, meter_mode = self._read_unit(
                    sock,
                    self.meter_unit_id,
                    negative_ttl=DEFAULT_NEGATIVE_METER_TTL_SECONDS,
                )
                timings[f"modbus.meter_{meter_mode}"] = round(
                    (time.perf_counter() - t_meter) * 1000.0, 1
                )
            except (ModbusError, OSError) as exc:
                self.cache.set(self._cache_key(self.meter_unit_id), {"present": False})
                timings["modbus.meter_error"] = round((time.perf_counter() - t_meter) * 1000.0, 1)
                warnings.append(f"Modbus Smart Meter (unit {self.meter_unit_id}) unavailable: {exc}")

        timings["modbus.total"] = round((time.perf_counter() - t_start) * 1000.0, 1)
        snap = parse_sunspec_models(
            host=self.display_host,
            inv_models=inv_models,
            inv_common=inv_common,
            meter_models=meter_models,
            meter_common=meter_common,
            warnings=warnings,
        )
        snap.timings_ms = timings
        return snap

    def fetch_snapshot(self) -> SystemSnapshot:
        """Fetch inverter, battery, and Smart Meter snapshot over Modbus TCP."""
        reused = self._sock is not None
        try:
            try:
                return self._fetch_once()
            except (ModbusError, OSError):
                if reused:
                    # Persistent socket may have been closed by inverter; reconnect once
                    self.close()
                    return self._fetch_once()
                raise
        finally:
            if not self.keep_alive:
                self.close()


def _decode_common_model(regs: list[int]) -> tuple[str | None, str | None, str | None, str | None]:
    """Decode SunSpec Model 1 -> (manufacturer, model, version, serial)."""
    return (
        _string(regs, 0, 16),
        _string(regs, 16, 16),
        _string(regs, 40, 8),
        _string(regs, 48, 16),
    )


def _decode_inverter_int(regs: list[int], inv: InverterInfo) -> None:
    """Decode SunSpec Model 101/102/103 (Int+SF inverter)."""
    a_sf = _i16(regs, 4)
    v_sf = _i16(regs, 11)
    w_sf = _i16(regs, 13)
    hz_sf = _i16(regs, 15)
    va_sf = _i16(regs, 17)
    var_sf = _i16(regs, 19)
    pf_sf = _i16(regs, 21)
    wh_sf = _i16(regs, 24)
    dcw_sf = _i16(regs, 30)
    tmp_sf = _i16(regs, 35)

    inv.ac_current_a = _scale(_u16(regs, 0), a_sf)
    inv.ac_power_w = _scale(_i16(regs, 12), w_sf)
    inv.frequency_hz = _scale(_u16(regs, 14), hz_sf)
    inv.apparent_power_va = _scale(_i16(regs, 16), va_sf)
    inv.reactive_power_var = _scale(_i16(regs, 18), var_sf)
    pf_val = _scale(_i16(regs, 20), pf_sf)
    if pf_val is not None:
        inv.power_factor = pf_val / 100.0 if abs(pf_val) > 1.5 else pf_val
    inv.energy_total_wh = _scale(_u32(regs, 22), wh_sf)
    inv.dc_power_w = _scale(_i16(regs, 29), dcw_sf)
    inv.cabinet_temp_c = _scale(_i16(regs, 31), tmp_sf)
    inv.heatsink_temp_c = _scale(_i16(regs, 32), tmp_sf)

    st = _u16(regs, 36)
    if st is not None:
        inv.status_code = st
        inv.status_text = SUNSPEC_INVERTER_STATES.get(st, f"State {st}")

    phases: list[PhaseMetrics] = []
    for idx, (a_off, v_off) in enumerate(((1, 8), (2, 9), (3, 10)), start=1):
        u_p = _scale(_u16(regs, v_off), v_sf)
        i_p = _scale(_u16(regs, a_off), a_sf)
        if u_p is not None or i_p is not None:
            phases.append(PhaseMetrics(phase=f"L{idx}", voltage_v=u_p, current_a=i_p))
    if phases:
        inv.phases = phases
        valid_u = [p.voltage_v for p in phases if p.voltage_v is not None]
        if valid_u:
            inv.ac_voltage_v = round(sum(valid_u) / len(valid_u), 1)


def _decode_inverter_float(regs: list[int], inv: InverterInfo) -> None:
    """Decode SunSpec Model 111/112/113 (Float32 inverter)."""
    inv.ac_current_a = _f32(regs, 0)
    inv.ac_power_w = _f32(regs, 20)
    inv.frequency_hz = _f32(regs, 22)
    inv.apparent_power_va = _f32(regs, 24)
    inv.reactive_power_var = _f32(regs, 26)
    pf_val = _f32(regs, 28)
    if pf_val is not None:
        inv.power_factor = pf_val / 100.0 if abs(pf_val) > 1.5 else pf_val
    inv.energy_total_wh = _f32(regs, 30)
    inv.dc_power_w = _f32(regs, 36)
    inv.cabinet_temp_c = _f32(regs, 38)
    inv.heatsink_temp_c = _f32(regs, 40)

    st = _u16(regs, 46)
    if st is not None:
        inv.status_code = st
        inv.status_text = SUNSPEC_INVERTER_STATES.get(st, f"State {st}")

    phases: list[PhaseMetrics] = []
    for idx, (a_off, v_off) in enumerate(((2, 14), (4, 16), (6, 18)), start=1):
        u_p = _f32(regs, v_off)
        i_p = _f32(regs, a_off)
        if u_p is not None or i_p is not None:
            phases.append(PhaseMetrics(phase=f"L{idx}", voltage_v=u_p, current_a=i_p))
    if phases:
        inv.phases = phases
        valid_u = [p.voltage_v for p in phases if p.voltage_v is not None]
        if valid_u:
            inv.ac_voltage_v = round(sum(valid_u) / len(valid_u), 1)


def _decode_mppt_model(
    regs: list[int],
) -> tuple[list[MpptString], dict[str, float | None]]:
    """Decode SunSpec Model 160 -> (pv_strings, battery_dc_telemetry)."""
    if len(regs) < 8:
        return [], {}

    dca_sf = _i16(regs, 0)
    dcv_sf = _i16(regs, 1)
    dcw_sf = _i16(regs, 2)
    dcwh_sf = _i16(regs, 3)
    count = _u16(regs, 6) or 0

    strings: list[MpptString] = []
    batt_dc: dict[str, float | None] = {
        "charge_w": None,
        "discharge_w": None,
        "charge_wh": None,
        "discharge_wh": None,
        "voltage_v": None,
        "current_a": None,
    }

    for k in range(count):
        base = 8 + k * 20
        if base + 18 > len(regs):
            break
        mod_id = _u16(regs, base) or (k + 1)
        id_str = _string(regs, base + 1, 8) or ""
        dca = _scale(_u16(regs, base + 9), dca_sf)
        dcv = _scale(_u16(regs, base + 10), dcv_sf)
        dcw = _scale(_u16(regs, base + 11), dcw_sf)
        dcwh = _scale(_u32(regs, base + 12), dcwh_sf)

        label_lower = id_str.lower()
        is_discharge = "discharge" in label_lower or "entlad" in label_lower
        is_charge = ("charge" in label_lower or "lad" in label_lower) and not is_discharge
        if not is_charge and not is_discharge and count == 4 and k >= 2 and "string" not in label_lower:
            is_charge = k == 2
            is_discharge = k == 3

        if is_charge:
            batt_dc["charge_w"] = dcw
            batt_dc["charge_wh"] = dcwh
            if dcv is not None and dcv > 0:
                batt_dc["voltage_v"] = dcv
            if dca is not None:
                if dca > 0:
                    batt_dc["current_a"] = -dca
                elif batt_dc["current_a"] is None:
                    batt_dc["current_a"] = 0.0
        elif is_discharge:
            batt_dc["discharge_w"] = dcw
            batt_dc["discharge_wh"] = dcwh
            if dcv is not None and dcv > 0 and batt_dc["voltage_v"] is None:
                batt_dc["voltage_v"] = dcv
            if dca is not None:
                if dca > 0:
                    batt_dc["current_a"] = dca
                elif batt_dc["current_a"] is None:
                    batt_dc["current_a"] = 0.0
        else:
            name = id_str or f"PV String {len(strings) + 1}"
            if dcw is None and dcv is not None and dca is not None:
                dcw = round(dcv * dca, 1)
            strings.append(
                MpptString(
                    index=mod_id,
                    name=name,
                    voltage_v=dcv,
                    current_a=dca,
                    power_w=dcw,
                    energy_total_wh=dcwh,
                )
            )

    return strings, batt_dc


def _decode_extended_status_model(regs: list[int], inv: InverterInfo) -> None:
    """Decode SunSpec Model 122 (Extended Measurements & Status)."""
    inv.pv_conn = _u16(regs, 0)
    inv.storage_conn = _u16(regs, 1)
    inv.grid_conn = _u16(regs, 2)

    # Prefer exact 64-bit ActWh over Model 113 float32 WH when populated
    act_wh = _u64(regs, 3)
    if act_wh is not None and act_wh > 0:
        inv.energy_total_wh = float(act_wh)

    ris_sf = _i16(regs, 43)
    inv.insulation_resistance_ohms = _scale(_u16(regs, 42), ris_sf)


def _decode_controls_model(regs: list[int], inv: InverterInfo) -> None:
    """Decode SunSpec Model 123 (Immediate Controls)."""
    lim_sf = _i16(regs, 21)
    inv.power_limit_pct = _scale(_u16(regs, 3), lim_sf)
    lim_ena = _u16(regs, 7)
    inv.power_limit_enabled = (lim_ena == 1) if lim_ena is not None else None


def _decode_storage_model(regs: list[int]) -> BatteryInfo:
    """Decode SunSpec Model 124 (Basic Storage Control)."""
    wchamax_sf = _i16(regs, 16)
    minrsv_sf = _i16(regs, 19)
    chastate_sf = _i16(regs, 20)
    inbatv_sf = _i16(regs, 22)
    rate_sf = _i16(regs, 23)

    ctl_mod = _u16(regs, 3)
    cha_st = _u16(regs, 9)
    cha_gri = _u16(regs, 15)

    return BatteryInfo(
        soc_pct=_scale(_u16(regs, 6), chastate_sf),
        voltage_dc_v=_scale(_u16(regs, 8), inbatv_sf),
        state=SUNSPEC_BATTERY_STATES.get(cha_st) if cha_st is not None else None,
        min_reserve_pct=_scale(_u16(regs, 5), minrsv_sf),
        max_charge_power_w=_scale(_u16(regs, 0), wchamax_sf),
        control_mode=STOR_CTL_MODES.get(ctl_mod & 0x03) if ctl_mod is not None else None,
        discharge_rate_limit_pct=_scale(_i16(regs, 10), rate_sf),
        charge_rate_limit_pct=_scale(_i16(regs, 11), rate_sf),
        grid_charging_allowed=(cha_gri == 1) if cha_gri is not None else None,
    )


def _decode_meter_int(regs: list[int], meter: MeterInfo) -> None:
    """Decode SunSpec Model 201/203 (Int+SF Smart Meter)."""
    a_sf = _i16(regs, 4)
    v_sf = _i16(regs, 13)
    hz_sf = _i16(regs, 15)
    w_sf = _i16(regs, 20)
    va_sf = _i16(regs, 25)
    var_sf = _i16(regs, 30)
    pf_sf = _i16(regs, 35)
    wh_sf = _i16(regs, 52)

    meter.frequency_hz = _scale(_i16(regs, 14), hz_sf)
    meter.power_real_w = _scale(_i16(regs, 16), w_sf)
    meter.power_apparent_va = _scale(_i16(regs, 21), va_sf)
    meter.power_reactive_var = _scale(_i16(regs, 26), var_sf)
    pf_val = _scale(_i16(regs, 31), pf_sf)
    if pf_val is not None:
        meter.power_factor = pf_val / 100.0 if abs(pf_val) > 1.5 else pf_val
    meter.energy_export_total_wh = _scale(_u32(regs, 36), wh_sf)
    meter.energy_import_total_wh = _scale(_u32(regs, 44), wh_sf)

    phases: list[PhaseMetrics] = []
    for idx, (a_off, v_off, w_off) in enumerate(((1, 6, 17), (2, 7, 18), (3, 8, 19)), start=1):
        u_p = _scale(_i16(regs, v_off), v_sf)
        i_p = _scale(_i16(regs, a_off), a_sf)
        w_p = _scale(_i16(regs, w_off), w_sf)
        if u_p is not None or i_p is not None or w_p is not None:
            phases.append(PhaseMetrics(phase=f"L{idx}", voltage_v=u_p, current_a=i_p, power_w=w_p))
    if phases:
        meter.phases = phases


def _decode_meter_float(regs: list[int], meter: MeterInfo) -> None:
    """Decode SunSpec Model 211/213 (Float32 Smart Meter)."""
    meter.frequency_hz = _f32(regs, 24)
    meter.power_real_w = _f32(regs, 26)
    meter.power_apparent_va = _f32(regs, 34)
    meter.power_reactive_var = _f32(regs, 42)
    pf_val = _f32(regs, 50)
    if pf_val is not None:
        meter.power_factor = pf_val / 100.0 if abs(pf_val) > 1.5 else pf_val
    meter.energy_export_total_wh = _f32(regs, 58)
    meter.energy_import_total_wh = _f32(regs, 66)

    phases: list[PhaseMetrics] = []
    for idx, (a_off, v_off, w_off) in enumerate(((2, 10, 28), (4, 12, 30), (6, 14, 32)), start=1):
        u_p = _f32(regs, v_off)
        i_p = _f32(regs, a_off)
        w_p = _f32(regs, w_off)
        if u_p is not None or i_p is not None or w_p is not None:
            phases.append(PhaseMetrics(phase=f"L{idx}", voltage_v=u_p, current_a=i_p, power_w=w_p))
    if phases:
        meter.phases = phases


def parse_sunspec_models(
    *,
    host: str,
    inv_models: dict[int, list[int]],
    inv_common: dict[str, str | None] | None = None,
    meter_models: dict[int, list[int]] | None = None,
    meter_common: dict[str, str | None] | None = None,
    warnings: list[str] | None = None,
) -> SystemSnapshot:
    """Convert raw SunSpec model registers into a unified SystemSnapshot."""
    snapshot = SystemSnapshot(
        host=host,
        timestamp=datetime.now(timezone.utc).astimezone(),
        sources=["modbus"],
        warnings=list(warnings or []),
    )

    inv = snapshot.inverter
    pf = snapshot.power_flow

    # Common model (Model 1 or cached metadata)
    if 1 in inv_models:
        mn, md, vr, sn = _decode_common_model(inv_models[1])
        inv.manufacturer = mn or inv.manufacturer
        inv.model = md
        inv.firmware = vr
        inv.serial = sn
    elif inv_common:
        inv.manufacturer = inv_common.get("manufacturer") or inv.manufacturer
        inv.model = inv_common.get("model")
        inv.firmware = inv_common.get("firmware")
        inv.serial = inv_common.get("serial")

    # Inverter measurement model (Float 111/112/113 or Int+SF 101/102/103)
    for float_id in (113, 112, 111):
        if float_id in inv_models:
            _decode_inverter_float(inv_models[float_id], inv)
            break
    else:
        for int_id in (103, 102, 101):
            if int_id in inv_models:
                _decode_inverter_int(inv_models[int_id], inv)
                break

    # Extended status (Model 122: 64-bit ActWh, insulation resistance Ris, connection bitfields)
    if 122 in inv_models:
        _decode_extended_status_model(inv_models[122], inv)

    # Immediate controls (Model 123: active power curtailment WMaxLimPct / WMaxLim_Ena)
    if 123 in inv_models:
        _decode_controls_model(inv_models[123], inv)

    # Multiple MPPT extension (Model 160)
    batt_dc: dict[str, float | None] = {}
    if 160 in inv_models:
        strings, batt_dc = _decode_mppt_model(inv_models[160])
        if strings:
            inv.strings = strings
            p_list = [s.power_w for s in strings if s.power_w is not None]
            if p_list:
                pf.pv_w = round(sum(p_list), 1)
                inv.dc_power_w = pf.pv_w

    if pf.pv_w is None and inv.dc_power_w is not None:
        pf.pv_w = max(0.0, inv.dc_power_w)

    # Storage control model (Model 124) + battery DC channels from Model 160
    battery: BatteryInfo | None = None
    if 124 in inv_models:
        battery = _decode_storage_model(inv_models[124])

    charge_w = batt_dc.get("charge_w")
    discharge_w = batt_dc.get("discharge_w")
    if charge_w is not None or discharge_w is not None:
        if battery is None:
            battery = BatteryInfo()
        net_batt_w = (discharge_w or 0.0) - (charge_w or 0.0)
        battery.power_w = round(net_batt_w, 1)
        pf.battery_w = battery.power_w
        if battery.voltage_dc_v is None and batt_dc.get("voltage_v") is not None:
            battery.voltage_dc_v = batt_dc["voltage_v"]
        if batt_dc.get("current_a") is not None:
            battery.current_dc_a = batt_dc["current_a"]
        battery.energy_charged_total_wh = batt_dc.get("charge_wh")
        battery.energy_discharged_total_wh = batt_dc.get("discharge_wh")

    snapshot.battery = battery

    # Smart Meter (Unit ID 200: Model 1/cached + 213/203)
    if meter_models:
        meter = MeterInfo(location="grid")
        if 1 in meter_models:
            mn, md, _vr, sn = _decode_common_model(meter_models[1])
            meter.manufacturer = mn
            meter.model = md
            meter.serial = sn
        elif meter_common:
            meter.manufacturer = meter_common.get("manufacturer")
            meter.model = meter_common.get("model")
            meter.serial = meter_common.get("serial")
        for float_id in (213, 211):
            if float_id in meter_models:
                _decode_meter_float(meter_models[float_id], meter)
                break
        else:
            for int_id in (203, 201):
                if int_id in meter_models:
                    _decode_meter_int(meter_models[int_id], meter)
                    break
        snapshot.meter = meter
        pf.grid_w = meter.power_real_w

    # Derive household consumption & autonomy/self-consumption ratios from AC bus balance:
    # House Load = Inverter AC Output + Grid Import (where Grid Export is negative)
    if inv.ac_power_w is not None and pf.grid_w is not None:
        pf.load_w = round(max(0.0, inv.ac_power_w + pf.grid_w), 1)
        if pf.load_w > 1.0:
            self_supplied = max(0.0, pf.load_w - pf.grid_import_w)
            pf.autonomy_pct = round(min(100.0, (self_supplied / pf.load_w) * 100.0), 1)
        else:
            pf.autonomy_pct = 100.0

    if pf.pv_w is not None and pf.pv_w > 1.0 and pf.grid_w is not None:
        consumed_pv = max(0.0, pf.pv_w - pf.grid_export_w)
        pf.self_consumption_pct = round(min(100.0, (consumed_pv / pf.pv_w) * 100.0), 1)

    return snapshot
