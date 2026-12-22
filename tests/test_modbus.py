"""Tests for pure-Python SunSpec Modbus TCP client (Float and Int+SF maps)."""

from __future__ import annotations

import socketserver
import struct
import tempfile
import threading
import unittest
from pathlib import Path

from fronius_cli.cache import DiskCache
from fronius_cli.modbus_client import (
    SUNSPEC_BASE_ADDR,
    SUNSPEC_END_MODEL,
    SUNSPEC_MAGIC,
    ModbusError,
    SunSpecModbusClient,
)


def _str_regs(text: str, reg_count: int) -> list[int]:
    raw = text.encode("ascii")[: reg_count * 2].ljust(reg_count * 2, b"\x00")
    return list(struct.unpack(f">{reg_count}H", raw))


def _f32_regs(val: float) -> list[int]:
    return list(struct.unpack(">HH", struct.pack(">f", val)))


def _u32_regs(val: int) -> list[int]:
    return [(val >> 16) & 0xFFFF, val & 0xFFFF]


def _u64_regs(val: int) -> list[int]:
    return [
        (val >> 48) & 0xFFFF,
        (val >> 32) & 0xFFFF,
        (val >> 16) & 0xFFFF,
        val & 0xFFFF,
    ]


def _i16_reg(val: int) -> int:
    return val & 0xFFFF


def _build_common_model(mn: str, md: str, vr: str, sn: str) -> list[int]:
    regs = [0] * 65
    regs[0:16] = _str_regs(mn, 16)
    regs[16:32] = _str_regs(md, 16)
    regs[40:48] = _str_regs(vr, 8)
    regs[48:64] = _str_regs(sn, 16)
    regs[64] = 1
    return regs


def _build_model_160_gen24() -> list[int]:
    fixed = [_i16_reg(-2), _i16_reg(-1), _i16_reg(0), _i16_reg(0), 0, 0, 4, 0]

    def mod(mod_id: int, label: str, dca: int, dcv: int, dcw: int, dcwh: int) -> list[int]:
        r = [0] * 20
        r[0] = mod_id
        r[1:9] = _str_regs(label, 8)
        r[9] = dca
        r[10] = dcv
        r[11] = dcw
        r[12:14] = _u32_regs(dcwh)
        return r

    return (
        fixed
        + mod(1, "String 1", 650, 5800, 3770, 17420)
        + mod(2, "String 2", 580, 4150, 2407, 11220)
        + mod(3, "DC Charge", 680, 4120, 2800, 8950)
        + mod(4, "DC Discharge", 0, 4120, 0, 1120)
    )


def _build_model_122() -> list[int]:
    regs = [0xFFFF] * 44
    regs[0] = 7  # PVConn
    regs[1] = 7  # StorConn
    regs[2] = 1  # ECPConn
    regs[3:7] = _u64_regs(12345678)  # ActWh exact 64-bit counter
    regs[42] = 20365  # Ris = 20.365 MOhm
    regs[43] = _i16_reg(3)  # * 10^3
    return regs


def _build_model_123(*, limit_pct: int = 7000, enabled: int = 1) -> list[int]:
    regs = [0xFFFF] * 24
    regs[2] = 1  # Conn
    regs[3] = limit_pct  # WMaxLimPct (scaled by -2 -> 70.00%)
    regs[7] = enabled  # WMaxLim_Ena
    regs[21] = _i16_reg(-2)  # WMaxLimPct_SF
    return regs


def _build_model_124() -> list[int]:
    regs = [0xFFFF] * 24
    regs[0] = 10240
    regs[3] = 0
    regs[5] = 500
    regs[6] = 7640
    regs[8] = 4126
    regs[9] = 4
    regs[10] = _i16_reg(10000)
    regs[11] = _i16_reg(10000)
    regs[15] = 0
    regs[16] = _i16_reg(0)
    regs[19] = _i16_reg(-2)
    regs[20] = _i16_reg(-2)
    regs[22] = _i16_reg(-1)
    regs[23] = _i16_reg(-2)
    return regs


