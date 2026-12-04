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
                    self.assertEqual(len(seen_paths), 6)
                    self.assertEqual(snap1.inverter.name, "Home & Roof PV")

                    seen_paths.clear()
                    snap2 = client.fetch_snapshot(compact=False)
                    self.assertEqual(len(seen_paths), 5)
                    self.assertFalse(any("GetInverterInfo" in p for p in seen_paths))
                    self.assertIn("solar.inverter_info_cached", snap2.timings_ms)

                    seen_paths.clear()
                    snap3 = client.fetch_snapshot(compact=True)
                    self.assertEqual(len(seen_paths), 2)
                    self.assertTrue(any("GetPowerFlowRealtimeData" in p for p in seen_paths))
                    self.assertTrue(any("GetStorageRealtimeData" in p for p in seen_paths))
                    assert snap3.battery is not None
                    self.assertEqual(snap3.battery.temperature_c, 24.8)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
