# Device knowledge store

Researched specs per device model, shared by every capability. One file per manufacturer +
model in `~/.agent-toolkit/data/home-assistant/devices/`, named
`<slug(manufacturer)>__<slug(model_id or model)>.yaml` (slug = lowercase, runs of anything
that is not a-z/0-9 become `-`). `match_color.py build` prints the exact path it looks for.

Fill a file once per model, then reuse it. Re-research only when the user asks or HA reports a
different model for the entity.

## File format

```yaml
manufacturer: Signify Netherlands B.V.   # exactly as HA's device registry reports it
model: Hue color lamp
model_id: LCA001
checked: 2026-12-05                       # date you researched it
light:                                    # one section per capability that needs specs
  gamut:
    value: {red: [0.6915, 0.3083], green: [0.17, 0.7], blue: [0.1532, 0.0475]}
    confidence: high
    source: https://developers.meethue.com/develop/application-design-guidance/color-conversion-formulas-rgb-to-xy-and-back/
  white_point:            # xy of the bulb's full-RGB / colour white
    value: [0.3127, 0.3290]
    confidence: low
    source: "default: not published; D65 assumed"
  max_lumens:             # rated output at full white
    value: 806
    confidence: high
    source: https://www.philips-hue.com/...
  dimming_gamma:          # light output = (brightness/255)^gamma; 1.0 = linear
    value: 1.0
    confidence: low
    source: "default: dimming curve not published"
  rgb_encoding:           # only for bulbs without native xy: linear | srgb
    value: srgb
    confidence: low
    source: "default: firmware behaviour not published; HA's own assumption"
```

Every value has `confidence` (`high` | `medium` | `low`) and a `source`: a URL, or
`default: <reason>` for a fallback. The scripts carry the lowest confidence through to the
user's report, so be honest here: it is what tells the user where a result is a guess.

## Research procedure

Look up each field in this order and stop at the first that answers it:

1. **Manufacturer** datasheet, spec page or developer documentation for that exact model
   (match `model_id` first; model names are reused across generations). Confidence `high`.
2. **Reliable secondary source**: Zigbee2MQTT / ZHA device pages, published colorimeter
   measurements (reviews that measured the bulb), the integration's own source code (e.g.
   the gamut table an integration passes to HA). Confidence `medium`.
3. **Protocol or category default** from the table below. Confidence as listed.

Use web search and page fetches. Record the URL you actually read; never invent one. If two
sources disagree, prefer the more specific one and note the other in a YAML comment.

Cases that come up often:

- **Several lumen figures** for one model (e.g. 1040 lm at 4000 K and 990 lm at 2700 K, or an
  older and a newer page): use the highest rated white output, since `max_lumens` is full
  output at full white, and list the others in a comment.
- **Philips Hue gamut**: Hue's own gamut table is behind a developer login. Use the model id:
  Gamut A for LST001, LLC006, LLC007, LLC010-LLC013; Gamut B for LCT001-LCT003, LCT007,
  LLM001; Gamut C for every other Hue colour light (LCT010 and later, LCA, LCG, LCX, LCL, LLC020,
  LST002, and 12NC numbers like 929...). Confidence `medium`, source
  `default: Hue gamut by model id`, unless a page you read states the gamut.
- **Matter bulbs** often report a bare number as `model_id` (e.g. `1013`) and a generic model
  name. Identify the product through the CSA certified-product listing or a Matter product
  database (search the manufacturer + model name + "Matter"), and cross-check with what HA
  shows (firmware, colour temperature range). Rebranded products (e.g. Leedarson making
  Linkind bulbs) are common: say in a comment which retail product you matched and why, and
  keep confidence at `medium` at best for figures taken from it.

## Defaults when nothing is published

| Field | Default | Confidence |
|---|---|---|
| gamut, Philips Hue (and Hue-protocol bulbs) | Gamut A `red [0.704, 0.296] green [0.2151, 0.7106] blue [0.138, 0.08]`; B `[0.675, 0.322] [0.409, 0.518] [0.167, 0.04]`; C `[0.6915, 0.3083] [0.17, 0.7] [0.1532, 0.0475]`. Which gamut a model uses is in Hue's developer docs (most bulbs since 2016 are C). | medium |
| gamut, any other colour bulb | sRGB `red [0.64, 0.33] green [0.30, 0.60] blue [0.15, 0.06]` | low |
| white_point | D65 `[0.3127, 0.3290]` | low |
| max_lumens | From the "W equivalent" on the box: 40 W = 450, 60 W = 800, 75 W = 1100, 100 W = 1600 lm | low |
| dimming_gamma | 1.0 (linear) | low |
| rgb_encoding | `srgb`: what HA itself assumes when it converts xy/hs/rgb, so unknown bulbs are predicted the way HA drives them | low |

A colour bulb's gamut almost never exceeds what its datasheet claims; if a datasheet gives
only "16 million colours", that is not a gamut. Use the default and say so.

Why `srgb` rather than `linear`: a bulb that only takes hs/rgb gets HA's sRGB-encoded values.
`linear` assumes the firmware drives its LEDs straight from those numbers, which makes
pale colours come out much more saturated in the prediction (and the computed command much
paler or deeper to compensate). Without evidence either way, predicting what HA's own maths
assumes keeps the result closest to what the user already sees, and the low confidence tells
them it is a guess.
