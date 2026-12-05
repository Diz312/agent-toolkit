#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["websockets>=14.0"]
# ///
"""Home Assistant client for the home-assistant skill. Reads anything; writes only with --yes.

Reads HA_URL (e.g. http://homeassistant.local:8123) and HA_TOKEN (a long-lived access token of
an admin user) from the environment. Prints JSON on stdout. Exit codes: 1 error, 2 write refused.

Read:
  ha.py check                                  connectivity, version, admin, editable scenes
  ha.py get <api path>                         any REST GET, e.g. config, states/light.desk,
                                               history/period/2026-12-01T00:00:00Z?filter_entity_id=x
  ha.py states [--domain D]
  ha.py ws <type> [--data JSON]                any WebSocket command,
                                               e.g. config/device_registry/list
  ha.py template <file|->                      render a Jinja template on the server
  ha.py inventory [--domain D] [--entity E ...] states joined with entity/device/area registries
  ha.py scenes                                 scenes with their config id (editable if it has one)
  ha.py scene-get <config id>                  a scene's stored config (name, entities)
Write (show the user what changes and get a yes first):
  ha.py scene-create --name N --entities FILE [--icon I] --yes   new scene; never overwrites
  ha.py scene-apply --entities FILE [--transition S] --yes       live preview, saves nothing
  ha.py call <domain.action> [--data JSON] --yes                 any action (service call)
Fallback (no API):
  ha.py fallback-template inventory [--domain D]   template to paste into Developer Tools > Template
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SETUP_HINT = (
    "Set HA_URL and HA_TOKEN in ~/.secrets/agent.env (token: Home Assistant > your profile > "
    "Security > Long-lived access tokens, created by an admin user), then open a new shell."
)


class HAError(Exception):
    """A failed Home Assistant call, with a message fit to show the user."""


@dataclass
class Client:
    url: str
    token: str
    timeout: float = 15.0

    @classmethod
    def from_env(cls) -> Client:
        url = os.environ.get("HA_URL", "").strip().rstrip("/")
        token = os.environ.get("HA_TOKEN", "").strip()
        missing = [n for n, v in (("HA_URL", url), ("HA_TOKEN", token)) if not v]
        if missing:
            raise HAError(f"{' and '.join(missing)} not set. {SETUP_HINT}")
        return cls(url, token)

    def rest(self, method: str, path: str, body: Any = None) -> Any:
        """Call /api/<path>. Returns parsed JSON, or text when the response is not JSON."""
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            f"{self.url}/api/{path.lstrip('/')}",
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            hint = " (token invalid, or its user is not an admin)" if e.code == 401 else ""
            raise HAError(f"{method} /api/{path}: HTTP {e.code}{hint} {detail}".strip()) from e
        except urllib.error.URLError as e:
            raise HAError(f"cannot reach {self.url}: {e.reason}") from e
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw

    def ws(self, commands: list[dict[str, Any]]) -> list[Any]:
        """Run WebSocket commands in one authenticated session; return each command's result."""
        from websockets.sync.client import connect

        ws_url = "ws" + self.url[len("http") :] if self.url.startswith("http") else self.url
        results: list[Any] = []
        try:
            with connect(
                f"{ws_url}/api/websocket", max_size=None, open_timeout=self.timeout
            ) as conn:
                json.loads(conn.recv(timeout=self.timeout))  # auth_required
                conn.send(json.dumps({"type": "auth", "access_token": self.token}))
                auth = json.loads(conn.recv(timeout=self.timeout))
                if auth.get("type") != "auth_ok":
                    raise HAError(f"WebSocket auth failed: {auth.get('message', auth)}")
                for i, cmd in enumerate(commands, start=1):
                    conn.send(json.dumps({**cmd, "id": i}))
                    while True:
                        msg = json.loads(conn.recv(timeout=self.timeout * 4))
                        if msg.get("id") == i and msg.get("type") == "result":
                            break
                    if not msg.get("success"):
                        err = msg.get("error", {})
                        raise HAError(f"WebSocket {cmd.get('type')}: {err.get('message', err)}")
                    results.append(msg.get("result"))
        except HAError:
            raise
        except Exception as e:  # network, handshake, timeout
            raise HAError(f"WebSocket to {ws_url}/api/websocket failed: {e}") from e
        return results


