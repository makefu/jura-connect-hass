# One-tap brew buttons — build your own drink tile

The integration registers **one button entity per drink** in your machine's
product table:

```
button.<slug>_brew_cafe_barista
button.<slug>_brew_espresso
button.<slug>_brew_cappuccino
…
```

Pressing one brews *that* drink with its saved per-drink parameters — the
values the Brew controls (selects) remember for that product — independent of
what the brew panel currently has staged. While the machine blocks the drink
(e.g. a milk drink with the milk system dirty), is not ready (heating up,
rinsing, *please wait*), is offline, or another brew holds the machine's
single dongle session, the button is unavailable.

## Show the buttons on the device page

The buttons ship **hidden** (`hidden_by_default` in the entity registry): a
Z10 exposes ~25 drinks and visible-by-default would bury the rest of the
device page — which is why they were removed once before.

*Hidden* is not *disabled*: a hidden button still works — you can press it
from YAML cards, automations and service calls by `entity_id` right away.
Hiding only removes it from the device page and the UI entity pickers.

To make your drinks visible and pickable:

1. Settings → Devices & Services → **Jura Connect** → your machine.
2. **⋮ → Show hidden entities** (menu above the entity list).
3. Open each *Brew \<drink\>* you use and choose **Un-hide** in its entity
   dialog.

## Dashboard: entities tile

The pattern from [issue #22](https://github.com/makefu/jura-connect-hass/issues/22):
a plain entities card with one button per favourite drink.

```yaml
type: entities
title: Kaffeebert
entities:
  - entity: button.kuche_kaffeebert_brew_cafe_barista
    name: Cafe Barista
  - entity: button.kuche_kaffeebert_brew_espresso
    name: Espresso
  - entity: button.kuche_kaffeebert_brew_cappuccino
    name: Cappuccino
```

Pressing a row brews immediately. No card installation, no resources — these
are ordinary HA entities.

For a bigger tappable button, use the dashboard **Button tile / Button card**
and pick the entity; it greys out exactly when the machine cannot brew that
drink.

## Automation

```yaml
alias: Morning cappuccino
trigger:
  - platform: time
    at: "07:00:00"
condition:
  - condition: state
    entity_id: binary_sensor.kuche_kaffeebert_connectivity
    state: "on"
action:
  - action: button.press
    target:
      entity_id: button.kuche_kaffeebert_brew_cappuccino
```

The button's own availability covers readiness; the connectivity condition is
belt-and-braces so the automation does not log a failure while the machine
sleeps.

## Setting the per-drink parameters

The button reads the prefs the brew selects remember, so set them once via
the Brew controls (`select.<slug>_brew_*` for that product) or with
`jura.brew`-style service calls, and every button press reuses them:

```yaml
action: select.select_option
target:
  entity_id: select.kuche_kaffeebert_brew_water
data:
  option: "130"
```

(Select the drink in `select.<slug>_brew_product` first — the parameter
selects show the ranges of the currently selected product, and their choices
persist per product across restarts.)

## When to use what

| Need | Use |
| --- | --- |
| One favourite drink, polished tile, visual editor | built-in `custom:jura-coffee-button-card` |
| Full manual brew panel, YAML | built-in `custom:jura-brew-card` ([config reference](brew-card.md)) |
| Several one-tap drinks on one card, zero frontend code | the hidden brew buttons (this page) |
| Brew from automations / scripts / voice | the hidden brew buttons, or the `jura.brew` service |
