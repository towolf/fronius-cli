# fronius-cli

A fast, zero-dependency Python 3 terminal dashboard for **Fronius Symo GEN24 Plus** inverters paired with **BYD Battery-Box HV (HVS / HVS+ / HVM)** storage stacks and Fronius Smart Meters.

Uses only Python's standard library (Python 3.11+) — **no virtualenv or `pip install` required**.

## Features

- **Fast hybrid `--source both` (~80 ms network time):** Runs cached SunSpec Modbus TCP in parallel with the two fast Solar API v1 endpoints (`PowerFlow` + `Storage`) so you get every BYD, inverter, 3-phase, Smart Meter, and lifetime counter without hitting the slow GEN24 CGI endpoints.
- **Pure-Python SunSpec Modbus TCP:** Dynamic SunSpec discovery supporting both **Float** (`113` / `213`) and **Int+SF** (`103` / `203`) maps, **Model 160** (PV strings + per-string lifetime kWh + battery charge/discharge lifetime kWh), **Model 124** (BYD min reserve %, control mode, limits), and Smart Meter on Unit ID `200`.
- **Fronius Solar API v1:** HTTP/1.1 keep-alive client with automatic Modbus fallback (`--source auto`), BYD cell temperature & exact capacity/ETA, and `BackupMode`.
- **Zero-dependency terminal UI:** Rounded Unicode box layout with plain monochrome Unicode symbols (no color emojis), smooth 1/8th-cell fractional progress bars, responsive 2-column / 1-column layout, `--compact` mode, `--watch` live refresh with persistent sockets, `--timing`, and `--json` / NDJSON output.
- **Optional PragmataPro mode (`--pragmatapro` / `pragmatapro = true`):** Uses PragmataPro 0.904's native PUA tables — dynamic 10-step charging/discharging battery icons, Weather & Font Awesome monochrome icons (including long flow arrow `U+F178`), capsule progress bars (`U+EE00..05`), Powerline rounded pill badges (`U+E0B4..B7`), and animated watch spinner (`U+EE06..0B`).

## Quick Start (No Virtualenv)

Run directly from this directory:

```bash
./fronius 192.168.1.50 --source both --save-config
```

Or symlink into your `PATH` so you can run `fronius` from anywhere:

```bash
mkdir -p ~/.local/bin
ln -sf "$PWD/fronius" ~/.local/bin/fronius
```

Daily usage:

```bash
fronius                  # One-shot dashboard using saved config
fronius -w               # Live refresh every 2s (reuses TCP/HTTP sockets)
fronius -w -i 5          # Live refresh every 5s
fronius -c               # Compact single-panel summary
fronius --json           # Machine-readable JSON (NDJSON with -w)
fronius --timing         # Show per-call latency breakdown
fronius --no-cache       # Force a fresh SunSpec register scan & metadata refresh
fronius --pragmatapro --save-config   # Enable PragmataPro glyphs, capsule bars & Powerline pills
```

## GEN24 Setup Notes

- **Solar API v1:** GEN24 web UI → **Communication → Solar API** → enable **Activate communication via Solar API**.
- **Modbus TCP:** GEN24 web UI → **Communication → Modbus** → enable **Slave as Modbus TCP** (default port `502`, inverter unit ID `1`, Smart Meter unit ID `200`). Both `float` and `int + SF` maps are detected automatically.

## Caching

Static metadata (`GetInverterInfo`, SunSpec Model 1) and discovered SunSpec register offsets are cached at `~/.cache/fronius-cli/cache.json`:
- **Modbus TCP:** Warm runs drop from ~24 SunSpec reads to **4 self-validating reads** (if the register map changes, it automatically rescans).
- **Solar API v1:** Persistent HTTP/1.1 keep-alive connections (`max 2`), 24h cached `GetInverterInfo`, and 2-request fast path for `--compact` and `--source both`.

## Environment Variables

`FRONIUS_HOST`, `FRONIUS_SOURCE`, `FRONIUS_SCHEME`, `FRONIUS_MODBUS_PORT`, `FRONIUS_TIMEOUT`, `FRONIUS_INTERVAL`, `FRONIUS_PRAGMATAPRO`, `NO_COLOR`.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Provenance

This CLI was built tool-assisted with Gemini Neon.
