# Colour and brightness matching across bulbs

Goal: in one of the user's scenes, make chosen **target** lights show the same colour as a
**source** light, and make **every light that is on** give the same light output as a
**brightness reference**, even though the bulbs differ in make, LEDs, gamut and wattage. The
result is a **new scene in HA**, next to the original.

Why the maths is not "copy the values": the same `hs_color` or `rgb_color` looks different on
different bulbs. HA converts the stored colour to each bulb's native mode with fixed formulas
that ignore the bulb's real gamut, and each bulb's LEDs and firmware turn that into light
differently. Likewise 50% on an 800 lm bulb is not 50% on a 1600 lm bulb. `match_color.py`
models all of this: HA's own conversion code (ported), each bulb's primaries, white point and
drive encoding, CIE 1931 xy, CIEDE2000, and lumens.

Run folder: `RUN="$DATA/runs/$(date +%F)-<scene-slug>"; mkdir -p "$RUN"`.

## 1. Pick the scene (from HA)

```bash
uv run --script "$S/ha.py" scenes > "$RUN/scenes.json"
```

Show the user the scenes (name, number of entities; editable ones first) and ask which one.
Then fetch its stored config:

```bash
uv run --script "$S/ha.py" scene-get <config_id> > "$RUN/scene.json"
```

