"""Tests for the home-assistant skill's ha.py client, with a fake Home Assistant."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "local-skills/home-assistant/scripts/ha.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ha_client", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ha_client"] = mod
    spec.loader.exec_module(mod)
    return mod


ha = _load()


class FakeHA(ha.Client):  # type: ignore[misc, name-defined]
    def __init__(self) -> None:
        super().__init__("http://ha.test:8123", "tok")
        self.calls: list[tuple[str, str, Any]] = []
        self.states: list[dict[str, Any]] = [
            {
                "entity_id": "light.desk",
                "state": "on",
                "attributes": {"friendly_name": "Desk", "supported_color_modes": ["xy"]},
            },
            {"entity_id": "light.loose", "state": "off", "attributes": {}},
            {
                "entity_id": "scene.evening",
                "state": "unknown",
                "attributes": {
                    "friendly_name": "Evening",
                    "id": "111",
                    "entity_id": ["light.desk"],
                },
            },
            {"entity_id": "switch.fan", "state": "on", "attributes": {}},
        ]
        self.admin = True

    def rest(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        if path == "states":
            return self.states
        if path == "template":
            if not self.admin:
                raise ha.HAError("POST /api/template: HTTP 401")
            return "1"
        if path == "":
            return {"message": "API running."}
        if path == "config":
            return {"version": "2026.12.0", "location_name": "Home"}
        if method == "POST" and path.startswith("config/scene/config/"):
            cid = path.rsplit("/", 1)[1]
            self.states.append(
                {
                    "entity_id": "scene.new",
                    "state": "unknown",
                    "attributes": {"friendly_name": body["name"], "id": cid, "entity_id": []},
                }
            )
            return {"result": "ok"}
        return {"result": "ok"}

    def ws(self, commands: list[dict[str, Any]]) -> list[Any]:
        return [
            [{"entity_id": "light.desk", "device_id": "d1", "platform": "hue", "area_id": None}],
            [
                {
                    "id": "d1",
                    "manufacturer": "Signify",
                    "model": "Hue go",
                    "model_id": "LLC020",
                    "area_id": "a1",
                }
            ],
            [{"area_id": "a1", "name": "Office"}],
        ]


def test_inventory_joins_registries() -> None:
    rows = {r["entity_id"]: r for r in ha.inventory(FakeHA(), "light")}
    assert set(rows) == {"light.desk", "light.loose"}
    desk = rows["light.desk"]
    assert desk["integration"] == "hue"
    assert desk["area"] == "Office"  # inherited from the device
    assert desk["device"]["model_id"] == "LLC020"
    assert rows["light.loose"]["device"] is None


def test_scenes_marks_editable() -> None:
    s = ha.scenes(FakeHA())
    assert s == [
        {
            "entity_id": "scene.evening",
            "name": "Evening",
            "config_id": "111",
            "editable": True,
            "entities": ["light.desk"],
        }
    ]


def test_scene_create_refuses_existing_name() -> None:
    with pytest.raises(ha.HAError, match="already exists"):
        ha.scene_create(FakeHA(), "evening", {"light.desk": "on"}, wait=lambda _: None)


def test_scene_create_posts_and_finds_entity() -> None:
    fake = FakeHA()
    out = ha.scene_create(
        fake, "Evening matched", {"light.desk": {"state": "on"}}, wait=lambda _: None
    )
    assert out["entity_id"] == "scene.new"
    post = [c for c in fake.calls if c[0] == "POST"][0]
    assert post[1] == f"config/scene/config/{out['config_id']}"
    assert post[2] == {"name": "Evening matched", "entities": {"light.desk": {"state": "on"}}}


def test_check_reports_non_admin() -> None:
    fake = FakeHA()
    fake.admin = False
    out = ha.check(fake)
    assert out["admin"] is False and out["version"] == "2026.12.0"
    assert out["editable_scenes"] == 1


def test_call_validates_action_name() -> None:
    with pytest.raises(ha.HAError):
        ha.call(FakeHA(), "turn_on", {})


def test_writes_refused_without_yes(capsys: pytest.CaptureFixture[str]) -> None:
    assert ha.main(["scene-apply", "--entities", "x.json"]) == 2
    assert "write refused" in capsys.readouterr().err


def test_missing_env_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HA_URL", raising=False)
    monkeypatch.delenv("HA_TOKEN", raising=False)
    with pytest.raises(ha.HAError, match="HA_URL and HA_TOKEN"):
        ha.Client.from_env()


def test_fallback_template_mentions_device_fields() -> None:
    t = ha.fallback_inventory_template("light")
    assert "states.light" in t and "device_attr(did, 'model_id')" in t and "tojson" in t
