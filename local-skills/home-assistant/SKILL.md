---
name: home-assistant
description: Work on the user's Home Assistant smart home through its API - read entities, devices, areas, scenes and configs, and create scenes, previews and other config directly in Home Assistant. First capability - match light colours and brightness across different bulb models in a scene (Hue, LIFX, WiZ, IKEA, Zigbee, etc.), using each bulb's real specs. Use this whenever the user mentions Home Assistant, HA, their smart home, scenes, lights or bulbs that should look the same, YAML for Home Assistant, automations, scripts or entities, even if they don't say "skill" or "API".
---

# home-assistant

You work on the user's Home Assistant (HA) instance. HA runs in a container the user cannot
easily reach on disk, so **the API is the way in and out for everything**: read what you need
from HA, and write results back to HA. Copy/paste between chat and HA is the last resort.

## Ground rules

- **API first.** Before asking the user anything about their setup, pull it from HA:
  states, device/entity/area registries, scene configs, templates, history. Ask the user only
  for decisions (which scene, which lights, which option) and for facts HA cannot know.
- **Reads are free; writes need a yes.** Before any write (create a scene, preview, call an
  action), show exactly what will change and wait for the user's yes. Only then pass `--yes`.
  The token is an admin token: hold yourself to this.
- **Never overwrite or delete.** Create something new ("Evening - matched" next to
  "Evening"). Edit existing config only when the user explicitly asks for that.
- **Fallback only when the API truly can't.** If HA is unreachable or the API cannot do the
  job (e.g. a scene defined in a YAML package has no config id), say why, then use the paste
  fallback in [references/ha-api.md](references/ha-api.md#fallback-when-the-api-cannot).
- **Deterministic maths in scripts.** Conversions and calculations run in the bundled scripts,
  never in your head. Your job is gathering facts, research, choices with the user, reporting.

## Setup (every run)

```bash
SKILL_DIR="<folder containing this SKILL.md>"
S="$SKILL_DIR/scripts"
DATA="$HOME/.agent-toolkit/data/home-assistant"; mkdir -p "$DATA/devices" "$DATA/runs"
uv run --script "$S/ha.py" check
```

Shell variables do not survive between separate commands: set `S`, `DATA` (and `RUN`) again
at the start of each command you run. Call the scripts with `uv run --script` as shown.

`check` reports version, whether the token is admin, and how many scenes are editable. If it
says `HA_URL`/`HA_TOKEN` are not set, walk the user through
[references/ha-api.md](references/ha-api.md#setup) (they create and store the token themselves;
never ask them to paste it in chat). If it fails another way, show the error and stop.

## Tools

- `scripts/ha.py`: the generic client every capability uses (REST + WebSocket). Run it with
  `--help` for the command list; the endpoints and HA behaviour that matter are in
  [references/ha-api.md](references/ha-api.md). Output is JSON; save what you will reuse in the
  run folder (`$DATA/runs/<date>-<slug>/`) instead of re-pulling.
- `scripts/scene_fix.py`: brings a scene up to the scene contract (renamed entities, groups,
  missing brightness or colour mode). Run it on any scene before changing its lights, show the
  user what it fixed, and work on its output; see
  [references/ha-api.md](references/ha-api.md#scene-contract).
- `$DATA/devices/`: the device knowledge store, researched specs per manufacturer + model,
  each value with confidence and source. Format and research procedure:
  [references/devices.md](references/devices.md).

## Capabilities

Read the reference for the task before starting it.

| Task | Reference |
|---|---|
| Make lights in a scene show the same colour and/or brightness across different bulb models | [references/color-matching.md](references/color-matching.md) |

For a Home Assistant task with no reference yet (automations, scripts, dashboards, other
entities), still follow the ground rules: pull the current config and state through `ha.py`,
draft the change, show it, and write it through the API after a yes. If it is a task the user
will repeat, suggest adding it as a capability here.
