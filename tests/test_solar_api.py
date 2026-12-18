"""Tests for Fronius Solar API v1 client and payload parsing."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fronius_cli.cache import DiskCache
from fronius_cli.solar_api import (
    SolarApiClient,
    SolarApiError,
    normalize_base_url,
    parse_gen24_devices,
    parse_gen24_event_lists,
    parse_gen24_events,
    parse_solar_api_payloads,
)


def _ok_head(ts: str = "2026-12-04T13:15:00+01:00") -> dict:
    return {
        "RequestArguments": {},
        "Status": {"Code": 0, "Reason": "", "UserMessage": ""},
        "Timestamp": ts,
    }


def _sample_day_payloads() -> dict[str, dict]:
    return {
        "power_flow": {
            "Head": _ok_head(),
            "Body": {
                "Data": {
                    "Inverters": {
                        "1": {
                            "DT": 242,
                            "P": 3600.0,
                            "SOC": 72.5,
                            "Battery_Mode": "normal",
                            "E_Total": 42500.0,
                        }
                    },
                    "Site": {
                        "Mode": "bidirectional",
                        "BackupMode": False,
                        "P_PV": 6200.0,
                        "P_Akku": -2500.0,
                        "P_Grid": -1800.0,
                        "P_Load": -1800.0,
                        "rel_Autonomy": 100.0,
                        "rel_SelfConsumption": 71.0,
                        "E_Day": 18400.0,
                        "E_Year": 42500.0,
                        "E_Total": 42500.0,
                    },
                }
            },
        },
        "common": {
            "Head": _ok_head(),
            "Body": {
                "Data": {
                    "DeviceStatus": {"ErrorCode": 0, "StatusCode": 7},
                    "FAC": {"Unit": "Hz", "Value": 50.01},
                    "IAC": {"Unit": "A", "Value": 15.6},
                    "UAC": {"Unit": "V", "Value": 231.0},
                    "PAC": {"Unit": "W", "Value": 3600.0},
                    "SAC": {"Unit": "VA", "Value": 3620.0},
                    "UDC": {"Unit": "V", "Value": 580.0},
                    "IDC": {"Unit": "A", "Value": 6.5},
                    "UDC_2": {"Unit": "V", "Value": 410.0},
                    "IDC_2": {"Unit": "A", "Value": 5.9},
                    "TOTAL_ENERGY": {"Unit": "Wh", "Value": 42500.0},
                }
            },
        },
        "three_phase": {
            "Head": _ok_head(),
            "Body": {
                "Data": {
                    "UAC_L1": {"Unit": "V", "Value": 231.1},
                    "UAC_L2": {"Unit": "V", "Value": 230.4},
                    "UAC_L3": {"Unit": "V", "Value": 231.8},
                    "IAC_L1": {"Unit": "A", "Value": 5.2},
                    "IAC_L2": {"Unit": "A", "Value": 5.1},
                    "IAC_L3": {"Unit": "A", "Value": 5.3},
                }
            },
        },
        "storage": {
            "Head": _ok_head(),
            "Body": {
                "Data": {
                    "0": {
                        "Controller": {
                            "Capacity_Maximum": 10240.0,
                            "DesignedCapacity": 10240.0,
                            "Current_DC": -6.08,
                            "Voltage_DC": 411.2,
                            "StateOfCharge_Relative": 72.5,
                            "Status_BatteryCell": 3.0,
                            "Temperature_Cell": 24.8,
                            "Enable": 1,
                            "Details": {
                                "Manufacturer": "BYD",
                                "Model": "BYD Battery-Box Premium HV",
                                "Serial": "P030T020Z999",
                            },
                        },
                        "Modules": [],
                    }
                }
            },
        },
        "meter": {
            "Head": _ok_head(),
            "Body": {
                "Data": {
                    "0": {
                        "Details": {
                            "Manufacturer": "Fronius",
                            "Model": "Smart Meter TS 65A-3",
                            "Serial": "1987314142",
                        },
                        "Enable": 1,
                        "Meter_Location_Current": 0,
                        "PowerReal_P_Sum": -1800.0,
                        "PowerApparent_S_Sum": 1825.0,
                        "PowerReactive_Q_Sum": -120.0,
                        "PowerFactor_Sum": 0.99,
                        "Frequency_Phase_Average": 50.01,
                        "PowerReal_P_Phase_1": -600.0,
                        "PowerReal_P_Phase_2": -550.0,
                        "PowerReal_P_Phase_3": -650.0,
                        "Voltage_AC_Phase_1": 231.1,
                        "Voltage_AC_Phase_2": 230.4,
                        "Voltage_AC_Phase_3": 231.8,
                        "Current_AC_Phase_1": -2.6,
                        "Current_AC_Phase_2": -2.4,
                        "Current_AC_Phase_3": -2.8,
                        "EnergyReal_WAC_Sum_Consumed": 3200.0,
                        "EnergyReal_WAC_Sum_Produced": 21500.0,
                    }
                }
            },
        },
        "inverter_info": {
            "Head": _ok_head(),
            "Body": {
                "Data": {
                    "1": {
                        "CustomName": "Home &amp; Roof PV",
                        "DT": 242,
                        "ErrorCode": 0,
                        "PVPower": 10000,
                        "StatusCode": 7,
                        "UniqueID": "34281904",
                    }
                }
            },
        },
    }


class TestSolarApi(unittest.TestCase):
    def test_normalize_base_url(self) -> None:
        self.assertEqual(normalize_base_url("192.168.1.50"), ("192.168.1.50", "http://192.168.1.50"))
        self.assertEqual(normalize_base_url("http://fronius.local/"), ("fronius.local", "http://fronius.local"))
        self.assertEqual(normalize_base_url("https://10.0.0.5:8443/"), ("10.0.0.5:8443", "https://10.0.0.5:8443"))

    def test_parse_daytime_gen24_byd(self) -> None:
        p = _sample_day_payloads()
        snap = parse_solar_api_payloads(
            host="192.168.1.50",
            power_flow_payload=p["power_flow"],
            common_payload=p["common"],
            three_phase_payload=p["three_phase"],
            storage_payload=p["storage"],
            meter_payload=p["meter"],
            inverter_info_payload=p["inverter_info"],
        )

        self.assertEqual(snap.sources, ["solar_api"])
        self.assertEqual(snap.power_flow.pv_w, 6200.0)
        self.assertEqual(snap.power_flow.load_w, 1800.0)
        self.assertEqual(snap.power_flow.grid_w, -1800.0)
        self.assertEqual(snap.power_flow.grid_export_w, 1800.0)
        self.assertEqual(snap.power_flow.grid_import_w, 0.0)
        self.assertEqual(snap.power_flow.battery_charge_w, 2500.0)

        self.assertEqual(snap.inverter.name, "Home & Roof PV")
        self.assertEqual(snap.inverter.rated_power_w, 10000.0)
        self.assertEqual(snap.inverter.status_text, "Running")
        self.assertEqual(len(snap.inverter.strings), 2)
        self.assertAlmostEqual(snap.inverter.strings[0].power_w or 0, 3770.0)
        self.assertAlmostEqual(snap.inverter.strings[1].power_w or 0, 2419.0)
        self.assertEqual(len(snap.inverter.phases), 3)

        assert snap.battery is not None
        self.assertEqual(snap.battery.manufacturer, "BYD")
        self.assertEqual(snap.battery.soc_pct, 72.5)
        self.assertEqual(snap.battery.temperature_c, 24.8)
        self.assertEqual(snap.battery.inferred_state(), "Charging")
        self.assertEqual(snap.battery.cell_status_text, "Normal")
        self.assertAlmostEqual(snap.battery.stored_energy_wh or 0, 7424.0)
        assert snap.battery.eta_info is not None
        self.assertEqual(snap.battery.eta_info[0], "to full")

        assert snap.meter is not None
        self.assertEqual(snap.meter.model, "Smart Meter TS 65A-3")
        self.assertEqual(snap.meter.energy_export_total_wh, 21500.0)
        self.assertEqual(snap.meter.energy_import_total_wh, 3200.0)
        self.assertEqual(len(snap.meter.phases), 3)

    def test_parse_nighttime_null_pv_and_discharge(self) -> None:
        snap = parse_solar_api_payloads(
            host="192.168.1.50",
            power_flow_payload={
                "Head": _ok_head("2026-12-04T22:30:00+01:00"),
                "Body": {
                    "Data": {
                        "Inverters": {"1": {"DT": 242, "P": 920.0, "SOC": 45.0, "Battery_Mode": "normal"}},
                        "Site": {
                            "Mode": "bidirectional",
                            "P_PV": None,
                            "P_Akku": 960.0,
                            "P_Grid": 140.0,
                            "P_Load": -1060.0,
                            "rel_Autonomy": 86.8,
                            "rel_SelfConsumption": None,
                        },
                    }
                },
            },
            storage_payload={
                "Head": _ok_head(),
                "Body": {
                    "Data": {
                        "0": {
                            "Controller": {
                                "Capacity_Maximum": 10240.0,
                                "DesignedCapacity": 10240.0,
                                "Current_DC": 2.35,
                                "Voltage_DC": 408.5,
                                "StateOfCharge_Relative": 45.0,
                                "Temperature_Cell": 22.0,
                                "Enable": 1,
                                "Details": {"Manufacturer": "BYD", "Model": "BYD HVS+ 10.2"},
                            }
                        }
                    }
                },
            },
        )
        self.assertEqual(snap.power_flow.pv_w, 0.0)
        self.assertEqual(snap.power_flow.load_w, 1060.0)
        self.assertEqual(snap.power_flow.grid_import_w, 140.0)
        self.assertEqual(snap.power_flow.battery_discharge_w, 960.0)
        assert snap.battery is not None
        self.assertEqual(snap.battery.inferred_state(), "Discharging")
        assert snap.battery.eta_info is not None
        self.assertIn("reserve", snap.battery.eta_info[0])

    def test_http_client_partial_failure(self) -> None:
        payloads = _sample_day_payloads()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):  # noqa: N802
                if "GetPowerFlowRealtimeData" in self.path:
                    body = payloads["power_flow"]
                elif "CommonInverterData" in self.path:
                    body = payloads["common"]
                elif "3PInverterData" in self.path:
                    body = payloads["three_phase"]
                elif "GetStorageRealtimeData" in self.path:
                    body = payloads["storage"]
                elif "GetInverterInfo" in self.path:
                    body = payloads["inverter_info"]
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = SolarApiClient(f"127.0.0.1:{port}", timeout=2.0, cache=DiskCache(enabled=False))
            snap = client.fetch_snapshot()
            self.assertEqual(snap.power_flow.pv_w, 6200.0)
            assert snap.battery is not None
            self.assertEqual(snap.battery.soc_pct, 72.5)
            self.assertIsNone(snap.meter)
        finally:
            server.shutdown()
            server.server_close()

    def test_http_client_api_error_code_raises(self) -> None:
        class ErrorHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):  # noqa: N802
                raw = json.dumps(
                    {
                        "Head": {"Status": {"Code": 255, "Reason": "Solar API disabled", "UserMessage": ""}},
                        "Body": {"Data": {}},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), ErrorHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = SolarApiClient(f"127.0.0.1:{port}", timeout=2.0, cache=DiskCache(enabled=False))
            with self.assertRaisesRegex(SolarApiError, "Solar API disabled"):
                client.fetch_snapshot()
        finally:
            server.shutdown()
            server.server_close()

    def test_keepalive_cache_and_compact_mode(self) -> None:
        payloads = _sample_day_payloads()
        seen_paths: list[str] = []

        class KeepAliveHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):  # noqa: N802
                seen_paths.append(self.path)
                if "GetPowerFlowRealtimeData" in self.path:
                    body = payloads["power_flow"]
                elif "CommonInverterData" in self.path:
                    body = payloads["common"]
                elif "3PInverterData" in self.path:
                    body = payloads["three_phase"]
                elif "GetStorageRealtimeData" in self.path:
                    body = payloads["storage"]
                elif "GetMeterRealtimeData" in self.path:
                    body = payloads["meter"]
                elif "GetInverterInfo" in self.path:
                    body = payloads["inverter_info"]
                elif self.path == "/api/status/activeEvents":
                    body = [
                        {
                            "activeUntil": None,
                            "eventID": 1245,
                            "label": "SmartMeterCommunicationError",
                            "prefix": "GEN24",
                            "severity": 2,
                            "sourceID": 65537,
                            "timestamp": 1796789871,
                            "uuid": "uuid-active-1",
                            "viewer": 1,
                        },
                        {
                            "activeUntil": None,
                            "eventID": 1186,
                            "label": "GatewayNotReachable",
                            "prefix": "GEN24",
                            "severity": 2,
                            "sourceID": 65554,
                            "timestamp": 1796789872,
                            "uuid": "uuid-internal-1",
                            "viewer": 3,
                        },
                    ]
                elif self.path == "/api/status/events":
                    body = [
                        {
                            "activeUntil": None,
                            "eventID": 1245,
                            "label": "SmartMeterCommunicationError",
                            "prefix": "GEN24",
                            "severity": 2,
                            "sourceID": 65537,
                            "timestamp": 1796789871,
                            "uuid": "uuid-active-1",
                            "viewer": 1,
                        },
                        {
                            "activeUntil": 1796785000,
                            "eventID": 1175,
                            "label": "PowerLow",
                            "prefix": "GEN24",
                            "severity": 2,
                            "sourceID": 5,
                            "timestamp": 1796782000,
                            "uuid": "uuid-hist-1",
                            "viewer": 1,
                        },
                    ]
                elif self.path == "/api/status/devices":
                    body = [
                        {"status": 1, "statusMessage": "STATE_RUNNING", "type": "inverter"},
                        {"id": "BYD_1", "status": 1, "statusMessage": "STATE_3", "type": "battery"},
                        {"id": "SM_1", "status": 2, "statusMessage": "STATE_WARNING", "type": "powermeter"},
                    ]
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "cache.json"
            try:
                with SolarApiClient(
                    f"127.0.0.1:{port}", timeout=2.0, cache=DiskCache(cache_file), keep_alive=True
                ) as client:
                    snap1 = client.fetch_snapshot(compact=False)
                    self.assertEqual(len(seen_paths), 9)
                    self.assertEqual(snap1.inverter.name, "Home & Roof PV")
                    self.assertTrue(snap1.events_available)
                    self.assertEqual(len(snap1.events), 1)
                    self.assertEqual(snap1.events[0].code, "GEN24-1245")
                    self.assertTrue(snap1.events[0].active)
                    self.assertEqual([e.code for e in snap1.event_history], ["GEN24-1175"])
                    self.assertFalse(snap1.event_history[0].active)
                    self.assertEqual([d.device_type for d in snap1.devices], ["inverter", "powermeter", "battery"])
                    self.assertEqual(snap1.devices[1].status_text, "Warning")

                    seen_paths.clear()
                    snap2 = client.fetch_snapshot(compact=False)
                    self.assertEqual(len(seen_paths), 8)
                    self.assertFalse(any("GetInverterInfo" in p for p in seen_paths))
                    self.assertIn("solar.inverter_info_cached", snap2.timings_ms)
                    self.assertIn("solar.active_events", snap2.timings_ms)
                    self.assertIn("solar.events", snap2.timings_ms)
                    self.assertIn("solar.devices", snap2.timings_ms)

                    seen_paths.clear()
                    snap3 = client.fetch_snapshot(compact=True)
                    self.assertEqual(len(seen_paths), 2)
                    self.assertTrue(any("GetPowerFlowRealtimeData" in p for p in seen_paths))
                    self.assertTrue(any("GetStorageRealtimeData" in p for p in seen_paths))
                    self.assertFalse(snap3.events_available)
                    self.assertEqual(snap3.devices, [])
                    assert snap3.battery is not None
                    self.assertEqual(snap3.battery.temperature_c, 24.8)

                    seen_paths.clear()
                    snap4 = client.fetch_snapshot(compact=True, include_events=True)
                    self.assertEqual(len(seen_paths), 5)
                    self.assertTrue(snap4.events_available)
                    self.assertEqual(len(snap4.events), 1)
                    self.assertEqual(len(snap4.event_history), 1)
                    self.assertEqual(len(snap4.devices), 3)
            finally:
                server.shutdown()
                server.server_close()

    def test_parse_gen24_devices_orders_and_maps_status(self) -> None:
        devs = parse_gen24_devices(
            [
                {"type": "battery", "status": 1, "statusMessage": "STATE_3", "id": "BYD_1"},
                {"type": "inverter", "status": 0, "statusMessage": "STATE_STANDBY"},
                {"type": "powermeter", "status": 3, "statusMessage": "STATE_ERROR", "id": "SM_1"},
            ]
        )
        self.assertEqual([d.device_type for d in devs], ["inverter", "powermeter", "battery"])
        self.assertEqual([d.status_text for d in devs], ["Inactive", "Error", "Running"])

    def test_parse_gen24_events_filters_sentinels_viewer3_and_resolved(self) -> None:
        raw = [
            # Sentinel 0xFFFFFFFF -> skip
            {"eventID": 4294967295, "prefix": "BYD3", "label": "", "severity": 3, "viewer": 3, "activeUntil": None, "timestamp": 1796780000},
            # Internal viewer >= 3 (Fronius support/debug) -> skip
            {"eventID": 1186, "prefix": "GEN24", "label": "GatewayNotReachable", "severity": 2, "viewer": 3, "activeUntil": None, "timestamp": 1796780002, "uuid": "internal-1"},
            # Internal viewer > 1 with empty label -> skip
            {"eventID": 9999, "prefix": "GEN24", "label": "   ", "severity": 3, "viewer": 2, "activeUntil": None, "timestamp": 1796780001},
            # Resolved event -> skip
            {"eventID": 1245, "prefix": "GEN24", "label": "SmartMeterCommunicationError", "severity": 2, "viewer": 1, "activeUntil": 1796777873, "timestamp": 1796777871, "uuid": "resolved-1"},
            # Active warning (older)
            {"eventID": 1245, "prefix": "GEN24", "label": "SmartMeterCommunicationError", "severity": 2, "sourceID": 65537, "viewer": 1, "activeUntil": None, "timestamp": 1796789871, "uuid": "warn-1"},
            # Duplicate UUID -> skip
            {"eventID": 1245, "prefix": "GEN24", "label": "SmartMeterCommunicationError", "severity": 2, "sourceID": 65537, "viewer": 1, "activeUntil": None, "timestamp": 1796789871, "uuid": "warn-1"},
            # Active info (viewer=2 with label -> keep)
            {"eventID": 1197, "prefix": "GEN24", "label": "IsolationMeasurementTriggered", "severity": 3, "sourceID": 3, "viewer": 2, "activeUntil": 0, "timestamp": 1796790000, "uuid": "info-1"},
            # Active error -> sorts first
            {"eventID": 1187, "prefix": "GEN24", "label": "NoBatteryVoltageMeasured", "severity": 1, "sourceID": 5, "viewer": 1, "activeUntil": None, "timestamp": 1796789000, "uuid": "err-1"},
        ]
        events = parse_gen24_events(raw)
        self.assertEqual([e.code for e in events], ["GEN24-1187", "GEN24-1245", "GEN24-1197"])
        self.assertEqual([e.severity_text for e in events], ["Error", "Warning", "Info"])
        self.assertEqual(events[1].label, "SmartMeterCommunicationError")
        self.assertIsNotNone(events[1].timestamp)

    def test_parse_gen24_event_lists_active_overrides_orphans_and_keeps_history(self) -> None:
        # Reproduces real GEN24 behavior after power cycles/reboots: /api/status/events
        # retains orphaned activeUntil==None rows, while /api/status/activeEvents
        # reports only truly active conditions (plus viewer=3 internal entries).
        raw_events = [
            {"eventID": 1119, "prefix": "GEN24", "label": "VacLow", "severity": 1, "sourceID": 6, "viewer": 1, "activeUntil": None, "timestamp": 1797251634, "uuid": "orphan-1"},
            {"eventID": 1240, "prefix": "GEN24", "label": "NoBatteryDetected", "severity": 2, "sourceID": 65536, "viewer": 1, "activeUntil": None, "timestamp": 1797251635, "uuid": "orphan-2"},
            {"eventID": 1379, "prefix": "GEN24", "label": "AllInetIfaceDown", "severity": 2, "sourceID": 65554, "viewer": 3, "activeUntil": None, "timestamp": 1797252550, "uuid": "internal-v3"},
            {"eventID": 1175, "prefix": "GEN24", "label": "PowerLow", "severity": 2, "sourceID": 5, "viewer": 1, "activeUntil": 1797359351, "timestamp": 1797346890, "uuid": "resolved-1"},
            {"eventID": 1187, "prefix": "GEN24", "label": "NoBatteryVoltageMeasured", "severity": 1, "sourceID": 5, "viewer": 1, "activeUntil": None, "timestamp": 1797360000, "uuid": "real-active"},
        ]
        raw_active = [
            {"eventID": 1186, "prefix": "GEN24", "label": "GatewayNotReachable", "severity": 2, "sourceID": 65554, "viewer": 3, "activeUntil": None, "timestamp": 1797334386, "uuid": "active-v3"},
            {"eventID": 1187, "prefix": "GEN24", "label": "NoBatteryVoltageMeasured", "severity": 1, "sourceID": 5, "viewer": 1, "activeUntil": None, "timestamp": 1797360000, "uuid": "real-active"},
        ]

        active, history = parse_gen24_event_lists(raw_events, raw_active)
        self.assertEqual([e.code for e in active], ["GEN24-1187"])
        self.assertTrue(all(e.active for e in active))
        # History is newest-first, excludes active UUID and viewer>=3, and demotes orphans to inactive
        self.assertEqual([e.code for e in history], ["GEN24-1175", "GEN24-1240", "GEN24-1119"])
        self.assertTrue(all(not e.active for e in history))
        self.assertIsNotNone(history[0].active_until)
        self.assertIsNone(history[1].active_until)

        # When /api/status/activeEvents only has viewer=3 internal entries, no user events are active
        active_none, history_all = parse_gen24_event_lists(raw_events, [raw_active[0]])
        self.assertEqual(active_none, [])
        self.assertEqual([e.code for e in history_all], ["GEN24-1187", "GEN24-1175", "GEN24-1240", "GEN24-1119"])

        # Fallback when /api/status/activeEvents is unavailable (None)
        fb_active, fb_history = parse_gen24_event_lists(raw_events, None)
        self.assertEqual([e.code for e in fb_active], ["GEN24-1187", "GEN24-1119", "GEN24-1240"])
        self.assertEqual([e.code for e in fb_history], ["GEN24-1175"])


if __name__ == "__main__":
    unittest.main()
