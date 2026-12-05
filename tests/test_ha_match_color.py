"""Tests for the home-assistant skill's match_color.py: maths, HA conversions, matching, build."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

SKILL = Path(__file__).resolve().parents[1] / "local-skills/home-assistant"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SKILL / f"scripts/{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


m = _load("match_color")

SRGB = {"red": [0.64, 0.33], "green": [0.30, 0.60], "blue": [0.15, 0.06]}
HUE_C = {"red": [0.6915, 0.3083], "green": [0.17, 0.7], "blue": [0.1532, 0.0475]}
D65 = [0.3127, 0.3290]


def src(v: Any, conf: str = "high") -> dict[str, Any]:
    return {"value": v, "confidence": conf, "source": "https://example.test/spec"}


def spec(gamut: dict[str, Any], lumens: float = 800, enc: str = "linear") -> dict[str, Any]:
    return {
        "gamut": src(gamut),
        "white_point": src(D65),
        "max_lumens": src(lumens),
        "dimming_gamma": src(1.0),
        "rgb_encoding": src(enc),
    }


def light(
    state: dict[str, Any],
    modes: list[str],
    sp: dict[str, Any] | None = None,
    kelvin: tuple[int, int] | None = (2000, 6500),
) -> dict[str, Any]:
    ha: dict[str, Any] = {"supported_color_modes": modes}
    if kelvin and "color_temp" in modes:
        ha["min_color_temp_kelvin"], ha["max_color_temp_kelvin"] = kelvin
    return {"scene_state": state, "ha": ha, "device": {}, "spec": sp or {}}


def request(**kw: Any) -> Any:
    return m.MatchRequest.model_validate(kw)


# --------------------------------------------------------------------------- maths


def test_ciede2000_reference_pairs() -> None:
    # Sharma, Wu & Dalal (2005) test data, pairs 1 and 17.
    assert m.ciede2000((50, 2.6772, -79.7751), (50, 0, -82.7485)) == pytest.approx(2.0425, abs=1e-4)
    assert m.ciede2000((50, 2.5, 0), (73, 25, -18)) == pytest.approx(27.1492, abs=1e-4)


def test_planck_locus_known_points() -> None:
    assert m.planck_xy(6500) == pytest.approx((0.3135, 0.3237), abs=5e-4)
    assert m.planck_xy(2700) == pytest.approx((0.4599, 0.4106), abs=2e-3)


def test_srgb_bulb_matches_srgb_definition() -> None:
    b = m.Bulb(m.Gamut.model_validate(SRGB), tuple(D65), "linear")
    xy, y = b.emit_drive((1.0, 0.0, 0.0))
    assert xy == pytest.approx((0.64, 0.33), abs=1e-6)
    assert y == pytest.approx(0.2126, abs=1e-3)
    assert b.emit_drive((1.0, 1.0, 1.0))[1] == pytest.approx(1.0)
    assert b.luminance_at((0.64, 0.33)) == pytest.approx(0.2126, abs=1e-3)


def test_gamut_clip_and_contains() -> None:
    b = m.Bulb(m.Gamut.model_validate(SRGB), tuple(D65), "linear")
    assert b.contains((0.3127, 0.329))
    xy, clipped = b.clip((0.70, 0.29))
    assert clipped and b.contains(xy)
    assert b.clip(tuple(D65)) == (tuple(D65), False)


def test_invalid_gamut_rejected() -> None:
    with pytest.raises(ValueError):
        m.Gamut.model_validate({"red": [0.1, 0.1], "green": [0.2, 0.2], "blue": [0.3, 0.3]})


# --------------------------------------------------------------- Home Assistant conversions


def test_ha_conversions_match_home_assistant() -> None:
    # Values from homeassistant/util/color.py behaviour.
    assert m.ha_rgb_to_xy(255, 0, 0) == (0.701, 0.299)
    assert m.ha_hs_to_rgb(0, 100) == (255, 0, 0)
    assert m.ha_rgb_to_hs(255, 0, 0) == (0.0, 100.0)


def test_ha_to_native_follows_helper_order() -> None:
    assert m.ha_to_native("xy", (0.3, 0.3), ["hs", "rgb"])[0] == "hs"
    assert m.ha_to_native("hs", (0, 100), ["rgb", "xy"])[0] == "rgb"
    assert m.ha_to_native("rgb", (255, 0, 0), ["xy"])[1] == (0.701, 0.299)
    mode, _, notes = m.ha_to_native("color_temp", 3000, ["xy"])
    assert mode == "xy" and notes
    with pytest.raises(m.Unmodelled):
        m.ha_to_native("rgb", (1, 2, 3), ["rgbww"])


def test_scene_command_respects_color_mode_and_legacy_order() -> None:
    assert m.scene_command({"color_mode": "xy", "xy_color": [0.3, 0.3], "hs_color": [1, 1]}) == (
        "xy",
        [0.3, 0.3],
    )
    assert m.scene_command({"xy_color": [0.3, 0.3], "hs_color": [1, 1]}) == ("hs", [1, 1])
    assert m.scene_command({"color_temp": 370}) == ("color_temp", 2702)
    with pytest.raises(ValueError):
        m.scene_command({"color_mode": "xy"})


# --------------------------------------------------------------------------- matching


def test_identical_bulbs_match_exactly() -> None:
    req = request(
        lights={
            "light.a": light(
                {"state": "on", "color_mode": "xy", "xy_color": [0.4, 0.3]}, ["xy"], spec(HUE_C)
            ),
            "light.b": light(
                {"state": "on", "color_mode": "xy", "xy_color": [0.2, 0.2]}, ["xy"], spec(HUE_C)
            ),
        },
        color_source="light.a",
        color_targets=["light.b"],
    )
    r = m.run(req)
    b = r.lights["light.b"]
    assert b.command == {"color_mode": "xy", "xy_color": [0.4, 0.3]}
    assert b.delta_e == pytest.approx(0.0, abs=0.05)
    assert not b.flagged
    assert r.variants["matched"].entities["light.b"]["xy_color"] == [0.4, 0.3]


def test_xy_source_to_rgb_target_predicts_close_match() -> None:
    req = request(
        lights={
            "light.hue": light(
                {"state": "on", "color_mode": "xy", "xy_color": [0.45, 0.25]}, ["xy"], spec(HUE_C)
            ),
            "light.rgb": light(
                {"state": "on", "color_mode": "hs", "hs_color": [10, 10], "xy_color": [0.3, 0.3]},
                ["rgb"],
                spec(SRGB, enc="srgb"),
            ),
        },
        color_source="light.hue",
        color_targets=["light.rgb"],
    )
    r = m.run(req)
    t = r.lights["light.rgb"]
    assert t.command and t.command["color_mode"] == "rgb" and len(t.command["rgb_color"]) == 3
    assert t.delta_e is not None and t.delta_e < 1.0
    entry = r.variants["matched"].entities["light.rgb"]
    assert "hs_color" not in entry and "xy_color" not in entry  # stale colours removed


def test_out_of_gamut_is_clipped_and_flagged() -> None:
    req = request(
        lights={
            "light.wide": light(
                {"state": "on", "color_mode": "xy", "xy_color": [0.69, 0.30]}, ["xy"], spec(HUE_C)
            ),
            "light.narrow": light({"state": "on"}, ["hs"], spec(SRGB)),
        },
        color_source="light.wide",
        color_targets=["light.narrow"],
    )
    t = m.run(req).lights["light.narrow"]
    assert t.gamut_clipped and t.flagged
    assert t.delta_e is not None and t.delta_e >= m.DE_FLAG
    assert t.command and t.command["color_mode"] == "hs"


def test_white_stays_color_temp_when_in_range() -> None:
    req = request(
        lights={
            "light.s": light(
                {"state": "on", "color_mode": "color_temp", "color_temp_kelvin": 2700},
                ["color_temp", "xy"],
            ),
            "light.t": light({"state": "on"}, ["color_temp", "hs"]),
        },
        color_source="light.s",
        color_targets=["light.t"],
    )
    t = m.run(req).lights["light.t"]
    assert t.command == {"color_mode": "color_temp", "color_temp_kelvin": 2700}
    assert t.confidence == "medium"


def test_white_outside_target_range_falls_back_to_colour() -> None:
    req = request(
        lights={
            "light.s": light(
                {"state": "on", "color_mode": "color_temp", "color_temp_kelvin": 1800},
                ["color_temp"],
                kelvin=(1500, 6500),
            ),
            "light.t": light(
                {"state": "on"}, ["color_temp", "xy"], spec(HUE_C), kelvin=(2200, 6500)
            ),
        },
        color_source="light.s",
        color_targets=["light.t"],
    )
    t = m.run(req).lights["light.t"]
    assert t.command and t.command["color_mode"] == "xy"
    assert any("outside" in n for n in t.notes)


# --------------------------------------------------------------------------- brightness


def _white(b: int | None, lumens: float, gamut: dict[str, Any] = SRGB) -> dict[str, Any]:
    st: dict[str, Any] = {"state": "on", "color_mode": "color_temp", "color_temp_kelvin": 3000}
    if b is not None:
        st["brightness"] = b
    return light(st, ["color_temp", "xy"], spec(gamut, lumens))


def test_brightness_matches_lumens_across_wattages() -> None:
    req = request(
        lights={"light.small": _white(255, 800), "light.big": _white(200, 1600)},
        brightness_reference="light.small",
    )
    r = m.run(req)
    assert not r.decision_needed
    v = r.variants["matched"]
    assert v.target_lumens == pytest.approx(800)
    assert v.brightness["light.big"] == 128
    assert v.entities["light.big"]["brightness"] == 128
    assert v.entities["light.small"]["brightness"] == 255


def test_unreachable_brightness_offers_cap_and_lower_all() -> None:
    req = request(
        lights={"light.small": _white(255, 800), "light.big": _white(255, 1600)},
        brightness_reference="light.big",
    )
    r = m.run(req)
    assert r.decision_needed and set(r.variants) == {"cap", "lower_all"}
    assert r.variants["cap"].brightness == {"light.small": 255, "light.big": 255}
    assert r.variants["lower_all"].brightness == {"light.small": 255, "light.big": 128}
    assert r.lights["light.small"].flagged and not r.lights["light.small"].brightness_reachable


def test_off_lights_and_passthrough_untouched() -> None:
    req = request(
        lights={
            "light.a": _white(255, 800),
            "light.off": light({"state": "off"}, ["color_temp"], {}),
        },
        passthrough={"switch.fan": "on"},
        brightness_reference="light.a",
    )
    ents = m.run(req).variants["matched"].entities
    assert ents["light.off"] == {"state": "off"}
    assert ents["switch.fan"] == "on"


def test_coloured_light_brightness_is_low_confidence() -> None:
    req = request(
        lights={
            "light.white": _white(255, 800),
            "light.red": light(
                {"state": "on", "color_mode": "rgb", "rgb_color": [255, 0, 0]},
                ["rgb"],
                spec(SRGB, 800),
            ),
        },
        brightness_reference="light.red",
    )
    r = m.run(req)
    # Red at full is ~21% of white output, so the white light dims to match it.
    assert r.variants["matched"].brightness["light.white"] == pytest.approx(54, abs=1)
    assert r.lights["light.red"].confidence == "low"


# --------------------------------------------------------------------------- validation


def test_missing_specs_are_listed() -> None:
    req = request(
        lights={
            "light.a": light(
                {"state": "on", "color_mode": "xy", "xy_color": [0.4, 0.3]}, ["xy"], {}
            ),
            "light.b": light({"state": "on"}, ["xy"], {}),
        },
        color_source="light.a",
        color_targets=["light.b"],
        brightness_reference="light.a",
    )
    with pytest.raises(m.Incomplete) as e:
        m.run(req)
    text = "\n".join(e.value.missing)
    assert "light.a: spec.gamut" in text and "light.b: spec.max_lumens" in text
    assert text.count("light.a: spec.gamut") == 1  # one line per field, first reason wins


def test_target_off_is_reported() -> None:
    req = request(
        lights={
            "light.a": light(
                {"state": "on", "color_mode": "xy", "xy_color": [0.4, 0.3]}, ["xy"], spec(HUE_C)
            ),
            "light.b": light({"state": "off"}, ["xy"], spec(HUE_C)),
        },
        color_source="light.a",
        color_targets=["light.b"],
    )
    with pytest.raises(m.Incomplete, match="is off"):
        m.run(req)


def test_roles_must_name_scene_lights() -> None:
    with pytest.raises(ValueError):
        request(lights={}, color_source="light.x", color_targets=["light.y"])


# --------------------------------------------------------------------------- build + cli


def test_build_reads_device_store(tmp_path: Path) -> None:
    devices = tmp_path / "devices"
    devices.mkdir()
    dev = {
        "manufacturer": "Signify Netherlands B.V.",
        "model": "Hue color lamp",
        "model_id": "LCA001",
    }
    (devices / "signify-netherlands-b-v__lca001.yaml").write_text(
        yaml.safe_dump({**dev, "light": spec(HUE_C)})
    )
    inventory = [
        {
            "entity_id": "light.hue",
            "integration": "hue",
            "device": dev,
            "attributes": {
                "supported_color_modes": ["color_temp", "xy"],
                "min_color_temp_kelvin": 2000,
                "max_color_temp_kelvin": 6535,
            },
        },
        {
            "entity_id": "light.wiz",
            "integration": "wiz",
            "device": {"manufacturer": "WiZ", "model": "A19"},
            "attributes": {"supported_color_modes": ["rgbww"]},
        },
    ]
    scene = {
        "name": "Evening",
        "contract": 1,
        "entities": {
            "light.hue": {
                "state": "on",
                "color_mode": "xy",
                "xy_color": [0.5, 0.4],
                "brightness": 180,
            },
            "light.wiz": {"state": "on"},
            "switch.tv": "off",
        },
    }
    req, missing = m.build(inventory, scene, devices, "light.hue", ["light.wiz"], None)
    assert req.passthrough == {"switch.tv": "off"}
    assert req.lights["light.hue"].spec.gamut is not None
    assert req.lights["light.hue"].ha.integration == "hue"
    assert any("light.wiz: spec.gamut" in x and "wiz__a19.yaml" in x for x in missing)


def test_build_refuses_scene_not_through_scene_fix(tmp_path: Path) -> None:
    inv = [{"entity_id": "light.a", "attributes": {"supported_color_modes": ["onoff"]}}]
    with pytest.raises(m.Incomplete) as e:
        m.build(inv, {"entities": {"light.a": "on"}}, tmp_path, None, [], "light.a")
    assert "scene_fix.py" in e.value.missing[0]


def test_build_groups_pass_through_and_expand_as_targets(tmp_path: Path) -> None:
    modes = {"supported_color_modes": ["xy"]}
    inv = [
        {"entity_id": "light.a", "attributes": modes},
        {"entity_id": "light.b", "attributes": modes},
        {"entity_id": "light.c", "attributes": modes},
        {"entity_id": "light.zone", "attributes": {**modes, "entity_id": ["light.b", "light.c"]}},
        {"entity_id": "light.all", "attributes": {**modes, "entity_id": ["light.a", "light.zone"]}},
    ]
    on = {"state": "on", "brightness": 255, "color_mode": "xy", "xy_color": [0.4, 0.4]}
    scene = {
        "contract": 1,
        "entities": {
            "light.a": on,
            "light.b": on,
            "light.c": on,
            "light.zone": {"state": "on"},
        },
    }
    req, _ = m.build(inv, scene, tmp_path, "light.a", ["light.zone"], None)
    assert req.passthrough == {"light.zone": {"state": "on"}}
    assert req.color_targets == ["light.b", "light.c"]
    req, _ = m.build(inv, scene, tmp_path, "light.b", ["light.zone"], None)
    assert req.color_targets == ["light.c"]  # the source is never its own target
    with pytest.raises(ValueError, match="is a group"):
        m.build(inv, scene, tmp_path, "light.all", ["light.b"], None)


def test_cli_run_writes_result_and_yaml(tmp_path: Path) -> None:
    req = {
        "scene_name": "Evening",
        "lights": {
            "light.a": light(
                {"state": "on", "color_mode": "xy", "xy_color": [0.4, 0.3], "brightness": 255},
                ["xy"],
                spec(HUE_C),
            ),
            "light.b": light({"state": "on"}, ["xy"], spec(HUE_C, 1600)),
        },
        "color_source": "light.a",
        "color_targets": ["light.b"],
        "brightness_reference": "light.a",
    }
    (tmp_path / "req.json").write_text(json.dumps(req))
    rc = m.main(
        [
            "run",
            str(tmp_path / "req.json"),
            "--out",
            str(tmp_path / "res.json"),
            "--yaml-out",
            str(tmp_path / "rec"),
        ]
    )
    assert rc == 0
    res = json.loads((tmp_path / "res.json").read_text())
    assert res["variants"]["matched"]["brightness"]["light.b"] == 128
    text = (tmp_path / "rec/matched.yaml").read_text()
    lm_b = res["variants"]["matched"]["lumens"]["light.b"]
    assert "ΔE" in text and "light.b:" in text and f"{lm_b} lm" in text


def test_cli_incomplete_exits_3(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    req = {
        "lights": {"light.a": light({"state": "on"}, ["color_temp"], {})},
        "brightness_reference": "light.a",
    }
    (tmp_path / "req.json").write_text(json.dumps(req))
    assert m.main(["run", str(tmp_path / "req.json"), "--out", str(tmp_path / "o.json")]) == 3
    assert "max_lumens" in capsys.readouterr().out


def test_committed_schema_is_current(tmp_path: Path) -> None:
    out = tmp_path / "schema.json"
    assert m.main(["schema", "--out", str(out)]) == 0
    committed = SKILL / "references/match-schema.json"
    assert out.read_text() == committed.read_text(), "regenerate: match_color.py schema --out ..."


def _bri_req(**extra: Any) -> Any:
    lo = {**spec(HUE_C, 400), "dimming_gamma": src(1.0, "low")}
    hi = {**spec(HUE_C, 800), "dimming_gamma": src(1.0, "low")}
    white = {
        "state": "on",
        "brightness": 255,
        "color_mode": "color_temp",
        "color_temp_kelvin": 2700,
    }
    modes = ["color_temp", "xy"]
    return m.MatchRequest.model_validate(
        {
            "lights": {
                "light.ref": light(white, modes, lo),
                "light.big": light(dict(white), modes, hi),
                "light.spot": light(
                    dict(white), modes, {**spec(HUE_C, 200), "dimming_gamma": src(1.0, "low")}
                ),
            },
            "brightness_reference": "light.ref",
            **extra,
        }
    )


def test_dimming_curve_confidence_only_counts_when_dimmed() -> None:
    res = m.run(_bri_req(brightness_exclude=["light.spot"]))
    assert res.variants["matched"].brightness == {"light.ref": 255, "light.big": 128}
    assert res.lights["light.ref"].confidence == "high"  # at 100%: gamma irrelevant
    assert res.lights["light.big"].confidence == "low"  # dimmed: gamma default counts


def test_brightness_exclude_keeps_scene_brightness() -> None:
    res = m.run(_bri_req(brightness_exclude=["light.spot"]))
    assert not res.decision_needed
    assert "light.spot" not in res.variants["matched"].brightness
    assert res.variants["matched"].entities["light.spot"]["brightness"] == 255
    assert any("left out" in n for n in res.lights["light.spot"].notes)
    assert m.run(_bri_req()).decision_needed  # without exclusion the spot can't keep up
    with pytest.raises(ValueError, match="also excluded"):
        _bri_req(brightness_exclude=["light.ref"])


def test_lower_all_record_does_not_flag_lights_that_reach_its_target() -> None:
    res = m.run(_bri_req())
    assert res.decision_needed
    cap, low = m.render_yaml(res, "cap"), m.render_yaml(res, "lower_all")
    assert "FLAGGED" in cap
    assert "FLAGGED" not in low
