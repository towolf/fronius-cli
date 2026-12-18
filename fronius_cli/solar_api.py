"""Fronius Solar API v1 HTTP client with HTTP/1.1 keep-alive, caching, and compact mode."""

from __future__ import annotations

import html
import http.client
import json
import queue
import socket
import ssl
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

from fronius_cli.cache import DEFAULT_INFO_TTL_SECONDS, DiskCache
from fronius_cli.models import (
    BATTERY_CELL_STATUS_CODES,
    FRONIUS_DEVICE_TYPES,
    INVERTER_STATUS_CODES,
    BatteryInfo,
    DeviceStatus,
    InverterInfo,
    MeterInfo,
    MpptString,
    PhaseMetrics,
    PowerFlow,
    ServiceEvent,
    SystemSnapshot,
)

MAX_KEEPALIVE_CONNS = 3
GEN24_SENTINEL_EVENT_ID = 0xFFFFFFFF  # internal firmware marker (e.g. BYD3 viewer=3)


class SolarApiError(Exception):
    """Raised when the Fronius Solar API v1 cannot be reached or returns an error."""


def normalize_base_url(host: str, default_scheme: str = "http") -> tuple[str, str]:
    """Return (clean_host_display, base_url) for a user-supplied host or URL."""
    raw = host.strip().rstrip("/")
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        scheme = parsed.scheme or default_scheme
        netloc = parsed.netloc
        base = f"{scheme}://{netloc}"
        return netloc, base
    return raw, f"{default_scheme}://{raw}"


def _as_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return 0.0 if abs(f) < 1e-9 else f


def _as_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def _extract_measurement(data: dict[str, Any], key: str, target_unit: str | None = None) -> float | None:
    """Extract numeric value from Solar API `{Value, Unit}` entry or bare number."""
    entry = data.get(key)
    if entry is None:
        return None
    if isinstance(entry, dict):
        val = _as_float(entry.get("Value"))
        unit = str(entry.get("Unit", "")).strip()
    else:
        val = _as_float(entry)
        unit = ""

    if val is None:
        return None

    if target_unit == "Wh":
        if unit == "kWh":
            val *= 1000.0
        elif unit == "MWh":
            val *= 1_000_000.0
    elif target_unit == "W":
        if unit == "kW":
            val *= 1000.0
    elif target_unit == "VA":
        if unit == "kVA":
            val *= 1000.0

    return 0.0 if abs(val) < 1e-9 else val


def _parse_timestamp(raw: Any) -> datetime:
    if isinstance(raw, str) and raw.strip():
        try:
            return datetime.fromisoformat(raw.strip())
        except ValueError:
            pass
    return datetime.now(timezone.utc).astimezone()


