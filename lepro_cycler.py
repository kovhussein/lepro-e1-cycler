#!/usr/bin/env python3
"""Lepro E1 automatic theme cycler via Lepro Cloud REST + MQTT.

Protocol details adapted from the MIT-licensed Wheemer/lepro-cloud integration.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from datetime import datetime, time as dt_time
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

# Pinned MIT-licensed copy of the Lepro app MQTT client key (avoids committing
# a PEM private key directly into the user's repository).
DEFAULT_MQTT_KEY_URL = (
    "https://raw.githubusercontent.com/Wheemer/lepro-cloud/"
    "f775a939595944d2a9a81d54d9b2e6a6562ec364/"
    "custom_components/lepro_cloud/_private/mqtt_client_key.pem"
)

# Product identity helpers for E1 and other Lepro RGBIC lights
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
class ThemeEntry:
    """A playable Lepro theme/scene."""

    name: str
    datapoint: str  # "d50", "d6", "d5", "d52", "d3"
    payload: str
    brightness: int = 1000  # 100..1000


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


def parse_active_hours(window: str | None, tz_name: str | None, now: datetime | None = None) -> bool:
    """Return True if current time is inside an optional HH:MM-HH:MM window.

    Supports overnight windows such as '17:30-01:00'.
    """
    if not window or not window.strip():
        return True
    match = re.fullmatch(
        r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", window
    )
    if not match:
        raise LeproError(
            f"Invalid LEPRO_ACTIVE_HOURS format '{window}'. Expected 'HH:MM-HH:MM' (e.g. '17:30-23:30')."
        )
    sh, sm, eh, em = (int(g) for g in match.groups())
    start_t = dt_time(sh, sm)
    end_t = dt_time(eh, em)

    tz = ZoneInfo(tz_name.strip()) if tz_name and tz_name.strip() else ZoneInfo("UTC")
    current = (now.astimezone(tz) if now else datetime.now(tz)).time().replace(second=0, microsecond=0)
    if start_t <= end_t:
        return start_t <= current <= end_t
    # Overnight window (e.g. 18:00-01:00)
    return current >= start_t or current <= end_t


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


def encode_e1_solid_hex(hex_color: str, length: int = 30) -> str:
    """Encode a solid RGB hex color into E1's native N01:P1 d50 payload."""
    clean = hex_color.strip().lstrip("#").upper()
    if not re.fullmatch(r"[0-9A-F]{6}", clean):
        raise LeproError(f"Invalid hex color '{hex_color}'. Expected '#RRGGBB'.")
    return f"N01:P10001{clean}F210001{max(1, min(65535, int(length))):04X}U3V3000640000E1;"


def encode_e1_white_kelvin(kelvin: int, length: int = 30) -> str:
    """Encode a white color temperature (2700K-6500K) into E1's native N01:P4 d50 payload."""
    k = max(2700, min(6500, int(kelvin)))
    lepro_temp = round(((k - 2700) / (6500 - 2700)) * 1000)
    temp_byte = round(lepro_temp * 255 / 1000)
    return f"N01:P40001FF{temp_byte:02X}F210001{max(1, min(65535, int(length))):04X}U3V3000640000E1;"


def speed_to_hex(speed: int) -> str:
    """Convert speed percentage (0..100) to Lepro's 4-digit hex speed encoding."""
    clamped = max(0, min(100, int(speed)))
    if clamped <= 0:
        return "1000"
    raw = max(0, min(0xFFF, int(round(-117.41 * math.log(clamped + 1) + 597.75))))
    return f"0{raw:03X}"


