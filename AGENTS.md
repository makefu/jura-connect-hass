# Agent Development Guide

**Jura Connect** — Home Assistant custom component for JURA coffee
machines, talking to the WiFi dongle over TCP/51515 via the
reverse-engineered [`jura-connect`](https://github.com/makefu/jura-connect)
library.

## Project Structure

```
docs/
  brew-card.md         # config reference for the YAML-only jura-brew-card
  brew-buttons.md      # how-to for the hidden per-drink brew buttons
custom_components/jura/
  __init__.py          # Integration setup, service registration
  config_flow.py       # HA config flow: user choice -> discovery|manual -> pair -> machine_type
  const.py             # Domain, config keys, alert/counter/percent/setting maps
  coordinator.py       # JuraCoordinator (polling + command + write_setting dispatch)
  entity.py            # JuraEntity base (DeviceInfo + available override)
  sensor.py            # Status/brew/counter/percent/machine-type/setting-value sensors
  binary_sensor.py     # Per-alert + connectivity binary sensors
  select.py            # Writable setting entities (switch/combobox/item_slider)
  number.py            # Writable setting entities (step_slider — hardness etc.)
  serializers.py       # MachineSnapshot -> JSON-safe dict helpers
  lovelace.py          # Serves + auto-loads the bundled cards, jura/machines websocket command
  www/
    jura-brew-card.js           # Full brew panel card
    jura-coffee-button-card.js  # 2x2 favourite-drink card + visual editor
  cli.py               # Standalone CLI (just --version + discover)
  services.yaml        # HA service definitions
  manifest.json        # HA component metadata (version is source of truth)
  backends/
    base.py            # JuraBackend ABC + MachineSnapshot dataclass
    jura.py            # JuraConnectBackend wrapping jura_connect.JuraClient
tests/
  conftest.py          # HA module stubs + shared fixtures
  test_sensor.py
  test_binary_sensor.py
  test_coordinator.py
  test_config_flow.py
  test_services.py
  test_serializers.py
  test_lovelace.py
  test_offline_brew.py     # brew gating: offline/not-ready machines reported, not tried blindly
  test_brew_card.mjs           # node --test tests/*.mjs (dashboard cards)
  test_coffee_button_card.mjs
  test_card_compat.mjs         # legacy frontend / old WebView compatibility
  test_backends/
    test_base.py
    test_jura.py       # End-to-end with jura_connect.simulator.Simulator
```

## Development Environment

All development uses Nix. Enter the dev shell before running anything:

```sh
nix develop
```

This provides Python 3.13 with `jura_connect`, plus `pytest`, `pytest-asyncio`,
`ruff`, `mypy`, `voluptuous`, `freezegun`.

## Testing

### Unit Tests

```sh
nix develop -c pytest tests/ -v
```

The unit-test suite uses `tests/conftest.py` to stub Home Assistant modules so
code can be imported without HA installed. `tests/test_backends/test_jura.py`
spins up `jura_connect.simulator.Simulator` and exercises the real wire
protocol through `JuraConnectBackend` — that's the closest you can get to a
hardware test without a real machine.

When fixing a bug, start with a failing regression test.

### Real hardware

The maintainer uses a **JURA S8 EB** (`EF1091`); unless stated otherwise,
assume this machine type is available and used for hardware testing.

### NixOS VM Test

```sh
pueue add -- 'nix build .#checks.x86_64-linux.vm-test 2>&1'
pueue follow <task-id> | tail -n 20
```

Boots a NixOS VM with Home Assistant + this custom component installed and
a `jura_connect.simulator.Simulator` standing in for the coffee machine on
`127.0.0.1:51515`. A pre-seeded config entry (`machine_type` EF566, clock
sync manual, weekday timers on, pre-paired auth hash matching the
simulator) drives the whole integration end-to-end. The test asserts the
clock sensors and the connectivity sensor reach the entity registry — the
1.9.0/1.10.0 regression surface — and that no platform setup raised. The
journal only carries WARNING+, so gate on the entity registry, not on
INFO log lines like "Setting up jura".

## Linting and Formatting

All code must pass before committing:

```sh
nix develop -c ruff check
nix develop -c ruff format --check
```

Rules: line-length=120, target Python 3.13. Fix root causes of lint errors —
never silence them.

## Building

```sh
pueue add -- 'nix build 2>&1'
pueue follow <task-id> | tail -n 20
```

After building, verify the CLI:

```sh
./result/bin/jura-connect-ha --version
```

## Versioning

Version lives in two places — both must be updated together in the same commit:
- `custom_components/jura/manifest.json` (source of truth, read by flake.nix)
- `pyproject.toml`

Keep them in lockstep. They have drifted before (manifest at 0.8.0 while
pyproject lagged at 0.7.5); nothing consumes the pyproject metadata at
runtime, so the drift is harmless but confusing for anyone installing via
pip. When bumping, also check the `jura_connect` requirement floor matches
in both files (`requirements` in manifest.json, `dependencies` in
pyproject.toml).

Use semver: patch for bug fixes, minor for new entities/features.

### Release Process

1. Bump the version in **both** files above (and align the `jura_connect`
   floor if it changed).
2. Run the full gate — `pytest`, `ruff check`, `ruff format --check`, and
   the `ty` check must all pass (see the flake checks:
   `nix eval .#checks.x86_64-linux --apply builtins.attrNames`).
3. Commit with a `vX.Y.Z -- <summary>` subject.
4. Push to `main`.
5. Tag and publish the GitHub release, targeting `main`:

   ```sh
   gh release create vX.Y.Z --target main \
     --title "vX.Y.Z -- <summary>" --notes "<changelog>"
   ```

   Link the compare view (`compare/vPREV...vX.Y.Z`) in the notes.

## Adding New Files

Always track new files for Nix flakes before building:

```sh
git add -AN
```

Non-Python files in the package (`manifest.json`, `services.yaml`,
`strings.json`) must be listed under `[tool.setuptools.package-data]` in
`pyproject.toml`.

## Architecture Notes

- **`jura_connect` is synchronous.** All blocking I/O is funnelled through
  `asyncio.to_thread()` in `backends/jura.py`. Do not call `JuraClient`
  directly from coordinator/config-flow code — go through the backend.
- **One TCP session at a time.** The dongle serves one session at a time.
  A session opened right after the previous one closed can be reset
  (seen on a Z10, the library's PROTOCOL.md §4.5, and on an S8 EB,
  its docs/captures/2026-08-16-kaffeebert-s8eb.md).
  Whether a session opened while another client such as J.O.E. holds the
  dongle is refused with `WRONG_HASH` instead is unverified. The backend
  opens a fresh `JuraClient` per call and closes it again, so the
  coordinator's polling and any service-triggered commands never race on
  the wire, and the coordinator retries a refused handshake like an
  unreachable machine (`REFUSED_PAIRING_*`) before it asks to
  re-authenticate.
- **Pairing needs a human.** The user must press OK on the physical
  machine during the first pair. The config-flow surfaces this via the
  dedicated `pair` step; the resulting auth-hash is stored on the entry
  and reused on subsequent runs.
- **A refused pairing is not necessarily a lost one.** `@hp5:01`
  (WRONG_HASH) cannot tell a forgotten pairing from a stale or briefly
  refused one. The reauth flow therefore retries the stored hash before
  it re-pairs, and re-pairs under the *same* `conn_id`: entity unique IDs
  are derived from it, so a new one would orphan every entity.
- **Discovery is best-effort.** UDP broadcast is unreliable on some
  firmwares (notably TT237W). The flow falls back to a TCP /24 sweep and
  ultimately to manual IP entry.
- **Named services pass `allow_destructive=True`** for destructive ops
  (clean, descale, brew, …). The user opting into a documented service is
  the explicit gate that the library would otherwise require via flag.
  Genuinely dangerous registry entries (`reset-counters`, `set-pin`,
  `set-ssid`, `set-password`, `raw`) are *not* exposed as HA services in
  v1.

## Commit Messages

Use kernel-mailing-list style. Focus on WHY, not WHAT. Always test/lint/format
before committing.
