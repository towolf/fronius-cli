"""Tests for CLI entry point, configuration persistence, JSON output, and ANSI box rendering."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fronius_cli.cli import main
from fronius_cli.collector import Collector
from fronius_cli.config import CliConfig
from fronius_cli.display import render_compact, render_dashboard, render_error_panel, vis_len
from fronius_cli.models import (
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


def _sample_snapshot() -> SystemSnapshot:
    return SystemSnapshot(
        host="192.168.1.50",
        timestamp=datetime(2026, 12, 4, 14, 30, 0, tzinfo=timezone.utc),
        sources=["solar_api", "modbus"],
        power_flow=PowerFlow(
            pv_w=6350.0,
            grid_w=-1880.0,
            load_w=1550.0,
            battery_w=-2820.0,
            autonomy_pct=100.0,
            self_consumption_pct=70.4,
            mode="bidirectional",
            backup_mode=False,
        ),
        inverter=InverterInfo(
            name="Roof PV + BYD",
            model="Symo GEN24 10.0 Plus",
            manufacturer="Fronius",
            serial="34281904",
            firmware="1.35.4-1",
            rated_power_w=10000.0,
            ac_power_w=3430.0,
            apparent_power_va=3460.0,
            power_factor=0.99,
            frequency_hz=50.0,
            status_code=4,
            status_text="Running",
            cabinet_temp_c=38.4,
            heatsink_temp_c=42.1,
            energy_day_wh=28640.0,
            energy_total_wh=28640.0,
            strings=[
                MpptString(index=1, name="PV String 1", voltage_v=584.0, current_a=6.55, power_w=3825.2, energy_total_wh=17420.0),
                MpptString(index=2, name="PV String 2", voltage_v=415.5, current_a=6.07, power_w=2522.1, energy_total_wh=11220.0),
            ],
            phases=[
                PhaseMetrics(phase="L1", voltage_v=231.4, current_a=4.94),
                PhaseMetrics(phase="L2", voltage_v=230.8, current_a=4.95),
                PhaseMetrics(phase="L3", voltage_v=232.1, current_a=4.92),
            ],
        ),
        battery=BatteryInfo(
            manufacturer="BYD",
            model="BYD Battery-Box Premium HVS+ 10.2",
            serial="P030T020Z2612040042",
            soc_pct=76.4,
            power_w=-2820.0,
            voltage_dc_v=412.6,
            current_dc_a=-6.83,
            temperature_c=25.4,
            capacity_max_wh=10240.0,
            capacity_designed_wh=10240.0,
            mode="normal",
            state="Charging",
            cell_status_code=3,
            cell_status_text="Normal",
            min_reserve_pct=5.0,
            max_charge_power_w=10240.0,
            control_mode="Auto",
            grid_charging_allowed=False,
            energy_charged_total_wh=8950.0,
            energy_discharged_total_wh=1120.0,
        ),
        meter=MeterInfo(
            manufacturer="Fronius",
            model="Smart Meter TS 65A-3",
            location="grid",
            power_real_w=-1880.0,
            power_factor=0.98,
            frequency_hz=50.0,
            energy_import_total_wh=1420.0,
            energy_export_total_wh=12850.0,
            phases=[
                PhaseMetrics(phase="L1", voltage_v=231.4, current_a=-2.58, power_w=-598.0),
                PhaseMetrics(phase="L2", voltage_v=230.8, current_a=-2.75, power_w=-634.0),
                PhaseMetrics(phase="L3", voltage_v=232.1, current_a=-2.81, power_w=-648.0),
            ],
        ),
        timings_ms={"solar.total": 81.5, "modbus.total": 68.0, "collect.total": 82.2},
    )


class TestCliAndDisplay(unittest.TestCase):
    def test_cli_json_and_timing_flags(self) -> None:
        with patch.object(Collector, "fetch_snapshot", return_value=_sample_snapshot()):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["192.168.1.50", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["inverter"]["model"], "Symo GEN24 10.0 Plus")
            self.assertEqual(payload["battery"]["manufacturer"], "BYD")
            self.assertEqual(payload["power_flow"]["grid_export_w"], 1880.0)
            self.assertNotIn("timings_ms", payload)

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = main(["192.168.1.50", "--json", "--timing"])
            self.assertEqual(rc2, 0)
            payload2 = json.loads(buf2.getvalue())
            self.assertEqual(payload2["timings_ms"]["collect.total"], 82.2)

    def test_cli_dashboard_and_compact(self) -> None:
        with patch.object(Collector, "fetch_snapshot", return_value=_sample_snapshot()):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["192.168.1.50", "--timing", "--no-color"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("Symo GEN24 10.0 Plus", out)
            self.assertIn("BYD", out)
            self.assertIn("collect.total 82.2ms", out)

            buf_c = io.StringIO()
            with contextlib.redirect_stdout(buf_c):
                rc_c = main(["192.168.1.50", "--compact", "--timing", "--no-color"])
            self.assertEqual(rc_c, 0)
            out_c = buf_c.getvalue()
            self.assertIn("PV", out_c)
            self.assertIn("Load", out_c)
            self.assertIn("collect.total 82.2ms", out_c)

    def test_cli_missing_host_returns_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if k != "FRONIUS_HOST"}
            err = io.StringIO()
            with patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(err):
                rc = main(["--config", str(Path(tmp) / "missing.toml")])
            self.assertEqual(rc, 2)
            self.assertIn("No inverter host configured", err.getvalue())

    def test_config_save_load_and_env_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("FRONIUS_")}
            with patch.dict(os.environ, clean_env, clear=True):
                buf = io.StringIO()
                err = io.StringIO()
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                    rc = main(
                        [
                            "192.168.1.50",
                            "--source",
                            "both",
                            "--modbus-port",
                            "1502",
                            "--solar-interval",
                            "45",
                            "--pragmatapro",
                            "--mppt-kwp",
                            "5.915,5.005",
                            "--config",
                            str(cfg_file),
                            "--save-config",
                            "--show-config",
                            "--no-color",
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertTrue(cfg_file.is_file())
                self.assertIn("Solar API Interval", buf.getvalue())
                self.assertIn("45s", buf.getvalue())
                self.assertIn("MPPT1 5.915 kWp · MPPT2 5.005 kWp (10.92 kWp)", buf.getvalue())

                loaded = CliConfig.load(cfg_file)
                self.assertEqual(loaded.host, "192.168.1.50")
                self.assertEqual(loaded.source, "both")
                self.assertEqual(loaded.modbus_port, 1502)
                self.assertEqual(loaded.solar_interval, 45.0)
                self.assertIs(loaded.pragmatapro, True)
                self.assertEqual(loaded.mppt_kwp, [5.915, 5.005])

            with patch.dict(
                os.environ,
                {
                    **clean_env,
                    "FRONIUS_HOST": "10.0.0.99",
                    "FRONIUS_SOURCE": "modbus",
                    "FRONIUS_SOLAR_INTERVAL": "90",
                    "FRONIUS_PRAGMATAPRO": "0",
                    "FRONIUS_MPPT_KWP": "6.0, 4.5",
                },
                clear=True,
            ):
                loaded_env = CliConfig.load(cfg_file)
                self.assertEqual(loaded_env.host, "10.0.0.99")
                self.assertEqual(loaded_env.source, "modbus")
                self.assertEqual(loaded_env.solar_interval, 90.0)
                self.assertIs(loaded_env.pragmatapro, False)
                self.assertEqual(loaded_env.mppt_kwp, [6.0, 4.5])

    def test_plain_mode_has_no_color_emojis_and_aligns_exact(self) -> None:
        snap = _sample_snapshot()
        snap.warnings = ["Modbus enrichment unavailable"]
        forbidden_emojis = ("🔋", "🏠", "⚡", "📊", "☀", "⏱", "⚠")

        for width in (80, 116):
            for color in (False, True):
                rendered = render_dashboard(snap, watch_interval=2.0, width=width, color=color, show_timing=True, pragmatapro=False)
                for emoji in forbidden_emojis:
                    self.assertNotIn(emoji, rendered)
                for line in rendered.splitlines():
                    self.assertEqual(vis_len(line), width, f"Plain width mismatch at {width}: {line!r}")

        compact = render_compact(snap, watch_interval=2.0, width=100, color=False, show_timing=True, pragmatapro=False)
        for emoji in forbidden_emojis:
            self.assertNotIn(emoji, compact)
        for line in compact.splitlines():
            self.assertEqual(vis_len(line), 100)

        err_panel = render_error_panel("Could not reach inverter", solar_error="Refused", modbus_error="Timeout", host="192.168.1.50", width=90, color=False, pragmatapro=False)
        for line in err_panel.splitlines():
            self.assertEqual(vis_len(line), 90)
        self.assertIn("Connection Error", err_panel)

    def test_pragmatapro_mode_glyphs_ligatures_and_alignment(self) -> None:
        snap = _sample_snapshot()
        snap.warnings = ["Modbus enrichment unavailable"]

        for width in (80, 116):
            for color in (False, True):
                rendered = render_dashboard(
                    snap,
                    watch_interval=2.0,
                    width=width,
                    color=color,
                    show_timing=True,
                    pragmatapro=True,
                    tick=2,
                )
                self.assertIn("\ue30d", rendered)      # Weather Icons sun
                self.assertIn("\U000f008a", rendered)  # MDI battery-charging-80 (SoC 76.4% charging)
                self.assertIn("\uee03", rendered)      # Capsule progress bar left-full
                self.assertIn("\uee08", rendered)      # Watch spinner frame 2
                self.assertIn("\uf178", rendered)      # Font Awesome long-arrow-right
                self.assertIn("\uf071", rendered)      # Font Awesome warning
                if color:
                    self.assertIn("\ue0b6", rendered)  # Powerline rounded pill left cap
                    self.assertIn("\ue0b4", rendered)  # Powerline rounded pill right cap
                    self.assertIn("\x1b[1;7;32m RUNNING \x1b[0m", rendered)  # Bold reverse green (cut-out text) pill
                for line in rendered.splitlines():
                    self.assertEqual(vis_len(line), width, f"PragmataPro width mismatch at {width}: {line!r}")

        err_pp = render_error_panel("Connection failed", width=90, color=True, pragmatapro=True)
        self.assertIn("\uf057", err_pp)
        for line in err_pp.splitlines():
            self.assertEqual(vis_len(line), 90)

    def test_active_events_panel_wide_narrow_and_json(self) -> None:
        snap = _sample_snapshot()
        snap.inverter.insulation_resistance_ohms = 20_400_000.0
        snap.inverter.power_limit_enabled = True
        snap.inverter.power_limit_pct = 70.0
        snap.events_available = True
        snap.devices = [
            DeviceStatus(device_type="inverter", status=1, status_message="STATE_RUNNING"),
            DeviceStatus(device_type="powermeter", status=2, status_message="STATE_WARNING", device_id="SM_1"),
            DeviceStatus(device_type="battery", status=1, status_message="STATE_3", device_id="BYD_1"),
        ]
        snap.events = [
            ServiceEvent(
                code="GEN24-1187",
                event_id=1187,
                prefix="GEN24",
                label="NoBatteryVoltageMeasured",
                severity=1,
                source_id=5,
                timestamp=datetime(2026, 12, 4, 14, 10, 0, tzinfo=timezone.utc),
                uuid="err-1",
                active=True,
            ),
            ServiceEvent(
                code="GEN24-1245",
                event_id=1245,
                prefix="GEN24",
                label="SmartMeterCommunicationError",
                severity=2,
                source_id=65537,
                timestamp=datetime(2026, 12, 4, 11, 30, 0, tzinfo=timezone.utc),
                uuid="warn-1",
                active=True,
            ),
        ]
        snap.event_history = [
            ServiceEvent(
                code="GEN24-1175",
                event_id=1175,
                prefix="GEN24",
                label="PowerLow",
                severity=2,
                source_id=5,
                timestamp=datetime(2026, 12, 4, 8, 0, 0, tzinfo=timezone.utc),
                active_until=datetime(2026, 12, 4, 9, 15, 0, tzinfo=timezone.utc),
                uuid="hist-1",
                active=False,
            ),
            ServiceEvent(
                code="GEN24-1119",
                event_id=1119,
                prefix="GEN24",
                label="VacLow",
                severity=1,
                source_id=6,
                timestamp=datetime(2026, 12, 3, 12, 11, 0, tzinfo=timezone.utc),
                active_until=None,
                uuid="hist-2",
                active=False,
            ),
        ]

        # JSON serialization handles active events, history timestamps & device status cleanly
        as_dict = snap.to_dict()
        serialized = json.loads(json.dumps(as_dict))
        self.assertTrue(serialized["events_available"])
        self.assertEqual(len(serialized["events"]), 2)
        self.assertEqual(serialized["events"][0]["severity_text"], "Error")
        self.assertTrue(serialized["events"][0]["active"])
        self.assertEqual(serialized["events"][1]["timestamp"], "2026-12-04T11:30:00+00:00")
        self.assertEqual(len(serialized["event_history"]), 2)
        self.assertFalse(serialized["event_history"][0]["active"])
        self.assertEqual(serialized["event_history"][0]["active_until"], "2026-12-04T09:15:00+00:00")
        self.assertIsNone(serialized["event_history"][1]["active_until"])
        self.assertEqual(len(serialized["devices"]), 3)
        self.assertEqual(serialized["devices"][1]["status_text"], "Warning")

        # Wide >=140-col layout places Events in the 3-column bottom row within 42 lines
        for width in (80, 116, 140, 152, 182):
            for pragmatapro in (False, True):
                for color in (False, True):
                    rendered = render_dashboard(
                        snap,
                        watch_interval=2.0,
                        width=width,
                        color=color,
                        pragmatapro=pragmatapro,
                    )
                    self.assertIn("Events · 2 Active", rendered)
                    self.assertIn("ACTIVE", rendered)
                    self.assertIn("Recent history (2)", rendered)
                    self.assertIn("GEN24-1187", rendered)
                    self.assertIn("GEN24-1245", rendered)
                    self.assertIn("GEN24-1175", rendered)
                    self.assertIn("GEN24-1119", rendered)
                    self.assertIn("Subsystems", rendered)
                    self.assertIn("Iso 20.4 MΩ", rendered)
                    self.assertIn("LIMIT 70%", rendered)
                    if pragmatapro:
                        self.assertIn("\uf0f3", rendered)  # fa-bell
                    lines = rendered.splitlines()
                    if width >= 140:
                        self.assertLessEqual(len(lines), 42)
                    for line in lines:
                        self.assertEqual(vis_len(line), width, f"Events width mismatch at {width}: {line!r}")

        # Compact mode surfaces active event summary
        compact = render_compact(snap, width=100, color=False, pragmatapro=True)
        self.assertIn("GEN24-1187", compact)
        self.assertIn("(+1 more)", compact)
        for line in compact.splitlines():
            self.assertEqual(vis_len(line), 100)

        # No active events, but recent history is still displayed
        snap.events = []
        hist_only = render_dashboard(snap, width=182, color=False, pragmatapro=True)
        self.assertIn("No active events", hist_only)
        self.assertIn("Recent history (2)", hist_only)
        self.assertIn("GEN24-1175", hist_only)
        self.assertNotIn("ACTIVE", hist_only)
        self.assertLessEqual(len(hist_only.splitlines()), 42)
        for line in hist_only.splitlines():
            self.assertEqual(vis_len(line), 182)

        # Compact mode stays clean when only historical events exist
        compact_clear = render_compact(snap, width=100, color=False, pragmatapro=True)
        self.assertNotIn("GEN24-1175", compact_clear)

        # All-clear state when events endpoint succeeds with no active or historical events
        snap.event_history = []
        clear_out = render_dashboard(snap, width=182, color=False, pragmatapro=True)
        self.assertIn("Events", clear_out)
        self.assertIn("No active events", clear_out)
        self.assertIn("\uf058", clear_out)  # fa-check-circle
        for line in clear_out.splitlines():
            self.assertEqual(vis_len(line), 182)

    def test_compact_live_metrics_and_grid_charge(self) -> None:
        snap = _sample_snapshot()
        for width in (80, 100, 140):
            for pragmatapro in (False, True):
                for color in (False, True):
                    out = render_compact(snap, width=width, color=color, pragmatapro=pragmatapro)
                    for line in out.splitlines():
                        self.assertEqual(vis_len(line), width, f"Compact width mismatch at {width}: {line!r}")

        plain_140 = render_compact(snap, width=140, color=False, pragmatapro=False)
        box_lines = plain_140.splitlines()
        self.assertIn("PV 6.35 kW (MPPT1 3.83 kW / MPPT2 2.52 kW)", box_lines[1])
        self.assertNotIn("Autonomy", box_lines[1])
        self.assertIn("76.4%", box_lines[2])
        self.assertIn("7.8 kWh (7.3 kWh usable, 5% res)", box_lines[2])
        self.assertIn("Autonomy 100%", box_lines[2])
        self.assertIn("Self-use 70%", box_lines[2])
        self.assertNotIn("/10.2 kWh", plain_140)
        self.assertNotIn("Grid charge", plain_140)
        self.assertNotIn("25.4°C", plain_140)
        self.assertNotIn("Total ", plain_140)

        # Active grid-to-battery charging + backup/limit pills + control mode
        snap.power_flow.pv_w = 0.0
        snap.power_flow.load_w = 400.0
        snap.power_flow.battery_w = -2800.0
        snap.power_flow.grid_w = 3400.0
        snap.power_flow.backup_mode = True
        snap.inverter.power_limit_enabled = True
        snap.inverter.power_limit_pct = 70.0
        for s in snap.inverter.strings:
            s.power_w = 0.0
        assert snap.battery is not None
        snap.battery.grid_charging_allowed = True
        snap.battery.control_mode = "Charge Limit Active"

        grid_chg = render_compact(snap, width=140, color=False, pragmatapro=False)
        self.assertIn("Grid ➜ Batt 3.00 kW", grid_chg)
        self.assertIn("Charge Limit Active", grid_chg)
        self.assertIn("BACKUP", grid_chg)
        self.assertIn("LIMIT 70%", grid_chg)
        self.assertNotIn("MPPT1", grid_chg)  # hidden at night when PV strings are 0 W
        for line in grid_chg.splitlines():
            self.assertEqual(vis_len(line), 140)

    def test_inverter_panel_computed_phase_power_column(self) -> None:
        snap = _sample_snapshot()
        # Sample snapshot has ac_power_w=3430 W across L1/L2/L3 (~1.14 kW each)
        rendered = render_dashboard(snap, width=140, color=False, pragmatapro=False)
        self.assertIn("1.14 kW", rendered)
        for line in rendered.splitlines():
            self.assertEqual(vis_len(line), 140)

        # Negative AC power (grid-to-battery AC charging) preserves negative sign per phase
        snap.inverter.ac_power_w = -2700.0
        snap.inverter.phases = [
            PhaseMetrics(phase="L1", voltage_v=230.0, current_a=4.0),
            PhaseMetrics(phase="L2", voltage_v=230.0, current_a=4.0),
            PhaseMetrics(phase="L3", voltage_v=230.0, current_a=4.0),
        ]
        rendered_neg = render_dashboard(snap, width=140, color=False, pragmatapro=False)
        self.assertIn("-900 W", rendered_neg)

    def test_mppt_kwp_percentage_dashboard_compact_and_json(self) -> None:
        snap = _sample_snapshot()
        snap.inverter.strings[0].rated_power_w = 5915.0  # 3825.2 / 5915 = 64.7%
        snap.inverter.strings[1].rated_power_w = 5005.0  # 2522.1 / 5005 = 50.4%

        as_dict = snap.to_dict()
        self.assertEqual(as_dict["inverter"]["strings"][0]["rated_power_w"], 5915.0)
        self.assertEqual(as_dict["inverter"]["strings"][0]["power_pct"], 64.7)
        self.assertEqual(as_dict["inverter"]["strings"][1]["power_pct"], 50.4)

        for width in (80, 92, 100, 116, 140, 182):
            for pragmatapro in (False, True):
                for color in (False, True):
                    dash = render_dashboard(snap, width=width, color=color, pragmatapro=pragmatapro)
                    for line in dash.splitlines():
                        self.assertEqual(vis_len(line), width, f"MPPT % width mismatch at {width}: {line!r}")

        wide = render_dashboard(snap, width=140, color=False, pragmatapro=False)
        self.assertIn("% kWp", wide)
        self.assertIn("String 1 (5.915 kWp)", wide)
        self.assertIn("String 2 (5.005 kWp)", wide)
        self.assertIn("64.7%", wide)
        self.assertIn("50.4%", wide)

        narrow_2col = render_dashboard(snap, width=92, color=False, pragmatapro=False)
        self.assertIn("65%", narrow_2col)
        self.assertIn("50%", narrow_2col)

        compact = render_compact(snap, width=140, color=False, pragmatapro=False)
        self.assertIn("PV 6.35 kW (MPPT1 3.83 kW 64.7% / MPPT2 2.52 kW 50.4%)", compact)
        for line in compact.splitlines():
            self.assertEqual(vis_len(line), 140)

    def test_cli_invalid_mppt_kwp_returns_2(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = main(["192.168.1.50", "--mppt-kwp", "5.915,-1"])
        self.assertEqual(rc, 2)
        self.assertIn("invalid --mppt-kwp", err.getvalue())


if __name__ == "__main__":
    unittest.main()