def encode_e1_effect(
    colors: list[str],
    effect: str = "gradient",
    speed: int = 50,
    length: int = 15,
) -> str:
    """Encode a multi-color animated E1 N01 d50 payload with transition & speed.

    Supported effects: solid, breath, gradient, clockwise, counterclockwise, circular.
    """
    if not colors:
        raise LeproError("At least one hex color is required for an E1 effect.")
    seg_len = max(1, min(65535, int(length)))
    cleaned = []
    for c in colors[: min(9, seg_len)]:
        h = str(c).strip().lstrip("#").upper()
        if not re.fullmatch(r"[0-9A-F]{6}", h):
            raise LeproError(f"Invalid hex color '{c}'. Expected '#RRGGBB'.")
        cleaned.append(h)

    num_groups = len(cleaned)
    base = seg_len // num_groups
    rem = seg_len % num_groups
    group_lengths = [base + (1 if i < rem else 0) for i in range(num_groups)]

    colors_str = "".join(cleaned)
    lengths_str = "".join(f"{cnt:04X}" for cnt in group_lengths)
    spd = speed_to_hex(speed)

    mode = effect.strip().lower()
    if mode in ("solid", "none"):
        tail = "000640000E1"
    elif mode == "breath":
        tail = f"000640000E4{spd}0000{spd}1664"
    elif mode == "gradient":
        tail = f"100640000E3{spd}C2O6{spd}"
    elif mode == "clockwise":
        tail = f"00164{spd}E1"
    elif mode == "counterclockwise":
        tail = f"00264{spd}E1"
    elif mode == "circular":
        tail = f"100640000E1C2O6{spd}"
    else:
        raise LeproError(
            f"Unsupported effect '{effect}'. Choose from: "
            "solid, breath, gradient, clockwise, counterclockwise, circular."
        )

    return f"N01:P1{num_groups:04X}{colors_str}F21{num_groups:04X}{lengths_str}U3V3{tail};"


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
) -> list[ThemeEntry]:
    entries: list[ThemeEntry] = []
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
            ThemeEntry(
                name=name,
                datapoint=dp,
                payload=payload,
                brightness=saved_scene_brightness(scene, family),
            )
        )
    return entries