def _build_model_113_float() -> list[int]:
    regs = [0] * 60
    regs[0:2] = _f32_regs(14.5)
    regs[2:4] = _f32_regs(4.8)
    regs[4:6] = _f32_regs(4.9)
    regs[6:8] = _f32_regs(4.8)
    regs[14:16] = _f32_regs(231.2)
    regs[16:18] = _f32_regs(230.5)
    regs[18:20] = _f32_regs(232.0)
    regs[20:22] = _f32_regs(3300.0)
    regs[22:24] = _f32_regs(50.00)
    regs[24:26] = _f32_regs(3340.0)
    regs[26:28] = _f32_regs(90.0)
    regs[28:30] = _f32_regs(99.0)
    regs[30:32] = _f32_regs(28640.0)
    regs[36:38] = _f32_regs(6177.0)
    regs[38:40] = _f32_regs(38.5)
    regs[40:42] = _f32_regs(42.0)
    regs[46] = 4
    return regs


def _build_model_213_float() -> list[int]:
    regs = [0] * 124
    regs[2:4] = _f32_regs(-2.5)
    regs[4:6] = _f32_regs(-2.6)
    regs[6:8] = _f32_regs(-2.7)
    regs[10:12] = _f32_regs(231.2)
    regs[12:14] = _f32_regs(230.5)
    regs[14:16] = _f32_regs(232.0)
    regs[24:26] = _f32_regs(50.00)
    regs[26:28] = _f32_regs(-1800.0)
    regs[28:30] = _f32_regs(-580.0)
    regs[30:32] = _f32_regs(-600.0)
    regs[32:34] = _f32_regs(-620.0)
    regs[50:52] = _f32_regs(0.98)
    regs[58:60] = _f32_regs(12850.0)
    regs[66:68] = _f32_regs(1420.0)
    return regs


def _build_model_103_int() -> list[int]:
    regs = [0xFFFF] * 50
    regs[0] = 1450
    regs[1] = 480
    regs[2] = 490
    regs[3] = 480
    regs[4] = _i16_reg(-2)
    regs[8] = 2312
    regs[9] = 2305
    regs[10] = 2320
    regs[11] = _i16_reg(-1)
    regs[12] = _i16_reg(3300)
    regs[13] = _i16_reg(0)
    regs[14] = 5000
    regs[15] = _i16_reg(-2)
    regs[16] = _i16_reg(3340)
    regs[17] = _i16_reg(0)
    regs[18] = _i16_reg(90)
    regs[19] = _i16_reg(0)
    regs[20] = _i16_reg(9900)
    regs[21] = _i16_reg(-2)
    regs[22:24] = _u32_regs(28640)
    regs[24] = _i16_reg(0)
    regs[29] = _i16_reg(6177)
    regs[30] = _i16_reg(0)
    regs[31] = _i16_reg(385)
    regs[32] = _i16_reg(0x8000)
    regs[35] = _i16_reg(-1)
    regs[36] = 4
    return regs


def _build_model_203_int() -> list[int]:
    regs = [0] * 105
    regs[1] = _i16_reg(-250)
    regs[2] = _i16_reg(-260)
    regs[3] = _i16_reg(-270)
    regs[4] = _i16_reg(-2)
    regs[6] = _i16_reg(2312)
    regs[7] = _i16_reg(2305)
    regs[8] = _i16_reg(2320)
    regs[13] = _i16_reg(-1)
    regs[14] = _i16_reg(5000)
    regs[15] = _i16_reg(-2)
    regs[16] = _i16_reg(-1800)
    regs[17] = _i16_reg(-580)
    regs[18] = _i16_reg(-600)
    regs[19] = _i16_reg(-620)
    regs[20] = _i16_reg(0)
    regs[31] = _i16_reg(980)
    regs[35] = _i16_reg(-3)
    regs[36:38] = _u32_regs(12850)
    regs[44:46] = _u32_regs(1420)
    regs[52] = _i16_reg(0)
    return regs


def _pack_sunspec_chain(models: list[tuple[int, list[int]]]) -> dict[int, int]:
    mem: dict[int, int] = {}
    addr = SUNSPEC_BASE_ADDR
    mem[addr], mem[addr + 1] = SUNSPEC_MAGIC
    addr += 2
    for model_id, data in models:
        mem[addr] = model_id
        mem[addr + 1] = len(data)
        addr += 2
        for reg in data:
            mem[addr] = reg
            addr += 1
    mem[addr] = SUNSPEC_END_MODEL
    mem[addr + 1] = 0
    return mem


