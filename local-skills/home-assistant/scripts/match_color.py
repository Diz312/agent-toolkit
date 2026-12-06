#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pydantic>=2.9", "pyyaml>=6.0"]
# ///
"""Colour and brightness matching across different bulbs in a Home Assistant scene.

  match_color.py build --inventory INV.json --scene FIXED.json --devices DIR
                       [--source E] [--targets E ...] [--brightness-ref E]
                       [--brightness-exclude E ...] --out REQUEST.json
      Assemble a MatchRequest from `ha.py inventory`, the scene as fixed by scene_fix.py
      and the device knowledge store. Exit 3 with a list of what is missing (specs, or a
      scene that has not been through scene_fix.py).
  match_color.py run REQUEST.json --out RESULT.json [--yaml-out DIR]
      Validate the request and compute each light's command, ΔE, brightness and confidence.
      Exit 3 with the missing items if the request is incomplete.
  match_color.py schema [--out FILE]
      Print the JSON Schema of MatchRequest and MatchResult (the contract).

Model (details: references/color-matching.md):
  1. What the source emits: replay Home Assistant's own conversion from the scene's colour to
     the bulb's native colour mode (code ported from homeassistant/util/color.py and
     components/light/helper.py, 2026.12), then the bulb's physics (its primaries, white
     point and drive encoding), giving CIE 1931 xy and relative luminance.
  2. What each target must be told: the native-mode command that makes the target emit that
     xy, clipped to its gamut; whites stay colour temperature when the target supports it.
  3. Brightness: every light that is on gets the brightness that gives the reference's lumens:
     lumens = max_lumens * (brightness/255)^gamma * relative luminance of its colour.
"""

from __future__ import annotations

import argparse
import colorsys
import json
import math
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

T = TypeVar("T")
Confidence = Literal["high", "medium", "low"]
ColorMode = Literal[
    "onoff", "brightness", "color_temp", "hs", "xy", "rgb", "rgbw", "rgbww", "white"
]
XY = tuple[float, float]
Vec3 = tuple[float, float, float]
Mat3 = tuple[Vec3, Vec3, Vec3]

CONF_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2}
COLOR_ATTRS = (
    "xy_color",
    "hs_color",
    "rgb_color",
    "rgbw_color",
    "rgbww_color",
    "color_temp_kelvin",
    "color_temp",
    "color_mode",
)
MODE_ATTR = {
    "xy": "xy_color",
    "hs": "hs_color",
    "rgb": "rgb_color",
    "rgbw": "rgbw_color",
    "rgbww": "rgbww_color",
    "color_temp": "color_temp_kelvin",
}
# Order Home Assistant's light reproduce_state uses when a stored state has no color_mode.
LEGACY_ORDER = ("hs", "color_temp", "rgb", "rgbw", "rgbww", "xy")
COLOR_MODES = {"hs", "xy", "rgb", "rgbw", "rgbww"}
DE_FLAG = 2.0
SCENE_CONTRACT = 1  # set by scene_fix.py on a scene that meets the contract
D65_XYZ: Vec3 = (0.95047, 1.0, 1.08883)


# --------------------------------------------------------------------------- contract


class Sourced(BaseModel, Generic[T]):  # noqa: UP046 (pydantic generic)
    """A spec value with where it came from and how much to trust it."""

    model_config = ConfigDict(extra="forbid")
    value: T
    confidence: Confidence
    source: str = Field(min_length=1, description="URL, or 'default: <why>' for a fallback")


class Gamut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    red: XY
    green: XY
    blue: XY

    @model_validator(mode="after")
    def _valid(self) -> Gamut:
        for p in (self.red, self.green, self.blue):
            if not all(0.0 <= c <= 1.0 for c in p):
                raise ValueError(f"gamut point {p} outside 0..1")
        if abs(_cross(_sub(self.green, self.red), _sub(self.blue, self.red))) < 1e-4:
            raise ValueError("gamut points are collinear")
        return self


class LightSpec(BaseModel):
    """Physical specs of one bulb model. Any field may be missing; `run` says which it needs."""

    model_config = ConfigDict(extra="forbid")
    gamut: Sourced[Gamut] | None = None
    white_point: Sourced[XY] | None = Field(
        default=None, description="xy the bulb emits for full RGB / its colour white"
    )
    max_lumens: Sourced[float] | None = Field(
        default=None, description="rated output at full white"
    )
    dimming_gamma: Sourced[float] | None = Field(
        default=None, description="output = (brightness/255)^gamma; 1.0 = linear"
    )
    rgb_encoding: Sourced[Literal["linear", "srgb"]] | None = Field(
        default=None, description="how the firmware maps rgb/hs values to LED drive"
    )

    @field_validator("max_lumens", "dimming_gamma")
    @classmethod
    def _positive(cls, v: Sourced[float] | None) -> Sourced[float] | None:
        if v is not None and v.value <= 0:
            raise ValueError("must be > 0")
        return v


class HAFacts(BaseModel):
    model_config = ConfigDict(extra="ignore")
    supported_color_modes: list[ColorMode]
    min_color_temp_kelvin: int | None = None
    max_color_temp_kelvin: int | None = None
    integration: str | None = None


class DeviceRef(BaseModel):
    model_config = ConfigDict(extra="ignore")
    manufacturer: str | None = None
    model: str | None = None
    model_id: str | None = None


class LightInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scene_state: dict[str, Any] = Field(description="the light's entry in the scene, as stored")
    ha: HAFacts
    device: DeviceRef
    spec: LightSpec


class MatchRequest(BaseModel):
    """Everything the maths needs. Built by `build`, consumed by `run`."""

    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    scene_name: str | None = None
    lights: dict[str, LightInput]
    passthrough: dict[str, Any] = Field(
        default_factory=dict, description="non-light scene entities, copied unchanged"
    )
    color_source: str | None = None
    color_targets: list[str] = Field(default_factory=list)
    brightness_reference: str | None = None
    brightness_exclude: list[str] = Field(
        default_factory=list,
        description="lights left out of brightness matching; they keep their scene brightness",
    )

    @model_validator(mode="after")
    def _roles(self) -> MatchRequest:
        named = [*self.color_targets, *self.brightness_exclude]
        if self.color_source:
            named.append(self.color_source)
        if self.brightness_reference:
            named.append(self.brightness_reference)
        unknown = [e for e in named if e not in self.lights]
        if unknown:
            raise ValueError(f"role names lights not in the scene: {unknown}")
        if self.color_targets and not self.color_source:
            raise ValueError("color_targets given without color_source")
        if self.color_source in self.color_targets:
            raise ValueError("color_source is also a target")
        if self.brightness_reference in self.brightness_exclude:
            raise ValueError("brightness_reference is also excluded from brightness matching")
        if not self.color_targets and not self.brightness_reference:
            raise ValueError("nothing to do: no color_targets and no brightness_reference")
        return self


class LightResult(BaseModel):
    roles: list[str]
    command: dict[str, Any] | None = Field(
        default=None, description="color_mode + attribute written"
    )
    source_xy: XY | None = None
    predicted_xy: XY | None = None
    delta_e: float | None = Field(
        default=None, description="CIEDE2000 between source and prediction"
    )
    delta_uv: float | None = Field(default=None, description="Δu'v' between source and prediction")
    gamut_clipped: bool = False
    relative_luminance: float | None = Field(default=None, description="Y of its colour, white = 1")
    lumens: float | None = None
    brightness: int | None = None
    brightness_reachable: bool = True
    confidence: Confidence = "high"
    flagged: bool = False
    notes: list[str] = Field(default_factory=list)


class BrightnessVariant(BaseModel):
    target_lumens: float
    brightness: dict[str, int]
    lumens: dict[str, float]
    entities: dict[str, Any]


class MatchResult(BaseModel):
    version: Literal[1] = 1
    scene_name: str | None
    lights: dict[str, LightResult]
    decision_needed: bool = Field(
        description="True when a light cannot reach the reference brightness: ask cap vs lower_all"
    )
    variants: dict[str, BrightnessVariant] = Field(
        description="'matched' when all reachable, else 'cap' and 'lower_all'"
    )


class Incomplete(Exception):
    def __init__(self, missing: list[str]) -> None:
        super().__init__("; ".join(missing))
        self.missing = missing


class Unmodelled(Exception):
    """A Home Assistant conversion path this model does not reproduce faithfully."""


# --------------------------------------------------------------------------- small maths


def _sub(a: XY, b: XY) -> XY:
    return (a[0] - b[0], a[1] - b[1])


def _cross(a: XY, b: XY) -> float:
    return a[0] * b[1] - a[1] * b[0]


def _mat_vec(m: Mat3, v: Vec3) -> Vec3:
    return (
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    )


