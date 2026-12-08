#!/usr/bin/env python3
"""Lepro E1 automatic dual-string holiday & sunset-to-midnight theme cycler.

Supports:
- Controlling ALL discovered Lepro string lights simultaneously (with sync, mirror, or dual-palette choreography)
- Weighted pixel-level N01 patterns (meteors/comets with dark #000000 gaps, lightning sparks, tight stripes)
- Daily solar sunset-to-midnight schedule (Europe/London default) at 100% full brightness
- Automatic holiday switching (Christmas, Halloween, Easter, Valentine's, St. Patrick's, Bonfire, New Year's, Everyday)

Protocol details adapted from the MIT-licensed Wheemer/lepro-cloud and Sanji78/lepro_led projects.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import ssl
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import paho.mqtt.client as mqtt
import requests

# Lepro Cloud endpoints and app metadata
REGIONS = {
    "north_america": "api-na-iot.lepro.com",
    "europe": "api-eu-iot.lepro.com",
    "far_east": "api-fe-iot.lepro.com",
}
REGION_DISCOVERY_HOST = "api-iot.lepro.com"

APP_NAME = "Lepro"
APP_VERSION = "1.0.9.269"
DEFAULT_LANGUAGE = "en"
REQUEST_TIMEOUT = 20

# Default coordinates: London, UK (override with LEPRO_LAT / LEPRO_LON)
DEFAULT_LAT = 51.5074
DEFAULT_LON = -0.1278

DEFAULT_MQTT_KEY_URL = (
    "https://raw.githubusercontent.com/Wheemer/lepro-cloud/"
    "f775a939595944d2a9a81d54d9b2e6a6562ec364/"
    "custom_components/lepro_cloud/_private/mqtt_client_key.pem"
)

E1_PRODUCT_SERIES = {68: "E1-30", 115: "E1-30"}
EFFECT_FAMILIES = frozenset(
    {
        "earthlight",
        "ceilinglight",
        "floorlight",
        "striplight",
        "smartbulb",
        "tvlight",
        "neonlight",
        "notelight",
    }
)
NATIVE_LENGTHS = {
    "E1-30": 30,
    "E1-60": 60,
    "E1-90": 90,
    "E1-PLUS-30": 30,
    "E1-PLUS-60": 60,
    "E1-PLUS-90": 90,
    "E1-PLUS-120": 120,
    "E1-PLUS-180": 180,
    "EE1-30": 30,
    "EE1-60": 60,
    "EE1-90": 90,
    "EE1-120": 120,
    "EE1-180": 180,
}
HSV_HEX_RE = re.compile(r"^[0-9a-f]{12}$", re.IGNORECASE)
MQTT_TOPIC_PREFIX = "le"
SUBSCRIBE_SUFFIXES = ("rpt", "getr", "setr", "dsr/app/getr")
E1_STATE_DATAPOINTS = ("online", "d1", "d2", "d3", "d4", "d5", "d50", "d52", "d53")


class LeproError(Exception):
    """Raised when Lepro Cloud API or MQTT operations fail."""


@dataclass(frozen=True)
class ThemeSpec:
    """Raw theme specification before per-strip length encoding."""

    name: str
    holiday: str = "everyday"
    theme_id: str = ""
    brightness: int = 1000
    dual_mode: str = "sync"  # "sync", "mirror", "complement"
    effect: str = "clockwise"
    speed: int = 18
    transition: str = "crossfade"  # crossfade, curtain_wipe, center_bloom, dip_to_ember, ripple_wave, converge_inward, cut
    act_name: str = ""
    beats: tuple[tuple[str, int], ...] = ()  # optional sub-beats [(effect, speed), ...] within one chapter
    # Primary strip definition (one of datapoint+payload, generator, segments, colors, hex, kelvin)
    datapoint: str = "d50"
    payload: str = ""
    generator: str = ""  # downlights, silk_wave, ornament_drops, center_arch, candy_stripes, icicle_drops, alternating_twinkle
    gen_params: tuple[tuple[str, Any], ...] = ()
    segments: tuple[tuple[str, int], ...] = ()
    colors: tuple[str, ...] = ()
    hex_color: str = ""
    kelvin: int | None = None
    # Optional secondary strip overrides for dual-strip choreography ("complement" / "mirror")
    generator_b: str = ""
    gen_params_b: tuple[tuple[str, Any], ...] = ()
    segments_b: tuple[tuple[str, int], ...] = ()
    colors_b: tuple[str, ...] = ()
    effect_b: str = ""
    speed_b: int | None = None


@dataclass(frozen=True)
class ThemeEntry:
    """A concrete encoded theme ready to publish to one device."""

    name: str
    datapoint: str
    payload: str
    brightness: int = 1000
    holiday: str = "everyday"
    theme_id: str = ""


def _write_github_output(key: str, value: str) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT", "").strip()
    if out_file:
        try:
            with open(out_file, "a", encoding="utf-8") as fh:
                fh.write(f"{key}={value}\n")
        except OSError:
            pass


def _now_ts() -> int:
    return int(time.time())


def _persistent_mac(account: str) -> str:
    digest = hashlib.sha256(account.strip().lower().encode("utf-8")).hexdigest()
    return f"02:{digest[0:2]}:{digest[2:4]}:{digest[4:6]}:{digest[6:8]}:{digest[8:10]}"


def parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def easter_sunday(year: int) -> date:
    """Compute Gregorian Easter Sunday using Meeus/Jones/Butcher algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def active_holiday_for_date(d: date) -> str:
    """Return the active holiday key for a given local date."""
    m, day = d.month, d.day
    if (m == 12 and day == 31) or (m == 1 and day <= 2):
        return "new_year"
    if (m == 12 and 1 <= day <= 30) or (m == 1 and 3 <= day <= 5):
        return "christmas"
    if m == 2 and 10 <= day <= 15:
        return "valentines"
    if m == 3 and 15 <= day <= 18:
        return "st_patricks"
    easter = easter_sunday(d.year)
    if (easter - timedelta(days=10)) <= d <= (easter + timedelta(days=1)):
        return "easter"
    if (m == 10 and day >= 15) or (m == 11 and day == 1):
        return "halloween"
    if m == 11 and 2 <= day <= 6:
        return "bonfire"
    return "everyday"


def compute_sunset_local(
    local_date: date,
    lat: float = DEFAULT_LAT,
    lon: float = DEFAULT_LON,
    tz_name: str = "Europe/London",
) -> datetime:
    """Compute approximate local sunset datetime using NOAA solar equations (~1-2 min accuracy)."""
    day_of_year = local_date.timetuple().tm_yday
    gamma = 2.0 * math.pi / 365.0 * (day_of_year - 1)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2.0 * gamma)
        - 0.040849 * math.sin(2.0 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2.0 * gamma)
        + 0.000907 * math.sin(2.0 * gamma)
        - 0.002697 * math.cos(3.0 * gamma)
        + 0.00148 * math.sin(3.0 * gamma)
    )
    lat_rad = math.radians(lat)
    cos_ha = (
        math.cos(math.radians(90.833)) / (math.cos(lat_rad) * math.cos(decl))
    ) - math.tan(lat_rad) * math.tan(decl)
    cos_ha = max(-1.0, min(1.0, cos_ha))
    ha_deg = math.degrees(math.acos(cos_ha))
    sunset_utc_minutes = 720.0 - 4.0 * (lon - ha_deg) - eqtime
    utc_midnight = datetime(local_date.year, local_date.month, local_date.day, tzinfo=timezone.utc)
    sunset_utc = utc_midnight + timedelta(minutes=sunset_utc_minutes)
    return sunset_utc.astimezone(ZoneInfo(tz_name))


def sunset_to_midnight_action(
    now_local: datetime,
    lat: float = DEFAULT_LAT,
    lon: float = DEFAULT_LON,
    tz_name: str = "Europe/London",
    sunset_offset_minutes: int = 0,
    end_hour: int = 0,
    end_minute: int = 0,
) -> tuple[str, str]:
    """Decide whether to 'cycle', 'off', or 'skip' for a sunset-to-midnight schedule."""
    sunset = compute_sunset_local(now_local.date(), lat=lat, lon=lon, tz_name=tz_name) + timedelta(
        minutes=sunset_offset_minutes
    )
    if end_hour == 0 and end_minute == 0:
        if now_local >= sunset:
            return "cycle", f"Inside sunset-to-midnight window (sunset {sunset.strftime('%H:%M')} -> 00:00)"
        if now_local.hour == 0 and now_local.minute < 45:
            return "off", f"Past midnight ({now_local.strftime('%H:%M')}); ensuring lights are OFF"
        return "skip", f"Daytime ({now_local.strftime('%H:%M')}, sunset is at {sunset.strftime('%H:%M')}); skipping"

    end_dt = now_local.replace(hour=end_hour, minute=end_minute, second=0, microsecond=0)
    if end_dt <= sunset:
        if now_local >= sunset or now_local < end_dt:
            return "cycle", f"Inside sunset-to-{end_dt.strftime('%H:%M')} window"
        if end_dt <= now_local < (end_dt + timedelta(minutes=45)):
            return "off", f"Past cutoff ({end_dt.strftime('%H:%M')}); ensuring lights are OFF"
        return "skip", f"Daytime ({now_local.strftime('%H:%M')}, sunset is at {sunset.strftime('%H:%M')}); skipping"

    if sunset <= now_local < end_dt:
        return "cycle", f"Inside sunset-to-{end_dt.strftime('%H:%M')} window"
    if end_dt <= now_local < (end_dt + timedelta(minutes=45)):
        return "off", f"Past cutoff ({end_dt.strftime('%H:%M')}); ensuring lights are OFF"
    return "skip", f"Outside window ({now_local.strftime('%H:%M')}, sunset is at {sunset.strftime('%H:%M')}); skipping"