class _MockModbusServer:
    def __init__(self, unit_maps: dict[int, dict[int, int]]) -> None:
        self.unit_maps = unit_maps
        self.request_count = 0
        self.connection_count = 0
        self.drop_next_connection = False
        server_ref = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(handler_self):
                server_ref.connection_count += 1
                while True:
                    hdr = handler_self.request.recv(7)
                    if not hdr or len(hdr) < 7:
                        break
                    tx_id, proto, length, unit_id = struct.unpack(">HHHB", hdr)
                    pdu = handler_self.request.recv(length - 1)
                    if not pdu:
                        break
                    if server_ref.drop_next_connection:
                        server_ref.drop_next_connection = False
                        break
                    server_ref.request_count += 1
                    fc = pdu[0]
                    if fc != 3:
                        exc = struct.pack(">HHHBBB", tx_id, proto, 3, unit_id, fc | 0x80, 1)
                        handler_self.request.sendall(exc)
                        continue
                    start, count = struct.unpack(">HH", pdu[1:5])
                    reg_map = server_ref.unit_maps.get(unit_id)
                    if reg_map is None:
                        exc = struct.pack(">HHHBBB", tx_id, proto, 3, unit_id, 0x83, 11)
                        handler_self.request.sendall(exc)
                        continue
                    vals = [reg_map.get(start + i, 0) for i in range(count)]
                    payload = struct.pack(f">BB{count}H", 3, count * 2, *vals)
                    resp = struct.pack(">HHHB", tx_id, proto, len(payload) + 1, unit_id) + payload
                    handler_self.request.sendall(resp)

        class ReusableTCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True

        self._server = ReusableTCPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._server.shutdown()
        self._server.server_close()