def _mat_inv(m: Mat3) -> Mat3:
    (a, b, c), (d, e, f), (g, h, i) = m
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(det) < 1e-12:
        raise ValueError("singular matrix")
    return (
        ((e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det),
        ((f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det),
        ((d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det),
    )


def xy_to_xyz(xy: XY, big_y: float = 1.0) -> Vec3:
    x, y = xy[0], max(xy[1], 1e-11)
    return (big_y * x / y, big_y, big_y * (1 - x - y) / y)


def xyz_to_xy(xyz: Vec3) -> XY:
    s = sum(xyz)
    if s <= 0:
        raise ValueError("no light")
    return (xyz[0] / s, xyz[1] / s)


def srgb_decode(v: float) -> float:
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def srgb_encode(v: float) -> float:
    return 12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055


def planck_xy(kelvin: float) -> XY:
    """Planckian locus, Kim et al. (2002) cubic spline, valid 1667-25000 K."""
    t = min(max(kelvin, 1667.0), 25000.0)
    if t <= 4000:
        x = -0.2661239e9 / t**3 - 0.2343589e6 / t**2 + 0.8776956e3 / t + 0.179910
    else:
        x = -3.0258469e9 / t**3 + 2.1070379e6 / t**2 + 0.2226347e3 / t + 0.240390
    if t <= 2222:
        y = -1.1063814 * x**3 - 1.34811020 * x**2 + 2.18555832 * x - 0.20219683
    elif t <= 4000:
        y = -0.9549476 * x**3 - 1.37418593 * x**2 + 2.09137015 * x - 0.16748867
    else:
        y = 3.0817580 * x**3 - 5.87338670 * x**2 + 3.75112997 * x - 0.37001483
    return (x, y)


def mccamy_cct(xy: XY) -> float:
    n = (xy[0] - 0.3320) / (0.1858 - xy[1])
    return 449 * n**3 + 3525 * n**2 + 6823.3 * n + 5520.33


def xy_to_uv(xy: XY) -> XY:
    x, y = xy
    d = -2 * x + 12 * y + 3
    return (4 * x / d, 9 * y / d)


def delta_uv(a: XY, b: XY) -> float:
    ua, ub = xy_to_uv(a), xy_to_uv(b)
    return math.hypot(ua[0] - ub[0], ua[1] - ub[1])


def xyz_to_lab(xyz: Vec3, white: Vec3 = D65_XYZ) -> Vec3:
    def f(t: float) -> float:
        return t ** (1 / 3) if t > (6 / 29) ** 3 else t / (3 * (6 / 29) ** 2) + 4 / 29

    fx, fy, fz = (f(c / w) for c, w in zip(xyz, white, strict=True))
    return (116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz))


def ciede2000(lab1: Vec3, lab2: Vec3) -> float:
    """CIEDE2000 colour difference (Sharma, Wu & Dalal 2005)."""
    l1, a1, b1 = lab1
    l2, a2, b2 = lab2
    c1, c2 = math.hypot(a1, b1), math.hypot(a2, b2)
    cbar = (c1 + c2) / 2
    g = 0.5 * (1 - math.sqrt(cbar**7 / (cbar**7 + 25**7)))
    a1p, a2p = (1 + g) * a1, (1 + g) * a2
    c1p, c2p = math.hypot(a1p, b1), math.hypot(a2p, b2)
    h1p = math.degrees(math.atan2(b1, a1p)) % 360 if c1p else 0.0
    h2p = math.degrees(math.atan2(b2, a2p)) % 360 if c2p else 0.0
    dlp, dcp = l2 - l1, c2p - c1p
    if c1p * c2p == 0:
        dhp = 0.0
    elif abs(h2p - h1p) <= 180:
        dhp = h2p - h1p
    elif h2p - h1p > 180:
        dhp = h2p - h1p - 360
    else:
        dhp = h2p - h1p + 360
    dhp_big = 2 * math.sqrt(c1p * c2p) * math.sin(math.radians(dhp / 2))
    lbar, cbarp = (l1 + l2) / 2, (c1p + c2p) / 2
    if c1p * c2p == 0:
        hbar = h1p + h2p
    elif abs(h1p - h2p) <= 180:
        hbar = (h1p + h2p) / 2
    elif h1p + h2p < 360:
        hbar = (h1p + h2p + 360) / 2
    else:
        hbar = (h1p + h2p - 360) / 2
    t = (
        1
        - 0.17 * math.cos(math.radians(hbar - 30))
        + 0.24 * math.cos(math.radians(2 * hbar))
        + 0.32 * math.cos(math.radians(3 * hbar + 6))
        - 0.20 * math.cos(math.radians(4 * hbar - 63))
    )
    dtheta = 30 * math.exp(-(((hbar - 275) / 25) ** 2))
    rc = 2 * math.sqrt(cbarp**7 / (cbarp**7 + 25**7))
    sl = 1 + 0.015 * (lbar - 50) ** 2 / math.sqrt(20 + (lbar - 50) ** 2)
    sc = 1 + 0.045 * cbarp
    sh = 1 + 0.015 * cbarp * t
    rt = -math.sin(math.radians(2 * dtheta)) * rc
    return math.sqrt(
        (dlp / sl) ** 2 + (dcp / sc) ** 2 + (dhp_big / sh) ** 2 + rt * (dcp / sc) * (dhp_big / sh)
    )


def delta_e(a: XY, b: XY, big_y: float) -> float:
    """ΔE2000 between two chromaticities at the same luminance (white Y = 1)."""
    y = min(max(big_y, 0.05), 1.0)
    return ciede2000(xyz_to_lab(xy_to_xyz(a, y)), xyz_to_lab(xy_to_xyz(b, y)))


# ------------------------------------------- Home Assistant conversions (util/color.py port)


def ha_rgb_to_xy(r: float, g: float, b: float) -> XY:
    if r + g + b == 0:
        return (0.0, 0.0)
    lin = [srgb_decode(c / 255) for c in (r, g, b)]
    x_ = lin[0] * 0.664511 + lin[1] * 0.154324 + lin[2] * 0.162028
    y_ = lin[0] * 0.283881 + lin[1] * 0.668433 + lin[2] * 0.047685
    z_ = lin[0] * 0.000088 + lin[1] * 0.072310 + lin[2] * 0.986039
    s = x_ + y_ + z_
    return (round(x_ / s, 3), round(y_ / s, 3))


def ha_xy_to_rgb(x: float, y: float) -> tuple[int, int, int]:
    big_y = 1.0
    y = max(y, 1e-11)
    big_x = (big_y / y) * x
    big_z = (big_y / y) * (1 - x - y)
    rgb = [
        big_x * 1.656492 - big_y * 0.354851 - big_z * 0.255038,
        -big_x * 0.707196 + big_y * 1.655397 + big_z * 0.036152,
        big_x * 0.051713 - big_y * 0.121364 + big_z * 1.011530,
    ]
    rgb = [12.92 * c if c <= 0.0031308 else 1.055 * pow(c, 1 / 2.4) - 0.055 for c in rgb]
    rgb = [max(0.0, c) for c in rgb]
    m = max(rgb)
    if m > 1:
        rgb = [c / m for c in rgb]
    return (int(rgb[0] * 255), int(rgb[1] * 255), int(rgb[2] * 255))


def ha_rgb_to_hs(r: float, g: float, b: float) -> XY:
    h, s, _ = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    return (round(h * 360, 3), round(s * 100, 3))


def ha_hs_to_rgb(h: float, s: float) -> tuple[int, int, int]:
    f = colorsys.hsv_to_rgb(h / 360, s / 100, 1.0)
    return (round(f[0] * 255), round(f[1] * 255), round(f[2] * 255))


def ha_ct_to_rgb(kelvin: float) -> Vec3:
    """T. Helland's approximation, as in util/color.color_temperature_to_rgb."""
    t = min(max(kelvin, 1000), 40000) / 100

    def clamp(c: float) -> float:
        return min(max(c, 0.0), 255.0)

    red = 255.0 if t <= 66 else clamp(329.698727446 * (t - 60) ** -0.1332047592)
    if t <= 66:
        green = clamp(99.4708025861 * math.log(t) - 161.1195681661)
    else:
        green = clamp(288.1221695283 * (t - 60) ** -0.0755148492)
    if t >= 66:
        blue = 255.0
    elif t <= 19:
        blue = 0.0
    else:
        blue = clamp(138.5177312231 * math.log(t - 10) - 305.0447927307)
    return (red, green, blue)


def ha_to_native(mode: str, value: Any, supported: Sequence[str]) -> tuple[str, Any, list[str]]:
    """Replay light/helper.py: convert a commanded colour to one the light supports natively."""
    notes: list[str] = []
    if mode in supported:
        return mode, value, notes
    if mode == "color_temp":
        if "rgbww" in supported:
            raise Unmodelled("color_temp is emulated on an rgbww light (white channels)")
        if not COLOR_MODES & set(supported):
            raise Unmodelled("light supports neither color_temp nor colour")
        mode, value = "hs", ha_rgb_to_hs(*ha_ct_to_rgb(float(value)))
        notes.append("Home Assistant converts its colour temperature to hs (Helland approximation)")
        if mode in supported:
            return mode, value, notes
    if mode == "hs":
        if "rgb" in supported:
            return "rgb", ha_hs_to_rgb(*value), notes
        if "xy" in supported:
            r, g, b = ha_hs_to_rgb(*value)
            return "xy", ha_rgb_to_xy(r, g, b), notes
    elif mode == "rgb":
        if "hs" in supported:
            return "hs", ha_rgb_to_hs(*value), notes
        if "xy" in supported:
            return "xy", ha_rgb_to_xy(*value), notes
    elif mode == "xy":
        if "hs" in supported:
            return "hs", ha_rgb_to_hs(*ha_xy_to_rgb(*value)), notes
        if "rgb" in supported:
            return "rgb", ha_xy_to_rgb(*value), notes
    raise Unmodelled(f"{mode} on a light with modes {supported}: conversion not modelled")


# --------------------------------------------------------------------------- bulb physics


class Bulb:
    """Linear model of an RGB(-like) emitter: drive (0..1 per primary) -> XYZ, white Y = 1."""

    def __init__(self, gamut: Gamut, white: XY, encoding: str) -> None:
        self.gamut, self.white, self.encoding = gamut, white, encoding
        prim = [xy_to_xyz(p) for p in (gamut.red, gamut.green, gamut.blue)]
        p: Mat3 = (
            (prim[0][0], prim[1][0], prim[2][0]),
            (prim[0][1], prim[1][1], prim[2][1]),
            (prim[0][2], prim[1][2], prim[2][2]),
        )
        s = _mat_vec(_mat_inv(p), xy_to_xyz(white))
        if min(s) <= 0:
            raise ValueError("white point lies outside the gamut")
        self.m: Mat3 = (
            (p[0][0] * s[0], p[0][1] * s[1], p[0][2] * s[2]),
            (p[1][0] * s[0], p[1][1] * s[1], p[1][2] * s[2]),
            (p[2][0] * s[0], p[2][1] * s[1], p[2][2] * s[2]),
        )
        self.minv = _mat_inv(self.m)

    def contains(self, xy: XY) -> bool:
        g = self.gamut
        v1, v2, q = _sub(g.green, g.red), _sub(g.blue, g.red), _sub(xy, g.red)
        d = _cross(v1, v2)
        s, t = _cross(q, v2) / d, _cross(v1, q) / d
        eps = 1e-9
        return s >= -eps and t >= -eps and s + t <= 1 + eps

    def clip(self, xy: XY) -> tuple[XY, bool]:
        if self.contains(xy):
            return xy, False
        g = self.gamut
        best, best_d = xy, math.inf
        for a, b in ((g.red, g.green), (g.blue, g.red), (g.green, g.blue)):
            ab, ap = _sub(b, a), _sub(xy, a)
            t = min(max((ap[0] * ab[0] + ap[1] * ab[1]) / (ab[0] ** 2 + ab[1] ** 2), 0.0), 1.0)
            c = (a[0] + ab[0] * t, a[1] + ab[1] * t)
            d = math.dist(c, xy)
            if d < best_d:
                best, best_d = c, d
        return best, True

    def drive_for(self, xy: XY) -> Vec3:
        """Drive (max component 1) that emits xy, which must be inside the gamut."""
        d = _mat_vec(self.minv, xy_to_xyz(xy))
        d = (max(d[0], 0.0), max(d[1], 0.0), max(d[2], 0.0))
        m = max(d)
        return (d[0] / m, d[1] / m, d[2] / m)

    def luminance_at(self, xy: XY) -> float:
        """Y at full output for this chromaticity, relative to white = 1."""
        d = _mat_vec(self.minv, xy_to_xyz(xy))
        return 1.0 / max(d)

    def emit_drive(self, drive: Vec3) -> tuple[XY, float]:
        m = max(drive)
        if m <= 0:
            raise ValueError("command is black (all channels 0)")
        n = (drive[0] / m, drive[1] / m, drive[2] / m)
        xyz = _mat_vec(self.m, n)
        return xyz_to_xy(xyz), xyz[1]

    def decode(self, code: Vec3) -> Vec3:
        if self.encoding == "srgb":
            return (srgb_decode(code[0]), srgb_decode(code[1]), srgb_decode(code[2]))
        return code

    def encode(self, drive: Vec3) -> Vec3:
        if self.encoding == "srgb":
            return (srgb_encode(drive[0]), srgb_encode(drive[1]), srgb_encode(drive[2]))
        return drive


def emitted(bulb: Bulb | None, mode: str, value: Any) -> tuple[XY, float, bool]:
    """(xy, relative luminance at full brightness, gamut_clipped) the bulb emits natively."""
    if mode == "color_temp":
        return planck_xy(float(value)), 1.0, False
    if bulb is None:
        raise ValueError("bulb specs needed")
    if mode == "xy":
        xy, clipped = bulb.clip((float(value[0]), float(value[1])))
        return xy, bulb.luminance_at(xy), clipped
    if mode == "hs":
        code = colorsys.hsv_to_rgb(float(value[0]) / 360, float(value[1]) / 100, 1.0)
    elif mode in ("rgb", "rgbw", "rgbww"):
        if mode != "rgb" and any(float(w) > 0 for w in value[3:]):
            raise Unmodelled(f"{mode} with white channels on: white LED colour not modelled")
        code = (float(value[0]) / 255, float(value[1]) / 255, float(value[2]) / 255)
    else:
        raise Unmodelled(f"colour mode {mode}")
    xy, y = bulb.emit_drive(bulb.decode(code))
    return xy, y, False


# --------------------------------------------------------------------------- per light


def scene_command(state: dict[str, Any]) -> tuple[str, Any] | None:
    """The colour Home Assistant sends when this scene entry is applied (reproduce_state)."""
    st = dict(state)
    if "color_temp_kelvin" not in st and st.get("color_temp"):
        st["color_temp_kelvin"] = math.floor(1_000_000 / float(st["color_temp"]))
    mode = st.get("color_mode")
    if mode in MODE_ATTR:
        attr = MODE_ATTR[mode]
        if st.get(attr) is None:
            raise ValueError(f"color_mode {mode} without {attr}: Home Assistant would skip it")
        return mode, st[attr]
    if mode in ("onoff", "brightness", "white"):
        return None
    for m in LEGACY_ORDER:
        if st.get(MODE_ATTR[m]) is not None:
            return m, st[MODE_ATTR[m]]
    return None


def is_on(state: dict[str, Any]) -> bool:
    return str(state.get("state", "on")).lower() in ("on", "true")


def needs(req: MatchRequest) -> list[str]:
    """Spec fields `run` will use, as 'entity: field (why)'. Missing ones block the run."""
    missing: list[str] = []

    seen: set[tuple[str, str]] = set()

    def need(eid: str, field: str, why: str) -> None:
        if getattr(req.lights[eid].spec, field) is None and (eid, field) not in seen:
            seen.add((eid, field))
            missing.append(f"{eid}: spec.{field} ({why})")

    src_ct = False
    if req.color_source:
        src = req.lights[req.color_source]
        if not is_on(src.scene_state):
            missing.append(f"{req.color_source}: is off in the scene, so has no colour to copy")
        cmd = scene_command(src.scene_state)
        if cmd is None:
            missing.append(f"{req.color_source}: has no colour in the scene")
        elif cmd[0] == "color_temp" and "color_temp" in src.ha.supported_color_modes:
            src_ct = True
        else:
            for f in _colour_fields(src):
                need(req.color_source, f, "colour source")
    for t in req.color_targets:
        lt = req.lights[t]
        if not is_on(lt.scene_state):
            missing.append(f"{t}: is off in the scene; turn it on to match its colour")
        if src_ct and "color_temp" in lt.ha.supported_color_modes:
            continue
        for f in _colour_fields(lt):
            need(t, f, "colour target")
    if req.brightness_reference:
        for eid, li in req.lights.items():
            if not is_on(li.scene_state) or not _dimmable(li) or eid in req.brightness_exclude:
                continue
            need(eid, "max_lumens", "brightness matching")
            need(eid, "dimming_gamma", "brightness matching")
            final_ct = (
                eid in req.color_targets and src_ct and "color_temp" in li.ha.supported_color_modes
            )
            cmd = None if eid in req.color_targets else scene_command(li.scene_state)
            coloured = (eid in req.color_targets and not final_ct) or (
                cmd is not None and cmd[0] != "color_temp"
            )
            if coloured:
                for f in _colour_fields(li):
                    need(eid, f, "brightness of a coloured light")
    return sorted(set(missing))


def _colour_fields(li: LightInput) -> tuple[str, ...]:
    """Specs needed to model a light's colour; xy-native bulbs never use an rgb encoding."""
    if "xy" in li.ha.supported_color_modes:
        return ("gamut", "white_point")
    return ("gamut", "white_point", "rgb_encoding")


def _dimmable(li: LightInput) -> bool:
    return any(m != "onoff" for m in li.ha.supported_color_modes)


def _bulb(li: LightInput) -> Bulb | None:
    s = li.spec
    if s.gamut is None or s.white_point is None:
        return None
    enc = s.rgb_encoding.value if s.rgb_encoding else "linear"
    return Bulb(s.gamut.value, s.white_point.value, enc)


def _min_conf(*vals: Sourced[Any] | None) -> Confidence:
    ranks = [CONF_RANK[v.confidence] for v in vals if v is not None]
    if not ranks:
        return "high"
    lowest = min(ranks)
    return "high" if lowest == 2 else "medium" if lowest == 1 else "low"


def _lower(a: Confidence, b: Confidence) -> Confidence:
    return a if CONF_RANK[a] <= CONF_RANK[b] else b


def target_command(
    li: LightInput, src_xy: XY, src_ct: int | None
) -> tuple[str, Any, XY, float, bool, list[str]]:
    """Native command for a target, with predicted xy, luminance, clipped flag and notes."""
    modes = li.ha.supported_color_modes
    notes: list[str] = []
    lo, hi = li.ha.min_color_temp_kelvin, li.ha.max_color_temp_kelvin
    if src_ct is not None and "color_temp" in modes:
        if lo is not None and hi is not None and lo <= src_ct <= hi:
            return "color_temp", src_ct, planck_xy(src_ct), 1.0, False, notes
        notes.append(f"{src_ct} K is outside this bulb's {lo}-{hi} K range")
    if not COLOR_MODES & set(modes):
        if "color_temp" not in modes or lo is None or hi is None:
            raise Unmodelled("target supports neither colour nor colour temperature")
        k = round(min(max(src_ct if src_ct is not None else mccamy_cct(src_xy), lo), hi))
        notes.append(f"white-only bulb: closest colour temperature {k} K")
        return "color_temp", k, planck_xy(k), 1.0, True, notes
    bulb = _bulb(li)
    assert bulb is not None
    xy, clipped = bulb.clip(src_xy)
    if clipped:
        notes.append("source colour is outside this bulb's gamut; using the nearest it can show")
    value: Any
    if "xy" in modes:
        mode, value = "xy", (round(xy[0], 4), round(xy[1], 4))
    else:
        code = bulb.encode(bulb.drive_for(xy))
        if "hs" in modes:
            h, s, _ = colorsys.rgb_to_hsv(*code)
            mode, value = "hs", (round(h * 360, 2), round(s * 100, 2))
        else:
            rgb = tuple(round(c * 255) for c in code)
            mode = "rgb" if "rgb" in modes else "rgbw" if "rgbw" in modes else "rgbww"
            value = rgb + (0,) * {"rgb": 0, "rgbw": 1, "rgbww": 2}[mode]
    pxy, y, _ = emitted(bulb, mode, value)
    return mode, value, pxy, y, clipped, notes


def run(req: MatchRequest) -> MatchResult:
    missing = needs(req)
    if missing:
        raise Incomplete(missing)
    res: dict[str, LightResult] = {}
    for eid in req.lights:
        roles = []
        if eid == req.color_source:
            roles.append("color_source")
        if eid in req.color_targets:
            roles.append("color_target")
        if eid == req.brightness_reference:
            roles.append("brightness_reference")
        res[eid] = LightResult(roles=roles)

    final: dict[str, dict[str, Any]] = {e: dict(li.scene_state) for e, li in req.lights.items()}
    lum: dict[str, float] = {}  # relative luminance of each light's final colour

    # 1. Colour
    if req.color_source:
        src = req.lights[req.color_source]
        sr = res[req.color_source]
        cmd = scene_command(src.scene_state)
        assert cmd is not None
        src_ct: int | None = None
        if cmd[0] == "color_temp" and "color_temp" in src.ha.supported_color_modes:
            src_ct = round(float(cmd[1]))
            src_xy, src_y = planck_xy(src_ct), 1.0
            sr.confidence = "medium"
            sr.notes.append("white assumed to sit on the Planckian locus at its rated kelvin")
        else:
            nmode, nval, notes = ha_to_native(cmd[0], cmd[1], src.ha.supported_color_modes)
            sr.notes += notes
            src_xy, src_y, clipped = emitted(_bulb(src), nmode, nval)
            sr.gamut_clipped = clipped
            if clipped:
                sr.notes.append(
                    "the scene asks for more than this bulb can show; matched what it shows"
                )
            sr.confidence = _min_conf(src.spec.gamut, src.spec.white_point, src.spec.rgb_encoding)
        sr.source_xy = sr.predicted_xy = (round(src_xy[0], 4), round(src_xy[1], 4))
        sr.relative_luminance = round(src_y, 4)
        lum[req.color_source] = src_y

        for t in req.color_targets:
            li, tr = req.lights[t], res[t]
            mode, value, pxy, y, clipped, notes = target_command(li, src_xy, src_ct)
            tr.command = {"color_mode": mode, MODE_ATTR[mode]: _jsonable(value)}
            tr.source_xy = sr.source_xy
            tr.predicted_xy = (round(pxy[0], 4), round(pxy[1], 4))
            tr.delta_e = round(delta_e(src_xy, pxy, src_y), 2)
            tr.delta_uv = round(delta_uv(src_xy, pxy), 4)
            tr.gamut_clipped = clipped
            tr.relative_luminance = round(y, 4)
            tr.notes += notes
            conf: Confidence = sr.confidence
            if mode == "color_temp":
                conf = _lower(conf, "medium")
            else:
                conf = _lower(
                    conf, _min_conf(li.spec.gamut, li.spec.white_point, li.spec.rgb_encoding)
                )
            tr.confidence = conf
            tr.flagged = tr.delta_e >= DE_FLAG or clipped
            lum[t] = y
            entry = {k: v for k, v in final[t].items() if k not in COLOR_ATTRS}
            entry.update(tr.command)
            final[t] = entry

    # 2. Brightness
    variants: dict[str, BrightnessVariant] = {}
    decision = False
    if req.brightness_reference:
        on = [
            e
            for e, li in req.lights.items()
            if is_on(li.scene_state) and _dimmable(li) and e not in req.brightness_exclude
        ]
        for e in req.brightness_exclude:
            res[e].notes.append("left out of brightness matching; keeps its scene brightness")
        for e in on:
            if e in lum:
                continue
            li = req.lights[e]
            cmd = scene_command(li.scene_state)
            if cmd is None or (
                cmd[0] == "color_temp" and "color_temp" in li.ha.supported_color_modes
            ):
                lum[e] = 1.0
            else:
                nmode, nval, _ = ha_to_native(cmd[0], cmd[1], li.ha.supported_color_modes)
                _, lum[e], _ = emitted(_bulb(li), nmode, nval)

        def cap_lm(e: str) -> float:
            sp = req.lights[e].spec
            assert sp.max_lumens is not None
            return sp.max_lumens.value * lum[e]

        def bri_for(e: str, lm: float) -> tuple[int, bool]:
            sp = req.lights[e].spec
            assert sp.dimming_gamma is not None
            frac = lm / cap_lm(e)
            if frac > 1.0 + 1e-9:
                return 255, False
            return max(1, round(255 * frac ** (1 / sp.dimming_gamma.value))), True

        ref = req.brightness_reference
        ref_state = req.lights[ref].scene_state
        ref_b = ref_state.get("brightness")
        if ref_b is None:
            ref_b = 255
            res[ref].notes.append("no brightness stored for the reference; assumed full (255)")
        rsp = req.lights[ref].spec
        assert rsp.dimming_gamma is not None
        target_lm = cap_lm(ref) * (float(ref_b) / 255) ** rsp.dimming_gamma.value

        def variant(lm: float) -> BrightnessVariant:
            bri, lms, ents = {}, {}, {}
            for e in on:
                b, _ = bri_for(e, lm)
                bri[e] = b
                lms[e] = round(cap_lm(e) * (b / 255) ** req.lights[e].spec.dimming_gamma.value, 1)  # type: ignore[union-attr]
            for e, st in final.items():
                ents[e] = {**st, "brightness": bri[e]} if e in bri else st
            return BrightnessVariant(
                target_lumens=round(lm, 1),
                brightness=bri,
                lumens=lms,
                entities={**req.passthrough, **ents},
            )

        unreachable = [e for e in on if not bri_for(e, target_lm)[1]]
        for e in on:
            r = res[e]
            b, ok = bri_for(e, target_lm)
            r.brightness, r.brightness_reachable = b, ok
            r.relative_luminance = r.relative_luminance or round(lum[e], 4)
            r.lumens = round(min(target_lm, cap_lm(e)), 1)
            sp = req.lights[e].spec
            r.confidence = _lower(r.confidence, _min_conf(sp.max_lumens))
            if lum[e] < 0.999:
                r.confidence = _lower(r.confidence, "low")
                r.notes.append("lumens of a coloured light are scaled from the white rating")
            if not ok:
                r.flagged = True
                r.notes.append(
                    f"cannot reach {target_lm:.0f} lm; at most {cap_lm(e):.0f} lm in this colour"
                )
        if unreachable:
            decision = True
            variants["cap"] = variant(target_lm)
            variants["lower_all"] = variant(min(cap_lm(e) for e in on))
        else:
            variants["matched"] = variant(target_lm)
        # The dimming curve only matters where a light is not at full output (in any variant,
        # or the reference itself); at 255 its confidence must not drag the result down.
        for e in on:
            dimmed = any(v.brightness.get(e, 255) < 255 for v in variants.values())
            if dimmed or (e == ref and float(ref_b) < 255):
                sp = req.lights[e].spec
                res[e].confidence = _lower(res[e].confidence, _min_conf(sp.dimming_gamma))
    else:
        variants["matched"] = BrightnessVariant(
            target_lumens=0.0, brightness={}, lumens={}, entities={**req.passthrough, **final}
        )
    return MatchResult(
        scene_name=req.scene_name, lights=res, decision_needed=decision, variants=variants
    )


def _jsonable(v: Any) -> Any:
    return list(v) if isinstance(v, tuple) else v


# --------------------------------------------------------------------------- build


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "unknown"


def device_file(devices: Path, dev: DeviceRef) -> Path:
    name = f"{slug(dev.manufacturer or 'unknown')}__{slug(dev.model_id or dev.model or 'unknown')}"
    return devices / f"{name}.yaml"


def _group_leaves(
    gid: str, groups: dict[str, list[str]], seen: set[str] | None = None
) -> list[str]:
    seen = seen if seen is not None else {gid}
    out: list[str] = []
    for m in groups.get(gid, []):
        if m in seen:
            continue
        seen.add(m)
        out += _group_leaves(m, groups, seen) if m in groups else [m]
    return out


def build(
    inventory: list[dict[str, Any]],
    scene: dict[str, Any],
    devices: Path,
    source: str | None,
    targets: list[str],
    brightness_ref: str | None,
    brightness_exclude: list[str] | None = None,
) -> tuple[MatchRequest, list[str]]:
    entities: dict[str, Any] = scene.get("entities", scene)
    inv = {row["entity_id"]: row for row in inventory}
    lights: dict[str, LightInput] = {}
    passthrough: dict[str, Any] = {}
    missing: list[str] = []
    if scene.get("contract") != SCENE_CONTRACT:
        raise Incomplete(
            [
                "scene: not checked against the scene contract; run scene_fix.py on it first "
                "and build from its output"
            ]
        )
    groups = {
        eid: row["attributes"]["entity_id"]
        for eid, row in inv.items()
        if isinstance(row.get("attributes", {}).get("entity_id"), list)
    }
    for eid, st in entities.items():
        if not eid.startswith("light.") or eid in groups:
            passthrough[eid] = st  # groups only carry state; their members carry the settings
            continue
        state = st if isinstance(st, dict) else {"state": st}
        row = inv.get(eid)
        if row is None:
            missing.append(f"{eid}: not in the inventory (run ha.py inventory --domain light)")
            continue
        attrs = row.get("attributes", {})
        dev = DeviceRef.model_validate(row.get("device") or {})
        path = device_file(devices, dev)
        spec = LightSpec()
        if path.exists():
            data = yaml.safe_load(path.read_text()) or {}
            try:
                spec = LightSpec.model_validate(data.get("light") or {})
            except ValidationError as e:
                missing.append(f"{eid}: {path.name} is invalid: {e.errors()[0]['msg']}")
        lights[eid] = LightInput(
            scene_state=state,
            ha=HAFacts(
                supported_color_modes=attrs.get("supported_color_modes") or ["onoff"],
                min_color_temp_kelvin=attrs.get("min_color_temp_kelvin"),
                max_color_temp_kelvin=attrs.get("max_color_temp_kelvin"),
                integration=row.get("integration"),
            ),
            device=dev,
            spec=spec,
        )
    for role, picked in (("colour source", source), ("brightness reference", brightness_ref)):
        if picked in groups:
            raise ValueError(
                f"{picked} is a group; pick one of its lights as {role}: "
                + ", ".join(groups[picked])
            )
    expanded: list[str] = []
    for t in targets:  # a group as target means its member lights in this scene
        members = (
            [e for e in _group_leaves(t, groups) if e in lights and e != source]
            if t in groups
            else [t]
        )
        expanded += [e for e in members if e not in expanded]
    targets = expanded
    req = MatchRequest(
        scene_name=scene.get("name"),
        lights=lights,
        passthrough=passthrough,
        color_source=source,
        color_targets=targets,
        brightness_reference=brightness_ref,
        brightness_exclude=[
            e
            for x in brightness_exclude or []
            for e in (_group_leaves(x, groups) if x in groups else [x])
            if e in lights
        ],
    )
    for m in needs(req):
        eid = m.split(":")[0]
        missing.append(f"{m} -> {device_file(devices, req.lights[eid].device)}")
    return req, missing


# --------------------------------------------------------------------------- output


def render_yaml(result: MatchResult, variant: str) -> str:
    """Scene YAML with one comment per matched light: the record kept in the data folder."""
    v = result.variants[variant]
    lines = [f"# {result.scene_name or 'scene'}: {variant}"]
    if v.target_lumens:
        lines.append(f"# brightness matched to {v.target_lumens} lm")
    lines.append("entities:")
    for eid, st in v.entities.items():
        r = result.lights.get(eid)
        if r and (r.command or r.brightness is not None):
            bits = []
            if r.delta_e is not None:
                bits.append(f"ΔE {r.delta_e}, clipped: {'yes' if r.gamut_clipped else 'no'}")
            if eid in v.lumens:
                bits.append(f"{v.lumens[eid]} lm")
            bits.append(f"confidence: {r.confidence}")
            # Brightness flags depend on the variant: in lower_all every light reaches the target.
            short = eid in v.lumens and v.lumens[eid] < v.target_lumens - 0.5
            colour_flag = (r.delta_e is not None and r.delta_e >= DE_FLAG) or r.gamut_clipped
            if colour_flag or short:
                bits.append("FLAGGED")
            lines.append(f"  # {', '.join(bits)}")
        body = yaml.safe_dump({eid: st}, sort_keys=False, allow_unicode=True)
        lines += ["  " + ln for ln in body.rstrip().splitlines()]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--inventory", required=True)
    b.add_argument("--scene", required=True)
    b.add_argument("--devices", required=True)
    b.add_argument("--source")
    b.add_argument("--targets", nargs="*", default=[])
    b.add_argument("--brightness-ref", help="omit to skip brightness matching")
    b.add_argument(
        "--brightness-exclude", nargs="*", default=[], help="lights or groups to leave out"
    )
    b.add_argument("--out", required=True)
    r = sub.add_parser("run")
    r.add_argument("request")
    r.add_argument("--out", required=True)
    r.add_argument("--yaml-out", help="directory for <variant>.yaml records")
    s = sub.add_parser("schema")
    s.add_argument("--out")
    a = p.parse_args(argv)

    if a.cmd == "schema":
        schema = {
            "MatchRequest": MatchRequest.model_json_schema(),
            "MatchResult": MatchResult.model_json_schema(),
        }
        text = json.dumps(schema, indent=2, ensure_ascii=False) + "\n"
        if a.out:
            Path(a.out).write_text(text)
        else:
            print(text, end="")
        return 0
    try:
        if a.cmd == "build":
            req, missing = build(
                json.loads(Path(a.inventory).read_text()),
                json.loads(Path(a.scene).read_text()),
                Path(a.devices).expanduser(),
                a.source,
                a.targets,
                a.brightness_ref,
                a.brightness_exclude,
            )
            Path(a.out).write_text(req.model_dump_json(indent=2))
            if missing:
                print(json.dumps({"incomplete": missing}, indent=2, ensure_ascii=False))
                return 3
            print(json.dumps({"request": a.out, "complete": True}))
            return 0
        req = MatchRequest.model_validate_json(Path(a.request).read_text())
        result = run(req)
    except Incomplete as e:
        print(json.dumps({"incomplete": e.missing}, indent=2, ensure_ascii=False))
        return 3
    except (ValidationError, ValueError, Unmodelled) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    Path(a.out).write_text(result.model_dump_json(indent=2))
    if a.yaml_out:
        d = Path(a.yaml_out).expanduser()
        d.mkdir(parents=True, exist_ok=True)
        for name in result.variants:
            (d / f"{name}.yaml").write_text(render_yaml(result, name))
    print(result.model_dump_json(indent=2, include={"lights", "decision_needed"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