No `config_id` means HA cannot serve this scene's config over the API: explain that and use
the paste fallback in [ha-api.md](ha-api.md#fallback-when-the-api-cannot). A pasted scene is
the backup, never the first step.

## 1b. Fix the scene to the contract (before touching any light)

Scenes saved by older HA versions, renamed entities and groups break matching in quiet ways
(a light HA skips, a brightness that isn't there, a group fighting its own bulbs). Bring the
scene up to the [scene contract](ha-api.md#scene-contract) first:

```bash
uv run --script "$S/ha.py" states > "$RUN/states.json"
uv run --script "$S/scene_fix.py" --scene "$RUN/scene.json" --states "$RUN/states.json" \
  --out "$RUN/scene.fixed.json"
```

It never fails on scene content; it prints a report. Show the user, briefly:

- **renames**: old id -> new id and why. Guessed ones (`"guessed": true`) need their yes.
- **unresolved**: ids that no longer exist and have no single likely new id (candidates
  listed). Ask which light it is now, or whether to leave it out.
- **groups**: groups found and the member lights that now carry the settings.
- **broken_groups**: a group that lists lights which no longer exist. The group is broken in
  HA itself; tell the user how to fix it (see [ha-api.md](ha-api.md#scene-contract)).
- **fixes**: values filled in (brightness from the light's current state, colour mode taken
  the way HA would read it, ...). One line per kind is enough unless the user asks.

If the user corrects anything, run it again with `--map old=new ...` and/or `--drop old ...`
until `needs_confirmation` is false or the user accepts what is left. Every later step uses
`scene.fixed.json`; `build` refuses a scene that has not been through `scene_fix.py`. The fixes
land in the new scene; the original scene is never changed.

## 2. Pull the lights' facts (from HA)

```bash
uv run --script "$S/ha.py" inventory --domain light > "$RUN/inventory.json"
```

This gives, per light: manufacturer, model, model_id, integration, area, supported colour
modes, colour temperature range and state. Never ask the user for any of these.

## 3. Ask the user for the roles

Show the fixed scene's lights as a table (name, entity, area, manufacturer + model, state, current
colour in the scene) and ask, in this order:

1. **Colour source**: the light whose colour to copy (must be on in the scene, with a colour).
2. **Colour targets**: the lights that should show that colour (one or more; they must be on).
3. **Brightness reference**: the light whose light output every light that is on should
   match. It can differ from the colour source. "None" skips brightness matching: leave out
   `--brightness-ref` (and don't ask about brightness at all if the user only asked for
   colour).
4. **Leave any lights out of brightness matching?** Only ask when the scene spans rooms or
   kinds of light (e.g. kitchen spots in a living-room scene): a light that can't keep up
   otherwise drags every light down in `lower_all`. Excluded lights keep their scene
   brightness. Pass them (or a group) with `--brightness-exclude`.

Show groups as groups (with their members) so the user recognises them. A group picked as a
colour target means all its member lights; the source and the brightness reference must be
single lights (ask which member).

The user may skip colour matching and only match brightness, or the reverse.

## 4. Specs: knowledge store first, research the rest

```bash
uv run --script "$S/match_color.py" build --inventory "$RUN/inventory.json" --scene "$RUN/scene.fixed.json" \
  --devices "$DATA/devices" --source light.a --targets light.b light.c \
  --brightness-ref light.a [--brightness-exclude light.x ...] --out "$RUN/request.json"
```

Exit 0: the request is complete. Exit 3: it prints exactly which spec fields are missing for
which light and the device file to write. For each missing model, research it as in
[devices.md](devices.md) and write or extend that file, then run `build` again. Repeat until
it exits 0. Tell the user briefly which models you researched and where low-confidence
defaults had to be used.

The request is the contract between you and the maths; its schema is
[match-schema.json](match-schema.json) (`MatchRequest`). Don't hand-edit specs into the
request; fix the device file and rebuild, so the knowledge store stays the source of truth.

## 5. Compute

```bash
uv run --script "$S/match_color.py" run "$RUN/request.json" --out "$RUN/result.json" --yaml-out "$RUN"
```

The result (`MatchResult` in the schema) has per light: the command written (`color_mode` +
value), source and predicted xy, `delta_e` (CIEDE2000; under 1 is invisible, under 2 barely
noticeable), `delta_uv`, `gamut_clipped`, lumens, brightness, confidence, `flagged` and notes;
and `variants`: the full scene entities to write.

Exit 1 with "not modelled" means a light uses a conversion this model does not reproduce (for
example rgbww white channels); tell the user which light and why, and suggest leaving it out
of the targets.

## 6. Brightness decision (only if `decision_needed`)

Some light cannot reach the reference's output. Show both variants and let the user choose:

- **cap**: the weak light runs at 100% and stays dimmer than the rest (say by how much).
- **lower_all**: every light, including the reference, drops to what the weakest can do
  (give the new lumen level).

## 7. Report

Show a short table, one row per changed light: light, role, what it's set to, ΔE, lumens,
confidence, and a flag mark. Under it, one line per flagged light with its note and a
suggestion (e.g. "closest it can show is slightly less saturated"). Say plainly where results
rest on low-confidence specs (coloured-light lumens always do: published lumens are for white).
Name each spec source with its link (the URLs in the device files), so the user can check
them; a "low" confidence default says so instead of a link. If cap leaves every brightness as
it already was (the reference is the brightest light and already at 100%), say that plainly.
In `lower_all`, describe flags from that variant (`<variant>.yaml` marks them per variant).

ΔE is a prediction **under the specs in the device files**, not a measurement. When a target's
or the source's colour confidence is `low` (default gamut, white point or encoding), a ΔE of
0.0 only means "the maths agrees with itself": say so in one sentence, recommend the preview,
and don't present the number as how close it will look. A ΔE with `medium`/`high` colour
confidence can be stated as the expected match. Confidence is the lowest of the specs that
actually affect that light (the dimming curve only counts when the light is not at 100%).

## 8. Preview (optional, needs a yes)

Offer a live preview so the user can judge by eye. Extract the chosen variant (`matched`,
`cap` or `lower_all`):

```bash
jq '.variants.matched.entities' "$RUN/result.json" > "$RUN/entities.json"
```

Then, after their yes:

```bash
uv run --script "$S/ha.py" scene-apply --entities "$RUN/entities.json" --yes
```

Nothing is saved. If they want adjustments, change roles or specs and go back to step 4 or 5.

## 9. Create the new scene (needs a yes)

Propose a name (`"<original> - matched"`, or one the user gives; it must not exist yet), show
the name and the lights that change, and after their yes:

```bash
uv run --script "$S/ha.py" scene-create --name "<name>" --entities "$RUN/entities.json" --yes
```

Report the new scene's entity id. If the command warns no entity appeared, explain the
`scenes.yaml` include (see [ha-api.md](ha-api.md#writing-only-after-the-users-yes-with---yes)).
The annotated record of the run stays in `$RUN/<variant>.yaml`; mention the path.

Only if the API cannot write (HA unreachable, admin rights missing): print the variant as
scene YAML in chat for the user to paste into a new scene's YAML editor, and say why.
