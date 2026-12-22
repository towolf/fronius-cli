"""Tests for collector orchestration: auto fallback and hybrid Solar API + Modbus mode."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from fronius_cli.collector import CollectionError, Collector, collect_snapshot, merge_snapshots
from fronius_cli.config import CliConfig
from fronius_cli.modbus_client import ModbusError, SunSpecModbusClient
from fronius_cli.models import (
    BatteryInfo,
    DeviceStatus,
    InverterInfo,
    MpptString,
    PowerFlow,
    ServiceEvent,
    SystemSnapshot,
)
from fronius_cli.solar_api import SolarApiClient, SolarApiError


def _solar_snap(
    *,
    pv_w: float = 5000.0,
    temp_c: float = 25.5,
    soc_pct: float = 80.0,
    self_cons: float | None = 72.0,
    backup_mode: bool = False,
    events: list[ServiceEvent] | None = None,
) -> SystemSnapshot:
    return SystemSnapshot(
        host="192.168.1.50",
        timestamp=datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc),
        sources=["solar_api"],
        power_flow=PowerFlow(
            pv_w=pv_w,
            load_w=1200.0,
            grid_w=-1800.0,
            battery_w=-2000.0,
            self_consumption_pct=self_cons,
            mode="bidirectional",
            backup_mode=backup_mode,
        ),
        inverter=InverterInfo(
            name="Roof PV",
            model="Fronius Symo GEN24 Plus",
            rated_power_w=10000.0,
            ac_power_w=3000.0,
            strings=[MpptString(index=1, name="PV String 1", voltage_v=580.0, current_a=8.6, power_w=pv_w)],
        ),
        battery=BatteryInfo(
            manufacturer="BYD",
            model="BYD Battery-Box Premium HV",
            soc_pct=soc_pct,
            power_w=-2000.0,
            temperature_c=temp_c,
            capacity_max_wh=10240.0,
            mode="normal",
            cell_status_code=3,
            cell_status_text="Normal",
        ),
        events_available=events is not None,
        events=list(events or []),
        devices=[DeviceStatus(device_type="inverter", status=1, status_message="STATE_RUNNING")],
        timings_ms={"solar.total": 75.0},
    )


def _modbus_snap(
    *,
    pv_w: float = 4990.0,
    ac_power_w: float = 2990.0,
    soc_pct: float = 80.0,
    battery_w: float | None = -2000.0,
    self_cons: float | None = None,
    ts_sec: int = 10,
) -> SystemSnapshot:
    return SystemSnapshot(
        host="192.168.1.50",
        timestamp=datetime(2026, 12, 21, 10, 0, ts_sec, tzinfo=timezone.utc),
        sources=["modbus"],
        power_flow=PowerFlow(
            pv_w=pv_w,
            load_w=1200.0,
            grid_w=-1800.0,
            battery_w=battery_w,
            self_consumption_pct=self_cons,
        ),
        inverter=InverterInfo(
            model="Symo GEN24 10.0 Plus",
            firmware="1.35.4-1",
            cabinet_temp_c=37.2,
            status_code=4,
            status_text="Running",
            ac_power_w=ac_power_w,
            ac_voltage_v=231.0,
            ac_current_a=13.0,
            strings=[
                MpptString(
                    index=1,
                    name="String 1",
                    voltage_v=580.0,
                    current_a=8.6,
                    power_w=pv_w,
                    energy_total_wh=25000.0,
                )
            ],
        ),
        battery=BatteryInfo(
            soc_pct=soc_pct,
            power_w=battery_w,
            min_reserve_pct=5.0,
            control_mode="Auto",
            max_charge_power_w=10240.0,
            energy_charged_total_wh=9000.0,
            energy_discharged_total_wh=1500.0,
        ),
        timings_ms={"modbus.total": 18.0},
    )


class TestCollector(unittest.TestCase):
    def test_merge_snapshots_prefers_live_modbus_and_enriches_solar_metadata(self) -> None:
        solar = _solar_snap(pv_w=5000.0, soc_pct=78.0, backup_mode=True)
        modbus = _modbus_snap(pv_w=4200.0, ac_power_w=2400.0, soc_pct=81.5, battery_w=-1800.0, ts_sec=35)
        merged = merge_snapshots(solar, modbus, solar_cached=True)

        self.assertEqual(merged.sources, ["solar_api", "modbus"])
        # Live telemetry & timestamp come from Modbus
        self.assertEqual(merged.timestamp, modbus.timestamp)
        self.assertEqual(merged.power_flow.pv_w, 4200.0)
        self.assertEqual(merged.inverter.ac_power_w, 2400.0)
        self.assertEqual(merged.inverter.model, "Symo GEN24 10.0 Plus")
        self.assertEqual(merged.inverter.firmware, "1.35.4-1")
        self.assertEqual(merged.inverter.cabinet_temp_c, 37.2)
        self.assertEqual(merged.inverter.strings[0].energy_total_wh, 25000.0)
        # Solar API metadata & slow fields enrich Modbus
        self.assertEqual(merged.inverter.name, "Roof PV")
        self.assertEqual(merged.inverter.rated_power_w, 10000.0)
        self.assertEqual(merged.power_flow.mode, "bidirectional")
        self.assertIs(merged.power_flow.backup_mode, True)
        assert merged.battery is not None
        self.assertEqual(merged.battery.soc_pct, 81.5)
        self.assertEqual(merged.battery.power_w, -1800.0)
        self.assertEqual(merged.battery.manufacturer, "BYD")
        self.assertEqual(merged.battery.temperature_c, 25.5)
        self.assertEqual(merged.battery.capacity_max_wh, 10240.0)
        self.assertEqual(merged.battery.cell_status_text, "Normal")
        self.assertEqual(merged.battery.min_reserve_pct, 5.0)
        self.assertEqual(merged.battery.control_mode, "Auto")
        self.assertEqual(merged.battery.energy_charged_total_wh, 9000.0)
        self.assertEqual(merged.battery.energy_discharged_total_wh, 1500.0)
        # Cached Solar API timing marks solar.cached instead of copying old solar.total
        self.assertEqual(merged.timings_ms["solar.cached"], 0.0)
        self.assertNotIn("solar.total", merged.timings_ms)
        # Original cached solar snapshot is not mutated
        self.assertEqual(solar.sources, ["solar_api"])
        self.assertEqual(solar.power_flow.pv_w, 5000.0)

    def test_merge_snapshots_does_not_copy_stale_self_consumption_when_pv_is_zero(self) -> None:
        solar = _solar_snap(pv_w=1000.0, self_cons=85.0)
        modbus = _modbus_snap(pv_w=0.0, self_cons=None)
        merged = merge_snapshots(solar, modbus, solar_cached=True)
        self.assertEqual(merged.power_flow.pv_w, 0.0)
        self.assertIsNone(merged.power_flow.self_consumption_pct)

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
            snap = _solar_snap(
                events=[
                    ServiceEvent(
                        code="GEN24-1245",
                        event_id=1245,
                        label="SmartMeterCommunicationError",
                        severity=2,
                        active=True,
                    )
                ]
            )
            snap.inverter.strings = []
            snap.inverter.status_code = None
            snap.inverter.status_text = None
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

    def test_both_polls_modbus_every_tick_and_solar_api_every_60s(self) -> None:
        now = [100.0]
        solar_calls = 0
        modbus_calls = 0

        def fake_solar(self_client, *, compact=False, include_events=None):
            nonlocal solar_calls
            solar_calls += 1
            return _solar_snap(
                temp_c=25.0 + solar_calls,
                events=[ServiceEvent(code=f"GEN24-{solar_calls}", event_id=solar_calls, active=True)],
            )

        def fake_modbus(self_client):
            nonlocal modbus_calls
            modbus_calls += 1
            return _modbus_snap(pv_w=1000.0 * modbus_calls, soc_pct=50.0 + modbus_calls)

        cfg = CliConfig(host="192.168.1.50", source="both", solar_interval=60.0)
        with (
            patch("fronius_cli.collector.time.monotonic", side_effect=lambda: now[0]),
            patch.object(SolarApiClient, "fetch_snapshot", autospec=True, side_effect=fake_solar),
            patch.object(SunSpecModbusClient, "fetch_snapshot", autospec=True, side_effect=fake_modbus),
            Collector(cfg, use_cache=False, keep_alive=True) as collector,
        ):
            # Modbus keeps persistent socket; Solar API closes sockets between 60s bursts
            self.assertTrue(collector.modbus_client.keep_alive)
            self.assertFalse(collector.solar_client.keep_alive)

            # Tick 0 (t=100s): initial fetch hits both Modbus and Solar API
            s0 = collector.fetch_snapshot()
            self.assertEqual((modbus_calls, solar_calls), (1, 1))
            self.assertEqual(s0.power_flow.pv_w, 1000.0)
            assert s0.battery is not None
            self.assertEqual(s0.battery.temperature_c, 26.0)
            self.assertIn("solar.total", s0.timings_ms)
            self.assertNotIn("solar.cached", s0.timings_ms)

            # Tick 1 (t=102s): Modbus only, Solar API metadata reused from cache
            now[0] = 102.0
            s1 = collector.fetch_snapshot()
            self.assertEqual((modbus_calls, solar_calls), (2, 1))
            self.assertEqual(s1.power_flow.pv_w, 2000.0)
            assert s1.battery is not None
            self.assertEqual(s1.battery.soc_pct, 52.0)
            self.assertEqual(s1.battery.temperature_c, 26.0)
            self.assertEqual(s1.events[0].code, "GEN24-1")
            self.assertEqual(s1.timings_ms["solar.cached"], 0.0)
            self.assertNotIn("solar.total", s1.timings_ms)

            # Tick 2 (t=159s): still within 60s window -> Modbus only
            now[0] = 159.0
            s2 = collector.fetch_snapshot()
            self.assertEqual((modbus_calls, solar_calls), (3, 1))
            self.assertEqual(s2.power_flow.pv_w, 3000.0)

            # Tick 3 (t=160s): 60s elapsed -> Solar API refreshes in parallel with Modbus
            now[0] = 160.0
            s3 = collector.fetch_snapshot()
            self.assertEqual((modbus_calls, solar_calls), (4, 2))
            self.assertEqual(s3.power_flow.pv_w, 4000.0)
            assert s3.battery is not None
            self.assertEqual(s3.battery.temperature_c, 27.0)
            self.assertEqual(s3.events[0].code, "GEN24-2")
            self.assertIn("solar.total", s3.timings_ms)
            self.assertNotIn("solar.cached", s3.timings_ms)

    def test_both_keeps_cached_solar_metadata_when_60s_refresh_fails(self) -> None:
        now = [100.0]
        solar_attempts = 0

        def fake_solar(self_client, *, compact=False, include_events=None):
            nonlocal solar_attempts
            solar_attempts += 1
            if solar_attempts == 1:
                return _solar_snap(temp_c=24.5)
            raise SolarApiError("HTTP 503")

        cfg = CliConfig(host="192.168.1.50", source="both", solar_interval=60.0)
        with (
            patch("fronius_cli.collector.time.monotonic", side_effect=lambda: now[0]),
            patch.object(SolarApiClient, "fetch_snapshot", autospec=True, side_effect=fake_solar),
            patch.object(SunSpecModbusClient, "fetch_snapshot", return_value=_modbus_snap(pv_w=3500.0)),
            Collector(cfg, use_cache=False, keep_alive=True) as collector,
        ):
            s0 = collector.fetch_snapshot()
            self.assertEqual(s0.inverter.name, "Roof PV")

            now[0] = 165.0
            s1 = collector.fetch_snapshot()
            self.assertEqual(solar_attempts, 2)
            self.assertEqual(s1.sources, ["solar_api", "modbus"])
            self.assertEqual(s1.inverter.name, "Roof PV")
            assert s1.battery is not None
            self.assertEqual(s1.battery.temperature_c, 24.5)
            self.assertTrue(any("using cached metadata" in w for w in s1.warnings))

            # Next tick 2s later does not hammer Solar API again
            now[0] = 167.0
            collector.fetch_snapshot()
            self.assertEqual(solar_attempts, 2)

    def test_both_falls_back_to_solar_immediately_if_modbus_fails_mid_window(self) -> None:
        now = [100.0]
        modbus_attempts = 0
        solar_calls: list[tuple[bool, bool | None]] = []

        def fake_solar(self_client, *, compact=False, include_events=None):
            solar_calls.append((compact, include_events))
            return _solar_snap()

        def fake_modbus(self_client):
            nonlocal modbus_attempts
            modbus_attempts += 1
            if modbus_attempts == 1:
                return _modbus_snap()
            raise ModbusError("TCP reset")

        cfg = CliConfig(host="192.168.1.50", source="both", solar_interval=60.0)
        with (
            patch("fronius_cli.collector.time.monotonic", side_effect=lambda: now[0]),
            patch.object(SolarApiClient, "fetch_snapshot", autospec=True, side_effect=fake_solar),
            patch.object(SunSpecModbusClient, "fetch_snapshot", autospec=True, side_effect=fake_modbus),
            Collector(cfg, use_cache=False, keep_alive=True) as collector,
        ):
            collector.fetch_snapshot()
            self.assertEqual(solar_calls, [(True, True)])

            now[0] = 102.0
            fallback = collector.fetch_snapshot()
            self.assertEqual(solar_calls, [(True, True), (False, None)])
            self.assertEqual(fallback.sources, ["solar_api"])
            self.assertTrue(any("Modbus enrichment unavailable" in w for w in fallback.warnings))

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

    def test_collector_applies_mppt_kwp_config(self) -> None:
        modbus = _modbus_snap(pv_w=2957.5)
        modbus.inverter.strings = [
            MpptString(index=1, name="String 1", voltage_v=450.0, current_a=4.0, power_w=1800.0),
            MpptString(index=2, name="String 2", voltage_v=375.0, current_a=3.0, power_w=1125.0),
        ]
        cfg = CliConfig(host="192.168.1.50", source="modbus", mppt_kwp=[5.915, 5.005])
        with patch.object(SunSpecModbusClient, "fetch_snapshot", return_value=modbus):
            snap = collect_snapshot(cfg, use_cache=False)
        self.assertEqual(snap.inverter.strings[0].rated_power_w, 5915.0)
        self.assertAlmostEqual(snap.inverter.strings[0].power_pct or 0.0, 30.43, places=1)
        self.assertEqual(snap.inverter.strings[1].rated_power_w, 5005.0)
        self.assertAlmostEqual(snap.inverter.strings[1].power_pct or 0.0, 22.48, places=1)
        # Fallback total rated_power_w derived from configured MPPT sum when missing
        self.assertEqual(snap.inverter.rated_power_w, 10920.0)


if __name__ == "__main__":
    unittest.main()
