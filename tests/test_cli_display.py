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
    InverterInfo,
    MeterInfo,
    MpptString,
    PhaseMetrics,
    PowerFlow,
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
                            "--pragmatapro",
                            "--config",
                            str(cfg_file),
                            "--save-config",
                            "--show-config",
                            "--no-color",
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertTrue(cfg_file.is_file())

                loaded = CliConfig.load(cfg_file)
                self.assertEqual(loaded.host, "192.168.1.50")
                self.assertEqual(loaded.source, "both")
                self.assertEqual(loaded.modbus_port, 1502)
                self.assertIs(loaded.pragmatapro, True)

            with patch.dict(
                os.environ,
                {**clean_env, "FRONIUS_HOST": "10.0.0.99", "FRONIUS_SOURCE": "modbus", "FRONIUS_PRAGMATAPRO": "0"},
                clear=True,
            ):
                loaded_env = CliConfig.load(cfg_file)
                self.assertEqual(loaded_env.host, "10.0.0.99")
                self.assertEqual(loaded_env.source, "modbus")
                self.assertIs(loaded_env.pragmatapro, False)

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
                for line in rendered.splitlines():
                    self.assertEqual(vis_len(line), width, f"PragmataPro width mismatch at {width}: {line!r}")

        err_pp = render_error_panel("Connection failed", width=90, color=True, pragmatapro=True)
        self.assertIn("\uf057", err_pp)
        for line in err_pp.splitlines():
            self.assertEqual(vis_len(line), 90)


if __name__ == "__main__":
    unittest.main()