def parse_active_hours(window: str | None, tz_name: str | None, now: datetime | None = None) -> bool:
    if not window or not window.strip():
        return True
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", window)
    if not match:
        raise LeproError(f"Invalid LEPRO_ACTIVE_HOURS format '{window}'. Expected 'HH:MM-HH:MM'.")
    sh, sm, eh, em = (int(g) for g in match.groups())
    start_t = dt_time(sh, sm)
    end_t = dt_time(eh, em)
    tz = ZoneInfo(tz_name.strip()) if tz_name and tz_name.strip() else ZoneInfo("UTC")
    current = (now.astimezone(tz) if now else datetime.now(tz)).time().replace(second=0, microsecond=0)
    return (start_t <= current <= end_t) if start_t <= end_t else (current >= start_t or current <= end_t)


def clamp_effect_brightness(level: int) -> int:
    return max(100, min(1000, int(level)))


def parse_lepro_hsv(value: Any) -> tuple[int, int, int] | None:
    if not isinstance(value, str) or not HSV_HEX_RE.fullmatch(value):
        return None
    hsv = tuple(int(value[i : i + 4], 16) for i in range(0, 12, 4))
    if hsv[0] > 360 or any(p > 1000 for p in hsv[1:]):
        return None
    return hsv


def scene_brightness(value: str, brightness: int) -> str:
    if not re.fullmatch(
        r"[A-Za-z0-9_]{2}[0-9a-fA-F]{8}(?:[A-Za-z0-9_]{2}[0-9a-fA-F]{20})+", value
    ):
        raise ValueError("Invalid Lepro d6 scene")
    units = []
    for start in range(10, len(value), 22):
        unit = value[start : start + 22]
        if int(unit[2:14], 16) == 0:
            unit = f"{unit[:14]}{brightness:04X}{unit[18:]}"
        else:
            unit = f"{unit[:10]}{brightness:04X}{unit[14:]}"
        units.append(unit)
    return value[:10] + "".join(units)


def encode_e1_solid_hex(hex_color: str, length: int = 15) -> str:
    clean = hex_color.strip().lstrip("#").upper()
    if not re.fullmatch(r"[0-9A-F]{6}", clean):
        raise LeproError(f"Invalid hex color '{hex_color}'. Expected '#RRGGBB'.")
    return f"N01:P10001{clean}F210001{max(1, min(65535, int(length))):04X}U3V3000640000E1;"


def encode_e1_white_kelvin(kelvin: int, length: int = 15) -> str:
    k = max(2700, min(6500, int(kelvin)))
    lepro_temp = round(((k - 2700) / (6500 - 2700)) * 1000)
    temp_byte = round(lepro_temp * 255 / 1000)
    return f"N01:P40001FF{temp_byte:02X}F210001{max(1, min(65535, int(length))):04X}U3V3000640000E1;"


def speed_to_hex(speed: int) -> str:
    """Convert speed percentage (0..100) to Lepro's 4-digit hex step delay (ms).

    Higher hex = slower, calmer motion (0x1000=4096ms slowest .. 0x0040=64ms fastest).
    Using the full 64..3600ms range ensures 10-35% speeds are genuinely smooth and
    architectural on E1-60 hardware instead of rushing at 4+ steps/sec.
    """
    clamped = max(0, min(100, int(speed)))
    if clamped <= 0:
        return "1000"
    delay_ms = int(round(3600.0 * ((64.0 / 3600.0) ** (clamped / 100.0))))
    delay_ms = max(0x0038, min(0x1000, delay_ms))
    return f"{delay_ms:04X}"


def _effect_tail(effect: str, speed: int) -> str:
    spd = speed_to_hex(speed)
    mode = effect.strip().lower()
    if mode in ("solid", "none"):
        return "000640000E1"
    if mode == "breath":
        return f"000640000E4{spd}0000{spd}1664"
    if mode == "gradient":
        return f"100640000E3{spd}C2O6{spd}"
    if mode == "clockwise":
        return f"00164{spd}E1"
    if mode == "counterclockwise":
        return f"00264{spd}E1"
    if mode == "circular":
        return f"100640000E1C2O6{spd}"
    raise LeproError(
        f"Unsupported effect '{effect}'. Choose from: "
        "solid, breath, gradient, clockwise, counterclockwise, circular."
    )


def mirror_effect(effect: str) -> str:
    """Return the mirrored/opposing direction for a second string light."""
    m = effect.strip().lower()
    if m == "clockwise":
        return "counterclockwise"
    if m == "counterclockwise":
        return "clockwise"
    return m


def _scale_weights(weights: list[int], target_len: int) -> list[int]:
    """Scale positive integer segment weights so they sum exactly to target_len (each >= 1)."""
    n = len(weights)
    if n == 0:
        return []
    if target_len <= n:
        return [1] * target_len
    total_w = sum(max(1, w) for w in weights)
    scaled = [max(1, int(round(max(1, w) * target_len / total_w))) for w in weights]
    diff = target_len - sum(scaled)
    # Adjust largest groups first when shrinking, or largest weights when growing
    while diff > 0:
        idx = max(range(n), key=lambda i: weights[i])
        scaled[idx] += 1
        diff -= 1
    while diff < 0:
        candidates = [i for i in range(n) if scaled[i] > 1]
        if not candidates:
            break
        idx = max(candidates, key=lambda i: scaled[i])
        scaled[idx] -= 1
        diff += 1
    return scaled


def encode_e1_segments(
    segments: list[tuple[str, int]],
    effect: str = "clockwise",
    speed: int = 20,
    length: int = 15,
    *,
    max_groups: int = 60,
) -> str:
    """Encode a weighted multi-segment N01 d50 payload.

    Uses 4-digit uppercase hex for group count and lengths (e.g. 000F=15, 002D=45).
    """
    if not segments:
        raise LeproError("At least one [hex_color, weight] segment is required.")
    seg_len = max(1, min(65535, int(length)))
    trimmed = segments[: min(max_groups, seg_len)]

    cleaned_colors: list[str] = []
    raw_weights: list[int] = []
    for color, weight in trimmed:
        h = str(color).strip().lstrip("#").upper()
        if not re.fullmatch(r"[0-9A-F]{6}", h):
            raise LeproError(f"Invalid hex color '{color}'. Expected '#RRGGBB'.")
        cleaned_colors.append(h)
        raw_weights.append(max(1, int(weight)))

    group_lengths = _scale_weights(raw_weights, seg_len)
    # Run-length compress adjacent identical colors to keep MQTT packets compact
    compressed: list[tuple[str, int]] = []
    for col, cnt in zip(cleaned_colors, group_lengths):
        if compressed and compressed[-1][0] == col:
            compressed[-1] = (col, compressed[-1][1] + cnt)
        else:
            compressed.append((col, cnt))

    num_groups = len(compressed)
    colors_str = "".join(c for c, _ in compressed)
    lengths_str = "".join(f"{cnt:04X}" for _, cnt in compressed)
    tail = _effect_tail(effect, speed)
    return f"N01:P1{num_groups:04X}{colors_str}F21{num_groups:04X}{lengths_str}U3V3{tail};"


def encode_e1_pixels(
    pixels: list[str],
    effect: str = "clockwise",
    speed: int = 20,
) -> str:
    """Encode an exact per-bulb list of hex colors (one entry per LED) into N01 d50."""
    if not pixels:
        raise LeproError("pixels list cannot be empty.")
    return encode_e1_segments([(c, 1) for c in pixels], effect=effect, speed=speed, length=len(pixels), max_groups=len(pixels))


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.strip().lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    r, g, b = (max(0, min(255, int(round(c)))) for c in rgb)
    return f"#{r:02X}{g:02X}{b:02X}"


def _lerp_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t)),
        int(round(c1[1] + (c2[1] - c1[1]) * t)),
        int(round(c1[2] + (c2[2] - c1[2]) * t)),
    )


def _sample_gradient(palette: list[tuple[int, int, int]], pos: float, *, cyclic: bool = True) -> tuple[int, int, int]:
    n = len(palette)
    if n == 1:
        return palette[0]
    if cyclic:
        p = (pos % 1.0) * n
        i0 = int(math.floor(p)) % n
        i1 = (i0 + 1) % n
        return _lerp_rgb(palette[i0], palette[i1], p - math.floor(p))
    p = max(0.0, min(1.0, pos)) * (n - 1)
    i0 = min(n - 2, int(math.floor(p)))
    return _lerp_rgb(palette[i0], palette[i0 + 1], p - i0)