def check(client: Client) -> dict[str, Any]:
    out: dict[str, Any] = {"url": client.url}
    out["api"] = client.rest("GET", "")
    cfg = client.rest("GET", "config")
    out["version"] = cfg.get("version")
    out["location_name"] = cfg.get("location_name")
    try:
        client.rest("POST", "template", {"template": "{{ 1 }}"})
        out["admin"] = True
    except HAError as e:
        if "401" not in str(e):
            raise
        out["admin"] = False
    scs = scenes(client)
    out["scenes"] = len(scs)
    out["editable_scenes"] = sum(1 for s in scs if s["editable"])
    notes = []
    if not out["admin"]:
        notes.append("Token user is not an admin: templates and scene config are unavailable.")
    if scs and not out["editable_scenes"]:
        notes.append(
            "No scene has a config id: scenes may not come from scenes.yaml. New scenes need "
            "'scene: !include scenes.yaml' in configuration.yaml."
        )
    out["notes"] = notes
    return out


def states(client: Client, domain: str | None = None) -> list[dict[str, Any]]:
    all_states: list[dict[str, Any]] = client.rest("GET", "states")
    if domain:
        all_states = [s for s in all_states if s["entity_id"].startswith(f"{domain}.")]
    return sorted(all_states, key=lambda s: str(s["entity_id"]))


def inventory(
    client: Client, domain: str | None = None, entities: list[str] | None = None
) -> list[dict[str, Any]]:
    """Every entity's state joined with its registry entry, device and area."""
    sts = states(client, domain)
    if entities:
        wanted = set(entities)
        sts = [s for s in sts if s["entity_id"] in wanted]
    ent_reg, dev_reg, area_reg = client.ws(
        [
            {"type": "config/entity_registry/list"},
            {"type": "config/device_registry/list"},
            {"type": "config/area_registry/list"},
        ]
    )
    ents = {e["entity_id"]: e for e in ent_reg}
    devs = {d["id"]: d for d in dev_reg}
    areas = {a["area_id"]: a.get("name") for a in area_reg}
    rows = []
    for s in sts:
        e = ents.get(s["entity_id"], {})
        d = devs.get(e.get("device_id") or "", {})
        area_id = e.get("area_id") or d.get("area_id")
        rows.append(
            {
                "entity_id": s["entity_id"],
                "name": s.get("attributes", {}).get("friendly_name"),
                "state": s.get("state"),
                "area": areas.get(area_id) if area_id else None,
                "integration": e.get("platform"),
                "device": (
                    {
                        k: d.get(k)
                        for k in (
                            "id",
                            "name",
                            "manufacturer",
                            "model",
                            "model_id",
                            "sw_version",
                            "hw_version",
                        )
                    }
                    if d
                    else None
                ),
                "attributes": s.get("attributes", {}),
            }
        )
    return rows


def scenes(client: Client) -> list[dict[str, Any]]:
    out = []
    for s in states(client, "scene"):
        a = s.get("attributes", {})
        out.append(
            {
                "entity_id": s["entity_id"],
                "name": a.get("friendly_name"),
                "config_id": a.get("id"),
                "editable": a.get("id") is not None,
                "entities": a.get("entity_id", []),
            }
        )
    return out


def scene_get(client: Client, config_id: str) -> Any:
    return client.rest("GET", f"config/scene/config/{config_id}")


