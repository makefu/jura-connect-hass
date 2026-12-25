# Jura Connect — Home Assistant Integration

[![CI](https://github.com/makefu/jura-connect-hass/actions/workflows/ci.yml/badge.svg)](https://github.com/makefu/jura-connect-hass/actions/workflows/ci.yml)
[![hacs_custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz/docs/faq/custom_repositories)

Home Assistant integration for WiFi-connected JURA coffee machines (S8, EB, Z10,
TT237W series). Built on the reverse-engineered
[`jura-connect`](https://github.com/makefu/jura-connect) library — talks
directly to the machine's WiFi dongle on TCP/51515. No cloud, no vendor
account.

Requires `jura_connect>=0.16.2`. The integration ships the Python dependency
declaration; Nix users get it pinned via the flake input.

## Features

### Setup

- **Auto-discovery** on the local network (UDP broadcast first, with a TCP
  /24 fallback for firmwares like TT237W that don't reply to UDP); manual IP
  entry is always available.
- **One-shot pairing** — press OK on the machine once, the integration
  persists the resulting auth-hash on the config entry and reconnects
  silently afterwards.
- **Per-machine profiles** — pick your model from a dropdown of 89 known
  JURA variants (S8 EB, ENA 8, Z8, Z10, …). The profile drives the names of
  alerts, brew counters, and machine settings. Auto-detected from the UDP
  broadcast's article number when available.

### Sensors (main device-card section)

- **Status** — overall machine state derived from the active-alert bits.
- **Brew `<recipe>`** — one sensor per recipe the machine reports
  (espresso, coffee, cappuccino, macchiato, americano, …). Set is
  discovered from the machine; names from the profile when configured.
- **Brew total** — lifetime brews across all recipes.
- **Service `<kind>` level** — `cleaning`, `descale`, `filter change` —
  the percent-to-next-service indicators (0–100 %).
- **Setting `<name>`** — current value of each machine setting (language,
  hardness, auto-off, units, …); item-driven settings surface as the
  friendly catalogue name, sliders as the integer value.

### Binary sensors

- **Alert `<name>`** — one entity per status bit (`fill water`, `no beans`,
  `empty grounds`, drip tray, milk warning, heating up, coffee ready, …).
  Problem-class alerts live in the main view; running and informational
  bits move to the diagnostic section.

### Configuration controls (CONFIG section)

- **Brew controls** — one product picker plus profile-backed strength,
  water, temperature, milk and milk-foam selectors and a Brew button.
  Twin-grinder profiles additionally get a **grinder ratio** selector;
  profiles without `GRINDER_RATIO` get no such entity, and products
  without that parameter leave it unavailable. The left:right endpoints
  were physically verified on a GIGA 6 / EF566.
- **One-tap brew buttons** — `button.<slug>_brew_<drink>` (e.g.
  `button.kuche_kaffeebert_brew_cafe_barista`): one button per drink in your
  machine's product table. Pressing brews *that* drink with its saved
  per-drink parameters (the values the Brew controls remember), independent of
  the staged panel selection. The buttons ship *hidden* from the device page —
  a Z10 exposes ~25 drinks and visible-by-default would bury the rest — but
  hidden still works: press them from YAML cards, tiles or automations by
  `entity_id` today, or show your favourites via **⋮ → Show hidden entities**
  on the Jura device page.
  [docs/brew-buttons.md](docs/brew-buttons.md) is the full guide.
- **`select.*`** entities for switch / combobox / item-slider settings
  (language, units, auto-off delay, milk rinsing, frother instructions, …).
  Writes are validated against the profile before any TCP session opens, so
  invalid values surface a clear "klingon is not a recognised value.
  Allowed: german=01, english=02, …" message rather than a backend error.
- **`number.*`** entities for step-slider settings (currently water
  hardness on EF1091) with the min/max/step pulled from the profile XML.

### GIGA 6 and GIGA 10 weekday switch-on timers

On the GIGA 6 (`EF566`) or GIGA 10 (`EF1065`), open **Configure → Advanced
settings** and enable **Weekday switch-on timers (GIGA 6, GIGA 10)**.
This experimental option is off by default. The device page shows a
switch and a time field for each day, Monday through Sunday.

Set the time in hours and minutes using the machine's local clock. If the
day is enabled, changing the time updates the machine immediately. If the
day is disabled, Home Assistant saves the time locally until you turn
the switch on. Turning it off clears that day's switch-on time on the
machine and keeps the time in Home Assistant for later use.

The library reads the full schedule before a write and verifies it
afterward, preserving other weekdays and existing switch-off times.
If an **All days** timer is set, clear it on the machine before editing
individual weekdays. Check the machine's clock and weekday mapping
before relying on the schedule.

Like the other entities, the timer controls keep showing the last schedule
read from the machine through failed polls (see *Retain last values when
offline* below). Changes are refused until a poll succeeds again with the
machine answering (and none is running), and after a write that could not
be confirmed the controls stay unavailable until the next complete read.

### GIGA 6 and GIGA 10 clock synchronization

Under **Configure → Advanced settings → Clock synchronization**, choose
**One-off via button** or **Automatic**. The default is **Off**. Both modes
add a **Synchronize clock with HA** button, a clock-sync status sensor and
a last-check diagnostic sensor. The timestamp survives restarts.

Automatic mode checks the clock when the machine is ready for coffee on a
new local day or after a change in UTC offset, including daylight saving
time changes. Home Assistant supplies the local time in its configured
time zone. The machine must already be on and have the correct date.

A correction can take about two minutes. The integration checks the date
and all switch-on and switch-off times, even when the weekday timer option
is off. It skips writes near midnight and during time zone transitions.
It also skips any correction that would cross a timer or come within five
minutes of one. After a correction it reads back the time and verifies
that the clock advances.

Home Assistant shows the most recent correction for each machine in its
notification panel, including the previous and new time and whether the
button or an automatic check triggered it. An unconfirmed correction
shows a warning with the next check instead. Automatic mode waits for the
next local day or UTC offset change. The button can start another check
when the machine is ready. An already correct clock produces no notification.

### Diagnostics (collapsed by default)

- **Machine type** — the EF code + friendly name (e.g. `S8 (EB)` with
  `machine_type=EF1091` on attributes).
- **Connectivity** — the canonical "is the machine reachable right now"
  signal (`binary_sensor` with `device_class=connectivity`). Wire
  automations against this rather than the per-entity `available` flag.
- **Cycles `<kind>`** — the six maintenance counters (cleaning, descale,
  filter change, cappu rinse, coffee rinse, cappu clean).
- Running / informational binary sensors (heating up, coffee ready,
  welcome, please wait, …).

### Resilience

Entities keep showing their last value when the machine is offline — JURA
dongles sleep regularly and v0.1 caused dashboards to flash with every
failed poll. The connectivity binary sensor is the single source of truth
for reachability. Turn this off per machine under Advanced settings
(*Retain last values when offline*, default on); with it off, entities go
`unavailable` on the second consecutive failed poll.

Actions are the exception: the **Brew button** is unavailable whenever the
machine is offline, retained values or not, and while it cannot brew:
heating up, switching off (`switch_off_delay_active`), rinsing, filling,
*please wait*, or waiting for you (water, grounds, tray, covers, errors).
On top, every brew checks the drink itself against the products the
machine currently blocks (e.g. milk drinks while the milk system needs
cleaning), whether it comes from the button, a card or `jura.brew`. Maintenance reminders such as *descale*
and hints such as *no beans* do not block. While the machine is heating
up the integration polls every 15 s instead of 60 s, so the button comes
back soon after it is ready. A second brew while one is running is
refused (*A drink is already being brewed.*), never queued.

If the machine accepts a recipe but shows no brew progress within 30 s
(*The coffee machine did not start brewing…*), the integration stops
waiting at once instead of holding the machine's only connection for the
whole follow window; a brew session that is still stuck after its time
budget is closed. A brew (button, card or
`jura.brew`) that finds the machine unreachable fails with a clear,
translated message (*The coffee machine is not reachable…*) and marks the
machine offline immediately, without waiting for the next polls. Other
brew failures are reported as *Brewing failed: …*.

A machine that refuses Home Assistant's stored pairing is handled like an
unreachable one: the connectivity sensor turns off and polling continues,
so a temporary refusal clears up on its own. The first refusal is logged,
as is the first successful poll after it. Only when the machine keeps
refusing (at least three times over ten minutes, with no successful poll
in between) does Home Assistant ask you to
[re-authenticate](#re-authentication). Switched-off periods in between do
not reset the count. A machine that accepts the connection but never
answers the handshake counts as unreachable, not as a refusal.

Home Assistant does not need the machine at startup: when it is off, the
integration starts with the machine offline. The drinks and their
parameter ranges come from the bundled machine profile, not from the
machine, so the dashboard cards show your drink even while the machine is
unreachable or its setup is being retried, with a hint instead of "no
machine found", and turn live once it answers.

The status sensor also exposes `brew_ready` (a drink can be started now,
machine-wide), `brew_blocker` (the alert that prevents it), `brewing` (a
brew is running) and `blocked_products` (drinks the machine blocks right
now); the Coffee Button uses them for its drink.

The status sensor exposes `last_successful_update` (UTC ISO timestamp, or
`null` before the first successful read) and `last_poll_success` (boolean).
Both keys are always present, even before the first snapshot. Only a
successful backend poll renews the timestamp. A failed poll sets the
success flag to false even when its last-known values are retained, so a
tolerated offline error cannot look like a fresh read. Command or brew
acknowledgements alone do not renew poll health. The timestamp is a string,
so compare it in templates via `as_timestamp`, e.g.
`now() | as_timestamp - state_attr('sensor.<slug>_status', 'last_successful_update') | as_timestamp`.

All coordinator I/O paths share a lock and leave a quiet period (default
ten seconds; 0 disables it) after the preceding operation ends before
opening another session — tunable under Advanced settings as *Quiet period
between sessions (seconds)*. The first operation is not delayed, elapsed
quiet time is reused, and errors do not trigger a command retry. While a
brew runs the integration follows its progress stream for up to two
minutes by default (*Follow brew progress up to (seconds)*; the window is
a cap — it ends as soon as the stream closes). This applies to one
coordinator, not another client such as J.O.E. or another process.
Cancelling a caller does not guarantee that a synchronous worker or a
drink already dispatched to the machine has stopped.

### Languages

Entity names use Home Assistant's native per-user translations, so each
client sees them in its own UI language. English ships in `strings.json`
(mirrored to `translations/en.json`); German (`de`) is fully translated in
`translations/de.json`. Brew controls also translate the EF566 product names,
temperature levels and the locale-neutral `factory_default` state (shown as
"Factory default" in English and "Standard" in German). Unknown product names
from other machine profiles remain usable as their raw profile value. The
dynamic `Brew <recipe>` and `Setting <name>` entities translate their prefix
and keep the machine-supplied name as a placeholder. To add a language, copy
`translations/de.json` to `translations/<lang>.json` and translate the `name`
and `state` values.

### Lovelace cards

Both dashboard cards ship inside the integration and are **loaded
automatically** -- no copying to `config/www/`, no manual dashboard
resource. The integration serves them under `/jura_connect/` and registers
each one as a dashboard resource (*Settings → Dashboards → Resources*, the
mechanism HACS uses), so the frontend loads them before it builds any card,
also on slow wall displays and in the companion apps. The entries carry a
content hash (`?v=…`) and are created, updated and de-duplicated
automatically; with resources managed in YAML the integration falls back to
extra script tags for both frontend builds. After installing (or updating)
the integration, restart Home Assistant and reload the browser.

The cards also run on older WebViews such as the Shelly Wall Display
(legacy frontend build, no `color-mix()`, classic script loading).

#### Jura Coffee Button (`custom:jura-coffee-button-card`)

A compact 2×2 tile for one favourite drink: product, your personal
parameters and a **Brew** button. Configure it entirely in the visual
editor -- it lists the products of your machine profile and offers only
the parameters (strength, water, temperature, grinder ratio, milk, milk
foam, bypass) the chosen product really has, with the profile's ranges. The drink
(*Getränk*) comes first and is always stored explicitly; a card without
one shows *Choose a drink* and does not brew. Anything left empty among
the parameters brews with the product's factory default. Put several tiles
side by side for "my espresso", "her cappuccino", …

```yaml
type: custom:jura-coffee-button-card
product: espresso        # required: product name from the machine profile
name: Morning espresso   # optional, defaults to the translated product name
strength: 9              # optional -- the fields mirror the jura.brew service
water_ml: 40
temperature: 2           # profile item value (EF1091: 0 low, 1 normal, 2 high)
confirm: false           # true = tap twice to brew
# device_id: …           # pin a machine when you have several (editor picker)
```

- **Status at a glance**: the dot on the cup is green (ready), orange
  (busy), red (needs attention -- the subtitle then shows the reason, e.g.
  *Fill water*) or grey (offline). Tap the header for the status details.
- **Brewing feedback**: the button shows *Brewing…* with the progress
  percentage while the integration follows the brew, then *Enjoy!*; errors
  appear on the tile.
- **Not ready**: while the machine heats up, switches off, rinses or waits
  for water, the button reads *Not ready* and the subtitle shows the
  reason (e.g. *Heating up*, *Switching off*). The tile checks its own
  drink, so a blocked milk drink does not disable an espresso tile, and it
  is also blocked while a brew started elsewhere is running.
- **Offline**: the button is disabled while the connectivity sensor is not
  on, and the tile says why (*Machine not reachable*, also while Home
  Assistant retries the setup). Pressing Brew on a machine that has just
  gone away shows *Machine not reachable* on the tile.
- Sizes to 2×2 in sections views (half a section) and to two rows in
  masonry views. Override the accent colour with the theme variable
  `jura-accent-color`.
- English and German UI; product and temperature names use the
  integration's translations.

#### Jura Brew Card (`custom:jura-brew-card`)

The full brew panel — status pill, Product picker, per-drink parameter
sliders (strength, water, temperature, grinder ratio, milk, milk foam,
bypass) and a Brew button in one card, bound to the brew control entities.
It is YAML-only (no visual editor): zero-config works out of the box, and
`machine:` pinning, per-entity overrides, translated-name binding and the
legacy manual-resource setup are documented in
[docs/brew-card.md](docs/brew-card.md).

### Services

| Service                | Description                                           |
| ---------------------- | ----------------------------------------------------- |
| `jura.force_update`    | Poll the machine immediately                          |
| `jura.lock_screen`     | Lock the front-panel display                          |
| `jura.unlock_screen`   | Unlock the front-panel display                        |
| `jura.brew`            | Brew a product by name, or a raw recipe payload       |
| `jura.clean`           | Start coffee-system cleaning cycle (~5 min)           |
| `jura.descale`         | Start descaling cycle (30+ min, requires descaler)    |
| `jura.filter_change`   | Run water-filter change procedure                     |
| `jura.cappu_rinse`     | Rinse the milk system                                 |
| `jura.cappu_clean`     | Clean the milk system (requires cleaning tablet)      |
| `jura.power_off`       | Put the machine into standby (TT237W ignores this)    |
| `jura.restart`         | Reboot the WiFi dongle                                |
| `jura.cancel`          | Cancel the current process/brew                       |
| `jura.skip_quality_step` | Skip the current quality-assistant step (`scope`: one/all). Irreversible; has been seen to zero maintenance counters |
| `jura.milk_cooler_status` | Read the milk-cooler temperature (response)        |
| `jura.restart_dongle`  | Reboot the WiFi dongle (library-gated variant)        |
| `jura.special_counters` | Read special-function counters (response)            |

All services accept `entity_id` (any Jura entity) or `config_entry_id` to
target a specific machine. Brewing returns the raw command result as the
service response.

Destructive registry entries that can lock you out of the machine
(`skip-quality-step`, `set-pin`, `set-ssid`, `set-password`, `raw`) are
deliberately **not** exposed as HA services. Use the upstream
`jura-connect` CLI if you need them.

## Installation

### HACS (recommended)

1. In HACS → Integrations → ⋮ → **Custom repositories**, add
   `https://github.com/makefu/jura-connect-hass` as type *Integration*.
2. Install **Jura Connect** from the list.
3. Restart Home Assistant.

### Manual

Copy `custom_components/jura/` into your Home Assistant
`config/custom_components/` directory and restart.

## Configuration

1. Settings → Devices & Services → **Add Integration** → *Jura Connect*.
2. Choose **Search for machines on the network** (recommended) or
   **Enter the IP address manually**. Discovery shows a progress
   spinner; empty results route to manual entry.
3. When prompted, **press OK on the coffee machine** to accept the pairing.
   The pairing dialog shows a spinner with a timeout of 60 seconds. The
   resulting auth-hash is persisted to the config entry; subsequent
   reconnects skip the on-machine confirmation.
4. Pick your **machine model** from the dropdown. Auto-detection
   pre-selects the right entry when the WiFi dongle replied to UDP
   discovery (the broadcast carries the article number, which maps to an
   EF code via the bundled catalogue). Otherwise choose your model — for
   example `S8 (EB) [EF1091]` — or pick *Use baseline (no profile)* for
   a generic EF536 fallback. Models without a profile won't get
   per-recipe brew counters or machine-setting entities.

### Re-authentication

If the machine keeps refusing Home Assistant's stored pairing (see
[Resilience](#resilience)), Home Assistant asks you to re-authenticate Jura
Connect (under Settings → Devices & services, and as an entry under
Settings → System → Repairs) instead of failing silently. Make sure the
machine is switched on and that no other app such as J.O.E. is connected to
it, then submit:

- Home Assistant first tries the stored pairing again. If the machine
  accepts it, that's all; the refusal was temporary.
- Only if the machine still refuses it does Home Assistant pair again,
  under the same connection name. Press OK when the machine shows the
  *Connect* prompt. Entities, their history and automations are kept.

Some machines refuse a new pairing under a connection name they still
hold, without showing a prompt. The form then says so; if it keeps
happening, remove the integration and add it again, which creates new
entities.

Fill in the PIN only if you changed the machine's PIN since setup.

### Advanced settings

Settings → Devices & Services → Jura Connect → **⋮ → Configure** opens a
form with all fields collapsed behind *Advanced settings*. Values are
stored on the config entry; saving reloads the integration and applies
them immediately.

| Option | Default | Range | Effect |
| --- | --- | --- | --- |
| *Retain last values when offline* | on | — | Keep entities at their last-known values through failed polls; off makes them `unavailable` on the second consecutive failure. |
| *Quiet period between sessions (seconds)* | 10 | 0–120 | Minimum gap between TCP/51515 sessions (polls, commands, brews). The dongle accepts one connection at a time; the gap keeps a reconnect from colliding with the previous session. `0` disables it. |
| *Follow brew progress up to (seconds)* | 120 | 10–600 | Cap on how long the integration holds the session following a running brew's progress stream. The follow ends as soon as the stream closes, so this bounds the worst case only. |

## Example automations

### Wake me up with espresso (gated on reachability and water)

```yaml
alias: Morning espresso
trigger:
  - platform: time
    at: "07:00:00"
condition:
  - condition: state
    entity_id: binary_sensor.jura_connectivity
    state: "on"
  - condition: state
    entity_id: binary_sensor.jura_alert_fill_water
    state: "off"
action:
  - service: jura.brew
    target:
      entity_id: sensor.jura_status
    data:
      recipe: "01"
```

### Notify when cleaning is due

```yaml
alias: Coffee machine needs cleaning
trigger:
  - platform: numeric_state
    entity_id: sensor.jura_service_cleaning_level
    above: 95
action:
  - service: notify.mobile_app
    data:
      message: "Cleaning cycle due — service level {{ states('sensor.jura_service_cleaning_level') }}%"
```

### Reduce auto-off delay at night

```yaml
alias: Power-saving overnight
trigger:
  - platform: time
    at: "22:00:00"
action:
  - service: select.select_option
    target:
      entity_id: select.jura_setting_auto_off
    data:
      option: "15min"
```

(Exact entity_id slugs depend on your machine's host / conn-id — check
the device page after setup.)

## Tested machines

Machines the integration was exercised on — hardware, firmware and what was
covered. Adding your machine (and PR'ing the README) keeps the profile
coverage honest.

| Machine | EF code | Firmware / dongle | Verified |
| --- | --- | --- | --- |
| JURA S8 EB ("Kaffeebert") | `EF1091` | WiFi dongle TT237W | Pairing + re-pairing, status/alerts, brew controls and per-drink buttons, machine settings incl. water hardness (`number.*`), counters and percentages, offline behaviour, session-reset handling. Maintainer's daily driver. |
| JURA Z10 | — | WiFi dongle | ~25 drinks, hidden brew buttons, session reset after close (PROTOCOL.md §4.5). |
| JURA GIGA 6 | `EF566` | — | Brew-parameter endpoints (left:right physically verified), weekday switch-on timers, clock synchronisation (one-off + automatic). |
| JURA GIGA 10 (EA) | `EF1065` | — | Pairing and re-pairing, status and alerts, weekday switch-on timers (set, enable and disable, each read back from the machine, daily switch-on from HA), timers kept on display through failed polls and nights offline. |

Anything else from the 89 bundled profiles is covered by the profile XML and
the `jura_connect.simulator`-based VM test, but not yet on real hardware.

## Development

See [AGENTS.md](AGENTS.md) for the full development guide. TL;DR:

```sh
nix develop -c pytest tests/ -v
nix develop -c ruff check
nix build
./result/bin/jura-connect-ha --version
```

## Acknowledgements

- [`jura-connect`](https://github.com/makefu/jura-connect) — the
  reverse-engineered protocol library this integration wraps. Most of
  the heavy lifting (handshake, status decoding, command registry,
  per-machine XML catalogue) lives upstream.
- The J.O.E. (Jura Operating Experience) Android app, from which the
  WiFi protocol was originally derived.
