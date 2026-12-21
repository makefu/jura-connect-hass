## Summary

<!-- What does this PR change and why? -->

## Testing

Check what you ran. Nix users: `nix develop` first.

- [ ] **Unit tests** — `nix develop -c pytest tests/ -v`
- [ ] **Lint + format** — `nix develop -c ruff check` and
      `nix develop -c ruff format --check`
- [ ] **Card tests** — `nix build .#checks.x86_64-linux.brew-card`
      (dashboard JS: brew card + coffee-button card + legacy-compat tests)
- [ ] **VM test (final gate)** — `nix build .#checks.x86_64-linux.vm-test`
      Boots a real Home Assistant with the integration installed and a
      simulated coffee machine (`jura_connect.simulator` on 127.0.0.1:51515).
      Catches platform-setup regressions the unit-test stubs hide (e.g. the
      1.10.0 clock-sensor crash). Takes ~10 min on first build.
- [ ] **Real hardware** — tested on an actual machine (see below; add your
      device to the tested-devices list in the README if new)

### Hardware details

<!-- Model, EF code, firmware, HA version, what you exercised -->

- Machine:
- Firmware:
- Home Assistant: