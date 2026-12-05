# Home Assistant API reference for this skill

Facts below were checked against home-assistant/core 2026.12.0. Command form:
`uv run --script "$S/ha.py" <command>`, with `S="<skill folder>/scripts"`.

## Setup

The client reads two environment variables, which live in `~/.secrets/agent.env` like every
other secret of the user's toolkit (names are listed in the agent-toolkit `.env.example`):

- `HA_URL`: base URL as seen from this machine, e.g. `http://homeassistant.local:8123`.
- `HA_TOKEN`: a long-lived access token. The user creates it in HA: profile (bottom left) >
  **Security** tab > **Long-lived access tokens** > **Create token**. It must belong to an
  **admin** user: templates and scene config are admin-only.

Tell the user to add both lines to `~/.secrets/agent.env` themselves (or re-run the toolkit
`bootstrap.sh`, which asks for missing keys), then open a new shell / restart the app. Never
ask them to paste the token into the chat.

## Reading

| Need | Command |
|---|---|
| Health, version, admin, editable scenes | `uv run --script "$S/ha.py" check` |
| All states (optionally one domain) | `uv run --script "$S/ha.py" states --domain light` |
| Entities joined with registry, device (manufacturer, model, model_id), area, integration | `uv run --script "$S/ha.py" inventory --domain light` (or `--entity light.a light.b`) |
| Scenes, with config id and member entities | `uv run --script "$S/ha.py" scenes` |
| A scene's stored config (what the editor saved) | `uv run --script "$S/ha.py" scene-get <config_id>` |
| Any REST GET | `uv run --script "$S/ha.py" get config`, `uv run --script "$S/ha.py" get states/light.desk`, `uv run --script "$S/ha.py" get "history/period/2026-12-01T00:00:00Z?filter_entity_id=light.desk"` |
| Any WebSocket command | `uv run --script "$S/ha.py" ws config/device_registry/list`, `uv run --script "$S/ha.py" ws config/entity_registry/list`, `uv run --script "$S/ha.py" ws config/area_registry/list`, `uv run --script "$S/ha.py" ws config_entries/get` |
| Render a Jinja template on the server | `echo "{{ states('sun.sun') }}" \| uv run --script "$S/ha.py" template -` |

`inventory` returns a JSON list, one object per entity:

```json
{"entity_id": "light.couch", "name": "Couch", "state": "on", "area": "Living Room",
 "integration": "matter",
 "device": {"id": "...", "name": "...", "manufacturer": "Leedarson", "model": "Smart RGBTW Bulb",
            "model_id": "1013", "sw_version": "3.00.00", "hw_version": "1.0.0"},
 "attributes": {"supported_color_modes": ["color_temp", "hs"], "min_color_temp_kelvin": 1801,
                "max_color_temp_kelvin": 6535, "brightness": 255, "...": "..."}}
```

`device` is null for entities without a device (e.g. HA group helpers). A light whose
`attributes.entity_id` is a list is a group (HA group helper, Hue room or zone).

Useful facts:

- Device entries carry `manufacturer`, `model`, `model_id`, `sw_version`, `hw_version` but not
  the integration; the entity registry's `platform` is the integration domain (`inventory`
  joins this for you). Use `config_entry_id`, not the deprecated `config_entries` list.
- Light state attributes: `supported_color_modes`, `color_mode` (null when off),
  `brightness` (0-255), `min_color_temp_kelvin`/`max_color_temp_kelvin` (only if
  `color_temp` is supported), `color_temp_kelvin` (only in color_temp mode), and
  `hs_color`/`rgb_color`/`xy_color`, all derived from the light's native value.

## Writing (only after the user's yes, with `--yes`)

| Action | Command |
|---|---|
| Create a new scene (refuses an existing name) | `uv run --script "$S/ha.py" scene-create --name "Evening - matched" --entities entities.json --yes` |
| Preview a scene live without saving | `uv run --script "$S/ha.py" scene-apply --entities entities.json --yes` |
| Any action | `uv run --script "$S/ha.py" call light.turn_on --data '{"entity_id":"light.desk","brightness":128}' --yes` |

How scene creation works (so you can explain it and spot problems):

- It uses `POST /api/config/scene/config/<id>`, the endpoint HA's own scene editor uses. It is
  **not in the official API docs** and could change; the client checks every response and the
  scene entity afterwards.
- It writes to `scenes.yaml`, which only loads if `configuration.yaml` contains
  `scene: !include scenes.yaml` (HA's default). If `scene-create` warns that no entity
  appeared, that include is the first suspect.
- HA reloads scenes after the write. The reload also removes scenes made at runtime with
  `scene.create`; mention this if the user relies on those.
- Each light entry in a scene must carry `color_mode` together with that mode's attribute
  (e.g. `color_mode: xy` + `xy_color`). With `color_mode` but no matching attribute HA skips
  the light; without `color_mode` HA takes the first of hs, color_temp, rgb, rgbw, rgbww, xy.
- `scene.apply` (the preview) sets the lights and saves nothing.

## Scene contract

Every capability that changes a scene's lights works on a scene that meets this contract;
`scene_fix.py` checks and fixes it (it marks its output `"contract": 1`):

1. **Every entity exists.** Renamed entities (e.g. `light.living_room_couch` ->
   `light.living_room_couch_2` after a re-pair) are matched to their new id by id/name
   similarity; guesses need the user's confirmation. Ids with no clear match are left out and
   reported for the user to map or drop.
2. **Groups carry only `state`.** A light group (HA group helper, Hue room or zone: any light
   whose state has an `entity_id` list) stays in the scene so the user sees it, but only as
   `state: on/off`; groups nested inside it are added the same way. Every member light is in
   the scene with its own settings, inherited from the most specific group that sets them
   unless the scene already sets that member. HA applies scene entries in parallel, so a group carrying colour would race its
   members; a bare `state: on` cannot override them. Members the group lists but that no longer
   exist are reported under `broken_groups`: the group itself needs fixing in HA (Settings >
   Devices & services > Helpers > the group > gear > Group options, or the Hue app for a Hue
   room/zone). Tell the user; it is not a scene change.
3. **Every light entry is complete.** `state` is `on` or `off`. An `on` light has
   `brightness` (unless it only switches on/off) and, if it has colour modes, `color_mode`
   plus exactly that mode's attribute (legacy mireds become `color_temp_kelvin`), in a mode the
   light supports: an xy colour on an hs-only bulb becomes the hs HA would send. Missing
   values come from what HA would have used, then the light's live state, then 255 for
   brightness; each fill is reported. Informational attributes (friendly_name, derived hs/xy
   copies, ...) are dropped.

## Fallback when the API cannot

Use only after saying why the API path failed.

- **Inventory without API:** `uv run --script "$S/ha.py" fallback-template inventory --domain light` prints a
  template. The user pastes it into HA **Developer Tools > Template** and copies the result
  (a JSON list, same shape as `inventory`) back into chat. Save it as `inventory.json`.
- **Scene not editable through the API** (no `config_id` in `uv run --script "$S/ha.py" scenes`): ask the user to
  open the scene in HA, switch the editor to YAML (three-dot menu > Edit in YAML), and paste
  it. Save it as `scene.json` with `{"name": ..., "entities": {...}}`.
- **Writing without API:** print the final scene YAML in chat; the user creates a new scene
  in HA, switches to YAML mode and pastes it.
