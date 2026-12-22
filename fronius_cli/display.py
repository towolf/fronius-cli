"""Zero-dependency ANSI + Unicode box-drawing terminal renderer for fronius-cli.

Default mode uses strictly plain monochrome Unicode characters (no color emojis).
Enabling `pragmatapro=True` activates PragmataPro 0.904 special tables:
- Dynamic 10-step Material Design battery & charging icons (U+F0079..U+F008E)
- Monochrome Weather Icons & Font Awesome glyphs (U+E30D, U+E32B, U+E350, U+F015, ...)
- Capsule progress bars (U+EE00..U+EE05) & watch spinner (U+EE06..U+EE0B)
- Powerline rounded pill badges (U+E0B6/U+E0B4, U+E0B7/U+E0B5)
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fronius_cli.config import CliConfig
from fronius_cli.models import (
    BatteryInfo,
    DeviceStatus,
    InverterInfo,
    MeterInfo,
    ServiceEvent,
    SystemSnapshot,
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_CODES: dict[str, str] = {
    "reset": "0",
    "bold": "1",
    "dim": "2",
    "reverse": "7",
    "black": "30",
    "red": "31",
    "green": "32",
    "yellow": "33",
    "blue": "34",
    "magenta": "35",
    "cyan": "36",
    "white": "37",
    "gray": "90",
    "bright_red": "91",
    "bright_green": "92",
    "bright_yellow": "93",
    "bright_blue": "94",
    "bright_magenta": "95",
    "bright_cyan": "96",
    "bright_white": "97",
    "on_red": "41",
    "on_green": "42",
    "on_yellow": "43",
    "on_cyan": "46",
    "on_gray": "100",
}

# Smooth 1/8th-cell fractional blocks for plain Unicode bars
_FRAC_BLOCKS = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")

# PragmataPro / Nerd Fonts PUA capsule bar (U+EE00..U+EE05) & spinner (U+EE06..U+EE0B)
_PP_BAR_EMPTY = ("\uee00", "\uee01", "\uee02")
_PP_BAR_FULL = ("\uee03", "\uee04", "\uee05")
_PP_SPINNER = ("\uee06", "\uee07", "\uee08", "\uee09", "\uee0a", "\uee0b")

# Powerline rounded pill caps (PragmataPro U+E0B4..U+E0B7)
_PL_LEFT_SOLID = "\ue0b6"
_PL_RIGHT_SOLID = "\ue0b4"
_PL_LEFT_THIN = "\ue0b7"
_PL_RIGHT_THIN = "\ue0b5"

# Material Design 10-step battery icons (verified adv=1024 in PragmataPro 0.904)
_PP_BATT_LEVELS = (
    "\U000f008e",  # outline (<5%)
    "\U000f007a",  # 10%
    "\U000f007b",  # 20%
    "\U000f007c",  # 30%
    "\U000f007d",  # 40%
    "\U000f007e",  # 50%
    "\U000f007f",  # 60%
    "\U000f0080",  # 70%
    "\U000f0081",  # 80%
    "\U000f0082",  # 90%
    "\U000f0079",  # 100%
)

_PP_BATT_CHARGING = (
    (25.0, "\U000f0086"),  # charging-20
    (35.0, "\U000f0087"),  # charging-30
    (50.0, "\U000f0088"),  # charging-40
    (70.0, "\U000f0089"),  # charging-60
    (85.0, "\U000f008a"),  # charging-80
    (95.0, "\U000f008b"),  # charging-90
    (101.0, "\U000f0085"),  # charging-100
)


@dataclass(frozen=True)
class _Glyphs:
    pragmatapro: bool
    sun: str
    moon: str
    battery_default: str
    home: str
    grid: str
    meter: str
    totals: str
    temp: str
    timing: str
    event: str
    ok: str
    info: str
    warn: str
    err: str
    arrow: str
    refresh: str


_PLAIN_GLYPHS = _Glyphs(
    pragmatapro=False,
    sun="\u263c",        # ☼ WHITE SUN WITH RAYS (plain monochrome)
    moon="\u263e",       # ☾ LAST QUARTER MOON
    battery_default="\u2393",  # ⎓ IEC DIRECT CURRENT SYMBOL
    home="\u2302",       # ⌂ HOUSE
    grid="\u2301",       # ⌁ ELECTRIC ARROW
    meter="\u223f",      # ∿ SINE WAVE (AC)
    totals="\u2211",     # ∑ SUMMATION
    temp="",             # clean numeric °C without clutter
    timing="\u25f7",     # ◷ CLOCK QUADRANT
    event="\u25c8",      # ◈ WHITE DIAMOND CONTAINING BLACK SMALL DIAMOND
    ok="\u2713",         # ✓ CHECK MARK
    info="\u25cb",       # ○ WHITE CIRCLE
    warn="\u25b3",       # △ WARNING TRIANGLE
    err="\u00d7",        # × CROSS
    arrow="\u279c",      # ➜ HEAVY ROUND-TIPPED RIGHTWARDS ARROW
    refresh="\u21bb",    # ↻
)

_PRAGMATAPRO_GLYPHS = _Glyphs(
    pragmatapro=True,
    sun="\ue30d",        # Weather Icons day-sunny
    moon="\ue32b",       # Weather Icons night
    battery_default="\U000f0079",  # MDI battery
    home="\uf015",       # Font Awesome home
    grid="\uf0e7",       # Font Awesome bolt
    meter="\uf1e6",      # Font Awesome plug
    totals="\uf080",     # Font Awesome bar-chart
    temp="\ue350 ",      # Weather Icons thermometer
    timing="\uf017",     # Font Awesome clock
    event="\uf0f3",      # Font Awesome bell
    ok="\uf058",         # Font Awesome check-circle
    info="\uf05a",       # Font Awesome info-circle
    warn="\uf071",       # Font Awesome warning
    err="\uf057",        # Font Awesome times-circle
    arrow="\uf178",      # Font Awesome long-arrow-right
    refresh="\u21bb",    # overridden by animated U+EE06..U+EE0B spinner in watch mode
)


def _glyphs(pragmatapro: bool) -> _Glyphs:
    return _PRAGMATAPRO_GLYPHS if pragmatapro else _PLAIN_GLYPHS


def _battery_icon(batt: BatteryInfo | None, g: _Glyphs) -> str:
    if not g.pragmatapro:
        return g.battery_default
    if batt is None or batt.soc_pct is None:
        return "\U000f008e"
    soc = max(0.0, min(100.0, batt.soc_pct))
    if batt.power_w is not None and batt.power_w <= -30.0:
        for threshold, icon in _PP_BATT_CHARGING:
            if soc < threshold:
                return icon
        return "\U000f0085"
    if soc < 5.0:
        return _PP_BATT_LEVELS[0]
    idx = min(10, max(1, int((soc + 5.0) // 10.0)))
    return _PP_BATT_LEVELS[idx]


def supports_color(stream: object = None) -> bool:
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    target = stream if stream is not None else sys.stdout
    isatty = getattr(target, "isatty", None)
    return bool(isatty and isatty())


def terminal_width(default: int = 100) -> int:
    try:
        return max(60, shutil.get_terminal_size((default, 24)).columns)
    except OSError:
        return default


class _Stylist:
    """Minimal ANSI color/style helper with automatic NO_COLOR / non-TTY support."""

    def __init__(self, color: bool = True) -> None:
        self.color = color

    def __call__(self, text: str, *styles: str) -> str:
        if not self.color or not styles or not text:
            return text
        codes = [_CODES[s] for s in styles if s in _CODES]
        if not codes:
            return text
        return f"\x1b[{';'.join(codes)}m{text}\x1b[0m"


def vis_len(text: str) -> int:
    """Visible terminal cell width, ignoring ANSI escape sequences."""
    plain = _ANSI_RE.sub("", text)
    width = 0
    for ch in plain:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _truncate(text: str, max_w: int) -> str:
    """Truncate ANSI-styled text to at most `max_w` visible cells."""
    if max_w <= 0:
        return ""
    if vis_len(text) <= max_w:
        return text
    target = max(0, max_w - 1)
    out: list[str] = []
    w = 0
    i = 0
    n = len(text)
    has_ansi = False
    while i < n:
        if text[i] == "\x1b":
            m = _ANSI_RE.match(text, i)
            if m:
                out.append(m.group(0))
                has_ansi = True
                i = m.end()
                continue
        ch = text[i]
        cw = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if w + cw > target:
            break
        out.append(ch)
        w += cw
        i += 1
    out.append("…")
    if has_ansi:
        out.append("\x1b[0m")
    return "".join(out)


def _pad_right(text: str, width: int) -> str:
    clipped = _truncate(text, width)
    return clipped + " " * max(0, width - vis_len(clipped))


def _pad_left(text: str, width: int) -> str:
    clipped = _truncate(text, width)
    return " " * max(0, width - vis_len(clipped)) + clipped


def _center(text: str, width: int) -> str:
    clipped = _truncate(text, width)
    rem = max(0, width - vis_len(clipped))
    left = rem // 2
    return (" " * left) + clipped + (" " * (rem - left))


def _lr_line(left: str, right: str, width: int) -> list[str]:
    lw, rw = vis_len(left), vis_len(right)
    if lw + rw + 2 <= width:
        return [left + (" " * (width - lw - rw)) + right]
    if lw + rw + 1 <= width:
        return [left + " " + right]
    return [_pad_right(left, width), _pad_left(right, width)]


def _box(
    lines: list[str],
    width: int,
    *,
    st: _Stylist,
    title: str = "",
    subtitle: str = "",
    border: str = "gray",
    pad: int = 1,
) -> list[str]:
    """Draw a rounded Unicode box of exact column `width`."""
    inner = max(1, width - 2)
    content_w = max(1, inner - 2 * pad)
    pad_s = " " * pad
    vbar = st("│", border)

    if title:
        t_clip = _truncate(title, max(1, inner - 4))
        rem = max(0, inner - (vis_len(t_clip) + 2))
        l_dash = rem // 2
        top = st("╭" + "─" * l_dash + " ", border) + t_clip + st(" " + "─" * (rem - l_dash) + "╮", border)
    else:
        top = st("╭" + "─" * inner + "╮", border)

    if subtitle:
        s_clip = _truncate(subtitle, max(1, inner - 4))
        rem = max(0, inner - (vis_len(s_clip) + 2))
        l_dash = rem // 2
        bot = st("╰" + "─" * l_dash + " ", border) + s_clip + st(" " + "─" * (rem - l_dash) + "╯", border)
    else:
        bot = st("╰" + "─" * inner + "╯", border)

    body = [f"{vbar}{pad_s}{_pad_right(line, content_w)}{pad_s}{vbar}" for line in lines]
    return [top, *body, bot]


def _hstack(boxes: list[tuple[list[str], str]], widths: list[int], st: _Stylist, gap: int = 1) -> list[str]:
    """Place bordered boxes side by side, stretching shorter boxes so bottom borders align."""
    max_h = max(len(b[0]) for b in boxes)
    stretched: list[list[str]] = []
    for (lines, border), w in zip(boxes, widths):
        if len(lines) < max_h and len(lines) >= 2:
            blank = st("│", border) + (" " * (w - 2)) + st("│", border)
            lines = lines[:-1] + [blank] * (max_h - len(lines)) + [lines[-1]]
        stretched.append(lines)
    sep = " " * gap
    return [sep.join(row) for row in zip(*stretched)]


def _split_widths(total: int, count: int, gap: int = 1) -> list[int]:
    avail = total - gap * (count - 1)
    base, rem = divmod(avail, count)
    return [base + (1 if i < rem else 0) for i in range(count)]


def _bottom_row_widths(total: int, gap: int = 1) -> list[int]:
    """Allocate 3-column bottom-row widths: compact Meter & Totals, generous Events."""
    avail = total - gap * 2
    meter_w = min(44, max(40, int(avail * 0.25)))
    totals_w = min(36, max(34, int(avail * 0.19)))
    events_w = max(56, avail - meter_w - totals_w)
    return [meter_w, totals_w, events_w]


def _kv_lines(rows: list[tuple[str, str]], width: int, st: _Stylist) -> list[str]:
    out: list[str] = []
    for k, v in rows:
        out.extend(_lr_line(st(k, "dim"), v, width))
    return out


def _table_lines(
    headers: list[str],
    rows: list[list[str]],
    right_align: list[bool],
    width: int,
    st: _Stylist,
) -> list[str]:
    ncols = len(headers)
    col_w = [vis_len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            col_w[i] = max(col_w[i], vis_len(cell))

    min_gap = 2
    total_min = sum(col_w) + min_gap * (ncols - 1)
    if total_min <= width and ncols > 1:
        extra = width - total_min
        per_gap, rem = divmod(extra, ncols - 1)
        gaps = [min_gap + per_gap + (1 if i < rem else 0) for i in range(ncols - 1)]
    else:
        gaps = [1] * (ncols - 1)

    def fmt_row(cells: list[str]) -> str:
        parts = [
            _pad_left(cell, col_w[i]) if right_align[i] else _pad_right(cell, col_w[i])
            for i, cell in enumerate(cells)
        ]
        line = parts[0]
        for g, p in zip(gaps, parts[1:]):
            line += (" " * g) + p
        return _truncate(line, width)

    out = [fmt_row([st(h, "dim") for h in headers]), st("─" * width, "gray")]
    for r in rows:
        out.append(fmt_row(r))
    return out


# ── Value Formatters & Bars ───────────────────────────────────────────────────


def fmt_power(watts: float | None, *, signed: bool = False, precision: int = 2) -> str:
    if watts is None:
        return "—"
    abs_w = abs(watts)
    sign = ""
    if signed:
        if watts > 0.5:
            sign = "+"
        elif watts < -0.5:
            sign = "-"
    elif watts < -0.5:
        sign = "-"
    if abs_w >= 1000.0:
        return f"{sign}{abs_w / 1000.0:.{precision}f} kW"
    return f"{sign}{abs_w:.0f} W"


def fmt_energy(wh: float | None) -> str:
    if wh is None:
        return "—"
    abs_wh = abs(wh)
    if abs_wh >= 1_000_000.0:
        return f"{wh / 1_000_000.0:.2f} MWh"
    if abs_wh >= 1000.0:
        return f"{wh / 1000.0:.2f} kWh"
    return f"{wh:.0f} Wh"


def fmt_num(val: float | None, unit: str = "", precision: int = 1) -> str:
    if val is None:
        return "—"
    return f"{val:.{precision}f} {unit}" if unit else f"{val:.{precision}f}"


def fmt_resistance(ohms: float | None) -> str:
    if ohms is None:
        return "—"
    if ohms >= 1_000_000.0:
        return f"{ohms / 1_000_000.0:.1f} MΩ"
    if ohms >= 1_000.0:
        return f"{ohms / 1_000.0:.0f} kΩ"
    return f"{ohms:.0f} Ω"


def fmt_duration(seconds: int) -> str:
    if seconds < 60:
        return "<1m"
    minutes = seconds // 60
    hours, rem_min = divmod(minutes, 60)
    if hours >= 48:
        days, rem_hr = divmod(hours, 24)
        return f"{days}d {rem_hr}h"
    if hours > 0:
        return f"{hours}h {rem_min:02d}m"
    return f"{rem_min}m"


def _progress_bar(
    pct: float | None,
    width: int,
    st: _Stylist,
    g: _Glyphs,
    *,
    fill_styles: tuple[str, ...] = ("green",),
    thin: bool = False,
) -> str:
    """Render either a PragmataPro capsule bar (U+EE00..05) or fractional/line Unicode bar."""
    if g.pragmatapro and width >= 2:
        filled = 0 if pct is None else int(round((max(0.0, min(100.0, pct)) / 100.0) * width))
        chars: list[str] = []
        for i in range(width):
            pos = 0 if i == 0 else (2 if i == width - 1 else 1)
            if i < filled:
                chars.append(st(_PP_BAR_FULL[pos], *fill_styles))
            else:
                chars.append(st(_PP_BAR_EMPTY[pos], "gray"))
        return "".join(chars)

    if thin:
        if pct is None:
            return st("─" * width, "gray")
        filled = int(round((max(0.0, min(100.0, pct)) / 100.0) * width))
        return st("━" * filled, *fill_styles) + st("─" * (width - filled), "gray")

    # Smooth 1/8th-cell fractional block bar for plain Unicode mode
    if pct is None:
        return st("░" * width, "gray")
    clamped = max(0.0, min(100.0, pct))
    eighths = int(round((clamped / 100.0) * width * 8))
    full_cells, rem = divmod(eighths, 8)
    if full_cells >= width:
        return st("█" * width, *fill_styles)
    part = _FRAC_BLOCKS[rem]
    empty_cells = width - full_cells - (1 if part else 0)
    return st("█" * full_cells + part, *fill_styles) + st("░" * empty_cells, "gray")


def _pill(label: str, fg_color: str, bg_color: str, st: _Stylist, g: _Glyphs) -> str:
    """Render a Powerline rounded pill in PragmataPro mode, or plain dot badge otherwise."""
    if g.pragmatapro:
        if st.color:
            return st(_PL_LEFT_SOLID, fg_color) + st(f" {label} ", "bold", "reverse", fg_color) + st(_PL_RIGHT_SOLID, fg_color)
        return f"[{label}]"
    return st(f"● {label}", "bold", fg_color)


def _soc_styles(soc: float | None) -> tuple[str, ...]:
    if soc is None:
        return ("dim",)
    if soc <= 15.0:
        return ("bold", "red")
    if soc <= 35.0:
        return ("bold", "yellow")
    return ("bold", "green")


def _temp_styles(temp_c: float | None) -> tuple[str, ...]:
    if temp_c is None:
        return ("dim",)
    if temp_c >= 45.0 or temp_c <= 5.0:
        return ("bold", "red")
    if temp_c >= 35.0 or temp_c <= 12.0:
        return ("yellow",)
    return ("green",)


def _iso_styles(ohms: float | None) -> tuple[str, ...]:
    if ohms is None:
        return ("dim",)
    if ohms < 1_000_000.0:
        return ("bold", "red")
    if ohms < 2_000_000.0:
        return ("yellow",)
    return ("green",)


def _status_badge(inv: InverterInfo, st: _Stylist, g: _Glyphs) -> str:
    status = inv.status_text or "Unknown"
    low = status.lower()
    if low in ("running", "mppt"):
        fg, bg = "green", "on_green"
    elif low in ("error", "fault"):
        fg, bg = "red", "on_red"
    elif low in ("standby", "starting", "startup", "throttled", "service", "bootloading"):
        fg, bg = "yellow", "on_yellow"
    else:
        fg, bg = "gray", "on_gray"
    badge = _pill(status.upper(), fg, bg, st, g)
    if inv.error_code:
        badge += " " + st(f"(Err {inv.error_code})", "bold", "red")
    return badge


def _source_label(snapshot: SystemSnapshot, st: _Stylist, g: _Glyphs) -> str:
    srcs = set(snapshot.sources)
    if srcs == {"solar_api", "modbus"}:
        label, color = "Solar API + Modbus", "cyan"
    elif "modbus" in srcs:
        label = "Modbus TCP · Fallback" if snapshot.fallback_used else "Modbus TCP"
        color = "yellow" if snapshot.fallback_used else "cyan"
    else:
        label, color = "Solar API v1", "cyan"
    if g.pragmatapro:
        return st(_PL_LEFT_THIN, "gray") + st(label, color) + st(_PL_RIGHT_THIN, "gray")
    return st(label, color)


def _refresh_indicator(watch_interval: float | None, tick: int, st: _Stylist, g: _Glyphs) -> str:
    if watch_interval is None:
        return ""
    if g.pragmatapro:
        spin = _PP_SPINNER[tick % len(_PP_SPINNER)]
        return " " + st(f"{spin} {watch_interval:g}s", "cyan")
    return st(f" {g.refresh}{watch_interval:g}s", "dim", "cyan")


# ── Dashboard Panels ──────────────────────────────────────────────────────────


def _header_panel(
    snapshot: SystemSnapshot,
    width: int,
    st: _Stylist,
    g: _Glyphs,
    watch_interval: float | None,
    tick: int,
) -> list[str]:
    inv = snapshot.inverter
    pv_active = (snapshot.power_flow.pv_w or 0.0) > 5.0
    title = inv.model or "Fronius GEN24 Inverter"
    if inv.manufacturer and inv.manufacturer.lower() not in title.lower():
        title = f"{inv.manufacturer} {title}"

    icon = st(g.sun, "bold", "yellow") if pv_active else st(g.moon, "dim", "cyan")
    left = icon + " " + st(title, "bold", "white")
    if inv.name and inv.name.lower() not in title.lower() and width >= 100:
        left += st(f" ({inv.name})", "dim")
    left += "  " + _status_badge(inv, st, g)
    if snapshot.power_flow.backup_mode:
        left += "  " + _pill("BACKUP", "yellow", "on_yellow", st, g)
    if inv.power_limit_enabled:
        lim_lbl = f"LIMIT {inv.power_limit_pct:.0f}%" if inv.power_limit_pct is not None else "LIMIT"
        left += "  " + _pill(lim_lbl, "yellow", "on_yellow", st, g)

    right = (
        _source_label(snapshot, st, g)
        + st(f" · {snapshot.host}", "dim")
        + st(f" · {snapshot.timestamp.strftime('%H:%M:%S')}", "white")
        + _refresh_indicator(watch_interval, tick, st, g)
    )
    return _box(_lr_line(left, right, width - 4), width, st=st, border="bright_blue")


def _flow_panel(snapshot: SystemSnapshot, width: int, st: _Stylist, g: _Glyphs) -> list[str]:
    pf = snapshot.power_flow
    inv = snapshot.inverter
    batt = snapshot.battery
    inner_w = width - 4
    narrow = width < 96
    card_ws = _split_widths(inner_w, 4, gap=1)

    pv_active = (pf.pv_w or 0.0) > 5.0
    pv_icon = g.sun if pv_active else g.moon

    # 1. PV Solar card
    pv_val = st(fmt_power(pf.pv_w), "bold", "yellow") if pv_active else st(fmt_power(pf.pv_w), "dim")
    if inv.strings:
        if narrow:
            pv_sub1 = st(" + ".join(f"{(s.power_w or 0) / 1000:.1f}" for s in inv.strings[:2]) + " kW", "dim")
        else:
            pv_sub1 = st(" · ".join(f"S{s.index} {fmt_power(s.power_w, precision=1)}" for s in inv.strings[:2]), "dim")
    else:
        pv_sub1 = st("Generating" if pv_active else "Night / Idle", "dim")
    if inv.rated_power_w and pf.pv_w is not None and inv.rated_power_w > 0:
        pv_sub2 = st(f"{(pf.pv_w / inv.rated_power_w) * 100:.0f}% of {inv.rated_power_w / 1000:.0f} kW", "dim")
    else:
        pv_sub2 = st("DC Input", "dim")
    pv_border = "yellow" if pv_active else "gray"
    c_pv = _box(
        [_center(x, card_ws[0] - 2) for x in (pv_val, pv_sub1, pv_sub2)],
        card_ws[0],
        st=st,
        title=st(f"{pv_icon} PV Solar", "bold", "yellow" if pv_active else "dim"),
        border=pv_border,
        pad=0,
    )

    # 2. Battery card
    b_icon = _battery_icon(batt, g)
    if batt is not None:
        b_state = batt.inferred_state()
        if pf.battery_charge_w >= 30:
            b_val = st(f"▼ {fmt_power(pf.battery_charge_w)}", "bold", "cyan")
            b_border = "cyan"
        elif pf.battery_discharge_w >= 30:
            b_val = st(f"▲ {fmt_power(pf.battery_discharge_w)}", "bold", "bright_green")
            b_border = "green"
        else:
            b_val = st(fmt_power(abs(batt.power_w or 0.0)), "dim")
            b_border = "gray"
        bar_w = 6 if narrow else 10
        soc_fmt = f"{batt.soc_pct:.0f}%" if (narrow and batt.soc_pct is not None) else (
            f"{batt.soc_pct:.1f}%" if batt.soc_pct is not None else "—"
        )
        b_sub1 = _progress_bar(batt.soc_pct, bar_w, st, g, fill_styles=_soc_styles(batt.soc_pct)) + " " + st(
            soc_fmt, *_soc_styles(batt.soc_pct)
        )
        b_sub2 = st(b_state, "dim")
        b_label = "BYD" if (batt.manufacturer and "byd" in batt.manufacturer.lower()) else "Battery"
        b_title = st(f"{b_icon} {b_label}", "bold", "cyan")
    else:
        b_val, b_sub1, b_sub2, b_border = st("—", "dim"), st("Not detected", "dim"), "", "gray"
        b_title = st(f"{b_icon} Battery", "dim")
    c_batt = _box(
        [_center(x, card_ws[1] - 2) for x in (b_val, b_sub1, b_sub2)],
        card_ws[1],
        st=st,
        title=b_title,
        border=b_border,
        pad=0,
    )

    # 3. Home Load card
    l_val = st(fmt_power(pf.load_w), "bold", "magenta")
    if pf.autonomy_pct is not None:
        l_sub1 = st(f"{pf.autonomy_pct:.0f}% autonomy", "green" if pf.autonomy_pct >= 80 else "dim")
    else:
        l_sub1 = st("Active load", "dim")
    c_load = _box(
        [_center(x, card_ws[2] - 2) for x in (l_val, l_sub1, st("Consumption", "dim"))],
        card_ws[2],
        st=st,
        title=st(f"{g.home} Home", "bold", "magenta"),
        border="magenta",
        pad=0,
    )

    # 4. Grid card
    if pf.grid_w is None:
        g_val, g_sub1, g_border = st("—", "dim"), st("No meter", "dim"), "gray"
    elif pf.grid_export_w >= 15:
        g_val, g_sub1, g_border = st(f"▲ {fmt_power(pf.grid_export_w)}", "bold", "green"), st("Exporting", "green"), "green"
    elif pf.grid_import_w >= 15:
        g_val, g_sub1, g_border = st(f"▼ {fmt_power(pf.grid_import_w)}", "bold", "red"), st("Importing", "red"), "red"
    else:
        g_val, g_sub1, g_border = st(fmt_power(abs(pf.grid_w)), "dim"), st("Balanced", "dim"), "gray"
    freq = (snapshot.meter.frequency_hz if snapshot.meter else None) or inv.frequency_hz
    g_sub2 = st(f"{freq:.2f} Hz" if freq is not None else "Grid Point", "dim")
    c_grid = _box(
        [_center(x, card_ws[3] - 2) for x in (g_val, g_sub1, g_sub2)],
        card_ws[3],
        st=st,
        title=st(f"{g.grid} Grid", "bold", "white"),
        border=g_border,
        pad=0,
    )

    lines = _hstack([(c_pv, pv_border), (c_batt, b_border), (c_load, "magenta"), (c_grid, g_border)], card_ws, st)

    # Directional live energy flow ribbon
    srcs: list[str] = []
    sinks: list[str] = []
    if (pf.pv_w or 0.0) >= 15.0:
        srcs.append(st(f"{g.sun} PV {fmt_power(pf.pv_w)}", "bold", "yellow"))
    if pf.battery_discharge_w >= 30.0:
        srcs.append(st(f"{b_icon} Batt {fmt_power(pf.battery_discharge_w)}", "bold", "bright_green"))
    if pf.grid_import_w >= 15.0:
        srcs.append(st(f"{g.grid} Grid {fmt_power(pf.grid_import_w)}", "bold", "red"))

    if pf.battery_charge_w >= 30.0:
        sinks.append(st(f"{b_icon} Batt {fmt_power(pf.battery_charge_w)}", "bold", "cyan"))
    if (pf.load_w or 0.0) >= 10.0:
        sinks.append(st(f"{g.home} Home {fmt_power(pf.load_w)}", "bold", "magenta"))
    if pf.grid_export_w >= 15.0:
        sinks.append(st(f"{g.grid} Grid {fmt_power(pf.grid_export_w)}", "bold", "green"))

    if srcs and sinks:
        ribbon = (
            st(" + ", "dim").join(srcs)
            + st(f"  {g.arrow}  ", "bold", "white")
            + st(" · ", "dim").join(sinks)
        )
    else:
        ribbon = st("System idle — minimal power flow", "dim")
    lines.append(_center(ribbon, inner_w))

    # Autonomy & Self-Consumption bars
    if pf.autonomy_pct is not None or pf.self_consumption_pct is not None:
        rbar_w = 12 if narrow else 20
        aut = (
            st("Autonomy ", "dim")
            + _progress_bar(pf.autonomy_pct, rbar_w, st, g, fill_styles=("green",), thin=True)
            + st(
                f" {pf.autonomy_pct:.0f}%" if pf.autonomy_pct is not None else " —",
                "bold",
                "green" if (pf.autonomy_pct or 0) >= 50 else "white",
            )
        )
        sc = (
            st("Self-Use " if narrow else "Self-Consumption ", "dim")
            + _progress_bar(pf.self_consumption_pct, rbar_w, st, g, fill_styles=("yellow",), thin=True)
            + st(
                f" {pf.self_consumption_pct:.0f}%" if pf.self_consumption_pct is not None else " —",
                "bold",
                "yellow" if (pf.self_consumption_pct or 0) >= 50 else "white",
            )
        )
        half_w = inner_w // 2
        lines.append(_center(aut, half_w) + _center(sc, inner_w - half_w))

    return _box(lines, width, st=st, title=st("Live Energy Flow", "bold", "white"), border="gray")


def _battery_panel(batt: BatteryInfo | None, width: int, st: _Stylist, g: _Glyphs) -> tuple[list[str], str]:
    inner_w = width - 4
    b_icon = _battery_icon(batt, g)
    if batt is None:
        return (
            _box(
                [st("No battery storage reported by inverter.", "dim")],
                width,
                st=st,
                title=st(f"{b_icon} Battery Storage", "bold", "cyan"),
                border="gray",
            ),
            "gray",
        )

    title_name = batt.model or "Battery Storage"
    if batt.manufacturer and batt.manufacturer.lower() not in title_name.lower():
        title_name = f"{batt.manufacturer} {title_name}"

    bar_w = 18 if inner_w < 46 else 22
    soc_line = _progress_bar(batt.soc_pct, bar_w, st, g, fill_styles=_soc_styles(batt.soc_pct))
    if batt.soc_pct is not None:
        soc_line += st(f"  {batt.soc_pct:.1f}%", *_soc_styles(batt.soc_pct))
    stored, cap = batt.stored_energy_wh, batt.usable_capacity_wh
    if stored is not None and cap is not None:
        soc_line += st(f"  ({stored / 1000:.2f} / {cap / 1000:.2f} kWh)", "dim")

    rows: list[tuple[str, str]] = []
    state = batt.inferred_state()
    state_st = ("bold", "cyan") if state == "Charging" else ("bold", "green") if state == "Discharging" else ("white",)
    state_val = st(state, *state_st)
    if (eta := batt.eta_info) is not None:
        state_val += st(f"  (~{fmt_duration(eta[1])} {eta[0]})", "dim")
    rows.append(("State", state_val))

    if batt.power_w is not None:
        if batt.power_w <= -30:
            rows.append(("Power", st(f"Charging {fmt_power(abs(batt.power_w))}", "bold", "cyan")))
        elif batt.power_w >= 30:
            rows.append(("Power", st(f"Discharging {fmt_power(batt.power_w)}", "bold", "bright_green")))
        else:
            rows.append(("Power", st(fmt_power(abs(batt.power_w)), "dim")))

    vi = [x for x in (fmt_num(batt.voltage_dc_v, "V", 1) if batt.voltage_dc_v is not None else None,
                      f"{batt.current_dc_a:+.2f} A" if batt.current_dc_a is not None else None) if x]
    if vi:
        rows.append(("DC Bus", "  ·  ".join(vi)))

    if batt.temperature_c is not None:
        rows.append(("Cell Temp", st(f"{g.temp}{batt.temperature_c:.1f} °C", *_temp_styles(batt.temperature_c))))

    if batt.capacity_max_wh is not None:
        cap_s = fmt_energy(batt.capacity_max_wh)
        if batt.health_pct is not None:
            cap_s += f"  ({batt.health_pct:.0f}% of design)"
        rows.append(("Capacity", cap_s))

    bms = [x for x in (f"mode: {batt.mode}" if batt.mode else None,
                       f"cells: {batt.cell_status_text}" if batt.cell_status_text else None) if x]
    if bms:
        rows.append(("BMS Status", "  ·  ".join(bms)))

    if batt.min_reserve_pct is not None:
        rsv = f"{batt.min_reserve_pct:.1f}%" + (f"  ·  {batt.control_mode}" if batt.control_mode else "")
        rows.append(("Reserve / Ctrl", rsv))

    lims = [x for x in (f"max {fmt_power(batt.max_charge_power_w)}" if batt.max_charge_power_w is not None else None,
                        ("grid charge: on" if batt.grid_charging_allowed else "grid charge: off")
                        if batt.grid_charging_allowed is not None else None) if x]
    if lims:
        rows.append(("Limits", "  ·  ".join(lims)))

    if batt.energy_charged_total_wh is not None or batt.energy_discharged_total_wh is not None:
        rows.append(("Lifetime In / Out", f"{fmt_energy(batt.energy_charged_total_wh)} / {fmt_energy(batt.energy_discharged_total_wh)}"))

    if batt.serial:
        rows.append(("Serial", st(batt.serial, "dim")))

    lines = [soc_line, "", *_kv_lines(rows, inner_w, st)]
    return _box(lines, width, st=st, title=st(f"{b_icon} {title_name}", "bold", "cyan"), border="cyan"), "cyan"


def _inverter_phase_powers(inv: InverterInfo) -> list[float | None]:
    """Return per-phase active power (W), using measured values or estimating from V*I and AC output."""
    phases = inv.phases
    if not phases:
        return []
    if all(p.power_w is not None for p in phases):
        return [p.power_w for p in phases]

    apparent = [
        (p.voltage_v * abs(p.current_a)) if (p.voltage_v is not None and p.current_a is not None) else None
        for p in phases
    ]
    if inv.ac_power_w is not None and all(s is not None for s in apparent):
        s_vals = [s for s in apparent if s is not None]
        s_sum = sum(s_vals)
        if s_sum > 0.0:
            return [
                p.power_w if p.power_w is not None else (inv.ac_power_w * (s / s_sum))
                for p, s in zip(phases, s_vals)
            ]
        return [p.power_w if p.power_w is not None else 0.0 for p in phases]

    pf_mag = abs(inv.power_factor) if (inv.power_factor is not None and abs(inv.power_factor) <= 1.0) else 1.0
    sign = -1.0 if (inv.ac_power_w is not None and inv.ac_power_w < -0.5) else 1.0
    return [
        p.power_w if p.power_w is not None else (sign * s * pf_mag if s is not None else None)
        for p, s in zip(phases, apparent)
    ]


def _inverter_panel(inv: InverterInfo, width: int, st: _Stylist, g: _Glyphs) -> tuple[list[str], str]:
    inner_w = width - 4
    lines: list[str] = []

    if inv.strings:
        has_wh = any(s.energy_total_wh is not None for s in inv.strings)
        has_pct = any(s.power_pct is not None for s in inv.strings)
        compact_tbl = has_wh and has_pct and inner_w < 52
        hdrs = ["MPPT", "Voltage", "Current", "Power"]
        aligns = [False, True, True, True]
        if has_pct:
            hdrs.append("%" if compact_tbl else "% kWp")
            aligns.append(True)
        if has_wh:
            hdrs.append("Total")
            aligns.append(True)
        trows = []
        for s in inv.strings:
            if compact_tbl:
                name = f"S{s.index}"
            else:
                name = s.name.replace("PV String ", "String ") if (has_wh or has_pct) else s.name
            name_cell = st(name, "bold", "yellow")
            if has_pct and s.rated_power_w and s.rated_power_w > 0 and inner_w >= 66:
                name_cell += st(f" ({round(s.rated_power_w / 1000.0, 3):g} kWp)", "dim")
            row = [
                name_cell,
                fmt_num(s.voltage_v, "V", 1),
                fmt_num(s.current_a, "A", 2),
                st(fmt_power(s.power_w), "bold", "yellow"),
            ]
            if has_pct:
                pct = s.power_pct
                if pct is None:
                    row.append(st("—", "dim"))
                else:
                    pct_s = f"{pct:.0f}%" if (compact_tbl or pct >= 99.95) else f"{pct:.1f}%"
                    pct_styles = ("yellow",) if pct >= 0.5 else ("dim",)
                    row.append(st(pct_s, *pct_styles))
            if has_wh:
                row.append(st(fmt_energy(s.energy_total_wh), "dim"))
            trows.append(row)
        lines.extend(_table_lines(hdrs, trows, aligns, inner_w, st))
        lines.append("")

    ac_rows: list[tuple[str, str]] = []
    ac_s = fmt_power(inv.ac_power_w)
    if inv.ac_power_w is not None and inv.rated_power_w and inv.rated_power_w > 0:
        ac_s += f"  ({(inv.ac_power_w / inv.rated_power_w) * 100:.0f}% of {inv.rated_power_w / 1000:.1f} kW)"
    ac_val = st(ac_s, "bold", "white")
    if inv.power_limit_enabled and inv.power_limit_pct is not None:
        ac_val += st(f"  ·  Lim {inv.power_limit_pct:.0f}%", "bold", "yellow")
    ac_rows.append(("AC Output", ac_val))

    sync = [x for x in (
        f"{inv.frequency_hz:.2f} Hz" if inv.frequency_hz is not None else None,
        f"{inv.apparent_power_va:.0f} VA" if inv.apparent_power_va is not None else None,
        f"PF {inv.power_factor:.2f}" if inv.power_factor is not None else None,
    ) if x]
    if sync:
        ac_rows.append(("Grid Sync", "  ·  ".join(sync)))

    temps = [x for x in (
        f"Cab {inv.cabinet_temp_c:.1f}°C" if inv.cabinet_temp_c is not None else None,
        f"Sink {inv.heatsink_temp_c:.1f}°C" if inv.heatsink_temp_c is not None else None,
        f"Amb {inv.ambient_temp_c:.1f}°C" if inv.ambient_temp_c is not None else None,
    ) if x]
    iso_part = (
        st(f"Iso {fmt_resistance(inv.insulation_resistance_ohms)}", *_iso_styles(inv.insulation_resistance_ohms))
        if inv.insulation_resistance_ohms is not None
        else None
    )
    if temps and iso_part:
        ac_rows.append(("Temp / Iso", f"{g.temp}{'  ·  '.join(temps)}" + st("  ·  ", "dim") + iso_part))
    elif temps:
        ac_rows.append(("Temperatures", f"{g.temp}{'  ·  '.join(temps)}"))
    elif iso_part:
        ac_rows.append(("Isolation", iso_part))

    meta = [x for x in (f"FW {inv.firmware}" if inv.firmware else None, f"SN {inv.serial}" if inv.serial else None) if x]
    if meta:
        ac_rows.append(("Device", st("  ·  ".join(meta), "dim")))

    lines.extend(_kv_lines(ac_rows, inner_w, st))

    if inv.phases:
        lines.append("")
        phase_powers = _inverter_phase_powers(inv)
        prows = []
        for p, pw in zip(inv.phases, phase_powers):
            ps = ("cyan",) if (pw is not None and pw < -5.0) else ("white",) if (pw is not None and pw > 5.0) else ("dim",)
            prows.append([
                st(p.phase, "dim"),
                fmt_num(p.voltage_v, "V", 1),
                fmt_num(p.current_a, "A", 2),
                st(fmt_power(pw), *ps),
            ])
        lines.extend(_table_lines(["Phase", "Voltage", "Current", "Power"], prows, [False, True, True, True], inner_w, st))

    return _box(lines, width, st=st, title=st(f"{g.sun} PV Strings & Inverter", "bold", "yellow"), border="yellow"), "yellow"


def _meter_panel(meter: MeterInfo | None, width: int, st: _Stylist, g: _Glyphs) -> tuple[list[str], str]:
    inner_w = width - 4
    if meter is None:
        return (
            _box([st("No Smart Meter telemetry available.", "dim")], width, st=st, title=st(f"{g.meter} Smart Meter", "bold", "white"), border="gray"),
            "gray",
        )

    title = meter.model or "Smart Meter"
    if meter.manufacturer and meter.manufacturer.lower() not in title.lower():
        title = f"{meter.manufacturer} {title}"

    rows: list[tuple[str, str]] = []
    if meter.power_real_w is not None:
        if meter.power_real_w < -15:
            rows.append(("Net Power", st(f"Export {fmt_power(abs(meter.power_real_w))}", "bold", "green")))
        elif meter.power_real_w > 15:
            rows.append(("Net Power", st(f"Import {fmt_power(meter.power_real_w)}", "bold", "red")))
        else:
            rows.append(("Net Power", st(fmt_power(meter.power_real_w), "dim")))

    loc_str = (
        (f"pos: {meter.location}" if inner_w >= 40 else meter.location)
        if meter.location
        else None
    )
    meta = [x for x in (
        f"{meter.frequency_hz:.2f} Hz" if meter.frequency_hz is not None else None,
        f"PF {meter.power_factor:.2f}" if meter.power_factor is not None else None,
        loc_str,
    ) if x]
    if meta:
        sep = "  ·  " if inner_w >= 44 else " · "
        rows.append(("Metrics", sep.join(meta)))

    lines = _kv_lines(rows, inner_w, st)
    if meter.phases:
        lines.append("")
        prows = []
        for p in meter.phases:
            ps = ("green",) if (p.power_w or 0) < -15 else ("red",) if (p.power_w or 0) > 15 else ("dim",)
            prows.append([
                st(p.phase, "dim"),
                fmt_num(p.voltage_v, "V", 1),
                fmt_num(p.current_a, "A", 2),
                st(fmt_power(p.power_w, signed=True), *ps),
            ])
        lines.extend(_table_lines(["Phase", "Voltage", "Current", "Power"], prows, [False, True, True, True], inner_w, st))

    return _box(lines, width, st=st, title=st(f"{g.meter} {title}", "bold", "white"), border="gray"), "gray"


def _totals_panel(snapshot: SystemSnapshot, width: int, st: _Stylist, g: _Glyphs) -> tuple[list[str], str]:
    inv, meter, batt = snapshot.inverter, snapshot.meter, snapshot.battery
    rows: list[tuple[str, str]] = []

    if inv.energy_day_wh is not None:
        rows.append(("PV Today", st(fmt_energy(inv.energy_day_wh), "bold", "yellow")))
    if inv.energy_year_wh is not None:
        rows.append(("PV This Year", st(fmt_energy(inv.energy_year_wh), "bold", "white")))
    if inv.energy_total_wh is not None:
        rows.append(("PV Lifetime", st(fmt_energy(inv.energy_total_wh), "bold", "yellow")))

    if meter is not None:
        if meter.energy_export_total_wh is not None:
            rows.append(("Grid Exported", st(fmt_energy(meter.energy_export_total_wh), "bold", "green")))
        if meter.energy_import_total_wh is not None:
            rows.append(("Grid Imported", st(fmt_energy(meter.energy_import_total_wh), "bold", "red")))

    if batt is not None:
        if batt.energy_charged_total_wh is not None:
            rows.append(("Battery Charged", st(fmt_energy(batt.energy_charged_total_wh), "cyan")))
        if batt.energy_discharged_total_wh is not None:
            rows.append(("Battery Discharged", st(fmt_energy(batt.energy_discharged_total_wh), "bright_green")))

    if not rows:
        rows.append(("Energy Counters", st("Not reported by inverter", "dim")))

    return _box(_kv_lines(rows, width - 4, st), width, st=st, title=st(f"{g.totals} Energy Totals", "bold", "white"), border="gray"), "gray"


def _event_severity_style(severity: int | None, g: _Glyphs) -> tuple[str, tuple[str, ...]]:
    if severity == 1:
        return g.err, ("bold", "red")
    if severity == 2:
        return g.warn, ("bold", "yellow")
    return g.info, ("cyan",)


def _event_severity_colors(severity: int | None) -> tuple[str, str]:
    if severity == 1:
        return "red", "on_red"
    if severity == 2:
        return "yellow", "on_yellow"
    return "cyan", "on_cyan"


def _active_event_badge(severity: int | None, st: _Stylist, g: _Glyphs) -> str:
    fg, bg = _event_severity_colors(severity)
    if g.pragmatapro:
        return _pill("ACTIVE", fg, bg, st, g)
    if st.color:
        return st(" ACTIVE ", "bold", "reverse", fg)
    return "[ACTIVE]"


def _fmt_event_time(ev_ts: datetime | None, ref_ts: datetime) -> str:
    if ev_ts is None:
        return "—"
    ref_in_ev_tz = ref_ts.astimezone(ev_ts.tzinfo) if ev_ts.tzinfo else ref_ts
    if ev_ts.date() == ref_in_ev_tz.date():
        return ev_ts.strftime("%H:%M")
    return ev_ts.strftime("%b %d %H:%M")


def _fmt_event_duration(ev: ServiceEvent, ref_ts: datetime) -> str:
    if ev.timestamp is None:
        return "—"
    if ev.active:
        return fmt_duration(max(0, int((ref_ts - ev.timestamp).total_seconds())))
    if ev.active_until is not None:
        dur_sec = max(0, int((ev.active_until - ev.timestamp).total_seconds()))
        return f"{dur_sec}s" if dur_sec < 60 else fmt_duration(dur_sec)
    return "—"


def _fmt_event_ago(ev: ServiceEvent, ref_ts: datetime) -> str:
    if ev.timestamp is None:
        return "—"
    age_sec = max(0, int((ref_ts - ev.timestamp).total_seconds()))
    return f"{fmt_duration(age_sec)} ago"


def _events_table_lines(
    active: list[ServiceEvent],
    history: list[ServiceEvent],
    total_history: int,
    ref_ts: datetime,
    width: int,
    st: _Stylist,
    g: _Glyphs,
) -> list[str]:
    """Render unified aligned table for highlighted active events and muted history."""
    show_dur = width >= 86
    show_when = width >= 60

    all_events = [*active, *history]
    code_cells: list[str] = []
    raw_labels: list[str] = []
    when_cells: list[str] = []
    dur_cells: list[str] = []
    status_cells: list[str] = []

    for ev in all_events:
        icon, styles = _event_severity_style(ev.severity, g)
        fg, _ = _event_severity_colors(ev.severity)
        when_s = _fmt_event_time(ev.timestamp, ref_ts)
        dur_s = _fmt_event_duration(ev, ref_ts)
        raw_labels.append(ev.label or f"Event {ev.event_id}")

        if ev.active:
            code_cells.append(st(f"{icon} {ev.code}", *styles))
            when_cells.append(st(when_s, "white"))
            dur_cells.append(st(dur_s, "bold", fg))
            badge = _active_event_badge(ev.severity, st, g)
            status_cells.append(badge if show_dur else (badge + st(f" {dur_s}", "bold", fg)))
        else:
            code_cells.append(st(icon, "dim", fg) + st(f" {ev.code}", "dim"))
            when_cells.append(st(when_s, "dim"))
            dur_cells.append(st(dur_s, "dim"))
            status_cells.append(st(_fmt_event_ago(ev, ref_ts), "dim"))

    if show_dur:
        headers = ["Code", "Event", "When", "Dur", "Status"]
        aligns = [False, False, True, True, True]
        max_code = max(vis_len("Code"), *(vis_len(c) for c in code_cells))
        max_when = max(vis_len("When"), *(vis_len(w) for w in when_cells))
        max_dur = max(vis_len("Dur"), *(vis_len(d) for d in dur_cells))
        max_status = max(vis_len("Status"), *(vis_len(s) for s in status_cells))
        avail_label = max(12, width - max_code - max_when - max_dur - max_status - 8)
    elif show_when:
        headers = ["Code", "Event", "When", "Status"]
        aligns = [False, False, True, True]
        max_code = max(vis_len("Code"), *(vis_len(c) for c in code_cells))
        max_when = max(vis_len("When"), *(vis_len(w) for w in when_cells))
        max_status = max(vis_len("Status"), *(vis_len(s) for s in status_cells))
        avail_label = max(12, width - max_code - max_when - max_status - 6)
    else:
        headers = ["Code", "Event", "Status"]
        aligns = [False, False, True]
        max_code = max(vis_len("Code"), *(vis_len(c) for c in code_cells))
        max_status = max(vis_len("Status"), *(vis_len(s) for s in status_cells))
        avail_label = max(10, width - max_code - max_status - 4)

    rows: list[list[str]] = []
    for ev, c, lbl, wh, du, stu in zip(
        all_events, code_cells, raw_labels, when_cells, dur_cells, status_cells
    ):
        clipped = _truncate(lbl, avail_label)
        ev_cell = st(clipped, "bold", "bright_white") if ev.active else st(clipped, "dim")
        if show_dur:
            rows.append([c, ev_cell, wh, du, stu])
        elif show_when:
            rows.append([c, ev_cell, wh, stu])
        else:
            rows.append([c, ev_cell, stu])

    ncols = len(headers)
    col_w = [vis_len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            col_w[i] = max(col_w[i], vis_len(cell))

    min_gap = 2
    total_min = sum(col_w) + min_gap * (ncols - 1)
    if total_min <= width and ncols > 1:
        # Absorb surplus space into the Event description column (index 1) so Code
        # stays close to Event and right-aligned columns stay flush at the right edge.
        col_w[1] += width - total_min
        gaps = [min_gap] * (ncols - 1)
    else:
        gaps = [1] * (ncols - 1)

    def fmt_row(cells: list[str]) -> str:
        parts = [
            _pad_left(cell, col_w[i]) if aligns[i] else _pad_right(cell, col_w[i])
            for i, cell in enumerate(cells)
        ]
        line = parts[0]
        for gap_w, part in zip(gaps, parts[1:]):
            line += (" " * gap_w) + part
        return _truncate(line, width)

    out = [fmt_row([st(h, "dim") for h in headers]), st("─" * width, "gray")]
    split_idx = len(active)
    for idx, r in enumerate(rows):
        if split_idx > 0 and history and idx == split_idx:
            hist_lbl = (
                f"Recent history ({len(history)} of {total_history})"
                if total_history > len(history)
                else f"Recent history ({len(history)})"
            )
            rem_dash = max(0, width - len(hist_lbl) - 4)
            out.append(_truncate(st(f"┄┄ {hist_lbl} " + "┄" * rem_dash, "gray"), width))
        out.append(fmt_row(r))
    return out


def _device_status_chip(dev: DeviceStatus, st: _Stylist, g: _Glyphs) -> str:
    labels = {"inverter": "Inverter", "powermeter": "Meter", "battery": "Battery"}
    name = labels.get(dev.device_type, dev.device_type.title())
    if dev.status == 1:
        return st(f"{g.ok} {name}", "green")
    if dev.status == 2:
        return st(f"{g.warn} {name}", "bold", "yellow")
    if dev.status == 3:
        return st(f"{g.err} {name}", "bold", "red")
    return st(f"{g.info} {name}", "dim")


def _subsystems_lines(devices: list[DeviceStatus], width: int, st: _Stylist, g: _Glyphs) -> list[str]:
    if not devices:
        return []
    chips = st("  ·  ", "dim").join(_device_status_chip(d, st, g) for d in devices)
    return _lr_line(st("Subsystems", "dim"), chips, width)


def _events_panel(snapshot: SystemSnapshot, width: int, st: _Stylist, g: _Glyphs) -> tuple[list[str], str]:
    inner_w = width - 4
    active = snapshot.events
    history = snapshot.event_history
    devices = snapshot.devices
    sub_lines = _subsystems_lines(devices, inner_w, st, g)

    dev_border = (
        "red" if any(d.status == 3 for d in devices)
        else "yellow" if any(d.status == 2 for d in devices)
        else None
    )

    if active:
        if any(ev.severity == 1 for ev in active) or dev_border == "red":
            border = "red"
        elif any(ev.severity == 2 for ev in active) or dev_border == "yellow":
            border = "yellow"
        else:
            border = "cyan"

        max_hist = max(2, 5 - len(active))
        shown_history = history[:max_hist]
        prefix = [*sub_lines, ""] if sub_lines else []
        lines = prefix + _events_table_lines(
            active, shown_history, len(history), snapshot.timestamp, inner_w, st, g
        )
        title = st(f"{g.event} Events · {len(active)} Active", "bold", border)
        return _box(lines, width, st=st, title=title, border=border), border

    if snapshot.events_available or history:
        border = dev_border or "gray"
        title_color = border if dev_border else "white"
        clear_left = st(f"{g.ok} ", "bold", "green") + st("No active events", "green")

        if history:
            shown_history = history[:5]
            hist_lbl = (
                f"Recent history ({len(shown_history)} of {len(history)})"
                if len(history) > len(shown_history)
                else f"Recent history ({len(shown_history)})"
            )
            status_lines = _lr_line(clear_left, st(hist_lbl, "dim"), inner_w)
            lines = [
                *sub_lines,
                *status_lines,
                "",
                *_events_table_lines(
                    [], shown_history, len(history), snapshot.timestamp, inner_w, st, g
                ),
            ]
        else:
            prefix = [*sub_lines, ""] if sub_lines else []
            lines = prefix + [clear_left]

        return _box(lines, width, st=st, title=st(f"{g.event} Events", "bold", title_color), border=border), border

    if snapshot.inverter.error_code:
        border = "red" if dev_border == "red" else "yellow"
        prefix = [*sub_lines, ""] if sub_lines else []
        lines = prefix + [
            st(f"{g.warn} Error {snapshot.inverter.error_code}", "bold", "yellow")
            + st("  (detailed events unavailable)", "dim")
        ]
        return (
            _box(lines, width, st=st, title=st(f"{g.event} Events · 1 Active", "bold", border), border=border),
            border,
        )

    border = dev_border or "gray"
    title_color = border if dev_border else "white"
    prefix = [*sub_lines, ""] if sub_lines else []
    return (
        _box(
            prefix + [st("Events unavailable (GEN24 HTTP API).", "dim")],
            width,
            st=st,
            title=st(f"{g.event} Events", "bold", title_color),
            border=border,
        ),
        border,
    )


def _timing_panel(timings_ms: dict[str, float], width: int, st: _Stylist, g: _Glyphs) -> list[str]:
    text = st(f"{g.timing} ", "bold", "cyan") + st("  ·  ".join(f"{k} {v:.1f}ms" for k, v in timings_ms.items()), "dim")
    return _box([text], width, st=st, border="gray")


# ── Public Render Entry Points ────────────────────────────────────────────────


def render_dashboard(
    snapshot: SystemSnapshot,
    *,
    watch_interval: float | None = None,
    width: int | None = None,
    color: bool = True,
    show_timing: bool = False,
    pragmatapro: bool = False,
    tick: int = 0,
) -> str:
    """Render the full multi-panel terminal dashboard as a string."""
    w = max(60, width or terminal_width())
    st = _Stylist(color)
    g = _glyphs(pragmatapro)

    out: list[str] = []
    out.extend(_header_panel(snapshot, w, st, g, watch_interval, tick))
    out.extend(_flow_panel(snapshot, w, st, g))

    if w >= 140:
        col_ws = _split_widths(w, 2, gap=1)
        out.extend(_hstack([_inverter_panel(snapshot.inverter, col_ws[0], st, g), _battery_panel(snapshot.battery, col_ws[1], st, g)], col_ws, st))
        bot_ws = _bottom_row_widths(w, gap=1)
        out.extend(
            _hstack(
                [
                    _meter_panel(snapshot.meter, bot_ws[0], st, g),
                    _totals_panel(snapshot, bot_ws[1], st, g),
                    _events_panel(snapshot, bot_ws[2], st, g),
                ],
                bot_ws,
                st,
            )
        )
    elif w >= 92:
        col_ws = _split_widths(w, 2, gap=1)
        out.extend(_hstack([_inverter_panel(snapshot.inverter, col_ws[0], st, g), _battery_panel(snapshot.battery, col_ws[1], st, g)], col_ws, st))
        out.extend(_hstack([_meter_panel(snapshot.meter, col_ws[0], st, g), _totals_panel(snapshot, col_ws[1], st, g)], col_ws, st))
        if (
            snapshot.events_available
            or snapshot.events
            or snapshot.event_history
            or snapshot.devices
            or snapshot.inverter.error_code
        ):
            out.extend(_events_panel(snapshot, w, st, g)[0])
    else:
        out.extend(_inverter_panel(snapshot.inverter, w, st, g)[0])
        out.extend(_battery_panel(snapshot.battery, w, st, g)[0])
        out.extend(_meter_panel(snapshot.meter, w, st, g)[0])
        out.extend(_totals_panel(snapshot, w, st, g)[0])
        if (
            snapshot.events_available
            or snapshot.events
            or snapshot.event_history
            or snapshot.devices
            or snapshot.inverter.error_code
        ):
            out.extend(_events_panel(snapshot, w, st, g)[0])

    if snapshot.warnings:
        wlines = [st(f"{g.warn} ", "bold", "yellow") + st(msg, "yellow") for msg in snapshot.warnings]
        out.extend(_box(wlines, w, st=st, border="yellow"))

    if show_timing and snapshot.timings_ms:
        out.extend(_timing_panel(snapshot.timings_ms, w, st, g))

    return "\n".join(out)


def _wrap_segments(segments: list[str], sep: str, max_w: int) -> list[str]:
    """Join styled segments with `sep`, wrapping cleanly at boundaries before exceeding `max_w`."""
    if not segments:
        return []
    sep_w = vis_len(sep)
    lines: list[str] = []
    cur = segments[0]
    cur_w = vis_len(cur)
    for seg in segments[1:]:
        seg_w = vis_len(seg)
        if cur_w + sep_w + seg_w <= max_w:
            cur += sep + seg
            cur_w += sep_w + seg_w
        else:
            lines.append(cur)
            cur = seg
            cur_w = seg_w
    lines.append(cur)
    return lines


def render_compact(
    snapshot: SystemSnapshot,
    *,
    watch_interval: float | None = None,
    width: int | None = None,
    color: bool = True,
    show_timing: bool = False,
    pragmatapro: bool = False,
    tick: int = 0,
) -> str:
    """Render a compact single-panel summary as a string."""
    w = max(60, width or terminal_width())
    inner_w = w - 4
    st = _Stylist(color)
    g = _glyphs(pragmatapro)
    pf, inv, batt = snapshot.power_flow, snapshot.inverter, snapshot.battery
    pv_icon = g.sun if (pf.pv_w or 0.0) > 5.0 else g.moon
    b_icon = _battery_icon(batt, g)

    sep = st("  │  ", "gray")
    dot = st("  ·  ", "gray")

    # Line 1: PV (+ MPPT split), Load, Grid
    pv_part = st(f"{pv_icon} PV ", "bold", "yellow") + st(fmt_power(pf.pv_w), "bold", "white")
    if inv.strings and any((s.power_w or 0.0) >= 1.0 for s in inv.strings):
        mppt_parts = []
        for s in inv.strings:
            if s.power_w is None:
                continue
            part = st(f"MPPT{s.index} ", "dim") + st(fmt_power(s.power_w), "yellow")
            if s.power_pct is not None:
                pct_s = f"{s.power_pct:.0f}%" if s.power_pct >= 99.95 else f"{s.power_pct:.1f}%"
                part += st(f" {pct_s}", "dim")
            mppt_parts.append(part)
        if mppt_parts:
            pv_part += st(" (", "dim") + st(" / ", "gray").join(mppt_parts) + st(")", "dim")

    line1_parts = [
        pv_part,
        st(f"{g.home} Load ", "bold", "magenta") + st(fmt_power(pf.load_w), "bold", "white"),
    ]

    if pf.grid_w is None:
        line1_parts.append(st(f"{g.grid} Grid —", "dim"))
    elif pf.grid_export_w >= 15:
        line1_parts.append(st(f"{g.grid} Grid ▲ {fmt_power(pf.grid_export_w)} Export", "bold", "green"))
    elif pf.grid_import_w >= 15:
        line1_parts.append(st(f"{g.grid} Grid ▼ {fmt_power(pf.grid_import_w)} Import", "bold", "red"))
    else:
        line1_parts.append(st(f"{g.grid} Grid Balanced", "dim"))

    lines = _wrap_segments(line1_parts, sep, inner_w)

    # Line 2: All Battery telemetry + Autonomy & Self-use
    if batt is not None:
        b_s = st(f"{b_icon} ", "cyan")
        if batt.soc_pct is not None:
            b_s += st(f"{batt.soc_pct:.1f}%", *_soc_styles(batt.soc_pct))
        if pf.battery_charge_w >= 30:
            b_s += st(f" ▼ {fmt_power(pf.battery_charge_w)}", "cyan")
        elif pf.battery_discharge_w >= 30:
            b_s += st(f" ▲ {fmt_power(pf.battery_discharge_w)}", "bright_green")
        else:
            b_s += st(" Idle", "dim")
        if (eta := batt.eta_info) is not None:
            b_s += st(f" (~{fmt_duration(eta[1])} {eta[0]})", "dim")

        batt_parts = [b_s]
        if (stored := batt.stored_energy_wh) is not None:
            b_energy = st(f"{stored / 1000.0:.1f} kWh", "cyan")
            if batt.min_reserve_pct is not None:
                if batt.min_reserve_pct > 0 and (usable := batt.usable_energy_wh) is not None:
                    b_energy += st(f" ({usable / 1000.0:.1f} kWh usable, {batt.min_reserve_pct:.0f}% res)", "dim")
                else:
                    b_energy += st(f" ({batt.min_reserve_pct:.0f}% res)", "dim")
            batt_parts.append(b_energy)
        elif batt.min_reserve_pct is not None:
            batt_parts.append(st(f"Reserve {batt.min_reserve_pct:.0f}%", "dim"))

        if pf.grid_to_battery_w >= 30.0:
            batt_parts.append(st(f"Grid {g.arrow} Batt {fmt_power(pf.grid_to_battery_w)}", "bold", "yellow"))
        if batt.control_mode and batt.control_mode != "Auto":
            batt_parts.append(st(batt.control_mode, "yellow"))

        batt_lines = _wrap_segments(batt_parts, dot, inner_w)
    else:
        batt_lines = [st(f"{b_icon} —", "dim")]

    ratio_parts: list[str] = []
    if pf.autonomy_pct is not None:
        auto_c = "green" if pf.autonomy_pct >= 50 else "white"
        ratio_parts.append(st("Autonomy ", "dim") + st(f"{pf.autonomy_pct:.0f}%", auto_c))
    if pf.self_consumption_pct is not None:
        sc_c = "yellow" if pf.self_consumption_pct >= 50 else "white"
        ratio_parts.append(st("Self-use ", "dim") + st(f"{pf.self_consumption_pct:.0f}%", sc_c))
    if ratio_parts:
        ratio_str = st(" · ", "gray").join(ratio_parts)
        if vis_len(batt_lines[-1]) + vis_len(sep) + vis_len(ratio_str) <= inner_w:
            batt_lines[-1] += sep + ratio_str
        else:
            batt_lines.append(ratio_str)

    lines.extend(batt_lines)

    if snapshot.events:
        ev = snapshot.events[0]
        ev_icon, ev_styles = _event_severity_style(ev.severity, g)
        ev_msg = f"{ev_icon} {ev.code}" + (f" {ev.label}" if ev.label else "")
        if len(snapshot.events) > 1:
            ev_msg += f" (+{len(snapshot.events) - 1} more)"
        lines.append(st(ev_msg, *ev_styles))
    if snapshot.warnings:
        lines.append(st(f"{g.warn} {snapshot.warnings[0]}", "yellow"))
    if show_timing and snapshot.timings_ms:
        t_str = " · ".join(f"{k} {v:.1f}ms" for k, v in snapshot.timings_ms.items())
        lines.append(st(f"{g.timing} {t_str}", "dim", "cyan"))

    title = st(f"{pv_icon} {inv.model or 'Fronius GEN24'}", "bold", "yellow") + "  " + _status_badge(inv, st, g)
    if pf.backup_mode:
        title += "  " + _pill("BACKUP", "yellow", "on_yellow", st, g)
    if inv.power_limit_enabled:
        lim_lbl = f"LIMIT {inv.power_limit_pct:.0f}%" if inv.power_limit_pct is not None else "LIMIT"
        title += "  " + _pill(lim_lbl, "yellow", "on_yellow", st, g)
    subtitle = (
        _source_label(snapshot, st, g)
        + st(f" · {snapshot.host} · {snapshot.timestamp.strftime('%H:%M:%S')}", "dim")
        + _refresh_indicator(watch_interval, tick, st, g)
    )
    return "\n".join(_box(lines, w, st=st, title=title, subtitle=subtitle, border="bright_blue"))


def render_error_panel(
    message: str,
    *,
    solar_error: str | None = None,
    modbus_error: str | None = None,
    host: str | None = None,
    width: int | None = None,
    color: bool = True,
    pragmatapro: bool = False,
) -> str:
    """Render an actionable connection error panel."""
    w = max(60, min(100, width or terminal_width()))
    st = _Stylist(color)
    g = _glyphs(pragmatapro)
    lines = [st(f"{g.err} ", "bold", "red") + st(message, "bold", "white")]
    if solar_error:
        lines.append(st("  Solar API v1: ", "dim") + st(solar_error, "red"))
    if modbus_error:
        lines.append(st("  Modbus TCP:   ", "dim") + st(modbus_error, "red"))
    lines.extend([
        "",
        st("Hints:", "bold", "yellow"),
        st(f"  • Check LAN connectivity to {host or 'the inverter'}", "dim"),
        st("  • Solar API: GEN24 web UI → Communication → Solar API", "dim"),
        st("  • Modbus TCP: GEN24 web UI → Communication → Modbus (port 502)", "dim"),
    ])
    return "\n".join(_box(lines, w, st=st, title=st("Connection Error", "bold", "red"), border="red"))


def render_config_panel(
    cfg: CliConfig,
    config_path: Path,
    cache_path: Path,
    *,
    width: int | None = None,
    color: bool = True,
) -> str:
    """Render resolved CLI configuration."""
    w = max(60, min(90, width or terminal_width()))
    st = _Stylist(color)
    mppt_str = (
        " · ".join(f"MPPT{i} {v:g} kWp" for i, v in enumerate(cfg.mppt_kwp, start=1))
        + f" ({round(sum(cfg.mppt_kwp), 4):g} kWp)"
        if cfg.mppt_kwp
        else "(not set)"
    )
    rows = [
        ("Config file", f"{config_path} ({'exists' if config_path.is_file() else 'not saved yet'})"),
        ("Cache file", f"{cache_path} ({'exists' if cache_path.is_file() else 'empty'})"),
        ("Host", cfg.host or "(not set)"),
        ("Source", cfg.source),
        ("Scheme", cfg.scheme),
        ("Device ID", str(cfg.device_id)),
        ("Modbus Port", str(cfg.modbus_port)),
        ("Inverter Unit ID", str(cfg.inverter_unit_id)),
        ("Meter Unit ID", str(cfg.meter_unit_id)),
        ("Timeout", f"{cfg.timeout:g}s"),
        ("Watch Interval", f"{cfg.interval:g}s"),
        ("Solar API Interval", f"{cfg.solar_interval:g}s"),
        ("PragmataPro Mode", "enabled" if cfg.pragmatapro else "disabled"),
        ("MPPT Capacity", mppt_str),
    ]
    lines = _kv_lines([(k, st(v, "bold", "white")) for k, v in rows], w - 4, st)
    return "\n".join(_box(lines, w, st=st, title=st("fronius-cli Configuration", "bold", "cyan"), border="cyan"))
