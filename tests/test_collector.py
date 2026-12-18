"""Tests for collector orchestration: auto fallback and hybrid Solar API + Modbus mode."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from fronius_cli.collector import CollectionError, collect_snapshot, merge_snapshots
from fronius_cli.config import CliConfig
from fronius_cli.modbus_client import ModbusError, SunSpecModbusClient
from fronius_cli.models import BatteryInfo, InverterInfo, MpptString, PowerFlow, ServiceEvent, SystemSnapshot
from fronius_cli.solar_api import SolarApiClient, SolarApiError


def _solar_snap() -> SystemSnapshot:
    return SystemSnapshot(
        host="192.168.1.50",
        sources=["solar_api"],
        power_flow=PowerFlow(pv_w=5000.0, load_w=1200.0, grid_w=-1800.0, battery_w=-2000.0),
        inverter=InverterInfo(
            name="Roof PV",
            model="Fronius Symo GEN24 Plus",
            ac_power_w=3000.0,
            strings=[MpptString(index=1, name="PV String 1", voltage_v=580.0, current_a=8.6, power_w=5000.0)],
        ),
        battery=BatteryInfo(
            manufacturer="BYD",
            model="BYD Battery-Box Premium HV",
            soc_pct=80.0,
            power_w=-2000.0,
            temperature_c=25.5,
            capacity_max_wh=10240.0,
        ),
    )


def _modbus_snap() -> SystemSnapshot:
    return SystemSnapshot(
        host="192.168.1.50",
        sources=["modbus"],
        power_flow=PowerFlow(pv_w=4990.0, load_w=1200.0, grid_w=-1800.0, battery_w=-2000.0),
        inverter=InverterInfo(
            model="Symo GEN24 10.0 Plus",
            firmware="1.35.4-1",
            cabinet_temp_c=37.2,
            status_code=4,
            status_text="Running",
            ac_voltage_v=231.0,
            ac_current_a=13.0,
            strings=[
                MpptString(
                    index=1,
                    name="String 1",
                    voltage_v=580.0,
                    current_a=8.6,
                    power_w=4990.0,
                    energy_total_wh=25000.0,
                )
            ],
        ),
        battery=BatteryInfo(
            soc_pct=80.0,
            min_reserve_pct=5.0,
            control_mode="Auto",
            max_charge_power_w=10240.0,
            energy_charged_total_wh=9000.0,
            energy_discharged_total_wh=1500.0,
        ),
    )


class TestCollector(unittest.TestCase):
    def test_merge_snapshots_enriches_solar_with_modbus(self) -> None:
        merged = merge_snapshots(_solar_snap(), _modbus_snap())
        self.assertEqual(merged.sources, ["solar_api", "modbus"])
        self.assertEqual(merged.inverter.model, "Symo GEN24 10.0 Plus")
        self.assertEqual(merged.inverter.firmware, "1.35.4-1")
        self.assertEqual(merged.inverter.cabinet_temp_c, 37.2)
        self.assertEqual(merged.inverter.strings[0].energy_total_wh, 25000.0)
        assert merged.battery is not None
        self.assertEqual(merged.battery.temperature_c, 25.5)
        self.assertEqual(merged.battery.capacity_max_wh, 10240.0)
        self.assertEqual(merged.battery.min_reserve_pct, 5.0)
        self.assertEqual(merged.battery.control_mode, "Auto")
        self.assertEqual(merged.battery.energy_charged_total_wh, 9000.0)
        self.assertEqual(merged.battery.energy_discharged_total_wh, 1500.0)

    def test_auto_falls_back_to_modbus(self) -> None:
        with (
            patch.object(SolarApiClient, "fetch_snapshot", side_effect=SolarApiError("Solar API disabled")),
            patch.object(SunSpecModbusClient, "fetch_snapshot", return_value=_modbus_snap()),
        ):
            snap = collect_snapshot(CliConfig(host="192.168.1.50", source="auto"), use_cache=False)
        self.assertEqual(snap.sources, ["modbus"])
        self.assertTrue(snap.fallback_used)
        self.assertTrue(any("fell back to Modbus" in w for w in snap.warnings))

    def test_both_uses_fast_solar_and_merges_modbus(self) -> None:
        solar_calls: list[tuple[bool, bool | None]] = []

        def fake_solar(self_client, *, compact=False, include_events=None):
            solar_calls.append((compact, include_events))
            snap = _solar_snap()
            snap.inverter.strings = []
            snap.inverter.status_code = None
            snap.inverter.status_text = None
            snap.events_available = True
            snap.events = [ServiceEvent(code="GEN24-1245", event_id=1245, label="SmartMeterCommunicationError", severity=2, active=True)]
            snap.event_history = [ServiceEvent(code="GEN24-1175", event_id=1175, label="PowerLow", severity=2, active=False)]
            return snap

        with (
            patch.object(SolarApiClient, "fetch_snapshot", autospec=True, side_effect=fake_solar),
            patch.object(SunSpecModbusClient, "fetch_snapshot", return_value=_modbus_snap()),
        ):
            snap = collect_snapshot(CliConfig(host="192.168.1.50", source="both"), use_cache=False)

        self.assertEqual(solar_calls, [(True, True)])
        self.assertEqual(snap.sources, ["solar_api", "modbus"])
        self.assertEqual(snap.inverter.status_text, "Running")
        self.assertEqual(snap.inverter.ac_voltage_v, 231.0)
        self.assertEqual(len(snap.inverter.strings), 1)
        self.assertTrue(snap.events_available)
        self.assertEqual(len(snap.events), 1)
        self.assertEqual(snap.events[0].code, "GEN24-1245")
        self.assertEqual([e.code for e in snap.event_history], ["GEN24-1175"])
        assert snap.battery is not None
        self.assertEqual(snap.battery.temperature_c, 25.5)
        self.assertEqual(snap.battery.min_reserve_pct, 5.0)

    def test_both_backfills_full_solar_when_modbus_fails(self) -> None:
        solar_calls: list[tuple[bool, bool | None]] = []

        def fake_solar(self_client, *, compact=False, include_events=None):
            solar_calls.append((compact, include_events))
            return _solar_snap()

        with (
            patch.object(SolarApiClient, "fetch_snapshot", autospec=True, side_effect=fake_solar),
            patch.object(SunSpecModbusClient, "fetch_snapshot", side_effect=ModbusError("Connection refused")),
        ):
            snap = collect_snapshot(CliConfig(host="192.168.1.50", source="both"), use_cache=False)

        self.assertEqual(solar_calls, [(True, True), (False, None)])
        self.assertEqual(snap.sources, ["solar_api"])
        self.assertTrue(any("Modbus enrichment unavailable" in w for w in snap.warnings))

    def test_auto_raises_collection_error_when_both_fail(self) -> None:
        with (
            patch.object(SolarApiClient, "fetch_snapshot", side_effect=SolarApiError("HTTP 500")),
            patch.object(SunSpecModbusClient, "fetch_snapshot", side_effect=ModbusError("Connection refused")),
        ):
            with self.assertRaises(CollectionError) as ctx:
                collect_snapshot(CliConfig(host="192.168.1.50", source="auto"), use_cache=False)
        self.assertEqual(ctx.exception.solar_error, "HTTP 500")
        self.assertEqual(ctx.exception.modbus_error, "Connection refused")


if __name__ == "__main__":
    unittest.main()
