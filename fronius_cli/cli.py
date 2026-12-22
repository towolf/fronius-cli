"""Command-line entry point for fronius-cli."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Sequence

from fronius_cli import __version__
from fronius_cli.cache import default_cache_path
from fronius_cli.collector import CollectionError, Collector
from fronius_cli.config import (
    VALID_SCHEMES,
    VALID_SOURCES,
    CliConfig,
    default_config_path,
    parse_mppt_kwp,
)
from fronius_cli.display import (
    render_compact,
    render_config_panel,
    render_dashboard,
    render_error_panel,
    supports_color,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fronius",
        description="Terminal dashboard for Fronius Symo GEN24 Plus inverters & BYD HV batteries.",
        epilog=(
            "Examples:\n"
            "  fronius 192.168.1.50 --source both --save-config   Save settings & show dashboard\n"
            "  fronius                                            Quick snapshot using saved config\n"
            "  fronius -w                                         Live dashboard every 2s\n"
            "  fronius -c                                         Compact summary\n"
            "  fronius --timing                                   Show per-call latency breakdown\n"
            "  fronius --json                                     Output machine-readable JSON"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "host",
        nargs="?",
        help="Inverter IP address, hostname, or URL (overrides config & FRONIUS_HOST)",
    )
    parser.add_argument(
        "-w",
        "--watch",
        action="store_true",
        help="Continuously refresh the dashboard (Ctrl+C to exit)",
    )
    parser.add_argument(
        "-i",
        "--interval",
        type=float,
        default=None,
        help="Refresh interval in seconds for --watch mode (default: 2.0)",
    )
    parser.add_argument(
        "--solar-interval",
        type=float,
        default=None,
        help="Solar API metadata refresh interval in seconds for --source both --watch (default: 60.0)",
    )
    parser.add_argument(
        "-c",
        "--compact",
        action="store_true",
        help="Render a compact single-panel summary",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print JSON output (NDJSON stream when combined with --watch)",
    )
    parser.add_argument(
        "--source",
        choices=VALID_SOURCES,
        default=None,
        help="Data source: auto (default), solar-api, modbus, or both (fast hybrid)",
    )
    parser.add_argument("--modbus-port", type=int, default=None, help="Modbus TCP port (default: 502)")
    parser.add_argument("--inverter-unit-id", type=int, default=None, help="Modbus inverter unit ID (default: 1)")
    parser.add_argument("--meter-unit-id", type=int, default=None, help="Modbus Smart Meter unit ID, or 0 to skip (default: 200)")
    parser.add_argument("--device-id", type=int, default=None, help="Solar API inverter DeviceId (default: 1)")
    parser.add_argument("--scheme", choices=VALID_SCHEMES, default=None, help="HTTP scheme for Solar API (default: http)")
    parser.add_argument("--timeout", type=float, default=None, help="Network timeout in seconds (default: 4.0)")
    parser.add_argument("--timing", action="store_true", help="Display per-call latency breakdown")
    parser.add_argument("--no-cache", action="store_true", help="Bypass on-disk SunSpec/metadata cache")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    parser.add_argument(
        "--pragmatapro",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable PragmataPro special glyphs, capsule bars, Powerline pills & ligatures",
    )
    parser.add_argument(
        "--mppt-kwp",
        type=str,
        default=None,
        help="Comma-separated installed peak power in kWp per MPPT (e.g. 5.915,5.005)",
    )
    parser.add_argument("--config", type=Path, default=None, help=f"Config file path (default: {default_config_path()})")
    parser.add_argument("--save-config", action="store_true", help="Save resolved connection settings to config file")
    parser.add_argument("--show-config", action="store_true", help="Display resolved configuration and exit")
    parser.add_argument("--version", action="version", version=f"fronius-cli {__version__}")
    return parser


def resolve_config(args: argparse.Namespace) -> CliConfig:
    cfg = CliConfig.load(args.config)
    for attr in (
        "host",
        "source",
        "modbus_port",
        "inverter_unit_id",
        "meter_unit_id",
        "device_id",
        "scheme",
        "timeout",
        "interval",
        "solar_interval",
        "pragmatapro",
    ):
        val = getattr(args, attr)
        if val is not None:
            setattr(cfg, attr, val.strip() if isinstance(val, str) else val)
    if args.mppt_kwp is not None:
        cfg.mppt_kwp = parse_mppt_kwp(args.mppt_kwp)
    return cfg


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = resolve_config(args)
    except ValueError as exc:
        print(f"Error: invalid --mppt-kwp value ({exc}). Example: --mppt-kwp 5.915,5.005", file=sys.stderr)
        return 2
    config_path = args.config or default_config_path()
    use_color = (not args.no_color) and supports_color(sys.stdout)
    err_color = (not args.no_color) and supports_color(sys.stderr)

    if args.interval is not None and args.interval <= 0:
        print("Error: --interval must be greater than 0.", file=sys.stderr)
        return 2
    if args.solar_interval is not None and args.solar_interval < 0:
        print("Error: --solar-interval must be 0 or greater.", file=sys.stderr)
        return 2
    if args.timeout is not None and args.timeout <= 0:
        print("Error: --timeout must be greater than 0.", file=sys.stderr)
        return 2

    if args.save_config:
        if not cfg.host:
            print("Error: provide a host to save, e.g. `fronius 192.168.1.50 --save-config`.", file=sys.stderr)
            return 2
        saved = cfg.save(config_path)
        if not args.as_json:
            print(f"Saved configuration to {saved}", file=sys.stderr)

    if args.show_config:
        print(render_config_panel(cfg, config_path, default_cache_path(), color=use_color))
        return 0

    if not cfg.host:
        print(
            "No inverter host configured.\n"
            "Pass your GEN24 IP or hostname, e.g.:\n"
            "  fronius 192.168.1.50 --source both --save-config",
            file=sys.stderr,
        )
        return 2

    def render_frame(collector: Collector, *, watch: bool, tick: int = 0) -> str:
        interval = cfg.interval if watch else None
        try:
            snap = collector.fetch_snapshot()
        except CollectionError as exc:
            return render_error_panel(
                str(exc),
                solar_error=exc.solar_error,
                modbus_error=exc.modbus_error,
                host=cfg.host,
                color=use_color,
                pragmatapro=cfg.pragmatapro,
            )
        if args.compact:
            return render_compact(
                snap,
                watch_interval=interval,
                color=use_color,
                show_timing=args.timing,
                pragmatapro=cfg.pragmatapro,
                tick=tick,
            )
        return render_dashboard(
            snap,
            watch_interval=interval,
            color=use_color,
            show_timing=args.timing,
            pragmatapro=cfg.pragmatapro,
            tick=tick,
        )

    with Collector(
        cfg,
        compact=args.compact,
        use_cache=not args.no_cache,
        keep_alive=args.watch,
    ) as collector:
        # JSON mode (one-shot or NDJSON stream)
        if args.as_json:
            if not args.watch:
                try:
                    snap = collector.fetch_snapshot()
                except CollectionError as exc:
                    print(
                        json.dumps({"error": str(exc), "solar_error": exc.solar_error, "modbus_error": exc.modbus_error}),
                        file=sys.stderr,
                    )
                    return 1
                print(json.dumps(snap.to_dict(include_timings=args.timing), indent=2))
                return 0

            try:
                while True:
                    try:
                        snap = collector.fetch_snapshot()
                        print(json.dumps(snap.to_dict(include_timings=args.timing)), flush=True)
                    except CollectionError as exc:
                        print(
                            json.dumps({"error": str(exc), "solar_error": exc.solar_error, "modbus_error": exc.modbus_error}),
                            file=sys.stderr,
                            flush=True,
                        )
                    time.sleep(cfg.interval)
            except KeyboardInterrupt:
                return 0

        # Terminal UI: one-shot
        if not args.watch:
            try:
                snap = collector.fetch_snapshot()
            except CollectionError as exc:
                print(
                    render_error_panel(
                        str(exc),
                        solar_error=exc.solar_error,
                        modbus_error=exc.modbus_error,
                        host=cfg.host,
                        color=err_color,
                        pragmatapro=cfg.pragmatapro,
                    ),
                    file=sys.stderr,
                )
                return 1
            if args.compact:
                print(render_compact(snap, color=use_color, show_timing=args.timing, pragmatapro=cfg.pragmatapro))
            else:
                print(render_dashboard(snap, color=use_color, show_timing=args.timing, pragmatapro=cfg.pragmatapro))
            return 0

        # Terminal UI: live --watch loop with persistent connections
        is_tty = sys.stdout.isatty()
        tick = 0
        try:
            if is_tty:
                sys.stdout.write("\x1b[?25l\x1b[2J")
            while True:
                frame = render_frame(collector, watch=True, tick=tick)
                if is_tty:
                    sys.stdout.write("\x1b[H" + frame + "\x1b[J\n")
                    sys.stdout.flush()
                else:
                    print(frame, flush=True)
                tick += 1
                time.sleep(cfg.interval)
        except KeyboardInterrupt:
            return 0
        finally:
            if is_tty:
                sys.stdout.write("\x1b[?25h")
                sys.stdout.flush()

    return 0