def scene_create(
    client: Client,
    name: str,
    entities: dict[str, Any],
    icon: str | None = None,
    wait: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Create a new scene in scenes.yaml. Refuses a name that already exists."""
    if not isinstance(entities, dict) or not entities:
        raise HAError("entities must be a non-empty object of entity_id -> state")
    taken = {(s["name"] or "").casefold() for s in scenes(client)}
    if name.casefold() in taken:
        raise HAError(f"a scene named {name!r} already exists; choose a new name")
    config_id = str(int(time.time() * 1000))
    body: dict[str, Any] = {"name": name, "entities": entities}
    if icon:
        body["icon"] = icon
    client.rest("POST", f"config/scene/config/{config_id}", body)
    for _ in range(15):
        wait(1.0)
        for s in scenes(client):
            if s["config_id"] == config_id:
                return {"config_id": config_id, "entity_id": s["entity_id"], "name": name}
    return {
        "config_id": config_id,
        "entity_id": None,
        "name": name,
        "warning": "Saved to scenes.yaml but no scene entity appeared within 15 s. Check that "
        "configuration.yaml has 'scene: !include scenes.yaml' and the Home Assistant log.",
    }


def scene_apply(client: Client, entities: dict[str, Any], transition: float | None = None) -> Any:
    data: dict[str, Any] = {"entities": entities}
    if transition is not None:
        data["transition"] = transition
    return client.rest("POST", "services/scene/apply", data)


def call(client: Client, action: str, data: dict[str, Any]) -> Any:
    domain, _, service = action.partition(".")
    if not domain or not service:
        raise HAError(f"action must look like domain.action, got {action!r}")
    return client.rest("POST", f"services/{domain}/{service}", data)


def fallback_inventory_template(domain: str = "light") -> str:
    """Jinja for Developer Tools > Template that prints the same rows as `inventory`."""
    return (
        "{%- set ns = namespace(rows=[]) -%}\n"
        f"{{%- for s in states.{domain} -%}}\n"
        "{%- set did = device_id(s.entity_id) -%}\n"
        "{%- set ids = (device_attr(did, 'identifiers') | list) if did else [] -%}\n"
        "{%- set ns.rows = ns.rows + [{\n"
        "  'entity_id': s.entity_id, 'name': s.name, 'state': s.state,\n"
        "  'area': area_name(s.entity_id),\n"
        "  'integration': (ids | first | first) if ids else none,\n"
        "  'device': {'id': did, 'name': device_attr(did, 'name'),\n"
        "    'manufacturer': device_attr(did, 'manufacturer'),\n"
        "    'model': device_attr(did, 'model'), 'model_id': device_attr(did, 'model_id'),\n"
        "    'sw_version': device_attr(did, 'sw_version'),\n"
        "    'hw_version': device_attr(did, 'hw_version')} if did else none,\n"
        "  'attributes': dict(s.attributes)\n"
        "}] -%}\n"
        "{%- endfor -%}\n"
        "{{ ns.rows | tojson }}\n"
    )


def _load_json(arg: str) -> Any:
    text = sys.stdin.read() if arg == "-" else Path(arg).read_text()
    return json.loads(text)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sp = sub.add_parser("get")
    sp.add_argument("path")
    sp = sub.add_parser("states")
    sp.add_argument("--domain")
    sp = sub.add_parser("ws")
    sp.add_argument("type")
    sp.add_argument("--data", default="{}")
    sp = sub.add_parser("template")
    sp.add_argument("file")
    sp = sub.add_parser("inventory")
    sp.add_argument("--domain")
    sp.add_argument("--entity", nargs="*")
    sub.add_parser("scenes")
    sp = sub.add_parser("scene-get")
    sp.add_argument("config_id")
    sp = sub.add_parser("scene-create")
    sp.add_argument("--name", required=True)
    sp.add_argument("--entities", required=True, help="JSON file (or -) of entity_id -> state")
    sp.add_argument("--icon")
    sp.add_argument("--yes", action="store_true")
    sp = sub.add_parser("scene-apply")
    sp.add_argument("--entities", required=True)
    sp.add_argument("--transition", type=float)
    sp.add_argument("--yes", action="store_true")
    sp = sub.add_parser("call")
    sp.add_argument("action")
    sp.add_argument("--data", default="{}")
    sp.add_argument("--yes", action="store_true")
    sp = sub.add_parser("fallback-template")
    sp.add_argument("what", choices=["inventory"])
    sp.add_argument("--domain", default="light")
    a = p.parse_args(argv)

    if a.cmd == "fallback-template":
        print(fallback_inventory_template(a.domain), end="")
        return 0
    if getattr(a, "yes", None) is False:
        print(
            f"write refused: '{a.cmd}' changes Home Assistant. Show the user what will change, "
            "get their yes, then rerun with --yes.",
            file=sys.stderr,
        )
        return 2
    try:
        c = Client.from_env()
        result: Any
        if a.cmd == "check":
            result = check(c)
        elif a.cmd == "get":
            result = c.rest("GET", a.path)
        elif a.cmd == "states":
            result = states(c, a.domain)
        elif a.cmd == "ws":
            result = c.ws([{"type": a.type, **json.loads(a.data)}])[0]
        elif a.cmd == "template":
            text = sys.stdin.read() if a.file == "-" else Path(a.file).read_text()
            result = c.rest("POST", "template", {"template": text})
        elif a.cmd == "inventory":
            result = inventory(c, a.domain, a.entity)
        elif a.cmd == "scenes":
            result = scenes(c)
        elif a.cmd == "scene-get":
            result = scene_get(c, a.config_id)
        elif a.cmd == "scene-create":
            result = scene_create(c, a.name, _load_json(a.entities), a.icon)
        elif a.cmd == "scene-apply":
            result = scene_apply(c, _load_json(a.entities), a.transition)
        else:  # call
            result = call(c, a.action, json.loads(a.data))
    except HAError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