class SolarApiClient:
    """Read-only HTTP/1.1 keep-alive client for Fronius Solar API v1."""

    def __init__(
        self,
        host: str,
        *,
        device_id: int = 1,
        timeout: float = 4.0,
        scheme: str = "http",
        verify_ssl: bool = False,
        cache: DiskCache | None = None,
        keep_alive: bool = False,
        max_connections: int = MAX_KEEPALIVE_CONNS,
    ) -> None:
        self.display_host, self.base_url = normalize_base_url(host, default_scheme=scheme)
        parsed = urllib.parse.urlparse(self.base_url)
        self._scheme = parsed.scheme
        self._hostname = parsed.hostname or self.display_host
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self.device_id = device_id
        self.timeout = timeout
        self.cache = cache if cache is not None else DiskCache(enabled=True)
        self.keep_alive = keep_alive
        self._max_conns = max(1, max_connections)
        self._pool: queue.LifoQueue[http.client.HTTPConnection] = queue.LifoQueue(
            maxsize=self._max_conns
        )

        self._ssl_ctx: ssl.SSLContext | None = None
        if self._scheme == "https" and not verify_ssl:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self._ssl_ctx = ctx

    def __enter__(self) -> SolarApiClient:
        self.keep_alive = True
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        while True:
            try:
                conn = self._pool.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except OSError:
                pass

    def _new_connection(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._hostname,
                self._port,
                timeout=self.timeout,
                context=self._ssl_ctx,
            )
        return http.client.HTTPConnection(self._hostname, self._port, timeout=self.timeout)

    def _acquire_connection(self) -> tuple[http.client.HTTPConnection, bool]:
        try:
            conn = self._pool.get_nowait()
            return conn, True
        except queue.Empty:
            return self._new_connection(), False

    def _release_connection(self, conn: http.client.HTTPConnection, reusable: bool) -> None:
        if reusable:
            try:
                self._pool.put_nowait(conn)
                return
            except queue.Full:
                pass
        try:
            conn.close()
        except OSError:
            pass

    def _single_request(
        self, conn: http.client.HTTPConnection, path: str, headers: dict[str, str]
    ) -> tuple[int, str, bytes, bool]:
        conn.request("GET", path, headers=headers)
        if conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, resp.reason, body, (not resp.will_close)

    def _http_get_bytes(self, path: str) -> tuple[int, str, bytes]:
        headers = {
            "Accept": "application/json",
            "User-Agent": "fronius-cli/0.1",
            "Connection": "keep-alive",
        }
        conn, reused = self._acquire_connection()
        try:
            status, reason, body, reusable = self._single_request(conn, path, headers)
        except (
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            http.client.CannotSendRequest,
            ConnectionResetError,
            BrokenPipeError,
        ):
            self._release_connection(conn, False)
            if not reused:
                raise
            # Reused keep-alive socket went stale; reconnect once transparently
            fresh = self._new_connection()
            try:
                status, reason, body, reusable = self._single_request(fresh, path, headers)
            except Exception:
                self._release_connection(fresh, False)
                raise
            self._release_connection(fresh, reusable)
            return status, reason, body
        except Exception:
            self._release_connection(conn, False)
            raise

        self._release_connection(conn, reusable)
        return status, reason, body

    def _get_json_value(self, path: str) -> tuple[Any, float]:
        t0 = time.perf_counter()
        try:
            status, reason, raw = self._http_get_bytes(path)
        except TimeoutError as exc:
            raise SolarApiError(
                f"Timed out after {self.timeout:.1f}s contacting {self.base_url}"
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise SolarApiError(f"Connection failed to {self.base_url}: {exc}") from exc

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if status >= 400:
            raise SolarApiError(f"HTTP {status} from {path}: {reason}")

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SolarApiError(f"Invalid response from {path}: {exc}") from exc

        return payload, elapsed_ms

    def _get_json(self, path: str) -> tuple[dict[str, Any], float]:
        payload, elapsed_ms = self._get_json_value(path)
        if not isinstance(payload, dict):
            raise SolarApiError(f"Unexpected JSON root from {path}")

        head = payload.get("Head", {})
        api_status = head.get("Status", {}) if isinstance(head, dict) else {}
        code = api_status.get("Code", 0)
        if code != 0:
            err_reason = api_status.get("Reason") or api_status.get("UserMessage") or f"API code {code}"
            raise SolarApiError(f"Solar API error on {path} (code {code}): {err_reason}")

        return payload, elapsed_ms

    def _get_json_list(self, path: str) -> tuple[list[Any], float]:
        payload, elapsed_ms = self._get_json_value(path)
        if not isinstance(payload, list):
            raise SolarApiError(f"Unexpected JSON root from {path}")
        return payload, elapsed_ms

    def _info_cache_key(self) -> str:
        return f"solar_info:{self.base_url}:d{self.device_id}"

    def fetch_snapshot(
        self, *, compact: bool = False, include_events: bool | None = None
    ) -> SystemSnapshot:
        """Query Solar API v1 endpoints over keep-alive connections and return a snapshot.

        When `compact=True`, only fetches PowerFlow + Storage (plus cached InverterInfo)
        to minimize round-trips on the GEN24's embedded web server.
        When `include_events` is True (defaults to `not compact`), also fetches GEN24's
        `/api/status/activeEvents`, `/api/status/events`, and `/api/status/devices`
        endpoints and degrades quietly if unsupported.
        """
        t_start = time.perf_counter()
        dev = self.device_id
        timings: dict[str, float] = {}
        want_events = (not compact) if include_events is None else include_events

        cached_info = self.cache.get(self._info_cache_key(), ttl=DEFAULT_INFO_TTL_SECONDS)

        endpoints: dict[str, str] = {
            "power_flow": "/solar_api/v1/GetPowerFlowRealtimeData.fcgi",
            "storage": "/solar_api/v1/GetStorageRealtimeData.cgi?Scope=System",
        }
        if not compact:
            endpoints["common"] = (
                f"/solar_api/v1/GetInverterRealtimeData.cgi"
                f"?Scope=Device&DeviceId={dev}&DataCollection=CommonInverterData"
            )
            endpoints["three_phase"] = (
                f"/solar_api/v1/GetInverterRealtimeData.cgi"
                f"?Scope=Device&DeviceId={dev}&DataCollection=3PInverterData"
            )
            endpoints["meter"] = "/solar_api/v1/GetMeterRealtimeData.cgi?Scope=System"

        if cached_info is None:
            endpoints["inverter_info"] = "/solar_api/v1/GetInverterInfo.cgi"
        else:
            timings["solar.inverter_info_cached"] = 0.0

        results: dict[str, dict[str, Any] | None] = {
            "power_flow": None,
            "common": None,
            "three_phase": None,
            "storage": None,
            "meter": None,
            "inverter_info": cached_info,
        }
        events_payload: list[Any] | None = None
        active_events_payload: list[Any] | None = None
        devices_payload: list[Any] | None = None
        errors: dict[str, str] = {}

        try:
            total_tasks = len(endpoints) + (3 if want_events else 0)
            workers = min(self._max_conns, total_tasks)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {key: pool.submit(self._get_json, path) for key, path in endpoints.items()}
                active_events_fut = (
                    pool.submit(self._get_json_list, "/api/status/activeEvents")
                    if want_events
                    else None
                )
                events_fut = (
                    pool.submit(self._get_json_list, "/api/status/events")
                    if want_events
                    else None
                )
                devices_fut = (
                    pool.submit(self._get_json_list, "/api/status/devices")
                    if want_events
                    else None
                )
                for key, fut in futures.items():
                    try:
                        payload, ms = fut.result()
                        results[key] = payload
                        timings[f"solar.{key}"] = round(ms, 1)
                    except SolarApiError as exc:
                        results[key] = None
                        errors[key] = str(exc)
                if active_events_fut is not None:
                    try:
                        active_events_payload, ms = active_events_fut.result()
                        timings["solar.active_events"] = round(ms, 1)
                    except SolarApiError:
                        active_events_payload = None
                if events_fut is not None:
                    try:
                        events_payload, ms = events_fut.result()
                        timings["solar.events"] = round(ms, 1)
                    except SolarApiError:
                        events_payload = None
                if devices_fut is not None:
                    try:
                        devices_payload, ms = devices_fut.result()
                        timings["solar.devices"] = round(ms, 1)
                    except SolarApiError:
                        devices_payload = None
        finally:
            if not self.keep_alive:
                self.close()

        if cached_info is None and results["inverter_info"] is not None:
            self.cache.set(self._info_cache_key(), results["inverter_info"])

        # Require at least power_flow or common inverter data to consider Solar API usable
        if results["power_flow"] is None and results["common"] is None:
            primary_err = errors.get("power_flow") or errors.get("common") or "No Solar API response"
            raise SolarApiError(primary_err)

        warnings: list[str] = []
        if results["power_flow"] is None and "power_flow" in errors:
            warnings.append(f"PowerFlow unavailable: {errors['power_flow']}")

        timings["solar.total"] = round((time.perf_counter() - t_start) * 1000.0, 1)

        snap = parse_solar_api_payloads(
            host=self.display_host,
            device_id=dev,
            power_flow_payload=results["power_flow"],
            common_payload=results["common"],
            three_phase_payload=results["three_phase"],
            storage_payload=results["storage"],
            meter_payload=results["meter"],
            inverter_info_payload=results["inverter_info"],
            events_payload=events_payload,
            active_events_payload=active_events_payload,
            devices_payload=devices_payload,
            inverter_info_from_cache=(cached_info is not None),
            warnings=warnings,
        )
        snap.timings_ms = timings
        return snap


def _parse_gen24_event_entries(
    raw_events: list[Any], *, force_active: bool | None = None
) -> list[tuple[int, int, ServiceEvent]]:
    """Filter and parse GEN24 event objects into `(sev_rank, ts_epoch, ServiceEvent)` tuples."""
    parsed: list[tuple[int, int, ServiceEvent]] = []
    seen_uuids: set[str] = set()

    for item in raw_events:
        if not isinstance(item, dict):
            continue
        event_id = _as_int(item.get("eventID"))
        if event_id is None or event_id == GEN24_SENTINEL_EVENT_ID:
            continue

        # Skip internal-only Fronius support/debug events (viewer >= 3, e.g.
        # GatewayNotReachable, AllInetIfaceDown, ConfigChanged) hidden from
        # Customer (viewer=1) and Technician (viewer=2) UI views.
        viewer = _as_int(item.get("viewer"))
        if viewer is not None and viewer > 2:
            continue

        label = str(item.get("label") or "").strip()
        if viewer is not None and viewer > 1 and not label:
            continue

        uuid = str(item.get("uuid") or "").strip() or None
        if uuid is not None:
            if uuid in seen_uuids:
                continue
            seen_uuids.add(uuid)

        au_raw = _as_int(item.get("activeUntil"))
        active_until = (
            datetime.fromtimestamp(au_raw, tz=timezone.utc).astimezone()
            if au_raw is not None and au_raw > 0
            else None
        )
        is_active = force_active if force_active is not None else (au_raw is None or au_raw <= 0)

        prefix = str(item.get("prefix") or "").strip() or None
        code = f"{prefix}-{event_id}" if prefix else str(event_id)
        severity = _as_int(item.get("severity"))
        source_id = _as_int(item.get("sourceID"))
        ts_raw = _as_int(item.get("timestamp"))
        ts = (
            datetime.fromtimestamp(ts_raw, tz=timezone.utc).astimezone()
            if ts_raw is not None and ts_raw > 0
            else None
        )
        ev = ServiceEvent(
            code=code,
            event_id=event_id,
            prefix=prefix,
            label=label or None,
            severity=severity,
            source_id=source_id,
            timestamp=ts,
            uuid=uuid,
            active=is_active,
            active_until=active_until,
            viewer=viewer,
        )
        sev_rank = severity if severity is not None else 99
        parsed.append((sev_rank, ts_raw or 0, ev))

    return parsed


def parse_gen24_events(raw_events: list[Any]) -> list[ServiceEvent]:
    """Parse active service events from a single GEN24 events list."""
    active = [entry for entry in _parse_gen24_event_entries(raw_events) if entry[2].active]
    active.sort(key=lambda entry: (entry[0], -entry[1], entry[2].code))
    return [entry[2] for entry in active]


def parse_gen24_event_lists(
    events_payload: list[Any] | None,
    active_events_payload: list[Any] | None = None,
) -> tuple[list[ServiceEvent], list[ServiceEvent]]:
    """Split GEN24 events into `(active_events, history_events)`.

    When `/api/status/activeEvents` is available, it is authoritative for active
    state (avoiding orphaned `activeUntil == null` history entries after power
    cycles/reboots). Otherwise, active state is inferred from `/api/status/events`.
    """
    if active_events_payload is not None:
        active_entries = _parse_gen24_event_entries(active_events_payload, force_active=True)
        active_entries.sort(key=lambda entry: (entry[0], -entry[1], entry[2].code))
        active_events = [entry[2] for entry in active_entries]

        active_uuids = {ev.uuid for ev in active_events if ev.uuid}
        active_fallback = {(entry[2].code, entry[2].source_id, entry[1]) for entry in active_entries}

        history_entries: list[tuple[int, int, ServiceEvent]] = []
        if events_payload is not None:
            for entry in _parse_gen24_event_entries(events_payload, force_active=False):
                ev = entry[2]
                if ev.uuid and ev.uuid in active_uuids:
                    continue
                if not ev.uuid and (ev.code, ev.source_id, entry[1]) in active_fallback:
                    continue
                history_entries.append(entry)
        history_entries.sort(key=lambda entry: (-entry[1], entry[0], entry[2].code))
        return active_events, [entry[2] for entry in history_entries]

    if events_payload is not None:
        all_entries = _parse_gen24_event_entries(events_payload, force_active=None)
        active_entries = [entry for entry in all_entries if entry[2].active]
        history_entries = [entry for entry in all_entries if not entry[2].active]
        active_entries.sort(key=lambda entry: (entry[0], -entry[1], entry[2].code))
        history_entries.sort(key=lambda entry: (-entry[1], entry[0], entry[2].code))
        return [entry[2] for entry in active_entries], [entry[2] for entry in history_entries]

    return [], []


def parse_gen24_devices(raw_devices: list[Any]) -> list[DeviceStatus]:
    """Parse subsystem statuses from GEN24 `/api/status/devices`."""
    order = {"inverter": 0, "powermeter": 1, "battery": 2}
    devices: list[DeviceStatus] = []
    for item in raw_devices:
        if not isinstance(item, dict):
            continue
        dev_type = str(item.get("type") or "").strip().lower()
        if not dev_type:
            continue
        status = _as_int(item.get("status"))
        msg = str(item.get("statusMessage") or "").strip() or None
        dev_id = str(item.get("id") or "").strip() or None
        devices.append(
            DeviceStatus(
                device_type=dev_type,
                status=status,
                status_message=msg,
                device_id=dev_id,
            )
        )
    devices.sort(key=lambda d: (order.get(d.device_type, 99), d.device_type, d.device_id or ""))
    return devices


def parse_solar_api_payloads(
    *,
    host: str,
    device_id: int = 1,
    power_flow_payload: dict[str, Any] | None = None,
    common_payload: dict[str, Any] | None = None,
    three_phase_payload: dict[str, Any] | None = None,
    storage_payload: dict[str, Any] | None = None,
    meter_payload: dict[str, Any] | None = None,
    inverter_info_payload: dict[str, Any] | None = None,
    events_payload: list[Any] | None = None,
    active_events_payload: list[Any] | None = None,
    devices_payload: list[Any] | None = None,
    inverter_info_from_cache: bool = False,
    warnings: list[str] | None = None,
) -> SystemSnapshot:
    """Parse raw Solar API v1 JSON payloads into a unified SystemSnapshot."""
    ts_raw = None
    for payload in (power_flow_payload, common_payload, storage_payload, meter_payload):
        if isinstance(payload, dict):
            head = payload.get("Head")
            if isinstance(head, dict) and head.get("Timestamp"):
                ts_raw = head["Timestamp"]
                break

    snapshot = SystemSnapshot(
        host=host,
        timestamp=_parse_timestamp(ts_raw),
        sources=["solar_api"],
        warnings=list(warnings or []),
    )

    inv = snapshot.inverter
    pf = snapshot.power_flow
    dev_key = str(device_id)

    # 1. PowerFlowRealtimeData
    pf_inv_entry: dict[str, Any] = {}
    if isinstance(power_flow_payload, dict):
        data = (power_flow_payload.get("Body") or {}).get("Data") or {}
        site = data.get("Site") or {}
        inverters = data.get("Inverters") or {}
        if dev_key in inverters and isinstance(inverters[dev_key], dict):
            pf_inv_entry = inverters[dev_key]
        elif inverters:
            first = next(iter(inverters.values()))
            if isinstance(first, dict):
                pf_inv_entry = first

        p_pv = _as_float(site.get("P_PV"))
        pf.pv_w = 0.0 if (p_pv is None and site) else p_pv
        pf.grid_w = _as_float(site.get("P_Grid"))
        raw_load = _as_float(site.get("P_Load"))
        if raw_load is not None:
            pf.load_w = max(0.0, -raw_load) if raw_load <= 0 else 0.0
        pf.battery_w = _as_float(site.get("P_Akku"))
        pf.autonomy_pct = _as_float(site.get("rel_Autonomy"))
        pf.self_consumption_pct = _as_float(site.get("rel_SelfConsumption"))
        pf.mode = str(site["Mode"]) if site.get("Mode") is not None else None
        if isinstance(site.get("BackupMode"), bool):
            pf.backup_mode = site["BackupMode"]

        inv.energy_day_wh = _as_float(site.get("E_Day"))
        inv.energy_year_wh = _as_float(site.get("E_Year"))
        inv.energy_total_wh = _as_float(site.get("E_Total"))

        if pf_inv_entry:
            inv.ac_power_w = _as_float(pf_inv_entry.get("P"))
            inv.device_type = _as_int(pf_inv_entry.get("DT"))
            if inv.energy_day_wh is None:
                inv.energy_day_wh = _as_float(pf_inv_entry.get("E_Day"))
            if inv.energy_year_wh is None:
                inv.energy_year_wh = _as_float(pf_inv_entry.get("E_Year"))
            if inv.energy_total_wh is None:
                inv.energy_total_wh = _as_float(pf_inv_entry.get("E_Total"))

    # 2. GetInverterInfo (custom name, rated PV power, serial/unique ID, DT)
    if isinstance(inverter_info_payload, dict):
        info_map = (inverter_info_payload.get("Body") or {}).get("Data") or {}
        entry = info_map.get(dev_key)
        if entry is None and info_map:
            entry = next(iter(info_map.values()))
        if isinstance(entry, dict):
            custom_name = entry.get("CustomName")
            if isinstance(custom_name, str) and custom_name.strip():
                inv.name = html.unescape(custom_name.strip())
            if entry.get("UniqueID") is not None:
                inv.serial = str(entry["UniqueID"])
            if inv.device_type is None:
                inv.device_type = _as_int(entry.get("DT"))
            inv.rated_power_w = _as_float(entry.get("PVPower"))
            if not inverter_info_from_cache:
                if inv.status_code is None:
                    inv.status_code = _as_int(entry.get("StatusCode"))
                if inv.error_code is None:
                    inv.error_code = _as_int(entry.get("ErrorCode"))

    if inv.model is None and inv.device_type in FRONIUS_DEVICE_TYPES:
        inv.model = FRONIUS_DEVICE_TYPES[inv.device_type]

    # 3. GetInverterRealtimeData (CommonInverterData)
    if isinstance(common_payload, dict):
        cdata = (common_payload.get("Body") or {}).get("Data") or {}
        pac = _extract_measurement(cdata, "PAC", "W")
        if pac is not None:
            inv.ac_power_w = pac
        inv.apparent_power_va = _extract_measurement(cdata, "SAC", "VA")
        inv.frequency_hz = _extract_measurement(cdata, "FAC")
        inv.ac_current_a = _extract_measurement(cdata, "IAC")
        inv.ac_voltage_v = _extract_measurement(cdata, "UAC")

        day_wh = _extract_measurement(cdata, "DAY_ENERGY", "Wh")
        year_wh = _extract_measurement(cdata, "YEAR_ENERGY", "Wh")
        total_wh = _extract_measurement(cdata, "TOTAL_ENERGY", "Wh")
        if day_wh is not None:
            inv.energy_day_wh = day_wh
        if year_wh is not None:
            inv.energy_year_wh = year_wh
        if total_wh is not None:
            inv.energy_total_wh = total_wh

        dev_status = cdata.get("DeviceStatus")
        if isinstance(dev_status, dict):
            sc = _as_int(dev_status.get("StatusCode"))
            if sc is not None:
                inv.status_code = sc
            ec = _as_int(dev_status.get("ErrorCode"))
            if ec is not None:
                inv.error_code = ec

        strings: list[MpptString] = []
        string_keys = [
            (1, "UDC", "IDC"),
            (2, "UDC_2", "IDC_2"),
            (3, "UDC_3", "IDC_3"),
            (4, "UDC_4", "IDC_4"),
        ]
        for idx, u_key, i_key in string_keys:
            if u_key in cdata or i_key in cdata:
                u_val = _extract_measurement(cdata, u_key)
                i_val = _extract_measurement(cdata, i_key)
                p_val = (
                    round(u_val * i_val, 1)
                    if (u_val is not None and i_val is not None)
                    else None
                )
                strings.append(
                    MpptString(
                        index=idx,
                        name=f"PV String {idx}",
                        voltage_v=u_val,
                        current_a=i_val,
                        power_w=p_val,
                    )
                )
        if strings:
            inv.strings = strings
            string_powers = [s.power_w for s in strings if s.power_w is not None]
            if string_powers:
                inv.dc_power_w = round(sum(string_powers), 1)
                if pf.pv_w is None:
                    pf.pv_w = inv.dc_power_w

    if inv.status_code is not None and inv.status_text is None:
        inv.status_text = INVERTER_STATUS_CODES.get(inv.status_code, f"Status {inv.status_code}")
    elif inv.status_text is None and (
        (inv.ac_power_w is not None and abs(inv.ac_power_w) > 5.0)
        or (pf.pv_w is not None and pf.pv_w > 5.0)
        or (pf.battery_w is not None and abs(pf.battery_w) > 30.0)
    ):
        inv.status_text = "Running"

    # 4. GetInverterRealtimeData (3PInverterData)
    if isinstance(three_phase_payload, dict):
        tp = (three_phase_payload.get("Body") or {}).get("Data") or {}
        phases: list[PhaseMetrics] = []
        for idx in (1, 2, 3):
            u_l = _extract_measurement(tp, f"UAC_L{idx}")
            i_l = _extract_measurement(tp, f"IAC_L{idx}")
            if u_l is not None or i_l is not None:
                phases.append(
                    PhaseMetrics(
                        phase=f"L{idx}",
                        voltage_v=u_l,
                        current_a=i_l,
                    )
                )
        if phases:
            inv.phases = phases
        t_amb = _extract_measurement(tp, "T_AMBIENT")
        if t_amb is not None:
            inv.ambient_temp_c = t_amb

    # 5. GetStorageRealtimeData (BYD HVS+ / HVM / etc.)
    battery: BatteryInfo | None = None
    if isinstance(storage_payload, dict):
        sdata = (storage_payload.get("Body") or {}).get("Data") or {}
        if isinstance(sdata, dict) and sdata:
            chosen_ctrl: dict[str, Any] | None = None
            for entry in sdata.values():
                if not isinstance(entry, dict):
                    continue
                ctrl = entry.get("Controller")
                if isinstance(ctrl, dict):
                    chosen_ctrl = ctrl
                    if ctrl.get("Enable", 1):
                        break
            if chosen_ctrl is not None:
                details = chosen_ctrl.get("Details") or {}
                cell_code = _as_int(chosen_ctrl.get("Status_BatteryCell"))
                u_dc = _as_float(chosen_ctrl.get("Voltage_DC"))
                i_dc = _as_float(chosen_ctrl.get("Current_DC"))
                batt_power = pf.battery_w
                if batt_power is None and u_dc is not None and i_dc is not None:
                    batt_power = round(u_dc * i_dc, 1)
                battery = BatteryInfo(
                    manufacturer=str(details["Manufacturer"]).strip()
                    if details.get("Manufacturer")
                    else None,
                    model=str(details["Model"]).strip() if details.get("Model") else None,
                    serial=str(details["Serial"]).strip() if details.get("Serial") else None,
                    soc_pct=_as_float(chosen_ctrl.get("StateOfCharge_Relative")),
                    power_w=batt_power,
                    voltage_dc_v=u_dc,
                    current_dc_a=i_dc,
                    temperature_c=_as_float(chosen_ctrl.get("Temperature_Cell")),
                    capacity_max_wh=_as_float(chosen_ctrl.get("Capacity_Maximum")),
                    capacity_designed_wh=_as_float(chosen_ctrl.get("DesignedCapacity")),
                    cell_status_code=cell_code,
                    cell_status_text=BATTERY_CELL_STATUS_CODES.get(cell_code)
                    if cell_code is not None
                    else None,
                )

    pf_soc = _as_float(pf_inv_entry.get("SOC"))
    pf_batt_mode = (
        str(pf_inv_entry["Battery_Mode"]) if pf_inv_entry.get("Battery_Mode") is not None else None
    )
    if battery is not None:
        if battery.soc_pct is None:
            battery.soc_pct = pf_soc
        if battery.mode is None:
            battery.mode = pf_batt_mode
    elif pf_soc is not None or pf.battery_w is not None:
        battery = BatteryInfo(
            soc_pct=pf_soc,
            power_w=pf.battery_w,
            mode=pf_batt_mode,
        )
    snapshot.battery = battery

    # 6. GetMeterRealtimeData (Smart Meter)
    if isinstance(meter_payload, dict):
        mdata = (meter_payload.get("Body") or {}).get("Data") or {}
        if isinstance(mdata, dict) and mdata:
            chosen_meter: dict[str, Any] | None = None
            for entry in mdata.values():
                if not isinstance(entry, dict):
                    continue
                if chosen_meter is None:
                    chosen_meter = entry
                if entry.get("Meter_Location_Current") == 0 and entry.get("Enable", 1):
                    chosen_meter = entry
                    break
            if chosen_meter is not None:
                details = chosen_meter.get("Details") or {}
                loc_code = _as_int(chosen_meter.get("Meter_Location_Current"))
                loc_map = {0: "grid", 1: "load", 3: "external"}
                m_phases: list[PhaseMetrics] = []
                for idx in (1, 2, 3):
                    u_p = _as_float(chosen_meter.get(f"Voltage_AC_Phase_{idx}"))
                    i_p = _as_float(chosen_meter.get(f"Current_AC_Phase_{idx}"))
                    p_p = _as_float(chosen_meter.get(f"PowerReal_P_Phase_{idx}"))
                    if u_p is not None or i_p is not None or p_p is not None:
                        m_phases.append(
                            PhaseMetrics(phase=f"L{idx}", voltage_v=u_p, current_a=i_p, power_w=p_p)
                        )
                imp_wh = _as_float(
                    chosen_meter.get("EnergyReal_WAC_Sum_Consumed")
                    if chosen_meter.get("EnergyReal_WAC_Sum_Consumed") is not None
                    else chosen_meter.get("EnergyReal_WAC_Plus_Absolute")
                )
                exp_wh = _as_float(
                    chosen_meter.get("EnergyReal_WAC_Sum_Produced")
                    if chosen_meter.get("EnergyReal_WAC_Sum_Produced") is not None
                    else chosen_meter.get("EnergyReal_WAC_Minus_Absolute")
                )
                meter = MeterInfo(
                    manufacturer=str(details["Manufacturer"]).strip()
                    if details.get("Manufacturer")
                    else None,
                    model=str(details["Model"]).strip() if details.get("Model") else None,
                    serial=str(details["Serial"]).strip() if details.get("Serial") else None,
                    location=loc_map.get(loc_code) if loc_code is not None else None,
                    power_real_w=_as_float(chosen_meter.get("PowerReal_P_Sum")),
                    power_apparent_va=_as_float(chosen_meter.get("PowerApparent_S_Sum")),
                    power_reactive_var=_as_float(chosen_meter.get("PowerReactive_Q_Sum")),
                    power_factor=_as_float(chosen_meter.get("PowerFactor_Sum")),
                    frequency_hz=_as_float(chosen_meter.get("Frequency_Phase_Average")),
                    energy_import_total_wh=imp_wh,
                    energy_export_total_wh=exp_wh,
                    phases=m_phases,
                )
                snapshot.meter = meter
                if pf.grid_w is None and meter.location == "grid":
                    pf.grid_w = meter.power_real_w

    # 7. GEN24 /api/status/activeEvents + /api/status/events
    if isinstance(events_payload, list) or isinstance(active_events_payload, list):
        snapshot.events_available = True
        snapshot.events, snapshot.event_history = parse_gen24_event_lists(
            events_payload if isinstance(events_payload, list) else None,
            active_events_payload if isinstance(active_events_payload, list) else None,
        )

    # 8. GEN24 /api/status/devices (subsystem health)
    if isinstance(devices_payload, list):
        snapshot.devices = parse_gen24_devices(devices_payload)

    return snapshot
