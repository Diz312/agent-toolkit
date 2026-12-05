#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pydantic>=2.9", "pyyaml>=6.0"]
# ///
"""Bring a Home Assistant scene up to the scene contract before anything changes its lights.

  scene_fix.py --scene SCENE.json --states STATES.json --out FIXED.json
               [--map OLD=NEW ...] [--drop OLD ...]

SCENE.json is `ha.py scene-get` output ({"name", "entities"}); STATES.json is `ha.py states`.
Writes FIXED.json (same shape, plus "contract": 1) and prints a report of every fix. Never
fails on scene content: problems it cannot settle alone are listed with
"needs_confirmation": true for the user to decide, then re-run with --map / --drop.

The contract (references/ha-api.md#scene-contract), per light entry:
  1. The entity exists. Renamed entities are matched to their new id (guessed renames need
     the user's confirmation); unknown ones are left out and reported.
  2. Light groups (HA groups, Hue rooms/zones: any light whose state lists member
     `entity_id`s), nested ones included, stay in the scene with only `state`; every member
     light is in the scene with its own settings (inherited from the most specific group
     unless the scene already sets that member).
  3. `state` is "on" or "off". An "on" light has `brightness` (unless it only switches) and,
     if it has colour modes, `color_mode` plus exactly that mode's attribute, in a mode the
     light supports (converted with Home Assistant's own formulas, as HA does when applying).
     Missing values are filled from the light's live state, then from defaults, and reported.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from match_color import Unmodelled, ha_to_native  # noqa: E402

CONTRACT = 1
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
NO_COLOUR = {"onoff", "brightness", "white"}
KEEP_EXTRA = ("effect",)


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def obj(eid: str) -> str:
    return eid.split(".", 1)[1]


def is_group(st: dict[str, Any] | None) -> bool:
    return bool(st) and isinstance((st or {}).get("attributes", {}).get("entity_id"), list)


def as_state(v: Any) -> dict[str, Any]:
    return dict(v) if isinstance(v, dict) else {"state": v}


def on_value(v: Any) -> str:
    return "on" if str(v if v is not None else "on").lower() in ("on", "true") else "off"


# --------------------------------------------------------------------------- renames


def rename_candidates(old: str, states: dict[str, dict[str, Any]]) -> list[tuple[str, str]]:
    """Existing entities in the same domain that `old` was probably renamed to, with why."""
    dom, o = old.split(".", 1)
    out: dict[str, str] = {}
    for eid, st in states.items():
        if not eid.startswith(dom + ".") or eid == old:
            continue
        n = obj(eid)
        name = slug(st.get("attributes", {}).get("friendly_name") or "")
        if re.fullmatch(re.escape(o) + r"_\d+", n) or re.fullmatch(re.escape(n) + r"_\d+", o):
            out[eid] = "same id with a number suffix"
        elif o.endswith("_" + n) or n.endswith("_" + o):
            out[eid] = "same id with an area/name prefix added or removed"
        elif name and (o == name or o.endswith("_" + name)):
            out[eid] = f"its name '{st['attributes']['friendly_name']}' matches the old id"
    return sorted(out.items())


# --------------------------------------------------------------------------- per light


def stored_colour(st: dict[str, Any]) -> tuple[str, Any, str] | None:
    """The colour HA would apply from a stored entry: (mode, value, how it was read)."""
    s = dict(st)
    if s.get("color_temp_kelvin") is None and s.get("color_temp"):
        s["color_temp_kelvin"] = math.floor(1_000_000 / float(s["color_temp"]))
    mode = s.get("color_mode")
    if mode in MODE_ATTR and s.get(MODE_ATTR[mode]) is not None:
        how = "legacy mireds converted to kelvin" if "color_temp_kelvin" not in st else "stored"
        return mode, s[MODE_ATTR[mode]], how if mode == "color_temp" else "stored"
    for m in LEGACY_ORDER:
        if s.get(MODE_ATTR[m]) is not None:
            why = (
                f"color_mode {mode} had no {MODE_ATTR[mode]}"
                if mode in MODE_ATTR
                else "no color_mode stored"
            )
            return m, s[MODE_ATTR[m]], f"{why}; took {MODE_ATTR[m]} as HA would"
    return None


def fix_light(
    eid: str, entry: dict[str, Any], live: dict[str, Any], fixes: list[dict[str, Any]]
) -> tuple[dict[str, Any], bool]:
    """Return the contract-complete entry and whether a value could not be settled."""
    attrs = live.get("attributes", {})
    modes = set(attrs.get("supported_color_modes") or ["onoff"])
    live_on = live.get("state") == "on"

    def fix(kind: str, detail: str) -> None:
        fixes.append({"entity": eid, "kind": kind, "detail": detail})

    if "state" not in entry:
        fix("state", "no state stored; set to on")
    state = on_value(entry.get("state"))
    out: dict[str, Any] = {"state": state}
    for k in KEEP_EXTRA:
        if entry.get(k) not in (None, "off", "none", "None"):
            out[k] = entry[k]
    if state == "off":
        return out, False

    unsettled = False
    if modes != {"onoff"}:
        b = entry.get("brightness")
        if b is None:
            if live_on and attrs.get("brightness") is not None:
                b = attrs["brightness"]
                fix("brightness", f"no brightness stored; used its current brightness {b}")
            else:
                b = 255
                fix("brightness", "no brightness stored and the light is off now; used 255")
        out["brightness"] = max(0, min(255, round(float(b))))

    if modes <= NO_COLOUR:
        return out, unsettled
    col = stored_colour(entry)
    if col is None and live_on and attrs.get("color_mode") in MODE_ATTR:
        m = attrs["color_mode"]
        if attrs.get(MODE_ATTR[m]) is not None:
            col = (m, attrs[MODE_ATTR[m]], "no colour stored; used its current colour")
    if col is None:
        fix("colour", "no colour stored and none to read live: needs a colour from the user")
        return out, True
    mode, value, how = col
    if how != "stored":
        fix("colour", f"{how} ({mode} {value})")
    supported = sorted(attrs.get("supported_color_modes") or [])
    if mode not in supported:
        try:
            nmode, nval, _ = ha_to_native(mode, value, supported)
        except Unmodelled as e:
            fix("colour", f"{mode} is not a mode this light supports and was kept: {e}")
        else:
            nval = [round(float(x), 4) for x in nval] if isinstance(nval, (list, tuple)) else nval
            fix(
                "colour",
                f"{mode} is not a mode this light supports; converted to {nmode} {nval} "
                "the way HA converts it when applying the scene",
            )
            mode, value = nmode, nval
    out["color_mode"] = mode
    out[MODE_ATTR[mode]] = list(value) if isinstance(value, (list, tuple)) else value
    return out, unsettled


# --------------------------------------------------------------------------- scene


def leaves(
    gid: str,
    states: dict[str, dict[str, Any]],
    seen: set[str],
    gone: list[str] | None = None,
    nested: list[str] | None = None,
) -> list[str]:
    """Member lights of a group, nested groups expanded, each once. Members that do not
    exist are collected in `gone`, nested groups in `nested`."""
    out: list[str] = []
    for m in states.get(gid, {}).get("attributes", {}).get("entity_id", []):
        if m in seen:
            continue
        seen.add(m)
        if m not in states:
            if gone is not None:
                gone.append(m)
        elif is_group(states.get(m)):
            if nested is not None:
                nested.append(m)
            out += leaves(m, states, seen, gone, nested)
        else:
            out.append(m)
    return out


def fix_scene(
    scene: dict[str, Any],
    state_list: list[dict[str, Any]],
    mapping: dict[str, str] | None = None,
    drop: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    states = {s["entity_id"]: s for s in state_list}
    mapping = dict(mapping or {})
    dropped = set(drop or [])
    entities: dict[str, Any] = scene.get("entities", {})
    fixes: list[dict[str, Any]] = []
    renames: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    for old, to in mapping.items():
        if to not in states:
            raise ValueError(f"--map {old}={to}: {to} does not exist in Home Assistant")

    # 1. entities that exist (renames resolved)
    stale = [e for e in entities if e not in states and e not in mapping and e not in dropped]
    guessed: dict[str, tuple[str, str]] = {}
    for old in stale:
        cands = [c for c in rename_candidates(old, states) if c[0] not in mapping.values()]
        if len(cands) == 1:
            guessed[old] = cands[0]
        else:
            unresolved.append({"entity": old, "candidates": [c for c, _ in cands]})
    targets = [n for n, _ in guessed.values()]
    for old, (cand, _why) in list(guessed.items()):
        if targets.count(cand) > 1:
            unresolved.append({"entity": old, "candidates": [cand]})
            del guessed[old]
    present: dict[str, Any] = {}
    for eid, v in entities.items():
        if eid in dropped:
            fixes.append({"entity": eid, "kind": "removed", "detail": "dropped as asked"})
            continue
        new = mapping.get(eid) or (guessed[eid][0] if eid in guessed else None)
        if new:
            if eid in guessed:
                renames.append({"old": eid, "new": new, "reason": guessed[eid][1], "guessed": True})
            else:
                renames.append({"old": eid, "new": new, "reason": "given", "guessed": False})
            if new in entities or new in present:
                fixes.append(
                    {"entity": eid, "kind": "removed", "detail": f"{new} is already in the scene"}
                )
                continue
            eid = new
        elif eid not in states:
            continue  # unresolved: reported, left out
        present[eid] = v

    # 2. groups (nested ones too) stay visible with state only; members carry the settings
    groups: dict[str, list[str]] = {}
    broken: dict[str, list[str]] = {}
    nested_of: dict[str, list[str]] = {}
    out: dict[str, Any] = {}
    for eid, v in present.items():
        if eid.startswith("light.") and is_group(states.get(eid)):
            gone: list[str] = []
            nested: list[str] = []
            groups[eid] = leaves(eid, states, {eid}, gone, nested)
            nested_of[eid] = nested
            if gone:
                broken[eid] = gone
                fixes.append(
                    {
                        "entity": eid,
                        "kind": "group_member_missing",
                        "detail": "the group itself lists entities that no longer exist: "
                        + ", ".join(gone)
                        + " (fix the group in HA; they are left out here)",
                    }
                )
            out[eid] = {"state": on_value(as_state(v).get("state"))}
        else:
            out[eid] = v
    # The most specific group wins: a zone's own settings beat those of a group containing it,
    # and a light the scene sets directly beats both.
    member_src: dict[str, str] = {}
    for gid in sorted(groups, key=lambda g: len(groups[g])):
        st = as_state(present[gid])
        for ng in nested_of[gid]:
            if ng not in out:
                out[ng] = {"state": out[gid]["state"]}
                fixes.append(
                    {"entity": ng, "kind": "added", "detail": f"group inside {gid}, state only"}
                )
        for mem in groups[gid]:
            if mem in present or mem in member_src:
                continue
            member_src[mem] = gid
            out[mem] = dict(st)
        fixes.append(
            {
                "entity": gid,
                "kind": "group",
                "detail": "group keeps only its state; settings moved to members "
                + ", ".join(groups[gid]),
            }
        )
    for mem, gid in member_src.items():
        fixes.append({"entity": mem, "kind": "added", "detail": f"member of {gid}"})
    all_groups = set(groups) | {g for n in nested_of.values() for g in n}

    # 3. every light entry complete
    needs_input = False
    final: dict[str, Any] = {}
    for eid, v in out.items():
        if not eid.startswith("light.") or eid in all_groups:
            final[eid] = v
            continue
        entry, unsettled = fix_light(eid, as_state(v), states[eid], fixes)
        needs_input = needs_input or unsettled
        final[eid] = entry

    fixed = {k: v for k, v in scene.items() if k != "entities"}
    fixed.update({"entities": final, "contract": CONTRACT})
    report = {
        "scene": scene.get("name"),
        "already_complete": not (fixes or renames or unresolved) and final == entities,
        "renames": renames,
        "unresolved": unresolved,
        "groups": groups,
        "broken_groups": broken,
        "fixes": fixes,
        "needs_confirmation": bool(unresolved or needs_input or any(r["guessed"] for r in renames)),
    }
    return fixed, report


def _pairs(items: list[str]) -> dict[str, str]:
    out = {}
    for it in items:
        old, sep, new = it.partition("=")
        if not sep or not old or not new:
            raise ValueError(f"--map wants OLD=NEW, got {it!r}")
        out[old.strip()] = new.strip()
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--scene", required=True)
    p.add_argument("--states", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--map", nargs="*", default=[], help="OLD=NEW renames to apply")
    p.add_argument("--drop", nargs="*", default=[], help="scene entities to leave out")
    a = p.parse_args(argv)
    try:
        fixed, report = fix_scene(
            json.loads(Path(a.scene).read_text()),
            json.loads(Path(a.states).read_text()),
            _pairs(a.map),
            a.drop,
        )
    except (ValueError, KeyError, json.JSONDecodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    Path(a.out).write_text(json.dumps(fixed, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