def load_themes_file(path: Path, led_length: int = 30) -> list[ThemeEntry]:
    """Load themes from a JSON file (exported scenes or custom hex/kelvin entries)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise LeproError(f"{path} must contain a JSON array of themes.")
    themes: list[ThemeEntry] = []
    for idx, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or f"Theme {idx}").strip()
        brightness = clamp_effect_brightness(int(item.get("brightness", 1000)))
        if "datapoint" in item and "payload" in item:
            themes.append(
                ThemeEntry(
                    name=name,
                    datapoint=str(item["datapoint"]),
                    payload=str(item["payload"]),
                    brightness=brightness,
                )
            )
        elif "colors" in item:
            themes.append(
                ThemeEntry(
                    name=name,
                    datapoint="d50",
                    payload=encode_e1_effect(
                        list(item["colors"]),
                        effect=str(item.get("effect", "gradient")),
                        speed=int(item.get("speed", 50)),
                        length=led_length,
                    ),
                    brightness=brightness,
                )
            )
        elif "hex" in item:
            themes.append(
                ThemeEntry(
                    name=name,
                    datapoint="d50",
                    payload=encode_e1_solid_hex(str(item["hex"]), length=led_length),
                    brightness=brightness,
                )
            )
        elif "kelvin" in item:
            themes.append(
                ThemeEntry(
                    name=name,
                    datapoint="d50",
                    payload=encode_e1_white_kelvin(int(item["kelvin"]), length=led_length),
                    brightness=brightness,
                )
            )
        else:
            raise LeproError(
                f"Theme entry #{idx} ('{name}') in {path} must have 'datapoint'+'payload', 'colors', 'hex', or 'kelvin'."
            )
    return themes


def build_command_values(
    theme: ThemeEntry, brightness_override_pct: int | None = None
) -> dict[str, Any]:
    """Build the Lepro MQTT 'd' payload to activate a theme."""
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


def choose_next_theme(
    themes: list[ThemeEntry],
    current_state: dict[str, Any],
    *,
    mode: str = "sequential",
    interval_minutes: int = 15,
    requested_theme: str | None = None,
    now_ts: float | None = None,
) -> ThemeEntry:
    """Pick the next theme based on active device state, mode, or explicit request."""
    if not themes:
        raise LeproError("No playable themes available to cycle.")

    if requested_theme:
        needle = requested_theme.strip().lower()
        for t in themes:
            if t.name.lower() == needle:
                return t
        for t in themes:
            if needle in t.name.lower():
                return t
        available = ", ".join(t.name for t in themes)
        raise LeproError(
            f"Requested theme '{requested_theme}' not found. Available: {available}"
        )

    current_idx: int | None = None
    for idx, t in enumerate(themes):
        cur_val = current_state.get(t.datapoint)
        if not isinstance(cur_val, str) or not t.payload:
            continue
        if cur_val == t.payload:
            current_idx = idx
            break
        if t.datapoint == "d5" and cur_val[:8].lower() == t.payload[:8].lower():
            current_idx = idx
            break
        if t.datapoint == "d6":
            try:
                if scene_brightness(cur_val, 1000) == scene_brightness(t.payload, 1000):
                    current_idx = idx
                    break
            except ValueError:
                pass

    if mode.strip().lower() == "random":
        if len(themes) == 1:
            return themes[0]
        candidates = [t for i, t in enumerate(themes) if i != current_idx]
        return random.choice(candidates)

    if current_idx is not None:
        return themes[(current_idx + 1) % len(themes)]

    # Fallback when current theme isn't in the list (e.g., first run): deterministic time slot
    ts = now_ts if now_ts is not None else time.time()
    step = max(1, interval_minutes) * 60
    return themes[int(ts // step) % len(themes)]


class LeproCloudClient:
    """Minimal synchronous client for Lepro Cloud REST + MQTT."""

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

    def product_effect_map(self) -> dict[str, str]:
        url = f"https://{self.host}/pub/resources/config.series.json"
        try:
            resp = self.session.get(url, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            items = resp.json()
            if isinstance(items, list):
                return {
                    str(item["series"]).upper(): item["effect"]
                    for item in items
                    if isinstance(item, dict)
                    and item.get("series")
                    and isinstance(item.get("effect"), str)
                    and item["effect"]
                }
        except Exception:
            pass
        return {}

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
        return list(by_did.values())

    def fetch_scenes(self, device: dict[str, Any], family: str | None) -> list[ThemeEntry]:
        raw_scenes: list[dict[str, Any]] = []
        if isinstance(device.get("scenes"), list):
            raw_scenes.extend(s for s in device["scenes"] if isinstance(s, dict))

        fids = device.get("_family_ids") or ([str(device["fid"])] if device.get("fid") else [])
        did = str(device["did"])
        denied_904 = False
        for fid in fids:
            cursor = 0
            for _ in range(50):
                try:
                    res = self._request(
                        "GET",
                        f"/v3/scene/list/fid/{fid}/did/{did}/cid/{cursor}/limit/6/timestamp/{_now_ts()}",
                    )
                except LeproError as err:
                    if "code=-904" in str(err):
                        denied_904 = True
                        break
                    break
                page = [s for s in res.get("list", []) if isinstance(s, dict)]
                if not page:
                    break
                raw_scenes.extend(page)
                cursors = [
                    int(s["cid"])
                    for s in page
                    if isinstance(s.get("cid"), (int, str)) and str(s["cid"]).isdigit()
                ]
                next_cursor = max(cursors, default=cursor)
                if next_cursor <= cursor:
                    break
                cursor = next_cursor

            # Also check group scenes if the device belongs to a group
            try:
                groups = self._request(
                    "GET", f"/v3/group/list/fid/{fid}/type/0/timestamp/{_now_ts()}"
                ).get("list", [])
            except LeproError:
                groups = []
            for grp in groups:
                gid = grp.get("gid")
                members = grp.get("devicesInfo")
                if not gid or not isinstance(members, list):
                    continue
                if not any(str(m.get("did")) == did for m in members if isinstance(m, dict)):
                    continue
                cursor = 0
                for _ in range(20):
                    try:
                        res = self._request(
                            "GET",
                            f"/v3/scene/list/fid/{fid}/gid/{gid}/cid/{cursor}/limit/6/timestamp/{_now_ts()}",
                        )
                    except LeproError:
                        break
                    page = [s for s in res.get("list", []) if isinstance(s, dict)]
                    if not page:
                        break
                    raw_scenes.extend(page)
                    cursors = [
                        int(s["cid"])
                        for s in page
                        if isinstance(s.get("cid"), (int, str)) and str(s["cid"]).isdigit()
                    ]
                    next_cursor = max(cursors, default=cursor)
                    if next_cursor <= cursor:
                        break
                    cursor = next_cursor

        themes = extract_themes_from_scenes(raw_scenes, family)
        if not themes and denied_904:
            print(
                "Note: Lepro returned code -904 (shared accounts sometimes cannot read saved scenes). "
                "Export scenes once using your main account with `--export-themes themes.json`, "
                "or define custom entries in themes.json.",
                file=sys.stderr,
            )
        return themes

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


class LeproMqttSession:
    """Short-lived MQTT session to read E1 state and send one command."""

    def __init__(self, api: LeproCloudClient, profile: dict[str, Any], device_id: str) -> None:
        self.api = api
        self.profile = profile
        self.device_id = str(device_id)
        self.state: dict[str, Any] = {}
        self._connected = threading.Event()
        self._got_state = threading.Event()
        self._got_ack = threading.Event()
        self._pending_cmd_id: int | None = None
        self._ack_code: int | None = None
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._client: mqtt.Client | None = None

    def __enter__(self) -> "LeproMqttSession":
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
        for suffix in SUBSCRIBE_SUFFIXES:
            client.subscribe(f"{MQTT_TOPIC_PREFIX}/{self.device_id}/prp/{suffix}", qos=0)
        self._connected.set()

    def _on_message(self, _client: mqtt.Client, _u: Any, msg: mqtt.MQTTMessage) -> None:
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        if "d" in payload and isinstance(payload["d"], dict):
            self.state.update(payload["d"])
            self._got_state.set()
        elif "c" in payload and self._pending_cmd_id is not None and payload.get("id") == self._pending_cmd_id:
            try:
                self._ack_code = int(payload["c"])
            except (TypeError, ValueError):
                self._ack_code = 0
            self._got_ack.set()

    def query_state(self, timeout: float = 5.0) -> dict[str, Any]:
        assert self._client is not None
        self._got_state.clear()
        payload = {"id": random.randrange(1_000_000_000), "d": list(E1_STATE_DATAPOINTS)}
        self._client.publish(
            f"{MQTT_TOPIC_PREFIX}/{self.device_id}/prp/get",
            json.dumps(payload, separators=(",", ":")),
            qos=0,
        )
        self._got_state.wait(timeout=timeout)
        return dict(self.state)

    def send_command(self, values: dict[str, Any], timeout: float = 5.0) -> int | None:
        assert self._client is not None
        cmd_id = random.randrange(1_000_000_000)
        self._pending_cmd_id = cmd_id
        self._ack_code = None
        self._got_ack.clear()
        message = json.dumps({"id": cmd_id, "d": values}, separators=(",", ":"))
        info = self._client.publish(
            f"{MQTT_TOPIC_PREFIX}/{self.device_id}/prp/set", message, qos=0
        )
        info.wait_for_publish(timeout=5)
        self._got_ack.wait(timeout=timeout)
        return self._ack_code


def select_target_device(
    devices: list[dict[str, Any]], device_id_filter: str | None, device_name_filter: str | None
) -> dict[str, Any]:
    if not devices:
        raise LeproError("No devices found on this Lepro account.")
    if device_id_filter:
        for d in devices:
            if str(d.get("did")) == device_id_filter.strip():
                return d
        raise LeproError(f"Device ID '{device_id_filter}' not found.")
    if device_name_filter:
        needle = device_name_filter.strip().lower()
        for d in devices:
            if device_name(d).lower() == needle:
                return d
        for d in devices:
            if needle in device_name(d).lower():
                return d
        raise LeproError(f"Device matching name '{device_name_filter}' not found.")
    # Prefer E1 / EE1 devices if multiple lights exist
    for d in devices:
        if product_series(d).startswith(("E1", "EE1")):
            return d
    return devices[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cycle Lepro E1 light themes via Lepro Cloud.")
    parser.add_argument("--list", action="store_true", help="List discovered devices and available themes.")
    parser.add_argument("--export-themes", metavar="FILE", help="Export saved Lepro scenes to a JSON file.")
    parser.add_argument("--themes-file", default=os.environ.get("LEPRO_THEMES_FILE", "themes.json"),
                        help="Optional custom/exported themes JSON file (default: themes.json if present).")
    parser.add_argument("--theme", default=os.environ.get("LEPRO_THEME", ""),
                        help="Activate a specific theme by name instead of cycling.")
    parser.add_argument("--off", action="store_true", help="Turn the light off.")
    parser.add_argument("--demo", action="store_true",
                        help="Run a ~1-minute live showcase cycling transitions and speeds (slow -> fast -> reverse -> breath -> gradient).")
    parser.add_argument("--force", action="store_true",
                        help="Run even if the light is currently OFF or outside LEPRO_ACTIVE_HOURS.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Inspect state and show next theme without sending commands.")
    args = parser.parse_args(argv)

    # Check active hours before hitting Lepro's cloud API (saves time & requests)
    if not args.list and not args.export_themes and not args.force and not args.off and not args.demo:
        active_hours = os.environ.get("LEPRO_ACTIVE_HOURS", "").strip()
        tz_name = os.environ.get("LEPRO_TIMEZONE", "UTC").strip()
        if active_hours and not parse_active_hours(active_hours, tz_name):
            print(f"Outside LEPRO_ACTIVE_HOURS ({active_hours} {tz_name}); skipping.")
            return 0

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
    effect_map = api.product_effect_map()

    target = select_target_device(
        devices,
        os.environ.get("LEPRO_DEVICE_ID"),
        os.environ.get("LEPRO_DEVICE_NAME"),
    )
    did = str(target["did"])
    series = product_series(target)
    family = effect_family_for_device(target, effect_map)
    print(f"Target device: {device_name(target)} (did={did}, series={series or 'unknown'}, family={family})")

    if args.list:
        print("\nDiscovered devices:")
        for d in devices:
            print(f"  - {device_name(d)} | did={d.get('did')} | series={product_series(d)}")
        cloud_themes = api.fetch_scenes(target, family)
        print(f"\nPlayable Lepro Cloud scenes for {device_name(target)} ({len(cloud_themes)}):")
        for idx, t in enumerate(cloud_themes, start=1):
            print(f"  {idx:2d}. {t.name} (dp={t.datapoint}, brightness={t.brightness})")
        themes_path = Path(args.themes_file)
        if themes_path.is_file():
            file_themes = load_themes_file(themes_path, NATIVE_LENGTHS.get(series, 30))
            print(f"\nThemes in {themes_path} ({len(file_themes)}):")
            for idx, t in enumerate(file_themes, start=1):
                print(f"  {idx:2d}. {t.name} (dp={t.datapoint}, brightness={t.brightness})")
        return 0

    if args.export_themes:
        cloud_themes = api.fetch_scenes(target, family)
        if not cloud_themes:
            raise LeproError("No saved scenes found in Lepro Cloud to export.")
        out = [
            {
                "name": t.name,
                "datapoint": t.datapoint,
                "payload": t.payload,
                "brightness": t.brightness,
            }
            for t in cloud_themes
        ]
        out_path = Path(args.export_themes)
        out_path.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
        print(f"Exported {len(out)} themes to {out_path}.")
        return 0

    only_when_on = parse_bool_env("LEPRO_ONLY_WHEN_ON", default=True) and not args.force
    mode = os.environ.get("LEPRO_MODE", "sequential").strip() or "sequential"
    interval_minutes = int(os.environ.get("LEPRO_INTERVAL_MINUTES", "15") or "15")
    brightness_env = os.environ.get("LEPRO_BRIGHTNESS", "").strip()
    brightness_pct = int(brightness_env) if brightness_env else None
    allowlist_raw = os.environ.get("LEPRO_THEMES", "").strip()
    allowlist = [x.strip().lower() for x in allowlist_raw.split(",") if x.strip()]

    with LeproMqttSession(api, profile, did) as session:
        state = session.query_state(timeout=6.0)
        led_len = state.get("d53") if isinstance(state.get("d53"), int) and state["d53"] > 0 else NATIVE_LENGTHS.get(series, 30)
        is_on = state.get("d1")
        print(f"Current state: online={state.get('online')}, power(d1)={is_on}, mode(d2)={state.get('d2')}, length(d53)={led_len}")

        if args.off:
            if args.dry_run:
                print("[dry-run] Would turn light OFF.")
                return 0
            ack = session.send_command({"d1": 0})
            print(f"Sent power OFF command (ack={ack}).")
            return 0

        if args.demo:
            cloud_themes = api.fetch_scenes(target, family)
            demo_steps: list[tuple[str, ThemeEntry, int]] = [
                (
                    "1/6 Rainbow Chase (Clockwise — SLOW, speed 15%)",
                    ThemeEntry(
                        "Demo: Rainbow Slow",
                        "d50",
                        encode_e1_effect(
                            ["#FF0000", "#FF8800", "#00FF00", "#0066FF", "#AA00FF"],
                            effect="clockwise",
                            speed=15,
                            length=led_len,
                        ),
                        1000,
                    ),
                    10,
                ),
                (
                    "2/6 Rainbow Chase (Clockwise — FAST, speed 95%)",
                    ThemeEntry(
                        "Demo: Rainbow Fast",
                        "d50",
                        encode_e1_effect(
                            ["#FF0000", "#FF8800", "#00FF00", "#0066FF", "#AA00FF"],
                            effect="clockwise",
                            speed=95,
                            length=led_len,
                        ),
                        1000,
                    ),
                    10,
                ),
                (
                    "3/6 Ocean Aurora (Counterclockwise — SLOW, speed 20%)",
                    ThemeEntry(
                        "Demo: Ocean Reverse Slow",
                        "d50",
                        encode_e1_effect(
                            ["#00FFFF", "#0044FF", "#00FF88", "#6600FF"],
                            effect="counterclockwise",
                            speed=20,
                            length=led_len,
                        ),
                        1000,
                    ),
                    10,
                ),
                (
                    "4/6 Sunset Fire (Breathing — FAST, speed 90%)",
                    ThemeEntry(
                        "Demo: Fire Breath Fast",
                        "d50",
                        encode_e1_effect(
                            ["#FF1100", "#FF6600", "#FFCC00"],
                            effect="breath",
                            speed=90,
                            length=led_len,
                        ),
                        1000,
                    ),
                    10,
                ),
                (
                    "5/6 Neon Pulse (Gradient — MEDIUM -> SLOW, speed 35%)",
                    ThemeEntry(
                        "Demo: Neon Gradient",
                        "d50",
                        encode_e1_effect(
                            ["#FF0088", "#7700FF", "#00CCFF"],
                            effect="gradient",
                            speed=35,
                            length=led_len,
                        ),
                        1000,
                    ),
                    10,
                ),
                (
                    "6/6 Party Spin (Circular — FAST, speed 92%)",
                    ThemeEntry(
                        "Demo: Party Circular Fast",
                        "d50",
                        encode_e1_effect(
                            ["#FF0044", "#00FF66", "#0088FF", "#FFEE00"],
                            effect="circular",
                            speed=92,
                            length=led_len,
                        ),
                        1000,
                    ),
                    10,
                ),
            ]
            print(f"Starting 1-minute live transition & speed demo (led_length={led_len})...", flush=True)
            for label, entry, hold_secs in demo_steps:
                cmd = build_command_values(entry, brightness_override_pct=brightness_pct)
                print(f"  -> {label}", flush=True)
                if args.dry_run:
                    print(f"     [dry-run] {json.dumps(cmd)}", flush=True)
                else:
                    session.send_command(cmd, timeout=1.5)
                    time.sleep(hold_secs)
            if cloud_themes and not args.dry_run:
                restore = cloud_themes[0]
                print(f"  -> Restoring saved scene '{restore.name}'", flush=True)
                session.send_command(build_command_values(restore), timeout=2.0)
            print("1-minute demo complete!", flush=True)
            return 0

        if only_when_on and is_on == 0:
            print("Light is currently OFF and LEPRO_ONLY_WHEN_ON=true; skipping theme change.")
            return 0

        include_cloud = parse_bool_env("LEPRO_INCLUDE_CLOUD_SCENES", default=True)
        themes: list[ThemeEntry] = []
        if include_cloud:
            cloud_themes = api.fetch_scenes(target, family)
            themes.extend(cloud_themes)
            print(f"Loaded {len(cloud_themes)} saved scenes from Lepro Cloud.")

        themes_path = Path(args.themes_file)
        if themes_path.is_file():
            file_themes = load_themes_file(themes_path, led_length=led_len)
            existing_payloads = {(t.datapoint, t.payload) for t in themes}
            added = [t for t in file_themes if (t.datapoint, t.payload) not in existing_payloads]
            themes.extend(added)
            print(f"Loaded {len(added)} additional themes from {themes_path}.")

        if allowlist:
            filtered = [t for t in themes if t.name.lower() in allowlist]
            if not filtered:
                available = ", ".join(t.name for t in themes)
                raise LeproError(
                    f"None of LEPRO_THEMES ({allowlist_raw}) matched available themes: {available}"
                )
            themes = filtered

        if not themes:
            raise LeproError(
                "No saved themes found! Save a few favorite themes in the Lepro app, "
                "or create a themes.json file (see README.md)."
            )

        chosen = choose_next_theme(
            themes,
            state,
            mode=mode,
            interval_minutes=interval_minutes,
            requested_theme=args.theme or None,
        )
        cmd = build_command_values(chosen, brightness_override_pct=brightness_pct)
        print(f"Selected theme: '{chosen.name}' (dp={chosen.datapoint})")

        if args.dry_run:
            print(f"[dry-run] Would publish MQTT payload: {json.dumps(cmd)}")
            return 0

        ack = session.send_command(cmd)
        print(f"Published theme '{chosen.name}' (ack={ack}).")
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except LeproError as err:
        print(f"Error: {err}", file=sys.stderr)
        raise SystemExit(1)