def generate_per_bulb_pixels(generator: str, params: dict[str, Any], length: int) -> list[str]:
    """Generate an exact per-bulb hex color list of exact `length` (e.g. 15 or 45).

    Uses physical bulb spacing so 45-LED garden strips and 15-LED front strips share
    identical refined visual proportions instead of stretching blocks.
    """
    n = max(1, int(length))
    kind = generator.strip().lower()

    if kind == "downlights":
        accents = [str(c) for c in params.get("accents", ["#FFAA33"])]
        base = str(params.get("base", "#240C00"))
        stride = max(2, int(params.get("stride", 3)))
        out = []
        accent_idx = 0
        for i in range(n):
            if i % stride == 0:
                out.append(accents[accent_idx % len(accents)])
                accent_idx += 1
            else:
                out.append(base)
        return out

    if kind == "silk_wave":
        palette = [_hex_to_rgb(str(c)) for c in params.get("palette", ["#CC0014", "#FFAA00"])]
        period = max(5, int(params.get("period", 15)))
        return [
            _rgb_to_hex(_sample_gradient(palette, (i % period) / period, cyclic=True))
            for i in range(n)
        ]

    if kind == "ornament_drops":
        base = str(params.get("base", "#003310"))
        ornaments = [str(c) for c in params.get("ornaments", ["#FF0018", "#FFBB22"])]
        stride = max(2, int(params.get("stride", 3)))
        out = []
        o_idx = 0
        for i in range(n):
            if i % stride == 1:
                out.append(ornaments[o_idx % len(ornaments)])
                o_idx += 1
            else:
                out.append(base)
        return out

    if kind == "center_arch":
        # Symmetric from outer edges (0.0) to roofline center (1.0)
        palette = [_hex_to_rgb(str(c)) for c in params.get("palette", ["#AA2200", "#FF8800", "#FFE0A0"])]
        if n == 1:
            return [_rgb_to_hex(palette[-1])]
        mid = (n - 1) / 2.0
        return [
            _rgb_to_hex(_sample_gradient(palette, 1.0 - abs(i - mid) / mid, cyclic=False))
            for i in range(n)
        ]

    if kind == "candy_stripes":
        stripes = [str(c) for c in params.get("palette", ["#EE0014", "#FFE0A8"])]
        width = max(1, int(params.get("width", 2)))
        return [stripes[(i // width) % len(stripes)] for i in range(n)]

    if kind == "icicle_drops":
        trail = [str(c) for c in params.get("trail", ["#D8F4FF", "#44AAFF", "#0055CC", "#001855", "#000B26"])]
        return [trail[i % len(trail)] for i in range(n)]

    if kind == "alternating_twinkle":
        palette = [str(c) for c in params.get("palette", ["#EE0014", "#FFAA00", "#009928"])]
        return [palette[i % len(palette)] for i in range(n)]

    if kind == "comet_gliders":
        head = _hex_to_rgb(str(params.get("head", "#FFF0C8")))
        halo = _hex_to_rgb(str(params.get("halo", "#FFAA22")))
        tail = _hex_to_rgb(str(params.get("tail", "#AA2200")))
        bg = _hex_to_rgb(str(params.get("bg", "#1A0600")))
        span = max(5, int(params.get("span", 9)))
        unit = [
            _rgb_to_hex(head),
            _rgb_to_hex(halo),
            _rgb_to_hex(_lerp_rgb(halo, tail, 0.5)),
            _rgb_to_hex(tail),
            _rgb_to_hex(_lerp_rgb(tail, bg, 0.65)),
        ]
        while len(unit) < span:
            unit.append(_rgb_to_hex(bg))
        return [unit[i % len(unit)] for i in range(n)]

    if kind == "prism_ribbon":
        a1 = str(params.get("accent1", "#EE0018"))
        a2 = str(params.get("accent2", "#FFBB22"))
        glow = str(params.get("glow", "#FF6A00"))
        velvet = str(params.get("velvet", "#1E0506"))
        pattern = [a1, glow, velvet, glow, a2, glow, velvet]
        return [pattern[i % len(pattern)] for i in range(n)]

    if kind == "fireplace_hearth":
        palette = [_hex_to_rgb(str(c)) for c in params.get("palette", ["#881A00", "#DD4400", "#FF8814", "#FFBB33", "#FFE4A0"])]
        # Deterministic organic wave interference so neighboring bulbs look like natural living firelight
        out = []
        for i in range(n):
            v = 0.5 + 0.30 * math.sin(i * 1.15) + 0.20 * math.cos(i * 2.35 + 0.7)
            out.append(_rgb_to_hex(_sample_gradient(palette, max(0.0, min(1.0, v)), cyclic=False)))
        return out

    if kind == "pillar_frame":
        pillar = _hex_to_rgb(str(params.get("pillar", "#FFE099")))
        mid_col = _hex_to_rgb(str(params.get("mid", "#FF8814")))
        fill = _hex_to_rgb(str(params.get("fill", "#220A00")))
        mid_idx = n // 2
        out = []
        for i in range(n):
            if i in (0, 1, n - 2, n - 1):
                out.append(_rgb_to_hex(pillar if i in (0, n - 1) else _lerp_rgb(pillar, fill, 0.45)))
            elif abs(i - mid_idx) <= 1:
                out.append(_rgb_to_hex(pillar if i == mid_idx else mid_col))
            elif i % 4 == 0:
                out.append(_rgb_to_hex(_lerp_rgb(mid_col, fill, 0.35)))
            else:
                out.append(_rgb_to_hex(fill))
        return out

    raise LeproError(f"Unknown per-bulb generator '{generator}'.")


def encode_e1_effect(
    colors: list[str],
    effect: str = "gradient",
    speed: int = 50,
    length: int = 15,
) -> str:
    """Encode equal-weighted multi-color N01 d50 payload."""
    return encode_e1_segments([(c, 1) for c in colors], effect=effect, speed=speed, length=length)


def product_series(device: dict[str, Any]) -> str:
    for key in ("proId", "pid"):
        raw = device.get(key)
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            continue
        if pid in E1_PRODUCT_SERIES:
            return E1_PRODUCT_SERIES[pid]
    return str(device.get("series") or device.get("pid") or "").strip().upper()


def device_name(device: dict[str, Any]) -> str:
    for key in ("friendlyName", "nickname", "deviceName", "devName", "name"):
        val = device.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return str(device.get("did") or "Lepro Light")


def is_light_device(device: dict[str, Any]) -> bool:
    for key in ("type", "deviceType", "devType"):
        val = device.get(key)
        if val is not None:
            try:
                if int(val) == 2 and product_series(device) == "P1":
                    return False
                if int(val) == 1:
                    return True
            except (TypeError, ValueError):
                pass
    return product_series(device) != "P1"


def effect_family_for_device(device: dict[str, Any], effect_map: dict[str, str]) -> str:
    series = product_series(device)
    if series.startswith(("E1-", "EE1-")):
        return "striplight"
    if series in effect_map and isinstance(effect_map[series], str):
        return effect_map[series]
    candidate = device.get("effect")
    if isinstance(candidate, str) and candidate in EFFECT_FAMILIES:
        return candidate
    return "striplight"


def selected_effect(
    scene: dict[str, Any], family: str | None, *, root_fallback: bool = True
) -> tuple[str, str] | None:
    value = scene.get(family if family in EFFECT_FAMILIES else "d5")
    if family == "striplight" and not isinstance(value, dict):
        value = scene.get("neonlight")
    if root_fallback and not isinstance(value, dict):
        value = scene.get("d5")
    if not isinstance(value, dict):
        return None
    dp, res = value.get("dp"), value.get("res")
    if not isinstance(dp, str):
        return None
    if dp in {"d3", "d52"}:
        return dp, ""
    if dp not in {"d5", "d6", "d50"} or not isinstance(res, str) or not res:
        return None
    if dp == "d5":
        hs = res[:8]
        if len(hs) != 8 or parse_lepro_hsv(f"{hs}0000") is None:
            return None
        res = res if parse_lepro_hsv(res) is not None else f"{hs}0000"
    if dp == "d6":
        try:
            scene_brightness(res, 1000)
        except ValueError:
            return None
    return dp, res


def saved_scene_brightness(scene: dict[str, Any], family: str | None) -> int:
    value = scene.get(family if family in EFFECT_FAMILIES else "d5")
    if family == "striplight" and not isinstance(value, dict):
        value = scene.get("neonlight")
    if not isinstance(value, dict):
        value = scene.get("d5")
    metadata = value.get("scene", "") if isinstance(value, dict) else ""
    if isinstance(metadata, str):
        fields = dict(
            part.split("=") for part in metadata.split("&") if part.count("=") == 1
        )
        try:
            return clamp_effect_brightness(int(fields.get("brightness", 1000)))
        except (ValueError, TypeError):
            pass
    return 1000


def extract_themes_from_scenes(
    scenes: list[dict[str, Any]], family: str | None
) -> list[ThemeSpec]:
    entries: list[ThemeSpec] = []
    used_names: set[str] = set()
    seen_payloads: set[tuple[str, str]] = set()
    for idx, scene in enumerate(scenes, start=1):
        if not isinstance(scene, dict):
            continue
        selected = selected_effect(scene, family)
        if selected is None:
            continue
        dp, payload = selected
        if payload and (dp, payload) in seen_payloads:
            continue
        if payload:
            seen_payloads.add((dp, payload))
        label = scene.get("scene")
        if not isinstance(label, str) or "=" in label:
            label = None
        raw_name = scene.get("name") or scene.get("groupName") or label or f"Scene {scene.get('cid', idx)}"
        base_name = str(raw_name).strip() or f"Scene {idx}"
        name = base_name
        suffix = 2
        while name in used_names:
            name = f"{base_name} {suffix}"
            suffix += 1
        used_names.add(name)
        entries.append(
            ThemeSpec(
                name=name,
                datapoint=dp,
                payload=payload,
                brightness=saved_scene_brightness(scene, family),
            )
        )
    return entries


def _parse_segments_list(raw: Any) -> tuple[tuple[str, int], ...]:
    if not isinstance(raw, list):
        return ()
    out: list[tuple[str, int]] = []
    for item in raw:
        if isinstance(item, list) and len(item) == 2:
            out.append((str(item[0]), int(item[1])))
        elif isinstance(item, dict) and "hex" in item:
            out.append((str(item["hex"]), int(item.get("w", item.get("weight", 1)))))
    return tuple(out)


def load_theme_specs(
    path: Path,
    *,
    holiday_filter: str | None = None,
    only_enabled: bool = True,
) -> list[ThemeSpec]:
    """Load ThemeSpec definitions from a JSON file (flat array or holiday-keyed object)."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        items = [x for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        for holiday_key, entries in raw.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict):
                    items.append({"holiday": holiday_key, **entry})
    else:
        raise LeproError(f"{path} must contain a JSON array or holiday-keyed object.")

    specs: list[ThemeSpec] = []
    for idx, item in enumerate(items, start=1):
        if only_enabled and item.get("enabled", True) is False:
            continue
        holiday = str(item.get("holiday", "everyday")).strip().lower() or "everyday"
        if holiday_filter and holiday != holiday_filter.strip().lower():
            continue
        name = str(item.get("name") or f"Theme {idx}").strip()
        theme_id = str(item.get("id") or "").strip()
        brightness = clamp_effect_brightness(int(item.get("brightness", 1000)))
        dual_mode = str(item.get("dual_mode", "sync")).strip().lower() or "sync"
        effect = str(item.get("effect", "clockwise")).strip().lower()
        speed = int(item.get("speed", 18))
        generator = str(item.get("generator", "")).strip().lower()
        gen_params = tuple(item.get("params", {}).items()) if isinstance(item.get("params"), dict) else ()
        generator_b = str(item.get("generator_b", "")).strip().lower()
        gen_params_b = tuple(item.get("params_b", {}).items()) if isinstance(item.get("params_b"), dict) else ()
        segments = _parse_segments_list(item.get("segments"))
        colors = tuple(str(c) for c in item.get("colors", [])) if isinstance(item.get("colors"), list) else ()
        segments_b = _parse_segments_list(item.get("segments_b"))
        colors_b = tuple(str(c) for c in item.get("colors_b", [])) if isinstance(item.get("colors_b"), list) else ()
        effect_b = str(item.get("effect_b", "")).strip().lower()
        speed_b = int(item["speed_b"]) if item.get("speed_b") is not None else None

        if "datapoint" in item and "payload" in item:
            specs.append(
                ThemeSpec(
                    name=name,
                    holiday=holiday,
                    theme_id=theme_id,
                    brightness=brightness,
                    datapoint=str(item["datapoint"]),
                    payload=str(item["payload"]),
                )
            )
        elif generator or segments or colors or "hex" in item or "kelvin" in item:
            specs.append(
                ThemeSpec(
                    name=name,
                    holiday=holiday,
                    theme_id=theme_id,
                    brightness=brightness,
                    dual_mode=dual_mode,
                    effect=effect,
                    speed=speed,
                    generator=generator,
                    gen_params=gen_params,
                    segments=segments,
                    colors=colors,
                    hex_color=str(item.get("hex", "")),
                    kelvin=int(item["kelvin"]) if item.get("kelvin") is not None else None,
                    generator_b=generator_b,
                    gen_params_b=gen_params_b,
                    segments_b=segments_b,
                    colors_b=colors_b,
                    effect_b=effect_b,
                    speed_b=speed_b,
                )
            )
        else:
            raise LeproError(
                f"Theme entry #{idx} ('{name}') in {path} must define generator, segments, colors, hex, kelvin, or datapoint+payload."
            )
    return specs


def render_pixels_for_strip(
    spec: ThemeSpec, led_length: int, *, strip_index: int = 0
) -> list[str]:
    """Return the exact per-bulb hex color array for a ThemeSpec on a specific strip."""
    is_secondary = strip_index % 2 == 1
    generator = spec.generator
    gen_params = dict(spec.gen_params)
    segments = spec.segments
    colors = spec.colors

    if is_secondary and spec.dual_mode in ("mirror", "complement"):
        if spec.generator_b:
            generator = spec.generator_b
        if spec.gen_params_b:
            gen_params = dict(spec.gen_params_b)
        if spec.segments_b:
            segments = spec.segments_b
        elif spec.colors_b:
            colors = spec.colors_b

    if generator:
        return generate_per_bulb_pixels(generator, gen_params, led_length)
    if segments:
        weights = [max(1, w) for _, w in segments]
        scaled = _scale_weights(weights, led_length)
        out: list[str] = []
        for (col, _), cnt in zip(segments, scaled):
            out.extend([col] * cnt)
        return out[:led_length]
    if colors:
        return [colors[i % len(colors)] for i in range(led_length)]
    if spec.hex_color:
        return [spec.hex_color] * led_length
    return ["#FFAA33"] * led_length


def build_transition_frames(
    prev_pixels: list[str],
    next_pixels: list[str],
    transition: str = "crossfade",
    steps: int = 5,
) -> list[list[str]]:
    """Build smooth per-bulb transition frames between two scenes.

    Supported transitions:
      - crossfade:    smooth per-bulb linear RGB blend
      - curtain_wipe: sweeps next scene left-to-right across the roofline
      - center_bloom: expands next scene outward from center peak to outer corners
      - dip_to_ember: softens through warm dark ember glow before rising into next scene
    """
    n = len(next_pixels)
    if len(prev_pixels) != n or steps <= 0 or transition == "cut":
        return []
    kind = transition.strip().lower()
    src = [_hex_to_rgb(c) for c in prev_pixels]
    dst = [_hex_to_rgb(c) for c in next_pixels]
    frames: list[list[str]] = []

    if kind == "curtain_wipe":
        for s in range(1, steps + 1):
            cut = int(round((s / (steps + 1)) * n))
            row = []
            for i in range(n):
                if i < cut:
                    row.append(_rgb_to_hex(dst[i]))
                elif i == cut:
                    row.append(_rgb_to_hex(_lerp_rgb(src[i], dst[i], 0.5)))
                else:
                    row.append(_rgb_to_hex(src[i]))
            frames.append(row)
        return frames

    if kind == "center_bloom":
        mid = (n - 1) / 2.0
        for s in range(1, steps + 1):
            radius = (s / (steps + 1)) * (mid + 0.5)
            row = []
            for i in range(n):
                dist = abs(i - mid)
                if dist <= radius:
                    row.append(_rgb_to_hex(dst[i]))
                elif dist <= radius + 1.0:
                    row.append(_rgb_to_hex(_lerp_rgb(src[i], dst[i], 0.5)))
                else:
                    row.append(_rgb_to_hex(src[i]))
            frames.append(row)
        return frames

    if kind == "dip_to_ember":
        ember = (42, 14, 0)  # warm dark amber ember
        half = max(1, steps // 2)
        for s in range(1, half + 1):
            t = s / (half + 1)
            frames.append([_rgb_to_hex(_lerp_rgb(c, ember, t)) for c in src])
        frames.append([_rgb_to_hex(ember) for _ in range(n)])
        rem = max(1, steps - half - 1)
        for s in range(1, rem + 1):
            t = s / (rem + 1)
            frames.append([_rgb_to_hex(_lerp_rgb(ember, c, t)) for c in dst])
        return frames

    if kind == "ripple_wave":
        crest_color = (255, 224, 150)  # golden magic wave crest
        for s in range(1, steps + 1):
            cut = int(round((s / (steps + 1)) * n))
            row = []
            for i in range(n):
                if i < cut - 1:
                    row.append(_rgb_to_hex(dst[i]))
                elif abs(i - cut) <= 1:
                    row.append(_rgb_to_hex(_lerp_rgb(dst[i], crest_color, 0.75)))
                else:
                    row.append(_rgb_to_hex(src[i]))
            frames.append(row)
        return frames

    if kind == "converge_inward":
        mid = (n - 1) / 2.0
        for s in range(1, steps + 1):
            inward = (s / (steps + 1)) * (mid + 0.5)
            row = []
            for i in range(n):
                edge_dist = min(i, (n - 1) - i)
                if edge_dist < inward:
                    row.append(_rgb_to_hex(dst[i]))
                elif edge_dist < inward + 1.0:
                    row.append(_rgb_to_hex(_lerp_rgb(src[i], dst[i], 0.5)))
                else:
                    row.append(_rgb_to_hex(src[i]))
            frames.append(row)
        return frames

    # Default: smooth crossfade
    for s in range(1, steps + 1):
        t = s / (steps + 1)
        frames.append([_rgb_to_hex(_lerp_rgb(a, b, t)) for a, b in zip(src, dst)])
    return frames


def load_story_acts(path: Path, holiday: str) -> list[dict[str, Any]]:
    """Load the evening story acts for a holiday from stories.json (falls back to everyday)."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    story = raw.get(holiday) or raw.get("everyday")
    if not isinstance(story, dict) or not isinstance(story.get("acts"), list):
        raise LeproError(f"No valid story acts found for holiday '{holiday}' in {path}.")
    return story["acts"]


def specs_for_evening_progress(
    acts: list[dict[str, Any]], holiday: str, progress: float
) -> tuple[str, list[ThemeSpec]]:
    """Select the active story Act and its ordered chapter ThemeSpecs for evening progress (0.0..1.0)."""
    p = max(0.0, min(0.9999, progress))
    chosen_act = acts[-1]
    for act in acts:
        if float(act.get("start_pct", 0.0)) <= p < float(act.get("end_pct", 1.0)):
            chosen_act = act
            break

    act_name = str(chosen_act.get("name", "Evening Story"))
    specs: list[ThemeSpec] = []
    for idx, ch in enumerate(chosen_act.get("chapters", []), start=1):
        if not isinstance(ch, dict):
            continue
        raw_beats = ch.get("beats")
        beats: list[tuple[str, int]] = []
        if isinstance(raw_beats, list):
            for b in raw_beats:
                if isinstance(b, dict) and b.get("effect"):
                    beats.append((str(b["effect"]).strip().lower(), int(b.get("speed", ch.get("speed", 18)))))
        specs.append(
            ThemeSpec(
                name=str(ch.get("name") or f"Chapter {idx}").strip(),
                holiday=holiday,
                theme_id=str(ch.get("id") or "").strip(),
                brightness=clamp_effect_brightness(int(ch.get("brightness", 1000))),
                dual_mode=str(ch.get("dual_mode", "sync")).strip().lower() or "sync",
                effect=str(ch.get("effect", "clockwise")).strip().lower(),
                speed=int(ch.get("speed", 16)),
                transition=str(ch.get("transition", "crossfade")).strip().lower(),
                act_name=act_name,
                beats=tuple(beats),
                generator=str(ch.get("generator", "")).strip().lower(),
                gen_params=tuple(ch.get("params", {}).items()) if isinstance(ch.get("params"), dict) else (),
                generator_b=str(ch.get("generator_b", "")).strip().lower(),
                gen_params_b=tuple(ch.get("params_b", {}).items()) if isinstance(ch.get("params_b"), dict) else (),
                effect_b=str(ch.get("effect_b", "")).strip().lower(),
                speed_b=int(ch["speed_b"]) if ch.get("speed_b") is not None else None,
            )
        )
    return act_name, specs


def render_theme_for_strip(
    spec: ThemeSpec, led_length: int, *, strip_index: int = 0
) -> ThemeEntry:
    """Render a ThemeSpec into a concrete ThemeEntry for a specific strip (0=primary, 1=secondary)."""
    if spec.payload:
        return ThemeEntry(
            name=spec.name,
            datapoint=spec.datapoint,
            payload=spec.payload,
            brightness=spec.brightness,
            holiday=spec.holiday,
            theme_id=spec.theme_id,
        )

    is_secondary = strip_index % 2 == 1
    effect = spec.effect
    speed = spec.speed
    generator = spec.generator
    gen_params = dict(spec.gen_params)
    segments = spec.segments
    colors = spec.colors

    if is_secondary:
        if spec.dual_mode == "mirror":
            effect = spec.effect_b or mirror_effect(spec.effect)
            if spec.generator_b:
                generator = spec.generator_b
            if spec.gen_params_b:
                gen_params = dict(spec.gen_params_b)
            if spec.segments_b:
                segments = spec.segments_b
            elif spec.colors_b:
                colors = spec.colors_b
            if spec.speed_b is not None:
                speed = spec.speed_b
        elif spec.dual_mode == "complement":
            if spec.generator_b:
                generator = spec.generator_b
            if spec.gen_params_b:
                gen_params = dict(spec.gen_params_b)
            if spec.segments_b:
                segments = spec.segments_b
            elif spec.colors_b:
                colors = spec.colors_b
            effect = spec.effect_b or mirror_effect(spec.effect)
            if spec.speed_b is not None:
                speed = spec.speed_b

    if generator:
        pixels = generate_per_bulb_pixels(generator, gen_params, led_length)
        payload = encode_e1_pixels(pixels, effect=effect, speed=speed)
    elif segments:
        payload = encode_e1_segments(list(segments), effect=effect, speed=speed, length=led_length)
    elif colors:
        payload = encode_e1_effect(list(colors), effect=effect, speed=speed, length=led_length)
    elif spec.hex_color:
        payload = encode_e1_solid_hex(spec.hex_color, length=led_length)
    elif spec.kelvin is not None:
        payload = encode_e1_white_kelvin(spec.kelvin, length=led_length)
    else:
        raise LeproError(f"Theme '{spec.name}' has no renderable payload.")

    return ThemeEntry(
        name=spec.name,
        datapoint="d50",
        payload=payload,
        brightness=spec.brightness,
        holiday=spec.holiday,
        theme_id=spec.theme_id,
    )


def build_command_values(
    theme: ThemeEntry, brightness_override_pct: int | None = None
) -> dict[str, Any]:
    if brightness_override_pct is not None:
        level = clamp_effect_brightness(round(max(10, min(100, brightness_override_pct)) * 10))
    else:
        level = clamp_effect_brightness(theme.brightness)

    values: dict[str, Any] = {"d1": 1, "d2": 2, theme.datapoint: theme.payload}
    if theme.datapoint == "d50":
        values["d52"] = level
    elif theme.datapoint == "d6" and brightness_override_pct is not None:
        values["d6"] = scene_brightness(theme.payload, level)
    elif theme.datapoint == "d5":
        values["d5"] = f"{theme.payload[:8]}{level:04X}"
    elif theme.datapoint in {"d3", "d52"}:
        values[theme.datapoint] = level
    return values


def choose_next_spec(
    specs: list[ThemeSpec],
    primary_state: dict[str, Any],
    primary_length: int,
    *,
    mode: str = "sequential",
    interval_minutes: int = 10,
    requested_theme: str | None = None,
    now_ts: float | None = None,
) -> ThemeSpec:
    if not specs:
        raise LeproError("No playable themes available to cycle.")

    if requested_theme:
        needle = requested_theme.strip().lower()
        for s in specs:
            if s.name.lower() == needle or (s.theme_id and s.theme_id.lower() == needle):
                return s
        for s in specs:
            if needle in s.name.lower() or (s.theme_id and needle in s.theme_id.lower()):
                return s
        available = ", ".join(s.name for s in specs)
        raise LeproError(f"Requested theme '{requested_theme}' not found. Available: {available}")

    current_idx: int | None = None
    for idx, spec in enumerate(specs):
        rendered = render_theme_for_strip(spec, primary_length, strip_index=0)
        cur_val = primary_state.get(rendered.datapoint)
        if not isinstance(cur_val, str) or not rendered.payload:
            continue
        if cur_val == rendered.payload:
            current_idx = idx
            break
        if rendered.datapoint == "d5" and cur_val[:8].lower() == rendered.payload[:8].lower():
            current_idx = idx
            break

    if mode.strip().lower() == "random":
        if len(specs) == 1:
            return specs[0]
        candidates = [s for i, s in enumerate(specs) if i != current_idx]
        return random.choice(candidates)

    if current_idx is not None:
        return specs[(current_idx + 1) % len(specs)]

    ts = now_ts if now_ts is not None else time.time()
    step = max(1, interval_minutes) * 60
    return specs[int(ts // step) % len(specs)]


class LeproCloudClient:
    """Minimal synchronous client for Lepro Cloud REST."""

    def __init__(self, region: str | None = None) -> None:
        self.session = requests.Session()
        self.host = REGIONS[region] if region and region in REGIONS else REGION_DISCOVERY_HOST
        self.token: str | None = None
        self.uid: str | None = None
        self.secret: str | None = None

    def _headers(self) -> dict[str, str]:
        headers = {
            "App-Name": APP_NAME,
            "App-Version": APP_VERSION,
            "Platform": "2",
            "Language": DEFAULT_LANGUAGE,
            "Slanguage": DEFAULT_LANGUAGE,
            "Timestamp": str(_now_ts()),
            "User-Agent": f"LE/{APP_VERSION} (Python)",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
            headers["token"] = self.token
        return headers

    def _request(
        self,
        method: str,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        _redirected: bool = False,
    ) -> dict[str, Any]:
        url = f"https://{self.host}{path}"
        resp = self.session.request(
            method,
            url,
            data=data,
            headers=self._headers(),
            timeout=REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        if 300 <= resp.status_code < 400:
            raise LeproError(f"Unexpected HTTP redirect ({resp.status_code}) from {self.host}")
        try:
            payload = resp.json()
        except ValueError as err:
            raise LeproError(f"Invalid JSON response (HTTP {resp.status_code})") from err
        if not isinstance(payload, dict):
            raise LeproError("Lepro API returned a non-object response")

        code = payload.get("code")
        if code == -100 and not _redirected:
            host = (payload.get("data") or {}).get("apiHost") if isinstance(payload.get("data"), dict) else None
            if host not in REGIONS.values():
                raise LeproError(f"Lepro redirected to unknown API host: {host}")
            self.host = host
            return self._request(method, path, data, _redirected=True)

        if resp.status_code == 401 or code in (-202, -203, -204, -205, -900, 401, 1001, 1002):
            raise LeproError(
                f"Lepro authentication failed (HTTP {resp.status_code}, code={code}). "
                "Verify LEPRO_EMAIL and LEPRO_PASSWORD."
            )
        if resp.status_code >= 400 or code != 0:
            raise LeproError(f"Lepro API error on {path}: HTTP {resp.status_code}, code={code}")

        body = payload.get("data")
        if isinstance(body, list):
            return {"list": body}
        if isinstance(body, dict):
            return body
        raise LeproError(f"Lepro API returned invalid data on {path}")

    def resolve_region(self, email: str) -> str:
        prev_host = self.host
        self.host = REGION_DISCOVERY_HOST
        try:
            info = self._request("POST", "/user/region", {"account": email, "timestamp": str(_now_ts())})
            api_host = str(info.get("apiHost") or "")
            for region_name, host in REGIONS.items():
                if host == api_host:
                    self.host = host
                    return region_name
            raise LeproError(f"Unknown Lepro region host returned: {api_host}")
        except Exception:
            self.host = prev_host
            raise

    def login(self, email: str, password: str, region: str | None = None) -> None:
        if region and region in REGIONS:
            self.host = REGIONS[region]
        else:
            self.resolve_region(email)
        result = self._request(
            "POST",
            "/user/login",
            {
                "platform": "2",
                "account": email,
                "password": password,
                "mac": _persistent_mac(email),
                "timestamp": str(_now_ts()),
                "language": DEFAULT_LANGUAGE,
                "fcmToken": "",
            },
        )
        self.token = result.get("token")
        self.uid = result.get("uid")
        self.secret = result.get("secret")
        if not self.token or not self.secret:
            raise LeproError("Lepro login returned incomplete credentials.")

    def profile(self) -> dict[str, Any]:
        return self._request("GET", "/user/profile")

    def devices(self) -> list[dict[str, Any]]:
        families = self._request("GET", f"/family/list/timestamp/{_now_ts()}").get("list", [])
        by_did: dict[str, dict[str, Any]] = {}
        for fam in families:
            fid = fam.get("fid")
            if not fid:
                continue
            devs = self._request("GET", f"/v3/device/list/fid/{fid}/timestamp/{_now_ts()}").get("list", [])
            for dev in devs:
                did = dev.get("did")
                if not did:
                    continue
                key = str(did)
                dev.setdefault("fid", fid)
                existing_fids = by_did.get(key, {}).get("_family_ids", [])
                dev["_family_ids"] = list(dict.fromkeys([*existing_fids, str(fid)]))
                by_did[key] = {**by_did.get(key, {}), **dev}
        # Stable ordering by name then did so strip 0 / strip 1 roles stay consistent
        return sorted(by_did.values(), key=lambda d: (device_name(d).lower(), str(d.get("did"))))

    def download_text(self, url_or_pem: str) -> str:
        if "-----BEGIN" in url_or_pem:
            return url_or_pem
        url = url_or_pem
        for _ in range(6):
            parsed = urlsplit(url)
            trusted = parsed.scheme == "https" and parsed.hostname == self.host
            resp = self.session.get(
                url,
                headers=self._headers() if trusted else {},
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                if not loc:
                    raise LeproError("Invalid redirect downloading MQTT certificate")
                url = urljoin(url, loc)
                continue
            resp.raise_for_status()
            return resp.text
        raise LeproError("Redirect limit exceeded downloading MQTT certificate")

    def load_mqtt_private_key(self) -> str:
        key_b64 = os.environ.get("LEPRO_MQTT_CLIENT_KEY_B64", "").strip()
        if key_b64:
            return base64.b64decode(key_b64).decode("utf-8").strip() + "\n"
        key_file = os.environ.get("LEPRO_MQTT_CLIENT_KEY_FILE", "").strip()
        if key_file:
            return Path(key_file).expanduser().read_text(encoding="utf-8").strip() + "\n"
        local_default = Path(__file__).resolve().parent / "mqtt_client_key.pem"
        if local_default.is_file():
            return local_default.read_text(encoding="utf-8").strip() + "\n"
        key_url = os.environ.get("LEPRO_MQTT_KEY_URL", DEFAULT_MQTT_KEY_URL).strip()
        resp = self.session.get(key_url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        text = resp.text.strip()
        if "-----BEGIN" not in text:
            raise LeproError("Downloaded MQTT private key is not valid PEM.")
        return text + "\n"


class LeproMqttMultiSession:
    """Short-lived MQTT session controlling one or more Lepro lights simultaneously."""

    def __init__(self, api: LeproCloudClient, profile: dict[str, Any], device_ids: list[str]) -> None:
        self.api = api
        self.profile = profile
        self.device_ids = [str(d) for d in device_ids]
        self.states: dict[str, dict[str, Any]] = {d: {} for d in self.device_ids}
        self._state_events: dict[str, threading.Event] = {d: threading.Event() for d in self.device_ids}
        self._connected = threading.Event()
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._client: mqtt.Client | None = None

    def __enter__(self) -> "LeproMqttMultiSession":
        info = self.profile.get("mqtt")
        if not isinstance(info, dict) or not all(info.get(k) for k in ("host", "port", "root", "cert")):
            raise LeproError("Lepro profile did not contain MQTT connection info.")

        root_pem = self.api.download_text(str(info["root"]))
        cert_pem = self.api.download_text(str(info["cert"]))
        key_pem = self.api.load_mqtt_private_key()

        self._tmp = tempfile.TemporaryDirectory(prefix="lepro_e1_")
        d = Path(self._tmp.name)
        root_path = d / "root.pem"
        cert_path = d / "cert.pem"
        key_path = d / "key.pem"
        for p, content in ((root_path, root_pem), (cert_path, cert_pem), (key_path, key_pem)):
            p.write_text(content, encoding="utf-8")
            p.chmod(0o600)

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"lepro-app-{self.api.secret}",
            clean_session=True,
        )
        client.tls_set(
            ca_certs=str(root_path),
            certfile=str(cert_path),
            keyfile=str(key_path),
            keyfile_password=self.api.secret,
            tls_version=ssl.PROTOCOL_TLS_CLIENT,
        )
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        client.connect(str(info["host"]), int(info["port"]), keepalive=20)
        client.loop_start()
        self._client = client

        if not self._connected.wait(timeout=12):
            raise LeproError("Timed out connecting to Lepro MQTT broker.")
        return self

    def __exit__(self, *_: Any) -> None:
        if self._client is not None:
            try:
                self._client.disconnect()
            finally:
                self._client.loop_stop()
                self._client = None
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None

    def _on_connect(self, client: mqtt.Client, _u: Any, _f: Any, rc: Any, _p: Any) -> None:
        if getattr(rc, "is_failure", False) or (isinstance(rc, int) and rc != 0):
            return
        for did in self.device_ids:
            for suffix in SUBSCRIBE_SUFFIXES:
                client.subscribe(f"{MQTT_TOPIC_PREFIX}/{did}/prp/{suffix}", qos=0)
        self._connected.set()

    def _on_message(self, _client: mqtt.Client, _u: Any, msg: mqtt.MQTTMessage) -> None:
        parts = msg.topic.split("/")
        if len(parts) < 4 or parts[0] != MQTT_TOPIC_PREFIX:
            return
        did = parts[1]
        if did not in self.states:
            return
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except Exception:
            return
        if isinstance(payload, dict) and isinstance(payload.get("d"), dict):
            self.states[did].update(payload["d"])
            self._state_events[did].set()

    def query_all_states(self, timeout: float = 5.0) -> dict[str, dict[str, Any]]:
        assert self._client is not None
        for did in self.device_ids:
            self._state_events[did].clear()
            payload = {"id": random.randrange(1_000_000_000), "d": list(E1_STATE_DATAPOINTS)}
            self._client.publish(
                f"{MQTT_TOPIC_PREFIX}/{did}/prp/get",
                json.dumps(payload, separators=(",", ":")),
                qos=0,
            )
        deadline = time.monotonic() + timeout
        for did in self.device_ids:
            remaining = max(0.0, deadline - time.monotonic())
            self._state_events[did].wait(timeout=remaining)
        return {d: dict(s) for d, s in self.states.items()}

    def is_connected(self) -> bool:
        return self._client is not None and bool(self._client.is_connected())

    def send_command(self, did: str, values: dict[str, Any]) -> None:
        assert self._client is not None
        cmd_id = random.randrange(1_000_000_000)
        message = json.dumps({"id": cmd_id, "d": values}, separators=(",", ":"))
        info = self._client.publish(f"{MQTT_TOPIC_PREFIX}/{did}/prp/set", message, qos=0)
        info.wait_for_publish(timeout=5)


def select_target_devices(
    devices: list[dict[str, Any]], device_id_filter: str | None, device_name_filter: str | None
) -> list[dict[str, Any]]:
    lights = [d for d in devices if is_light_device(d)]
    if not lights:
        raise LeproError("No light devices found on this Lepro account.")
    if device_id_filter:
        wanted = {x.strip() for x in device_id_filter.split(",") if x.strip()}
        matched = [d for d in lights if str(d.get("did")) in wanted]
        if not matched:
            raise LeproError(f"No devices matched LEPRO_DEVICE_ID='{device_id_filter}'.")
        return matched
    if device_name_filter:
        needles = [x.strip().lower() for x in device_name_filter.split(",") if x.strip()]
        matched = [d for d in lights if any(n in device_name(d).lower() for n in needles)]
        if not matched:
            raise LeproError(f"No devices matched LEPRO_DEVICE_NAME='{device_name_filter}'.")
        return matched
    # By default, control ALL E1 / EE1 string lights on the account!
    e1_lights = [d for d in lights if product_series(d).startswith(("E1", "EE1"))]
    return e1_lights or lights


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cycle Lepro E1 dual-string holiday themes via Lepro Cloud.")
    parser.add_argument("--list", action="store_true", help="List discovered devices and enabled themes.")
    parser.add_argument("--themes-file", default=os.environ.get("LEPRO_THEMES_FILE", "themes.json"),
                        help="Fallback themes JSON file (default: themes.json).")
    parser.add_argument("--stories-file", default=os.environ.get("LEPRO_STORIES_FILE", ""),
                        help="Explicit evening story arc JSON file (overrides --story-profile).")
    parser.add_argument("--story-profile", default=os.environ.get("LEPRO_STORY_PROFILE", "mode2"),
                        help="Named story mode: 'mode1' (Cozy Classic) or 'mode2' (Elaborate Cinematic).")
    parser.add_argument("--holiday", default=os.environ.get("LEPRO_HOLIDAY", ""),
                        help="Override holiday category (christmas, halloween, easter, etc.).")
    parser.add_argument("--theme", default=os.environ.get("LEPRO_THEME", ""),
                        help="Activate a specific theme by name or ID.")
    parser.add_argument("--off", action="store_true", help="Turn all target lights off.")
    parser.add_argument("--demo", action="store_true",
                        help="Run a ~1-minute live showcase across all target lights.")
    parser.add_argument("--probe", action="store_true",
                        help="Probe hardware per-bulb d50 group limits on connected E1 lights.")
    parser.add_argument("--continuous", action="store_true",
                        help="Run continuously until local midnight (or LEPRO_MAX_RUN_MINUTES) with exact equal theme intervals.")
    parser.add_argument("--force", action="store_true",
                        help="Run even if outside sunset-to-midnight hours.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Inspect state and show next theme without sending commands.")
    args = parser.parse_args(argv)

    tz_name = os.environ.get("LEPRO_TIMEZONE", "Europe/London").strip() or "Europe/London"
    tz = ZoneInfo(tz_name)
    now_local = datetime.now(tz)
    lat = float(os.environ.get("LEPRO_LAT", str(DEFAULT_LAT)) or DEFAULT_LAT)
    lon = float(os.environ.get("LEPRO_LON", str(DEFAULT_LON)) or DEFAULT_LON)
    sunset_offset = int(os.environ.get("LEPRO_SUNSET_OFFSET_MINUTES", "0") or "0")

    continuous = args.continuous or parse_bool_env("LEPRO_CONTINUOUS", default=False)
    max_wait_before_sunset = int(os.environ.get("LEPRO_MAX_WAIT_BEFORE_SUNSET_MINUTES", "210") or "210")
    max_run_minutes = int(os.environ.get("LEPRO_MAX_RUN_MINUTES", "300") or "300")

    schedule_mode = os.environ.get("LEPRO_SCHEDULE_MODE", "sunset_to_midnight").strip().lower()
    scheduled_off = False

    if not args.list and not args.force and not args.off and not args.demo and not args.probe:
        if schedule_mode == "sunset_to_midnight":
            sunset_today = compute_sunset_local(now_local.date(), lat=lat, lon=lon, tz_name=tz_name) + timedelta(
                minutes=sunset_offset
            )
            if continuous and now_local < sunset_today and not (now_local.hour == 0 and now_local.minute < 45):
                wait_secs = (sunset_today - now_local).total_seconds()
                if wait_secs <= max_wait_before_sunset * 60:
                    print(
                        f"Schedule ({tz_name}): Waiting {int(wait_secs // 60)}m {int(wait_secs % 60)}s "
                        f"until sunset at {sunset_today.strftime('%H:%M')}...",
                        flush=True,
                    )
                    if not args.dry_run:
                        time.sleep(wait_secs)
                        now_local = datetime.now(tz)
                else:
                    print(
                        f"Schedule ({tz_name}): Sunset ({sunset_today.strftime('%H:%M')}) is more than "
                        f"{max_wait_before_sunset}m away; skipping this shift.",
                        flush=True,
                    )
                    _write_github_output("reached_midnight", "true")
                    return 0

            decision, reason = sunset_to_midnight_action(
                now_local,
                lat=lat,
                lon=lon,
                tz_name=tz_name,
                sunset_offset_minutes=sunset_offset,
            )
            print(f"Schedule ({tz_name}): {reason}", flush=True)
            if decision == "skip":
                _write_github_output("reached_midnight", "true")
                return 0
            if decision == "off":
                scheduled_off = True
        else:
            active_hours = os.environ.get("LEPRO_ACTIVE_HOURS", "").strip()
            if active_hours and not parse_active_hours(active_hours, tz_name, now=now_local):
                print(f"Outside LEPRO_ACTIVE_HOURS ({active_hours} {tz_name}); skipping.")
                return 0

    holiday = args.holiday.strip().lower() or active_holiday_for_date(now_local.date())
    print(f"Active holiday for {now_local.strftime('%Y-%m-%d')}: {holiday}")

    email = os.environ.get("LEPRO_EMAIL", "").strip()
    password = os.environ.get("LEPRO_PASSWORD", "")
    if not email or not password:
        raise LeproError("LEPRO_EMAIL and LEPRO_PASSWORD environment variables are required.")

    region = os.environ.get("LEPRO_REGION", "").strip() or None
    api = LeproCloudClient(region=region)
    api.login(email, password, region=region)
    print(f"Authenticated with Lepro Cloud ({api.host}).")

    profile = api.profile()
    devices = api.devices()
    targets = select_target_devices(
        devices,
        os.environ.get("LEPRO_DEVICE_ID"),
        os.environ.get("LEPRO_DEVICE_NAME"),
    )
    print(f"Target devices ({len(targets)}):")
    for idx, d in enumerate(targets):
        print(f"  [{idx + 1}] {device_name(d)} (series={product_series(d) or 'unknown'})")

    themes_path = Path(args.themes_file)
    if args.list:
        if themes_path.is_file():
            specs = load_theme_specs(themes_path, holiday_filter=holiday, only_enabled=True)
            print(f"\nEnabled '{holiday}' themes in {themes_path} ({len(specs)}):")
            for idx, s in enumerate(specs, start=1):
                print(f"  {idx:2d}. {s.name} (effect={s.effect}, speed={s.speed}%, dual={s.dual_mode})")
        return 0

    only_when_on = parse_bool_env("LEPRO_ONLY_WHEN_ON", default=False) and not args.force
    mode = os.environ.get("LEPRO_MODE", "sequential").strip() or "sequential"
    interval_minutes = int(os.environ.get("LEPRO_INTERVAL_MINUTES", "2") or "2")
    steps_per_run = max(1, int(os.environ.get("LEPRO_STEPS_PER_RUN", "1") or "1"))
    step_seconds = max(5, int(os.environ.get("LEPRO_STEP_SECONDS", "120") or "120"))
    brightness_env = os.environ.get("LEPRO_BRIGHTNESS", "100").strip()
    brightness_pct = int(brightness_env) if brightness_env else 100

    dids = [str(d["did"]) for d in targets]

    with LeproMqttMultiSession(api, profile, dids) as session:
        states = session.query_all_states(timeout=6.0)
        lengths: dict[str, int] = {}
        for d in targets:
            did = str(d["did"])
            st = states.get(did, {})
            d53 = st.get("d53")
            lengths[did] = d53 if isinstance(d53, int) and d53 > 0 else 15
            print(
                f"  State [{device_name(d)}]: power(d1)={st.get('d1')}, "
                f"mode(d2)={st.get('d2')}, length(d53)={lengths[did]}"
            )

        if args.probe:
            print("Probing per-bulb N01 support on connected E1 lights...", flush=True)
            for d in targets:
                did = str(d["did"])
                n = lengths[did]
                # Build N distinct alternating warm/red/green bulbs
                palette = ["#FF8800", "#CC0018", "#009933", "#FFD066", "#2266CC"]
                pix = [palette[i % len(palette)] for i in range(n)]
                payload = encode_e1_pixels(pix, effect="clockwise", speed=18)
                print(f"  [{device_name(d)}] Sending {n}-group hex payload (len={len(payload)}, prefix={payload[:24]}...)", flush=True)
                session.send_command(did, {"d1": 1, "d2": 2, "d50": payload, "d52": 1000})
            time.sleep(2.5)
            after = session.query_all_states(timeout=5.0)
            for d in targets:
                did = str(d["did"])
                got = str(after.get(did, {}).get("d50") or "")
                print(f"  [{device_name(d)}] Readback d50 (len={len(got)}): {got[:40]}...{got[-20:] if len(got) > 60 else ''}", flush=True)
            return 0

        if args.off or scheduled_off:
            for d in targets:
                did = str(d["did"])
                if scheduled_off and states.get(did, {}).get("d1") == 0:
                    print(f"  [{device_name(d)}] already OFF after midnight.")
                    continue
                if args.dry_run:
                    print(f"  [dry-run] Would turn OFF {device_name(d)}.")
                else:
                    session.send_command(did, {"d1": 0})
                    print(f"  Sent OFF to {device_name(d)}.")
            _write_github_output("reached_midnight", "true")
            time.sleep(1.0)
            return 0

        profile_name = args.story_profile.strip().lower() or "mode2"
        if args.stories_file.strip():
            stories_path = Path(args.stories_file.strip())
        elif profile_name == "mode1" and Path("stories_mode1.json").is_file():
            stories_path = Path("stories_mode1.json")
        elif profile_name == "mode2" and Path("stories_mode2.json").is_file():
            stories_path = Path("stories_mode2.json")
        else:
            stories_path = Path("stories.json")
        use_story = stories_path.is_file() and not args.theme and parse_bool_env("LEPRO_STORY_MODE", default=True)
        story_acts = load_story_acts(stories_path, holiday) if use_story else []

        if use_story:
            print(f"Loaded {len(story_acts)}-Act evening story ({profile_name}) for '{holiday}' from {stories_path}.")
            specs = [s for act in story_acts for s in specs_for_evening_progress([act], holiday, float(act.get("start_pct", 0.0)))[1]]
        else:
            if not themes_path.is_file():
                raise LeproError(f"Themes file not found: {themes_path}")
            if args.theme:
                specs = load_theme_specs(themes_path, only_enabled=False)
                if stories_path.is_file():
                    for act in load_story_acts(stories_path, holiday):
                        specs.extend(specs_for_evening_progress([act], holiday, float(act.get("start_pct", 0.0)))[1])
            else:
                specs = load_theme_specs(themes_path, holiday_filter=holiday, only_enabled=True)
                if not specs:
                    specs = load_theme_specs(themes_path, holiday_filter="everyday", only_enabled=True)
            print(f"Loaded {len(specs)} '{holiday}' themes from {themes_path}.")

        prev_pixels_by_did: dict[str, list[str]] = {}

        def publish_spec_to_all(spec: ThemeSpec, *, with_transition: bool = True) -> None:
            next_pixels_by_did = {
                str(d["did"]): render_pixels_for_strip(spec, lengths[str(d["did"])], strip_index=strip_idx)
                for strip_idx, d in enumerate(targets)
            }
            if with_transition and prev_pixels_by_did and not args.dry_run and spec.transition != "cut":
                t_steps = 5
                frame_sets = {
                    did: build_transition_frames(
                        prev_pixels_by_did[did], next_pixels_by_did[did], transition=spec.transition, steps=t_steps
                    )
                    for did in dids
                    if did in prev_pixels_by_did
                }
                num_frames = max((len(v) for v in frame_sets.values()), default=0)
                if num_frames > 0:
                    print(f"    ~ Transition: {spec.transition} ({num_frames} smooth frames) ~", flush=True)
                    for f_idx in range(num_frames):
                        for d in targets:
                            did = str(d["did"])
                            flist = frame_sets.get(did)
                            if flist and f_idx < len(flist):
                                trans_payload = encode_e1_pixels(flist[f_idx], effect="solid", speed=10)
                                session.send_command(
                                    did,
                                    {
                                        "d1": 1,
                                        "d2": 2,
                                        "d50": trans_payload,
                                        "d52": clamp_effect_brightness(round(brightness_pct * 10)),
                                    },
                                )
                        time.sleep(0.95)

            for strip_idx, d in enumerate(targets):
                did = str(d["did"])
                rendered = render_theme_for_strip(spec, lengths[did], strip_index=strip_idx)
                cmd = build_command_values(rendered, brightness_override_pct=brightness_pct)
                if args.dry_run:
                    print(f"    [dry-run] {device_name(d)} -> {json.dumps(cmd)}", flush=True)
                else:
                    session.send_command(did, cmd)
            prev_pixels_by_did.update(next_pixels_by_did)

        if args.demo:
            demo_specs = specs[:6]
            print(
                f"Starting 1-minute LIVE dual-strip story demo ({len(demo_specs)} '{holiday}' chapters at {brightness_pct}% brightness)...",
                flush=True,
            )
            for idx, spec in enumerate(demo_specs, start=1):
                print(
                    f"  -> {idx}/{len(demo_specs)} [{spec.act_name}] {spec.name} "
                    f"({spec.transition} -> {spec.effect}, speed={spec.speed}%, dual={spec.dual_mode})",
                    flush=True,
                )
                publish_spec_to_all(spec, with_transition=(idx > 1))
                if not args.dry_run and idx < len(demo_specs):
                    time.sleep(10)
            if not args.dry_run:
                time.sleep(1.5)
            print("1-minute showcase complete!", flush=True)
            return 0

        if only_when_on and all(states.get(did, {}).get("d1") == 0 for did in dids):
            print("All lights are currently OFF and LEPRO_ONLY_WHEN_ON=true; skipping.")
            return 0

        primary_did = dids[0]
        active_state = dict(states.get(primary_did, {}))

        if args.theme or args.dry_run:
            total_steps: int | None = 1
        elif continuous:
            total_steps = None
        else:
            total_steps = steps_per_run

        sunset_dt = compute_sunset_local(now_local.date(), lat=lat, lon=lon, tz_name=tz_name) + timedelta(
            minutes=sunset_offset
        )
        next_day = now_local.date() + timedelta(days=1)
        end_midnight = datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0, tzinfo=tz)
        evening_span_secs = max(60.0, (end_midnight - sunset_dt).total_seconds())

        run_deadline_mono = time.monotonic() + (max_run_minutes * 60)
        start_mono = time.monotonic()
        step_num = 0
        last_act_name = ""
        act_chapter_idx = 0

        if continuous and not (args.theme or args.dry_run):
            print(
                f"Starting continuous Evening Story: exact {step_seconds}s per chapter + smooth transitions "
                f"until {end_midnight.strftime('%Y-%m-%d %H:%M %Z')} (max shift {max_run_minutes}m).",
                flush=True,
            )

        while total_steps is None or step_num < total_steps:
            now_step = datetime.now(tz)
            if schedule_mode == "sunset_to_midnight" and not args.force and now_step >= end_midnight:
                print(f"[{now_step.strftime('%H:%M:%S')}] Reached midnight — fading smoothly to OFF.", flush=True)
                # Gentle 4-step midnight fade-out before power OFF
                if prev_pixels_by_did and not args.dry_run:
                    for frac in (0.65, 0.35, 0.12):
                        for d in targets:
                            did = str(d["did"])
                            if did in prev_pixels_by_did:
                                dimmed = [
                                    _rgb_to_hex(_lerp_rgb((0, 0, 0), _hex_to_rgb(c), frac))
                                    for c in prev_pixels_by_did[did]
                                ]
                                try:
                                    session.send_command(
                                        did,
                                        {"d1": 1, "d2": 2, "d50": encode_e1_pixels(dimmed, effect="solid", speed=10), "d52": 1000},
                                    )
                                except Exception:
                                    pass
                        time.sleep(1.5)
                for d in targets:
                    try:
                        session.send_command(str(d["did"]), {"d1": 0})
                    except Exception:
                        pass
                _write_github_output("reached_midnight", "true")
                time.sleep(1.5)
                return 0

            if total_steps is None and step_num > 0 and time.monotonic() >= run_deadline_mono:
                print(
                    f"[{now_step.strftime('%H:%M:%S')}] Shift limit ({max_run_minutes}m) reached; handing off cleanly.",
                    flush=True,
                )
                return 0

            step_num += 1
            if use_story:
                progress = max(0.0, min(0.999, (now_step - sunset_dt).total_seconds() / evening_span_secs))
                act_name, act_specs = specs_for_evening_progress(story_acts, holiday, progress)
                if act_name != last_act_name:
                    print(f"\n=== Entering {act_name} ({int(progress * 100)}% through evening) ===", flush=True)
                    last_act_name = act_name
                    act_chapter_idx = 0
                chosen = act_specs[act_chapter_idx % len(act_specs)]
                act_chapter_idx += 1
            else:
                chosen = choose_next_spec(
                    specs,
                    active_state,
                    lengths[primary_did],
                    mode=mode,
                    interval_minutes=interval_minutes,
                    requested_theme=args.theme or None,
                )

            step_label = f"{step_num}/{total_steps}" if total_steps is not None else f"#{step_num}"
            print(
                f"[{now_step.strftime('%H:%M:%S')}] Step {step_label} -> '{chosen.name}' "
                f"(act='{chosen.act_name or chosen.holiday}', trans={chosen.transition}, effect={chosen.effect}, "
                f"speed={chosen.speed}%, dual={chosen.dual_mode}, brightness={brightness_pct}%)",
                flush=True,
            )
            try:
                if not args.dry_run and not session.is_connected():
                    raise LeproError("MQTT disconnected; reconnecting")
                publish_spec_to_all(chosen, with_transition=(step_num > 1))
            except Exception as err:
                print(f"  Publish/connection hiccup ({err}); re-authenticating and retrying...", flush=True)
                api.login(email, password, region=region)
                fresh_profile = api.profile()
                session.__exit__(None, None, None)
                session = LeproMqttMultiSession(api, fresh_profile, dids)
                session.__enter__()
                publish_spec_to_all(chosen, with_transition=False)

            active_rendered = render_theme_for_strip(chosen, lengths[primary_did], strip_index=0)
            active_state[active_rendered.datapoint] = active_rendered.payload

            if args.dry_run:
                break
            if total_steps is not None and step_num >= total_steps:
                break

            next_tick_mono = start_mono + (step_num * step_seconds)
            sleep_for = max(0.0, next_tick_mono - time.monotonic())
            if schedule_mode == "sunset_to_midnight" and not args.force:
                secs_to_midnight = max(0.0, (end_midnight - datetime.now(tz)).total_seconds())
                if secs_to_midnight <= sleep_for:
                    time.sleep(secs_to_midnight)
                    continue
            if total_steps is None:
                secs_to_deadline = max(0.0, run_deadline_mono - time.monotonic())
                if secs_to_deadline <= sleep_for:
                    print(
                        f"[{datetime.now(tz).strftime('%H:%M:%S')}] Shift complete ({max_run_minutes}m); handing off.",
                        flush=True,
                    )
                    return 0
            if sleep_for > 0:
                # If this chapter has multi-beat sub-movements (Mode 2), smoothly shift animation/speed mid-chapter!
                if chosen.beats and len(chosen.beats) > 1 and sleep_for >= 30:
                    beat_slice = sleep_for / len(chosen.beats)
                    for b_idx, (b_eff, b_spd) in enumerate(chosen.beats):
                        if b_idx == 0:
                            time.sleep(beat_slice)
                            continue
                        if schedule_mode == "sunset_to_midnight" and not args.force and datetime.now(tz) >= end_midnight:
                            break
                        beat_spec = ThemeSpec(**{**chosen.__dict__, "effect": b_eff, "speed": b_spd})
                        print(
                            f"    ~ Beat {b_idx + 1}/{len(chosen.beats)}: {b_eff} ({b_spd}%) ~",
                            flush=True,
                        )
                        try:
                            publish_spec_to_all(beat_spec, with_transition=False)
                        except Exception:
                            pass
                        rem_sleep = max(0.0, min(beat_slice, next_tick_mono - time.monotonic()))
                        if schedule_mode == "sunset_to_midnight" and not args.force:
                            rem_sleep = min(rem_sleep, max(0.0, (end_midnight - datetime.now(tz)).total_seconds()))
                        if rem_sleep > 0:
                            time.sleep(rem_sleep)
                else:
                    time.sleep(sleep_for)

        if not args.dry_run:
            time.sleep(1.5)
            print(f"Completed {step_num} story chapter(s) across all {len(targets)} string lights.")
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except LeproError as err:
        print(f"Error: {err}", file=sys.stderr)
        raise SystemExit(1)
