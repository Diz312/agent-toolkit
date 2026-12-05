"""Tests for the home-assistant skill's scene_fix.py: the scene contract."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SKILL = Path(__file__).resolve().parents[1] / "local-skills/home-assistant"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SKILL / f"scripts/{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


f = _load("scene_fix")

COLOUR = {"supported_color_modes": ["color_temp", "xy"]}


def st(eid: str, state: str = "on", name: str | None = None, **attrs: Any) -> dict[str, Any]:
    a = {**COLOUR, **attrs}
    if name:
        a["friendly_name"] = name
    return {"entity_id": eid, "state": state, "attributes": a}


def test_complete_scene_is_left_alone() -> None:
    entry = {"state": "on", "brightness": 100, "color_mode": "xy", "xy_color": [0.4, 0.4]}
    scene = {"name": "S", "entities": {"light.a": entry, "light.b": {"state": "off"}}}
    fixed, rep = f.fix_scene(scene, [st("light.a"), st("light.b")])
    assert fixed["entities"] == scene["entities"]
    assert fixed["contract"] == 1
    assert rep["already_complete"] and not rep["needs_confirmation"]


def test_renamed_entities_are_guessed_and_need_confirmation() -> None:
    scene = {
        "entities": {
            "light.living_room_couch": {"state": "on", "brightness": 9, "xy_color": [0.3, 0.3]},
            "light.living_room_stairs": {"state": "off"},
            "light.old_lamp": {"state": "off"},
            "light.living_room_reading": {"state": "off"},
        }
    }
    states = [
        st("light.living_room_couch_2"),
        st("light.stairs"),
        st("light.desk", name="Living Room Reading"),
        st("light.x1", name="Old Lamp"),
        st("light.x2", name="Old Lamp"),
    ]
    fixed, rep = f.fix_scene(scene, states)
    pairs = {r["old"]: r["new"] for r in rep["renames"]}
    assert pairs == {
        "light.living_room_couch": "light.living_room_couch_2",
        "light.living_room_stairs": "light.stairs",
        "light.living_room_reading": "light.desk",
    }
    assert rep["unresolved"] == [
        {"entity": "light.old_lamp", "candidates": ["light.x1", "light.x2"]}
    ]
    assert rep["needs_confirmation"]
    assert set(fixed["entities"]) == {"light.living_room_couch_2", "light.stairs", "light.desk"}
    couch = fixed["entities"]["light.living_room_couch_2"]
    assert couch == {"state": "on", "brightness": 9, "color_mode": "xy", "xy_color": [0.3, 0.3]}


def test_map_and_drop_settle_everything() -> None:
    scene = {"entities": {"light.gone": {"state": "off"}, "light.old": {"state": "off"}}}
    states = [st("light.new"), st("light.other")]
    fixed, rep = f.fix_scene(scene, states, {"light.old": "light.new"}, ["light.gone"])
    assert set(fixed["entities"]) == {"light.new"}
    assert not rep["needs_confirmation"]
    with pytest.raises(ValueError, match="does not exist"):
        f.fix_scene(scene, states, {"light.old": "light.nope"})


def test_rename_onto_entity_already_in_scene_drops_the_old_one() -> None:
    scene = {"entities": {"light.lamp": {"state": "off"}, "light.lamp_2": {"state": "off"}}}
    fixed, rep = f.fix_scene(scene, [st("light.lamp_2")])
    assert set(fixed["entities"]) == {"light.lamp_2"}
    assert any(x["kind"] == "removed" for x in rep["fixes"])


def test_groups_keep_state_and_members_inherit_settings() -> None:
    group_entry = {
        "state": "on",
        "brightness": 50,
        "color_mode": "color_temp",
        "color_temp_kelvin": 2700,
    }
    own = {"state": "on", "brightness": 200, "color_mode": "xy", "xy_color": [0.2, 0.3]}
    scene = {"entities": {"light.all": group_entry, "light.b": own}}
    states = [
        st("light.all", entity_id=["light.a", "light.zone"]),
        st("light.zone", entity_id=["light.b", "light.c", "light.all"]),
        st("light.a"),
        st("light.b"),
        st("light.c"),
    ]
    fixed, rep = f.fix_scene(scene, states)
    ents = fixed["entities"]
    assert ents["light.all"] == {"state": "on"}
    assert ents["light.zone"] == {"state": "on"}  # nested group stays visible, state only
    assert ents["light.a"] == group_entry and ents["light.c"] == group_entry
    assert ents["light.b"] == own
    assert rep["groups"] == {"light.all": ["light.a", "light.b", "light.c"]}


def test_missing_values_are_filled_and_reported() -> None:
    scene = {
        "entities": {
            "light.live": {
                "state": "on",
                "color_mode": "color_temp",
                "color_temp_kelvin": 2237,
                "xy_color": [0.5, 0.4],
                "friendly_name": "Live",
            },
            "light.dark": {"state": "on", "color_temp": 370},
            "light.badmode": {"color_mode": "xy", "hs_color": [30, 80], "brightness": 10},
            "light.nocolour": {"state": "on"},
            "light.plug": {"state": "on", "brightness": 5},
            "light.dim": {"state": "on"},
        }
    }
    states = [
        st("light.live", brightness=140),
        st("light.dark", state="off"),
        st("light.badmode"),
        st("light.nocolour", state="off"),
        st("light.plug", supported_color_modes=["onoff"]),
        st("light.dim", supported_color_modes=["brightness"], brightness=77),
    ]
    fixed, rep = f.fix_scene(scene, states)
    e = fixed["entities"]
    assert e["light.live"] == {
        "state": "on",
        "brightness": 140,
        "color_mode": "color_temp",
        "color_temp_kelvin": 2237,
    }
    assert e["light.dark"] == {
        "state": "on",
        "brightness": 255,
        "color_mode": "color_temp",
        "color_temp_kelvin": 2702,
    }
    # hs is not supported by this light (color_temp + xy): converted the way HA converts it
    assert e["light.badmode"]["color_mode"] == "xy"
    assert e["light.badmode"]["xy_color"] == pytest.approx([0.565, 0.391], abs=0.002)
    assert e["light.nocolour"] == {"state": "on", "brightness": 255}
    assert e["light.plug"] == {"state": "on"}
    assert e["light.dim"] == {"state": "on", "brightness": 77}
    kinds = {(x["entity"], x["kind"]) for x in rep["fixes"]}
    assert ("light.badmode", "state") in kinds and ("light.nocolour", "colour") in kinds
    assert rep["needs_confirmation"]


def test_live_colour_used_when_none_stored() -> None:
    scene = {"entities": {"light.a": {"state": "on", "brightness": 3}}}
    states = [st("light.a", color_mode="xy", xy_color=[0.31, 0.32])]
    fixed, rep = f.fix_scene(scene, states)
    assert fixed["entities"]["light.a"]["xy_color"] == [0.31, 0.32]
    assert not rep["needs_confirmation"]


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "s.json").write_text(json.dumps({"name": "S", "entities": {"light.a": "off"}}))
    (tmp_path / "st.json").write_text(json.dumps([st("light.a")]))
    args = ["--scene", str(tmp_path / "s.json"), "--states", str(tmp_path / "st.json")]
    assert f.main([*args, "--out", str(tmp_path / "o.json"), "--map", "light.x=light.a"]) == 0
    assert json.loads((tmp_path / "o.json").read_text())["entities"] == {
        "light.a": {"state": "off"}
    }
    assert json.loads(capsys.readouterr().out)["scene"] == "S"
    assert f.main([*args, "--out", str(tmp_path / "o.json"), "--map", "bad"]) == 1


def test_unsupported_mode_converted_like_ha() -> None:
    scene = {
        "entities": {"light.hs": {"state": "on", "brightness": 9, "xy_color": [0.5119, 0.4249]}}
    }
    fixed, rep = f.fix_scene(scene, [st("light.hs", supported_color_modes=["color_temp", "hs"])])
    e = fixed["entities"]["light.hs"]
    assert e["color_mode"] == "hs"
    assert e["hs_color"][0] == pytest.approx(38.6, abs=0.5)
    assert any("converted to hs" in x["detail"] for x in rep["fixes"])


def test_broken_group_members_are_reported() -> None:
    scene = {"entities": {"light.g": {"state": "on", "brightness": 50}}}
    states = [st("light.g", entity_id=["light.a", "light.gone"]), st("light.a")]
    fixed, rep = f.fix_scene(scene, states)
    assert rep["broken_groups"] == {"light.g": ["light.gone"]}
    assert set(fixed["entities"]) == {"light.g", "light.a"}


def test_most_specific_group_wins() -> None:
    outer = {"state": "on", "brightness": 50, "color_mode": "xy", "xy_color": [0.3, 0.3]}
    zone = {"state": "on", "brightness": 200, "color_mode": "xy", "xy_color": [0.5, 0.4]}
    scene = {"entities": {"light.all": outer, "light.zone": zone}}
    states = [
        st("light.all", entity_id=["light.a", "light.zone"]),
        st("light.zone", entity_id=["light.b"]),
        st("light.a"),
        st("light.b"),
    ]
    fixed, rep = f.fix_scene(scene, states)
    ents = fixed["entities"]
    assert ents["light.all"] == {"state": "on"} and ents["light.zone"] == {"state": "on"}
    assert ents["light.a"] == outer and ents["light.b"] == zone