class TestSunSpecModbus(unittest.TestCase):
    def test_float_map_inverter_battery_and_meter(self) -> None:
        inv_map = _pack_sunspec_chain(
            [
                (1, _build_common_model("Fronius", "Symo GEN24 10.0 Plus", "1.35.4-1", "34281904")),
                (113, _build_model_113_float()),
                (122, _build_model_122()),
                (123, _build_model_123(limit_pct=7000, enabled=1)),
                (160, _build_model_160_gen24()),
                (124, _build_model_124()),
            ]
        )
        meter_map = _pack_sunspec_chain(
            [
                (1, _build_common_model("Fronius", "Smart Meter TS 65A-3", "1.0", "2410984210")),
                (213, _build_model_213_float()),
            ]
        )

        with _MockModbusServer({1: inv_map, 200: meter_map}) as srv:
            client = SunSpecModbusClient("127.0.0.1", port=srv.port, timeout=2.0, cache=DiskCache(enabled=False))
            snap = client.fetch_snapshot()

        self.assertEqual(snap.sources, ["modbus"])
        self.assertEqual(snap.inverter.model, "Symo GEN24 10.0 Plus")
        self.assertEqual(snap.inverter.firmware, "1.35.4-1")
        self.assertAlmostEqual(snap.inverter.ac_power_w or 0, 3300.0)
        self.assertAlmostEqual(snap.inverter.power_factor or 0, 0.99, places=3)
        self.assertAlmostEqual(snap.inverter.cabinet_temp_c or 0, 38.5)
        self.assertAlmostEqual(snap.inverter.heatsink_temp_c or 0, 42.0)
        # Model 122 overrides Model 113 float32 WH with exact 64-bit ActWh and provides Ris
        self.assertEqual(snap.inverter.energy_total_wh, 12345678.0)
        self.assertAlmostEqual(snap.inverter.insulation_resistance_ohms or 0, 20365000.0)
        self.assertEqual(snap.inverter.pv_conn, 7)
        self.assertEqual(snap.inverter.storage_conn, 7)
        self.assertEqual(snap.inverter.grid_conn, 1)
        # Model 123 active power limit
        self.assertAlmostEqual(snap.inverter.power_limit_pct or 0, 70.0)
        self.assertIs(snap.inverter.power_limit_enabled, True)
        self.assertEqual(snap.inverter.status_text, "Running")
        self.assertEqual(len(snap.inverter.strings), 2)
        self.assertAlmostEqual(snap.inverter.strings[0].power_w or 0, 3770.0)
        self.assertAlmostEqual(snap.inverter.strings[0].energy_total_wh or 0, 17420.0)

        assert snap.battery is not None
        self.assertAlmostEqual(snap.battery.soc_pct or 0, 76.4)
        self.assertAlmostEqual(snap.battery.min_reserve_pct or 0, 5.0)
        self.assertAlmostEqual(snap.battery.power_w or 0, -2800.0)
        self.assertEqual(snap.battery.control_mode, "Auto")
        self.assertIs(snap.battery.grid_charging_allowed, False)
        self.assertAlmostEqual(snap.battery.energy_charged_total_wh or 0, 8950.0)
        self.assertAlmostEqual(snap.battery.energy_discharged_total_wh or 0, 1120.0)

        assert snap.meter is not None
        self.assertEqual(snap.meter.model, "Smart Meter TS 65A-3")
        self.assertAlmostEqual(snap.meter.power_real_w or 0, -1800.0)
        self.assertAlmostEqual(snap.power_flow.load_w or 0, 1500.0)
        self.assertAlmostEqual(snap.power_flow.autonomy_pct or 0, 100.0)

    def test_int_sf_map_and_missing_meter(self) -> None:
        inv_map = _pack_sunspec_chain(
            [
                (1, _build_common_model("Fronius", "Symo GEN24 10.0 Plus", "1.35.4-1", "34281904")),
                (103, _build_model_103_int()),
                (160, _build_model_160_gen24()),
                (124, _build_model_124()),
            ]
        )
        meter_map = _pack_sunspec_chain(
            [
                (1, _build_common_model("Fronius", "Smart Meter TS 65A-3", "1.0", "2410984210")),
                (203, _build_model_203_int()),
            ]
        )

        with _MockModbusServer({1: inv_map, 200: meter_map}) as srv:
            client = SunSpecModbusClient("127.0.0.1", port=srv.port, timeout=2.0, cache=DiskCache(enabled=False))
            snap = client.fetch_snapshot()

        self.assertAlmostEqual(snap.inverter.ac_power_w or 0, 3300.0)
        self.assertAlmostEqual(snap.inverter.cabinet_temp_c or 0, 38.5)
        self.assertIsNone(snap.inverter.heatsink_temp_c)
        assert snap.meter is not None
        self.assertAlmostEqual(snap.meter.power_real_w or 0, -1800.0)
        self.assertAlmostEqual(snap.power_flow.load_w or 0, 1500.0)

        with _MockModbusServer({1: inv_map}) as srv:
            client = SunSpecModbusClient("127.0.0.1", port=srv.port, timeout=2.0, cache=DiskCache(enabled=False))
            snap_no_meter = client.fetch_snapshot()
        self.assertIsNone(snap_no_meter.meter)
        self.assertTrue(any("Smart Meter" in w for w in snap_no_meter.warnings))

    def test_idle_battery_reports_zero_dc_current(self) -> None:
        fixed = [_i16_reg(-2), _i16_reg(-1), _i16_reg(0), _i16_reg(0), 0, 0, 4, 0]

        def mod(mod_id: int, label: str, dca: int, dcv: int, dcw: int, dcwh: int) -> list[int]:
            r = [0] * 20
            r[0] = mod_id
            r[1:9] = _str_regs(label, 8)
            r[9] = dca
            r[10] = dcv
            r[11] = dcw
            r[12:14] = _u32_regs(dcwh)
            return r

        idle_160 = (
            fixed
            + mod(1, "String 1", 0, 0, 0, 17420)
            + mod(2, "String 2", 0, 0, 0, 11220)
            + mod(3, "DC Charge", 0, 4120, 0, 8950)
            + mod(4, "DC Discharge", 0, 4120, 0, 1120)
        )
        inv_map = _pack_sunspec_chain(
            [
                (1, _build_common_model("Fronius", "Symo GEN24 10.0 Plus", "1.35.4-1", "34281904")),
                (113, _build_model_113_float()),
                (160, idle_160),
                (124, _build_model_124()),
            ]
        )
        with _MockModbusServer({1: inv_map}) as srv:
            client = SunSpecModbusClient(
                "127.0.0.1", port=srv.port, meter_unit_id=0, timeout=2.0, cache=DiskCache(enabled=False)
            )
            snap = client.fetch_snapshot()
        assert snap.battery is not None
        self.assertEqual(snap.battery.power_w, 0.0)
        self.assertEqual(snap.battery.current_dc_a, 0.0)

    def test_invalid_magic_raises(self) -> None:
        bad_map = {SUNSPEC_BASE_ADDR: 0x0000, SUNSPEC_BASE_ADDR + 1: 0x0000}
        with _MockModbusServer({1: bad_map}) as srv:
            client = SunSpecModbusClient("127.0.0.1", port=srv.port, timeout=2.0, cache=DiskCache(enabled=False))
            with self.assertRaisesRegex(ModbusError, "SunSpec"):
                client.fetch_snapshot()

    def test_offset_cache_reduces_reads_and_auto_heals(self) -> None:
        float_inv = _pack_sunspec_chain(
            [
                (1, _build_common_model("Fronius", "Symo GEN24 10.0 Plus", "1.35.4-1", "34281904")),
                (113, _build_model_113_float()),
                (160, _build_model_160_gen24()),
                (124, _build_model_124()),
            ]
        )
        float_meter = _pack_sunspec_chain(
            [
                (1, _build_common_model("Fronius", "Smart Meter TS 65A-3", "1.0", "2410984210")),
                (213, _build_model_213_float()),
            ]
        )
        int_inv = _pack_sunspec_chain(
            [
                (1, _build_common_model("Fronius", "Symo GEN24 10.0 Plus", "1.36.0-1", "34281904")),
                (103, _build_model_103_int()),
                (160, _build_model_160_gen24()),
                (124, _build_model_124()),
            ]
        )
        int_meter = _pack_sunspec_chain(
            [
                (1, _build_common_model("Fronius", "Smart Meter TS 65A-3", "1.0", "2410984210")),
                (203, _build_model_203_int()),
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "cache.json"
            with _MockModbusServer({1: float_inv, 200: float_meter}) as srv:
                c1 = SunSpecModbusClient("127.0.0.1", port=srv.port, timeout=2.0, cache=DiskCache(cache_file))
                snap1 = c1.fetch_snapshot()
                self.assertGreater(srv.request_count, 10)
                self.assertIn("modbus.inverter_scan", snap1.timings_ms)

                srv.request_count = 0
                c2 = SunSpecModbusClient("127.0.0.1", port=srv.port, timeout=2.0, cache=DiskCache(cache_file))
                snap2 = c2.fetch_snapshot()
                self.assertEqual(srv.request_count, 4)
                self.assertIn("modbus.inverter_cached", snap2.timings_ms)
                self.assertEqual(snap2.inverter.firmware, "1.35.4-1")

                srv.connection_count = 0
                with SunSpecModbusClient(
                    "127.0.0.1", port=srv.port, timeout=2.0, cache=DiskCache(cache_file), keep_alive=True
                ) as persistent:
                    persistent.fetch_snapshot()
                    persistent.fetch_snapshot()
                    self.assertEqual(srv.connection_count, 1)
                    srv.drop_next_connection = True
                    snap_reconn = persistent.fetch_snapshot()
                    self.assertEqual(srv.connection_count, 2)
                    self.assertIn("modbus.inverter_cached", snap_reconn.timings_ms)

                srv.unit_maps = {1: int_inv, 200: int_meter}
                c3 = SunSpecModbusClient("127.0.0.1", port=srv.port, timeout=2.0, cache=DiskCache(cache_file))
                snap3 = c3.fetch_snapshot()
                self.assertIn("modbus.inverter_scan", snap3.timings_ms)
                self.assertEqual(snap3.inverter.firmware, "1.36.0-1")

                srv.request_count = 0
                c4 = SunSpecModbusClient("127.0.0.1", port=srv.port, timeout=2.0, cache=DiskCache(cache_file))
                snap4 = c4.fetch_snapshot()
                self.assertEqual(srv.request_count, 4)
                self.assertIn("modbus.inverter_cached", snap4.timings_ms)


if __name__ == "__main__":
    unittest.main()
