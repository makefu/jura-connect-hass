# Jura Brew Card — configuration reference

The full configuration reference for the hand-written dashboard card
`custom:jura-brew-card`. It ships inside the integration and is **loaded
automatically** — see the *Lovelace cards* section in the [README](../README.md)
for how registration works; this file only covers what *you* configure.

The card is the full brew panel: status pill, Product picker, Strength /
Water / Temperature / Grinder-ratio / Milk / Milk-foam / Bypass sliders and a
Brew button in one card, bound to the brew control entities of one machine.

```yaml
type: custom:jura-brew-card
title: Kaffeebert   # optional — card header, default "Coffee"
machine: kaffeebert # optional — pin one machine (see below)
```

## Zero-config

With no options the card auto-discovers the brew + status entities of the
first machine (alphabetically) and logs a warning when several machines are
installed. Pin one with `machine:`.

## Pinning a machine

`machine:` matches by slug **token**, not exact prefix:

```yaml
machine: kaffeebert
```

resolves a machine whose entities drifted apart in the entity registry — for
example brew entities under `select.kuche_kaffeebert_brew_*` while the
connectivity sensor kept `binary_sensor.kaffeebert_connectivity`. A pinned
machine never borrows another machine's entities.

The token match is locale-independent: entities get their `entity_id` from
their **translated** name, so a German UI names the bypass select
`select.<slug>_bypass_wasser`, not `..._brew_bypass`; the card finds it by
its `bypass` token.

## Per-entity overrides

Exact per-entity options always win over auto-resolution. Use them to bind
the card to specific entities (or to work around a registry that assigned
parts of one device unrelated slugs):

```yaml
type: custom:jura-brew-card
product: select.kuche_kaffeebert_brew_product
strength: select.kuche_kaffeebert_brew_strength
water: select.kuche_kaffeebert_brew_water
temperature: select.kuche_kaffeebert_brew_temperature
grinder_ratio: select.kuche_kaffeebert_brew_grinder_ratio
milk: select.kuche_kaffeebert_brew_milk
milk_foam: select.kuche_kaffeebert_brew_milk_foam
bypass: select.kuche_kaffeebert_bypass_wasser
button: button.kuche_kaffeebert_brew
status: sensor.kuche_kaffeebert_status
connectivity: binary_sensor.kuche_kaffeebert_connectivity
```

Rows appear per product: a slider is hidden while the selected drink does not
declare that parameter (e.g. *Bypass* shows only for Cafe Barista / Barista
Lungo-style drinks, grinder ratio only on twin-grinder profiles). A slider at
its leftmost notch means **Factory Default** — the recipe builder uses the
product's XML default.

## Offline handling

`binary_sensor.<machine>_connectivity` is the reachability signal. When it is
`off` (or the status sensor is `unavailable`), the card shows a grey *Offline*
pill plus a "brewing unavailable" note and disables the sliders and the Brew
button — a retained `last_press` timestamp on the brew button is **not**
treated as "online".

## Manual resource setup (legacy)

Pre-1.4 releases required copying `www/jura-brew-card.js` to `config/www/`
and registering `/local/jura-brew-card.js` as a *module* dashboard resource.
If you still have such a setup, remove the old resource and the file in
`config/www/` — the bundled copy served under `/jura_connect/` is always the
version matching the integration, and its URL carries a content hash
(`?v=…`) so browsers never pin a stale copy.
