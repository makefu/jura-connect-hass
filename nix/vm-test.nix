{ pkgs, juraConnectPkg, ... }:
let
  version = (builtins.fromJSON (builtins.readFile ../custom_components/jura/manifest.json)).version;

  # Validates that the German translation HA serves is structurally
  # complete: every entity translation key declared in const.py has a
  # German name, placeholders survive translation, and the maintainer's
  # reviewed strings landed. Runs inside the booted VM against the files
  # HA actually loaded from /var/lib/hass.
  checkGerman = pkgs.writeText "check-german-translations.py" ''
    import importlib.util
    import json

    base = "/var/lib/hass/custom_components/jura"

    # Load const.py by path: importing the ``jura`` package would run its
    # __init__ (which pulls in Home Assistant) — const itself is dependency
    # free and is the source of truth for the entity key sets.
    spec = importlib.util.spec_from_file_location("jura_const", f"{base}/const.py")
    const = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(const)
    ALERT_BINARY_SENSORS = const.ALERT_BINARY_SENSORS
    COUNTER_KEYS = const.COUNTER_KEYS
    PERCENT_KEYS = const.PERCENT_KEYS


    def load(name):
        with open(f"{base}/{name}", encoding="utf-8") as f:
            return json.load(f)


    strings = load("strings.json")
    de = load("translations/de.json")
    en = load("translations/en.json")

    expected = {
        "sensor": {"status", "machine_type", "brew_total", "brew_counter"}
        | {f"counter_{k}" for k in COUNTER_KEYS}
        | {f"percent_{k}" for k in PERCENT_KEYS},
        "binary_sensor": {"connectivity", *ALERT_BINARY_SENSORS.keys()},
        "select": {"setting"},
        "number": {"setting"},
    }

    for catalog_name, catalog in (("strings.json", strings), ("en.json", en), ("de.json", de)):
        for platform, keys in expected.items():
            have = set(catalog["entity"][platform])
            missing = keys - have
            assert not missing, f"{catalog_name}: {platform} missing {sorted(missing)}"


    def name(catalog, platform, key):
        return catalog["entity"][platform][key]["name"]


    # German must actually be German for the maintainer-reviewed strings.
    assert name(de, "sensor", "machine_type") == "Maschinentyp"
    assert name(de, "sensor", "brew_total") == "Bezüge gesamt"
    assert name(de, "binary_sensor", "fill_water") == "Wasser nachfüllen"
    assert name(de, "binary_sensor", "press_rinse") == "Spültaste drücken"

    # Placeholders survive translation so HA can substitute machine data.
    assert "{product}" in name(de, "sensor", "brew_counter")
    assert "{setting}" in name(de, "select", "setting")
    assert "{setting}" in name(de, "number", "setting")

    # The bulk of alerts have a distinct German rendering (sanity that the
    # German file is not just a copy of English).
    translated = sum(
        1
        for k in en["entity"]["binary_sensor"]
        if name(en, "binary_sensor", k) != name(de, "binary_sensor", k)
    )
    assert translated >= 35, f"only {translated} alerts translated"

    print(f"OK: {translated} German alert names verified")
  '';

  # A simulated JURA machine speaking the real wire protocol on
  # 127.0.0.1:51515. The integration only needs host+port, so the seeded
  # config entry below drives the whole setup against it.
  # allow_setting_writes: the integration writes the @TM:05 clock slot;
  # the simulator refuses destructive writes without the flag (the plain
  # `python -m jura_connect.simulator` CLI has no flag for it).
  # Pre-paired hash: the entry and the simulator must agree on it, or the
  # simulator answers @hp5:02 (ABORTED) to every empty-hash handshake and no
  # entity ever registers. Deterministic (sha256 of the conn_id) so both
  # sides derive the same value without threading it through nix.
  seedHash = "F5FE288A0706ECF5CC17D4658CBE6862FABAF9C3171BB5A5FB027C67A08ED513";
  # conn_id "vm-sim" hex-encoded per jura_connect.client._conn_id_hex.
  seedConnIdHex = "766D2D73696D";

  simScript = pkgs.writeText "jura-simulator.py" ''
    import time
    from jura_connect.simulator import Simulator, SimulatorConfig

    cfg = SimulatorConfig(
        name="vm-sim",
        allow_setting_writes=True,
        paired_hashes={"${seedConnIdHex}": "${seedHash}"},
    )
    sim = Simulator(cfg, host="127.0.0.1", port=51515)
    sim.start()
    print(f"simulator listening on {sim.address[0]}:{sim.address[1]}", flush=True)
    while True:
        time.sleep(1)
  '';

  # Seed one config entry into .storage before HA starts: YAML setup does
  # not create entries, so the entry must be in core.config_entries.
  # machine_type EF566 + clock_sync "manual" turn on the clock sensors
  # (the PR #37 regression surface); weekday_timers opts into the timer
  # entities. auth_hash must match the simulator's paired_hashes entry.
  # unique_id must match config_flow._unique_id() = "<host>|<conn_id>".
  configEntriesJson = pkgs.writeText "core.config_entries" (builtins.toJSON {
    version = 1;
    minor_version = 5;
    key = "core.config_entries";
    data = {
      entries = [
        {
          entry_id = "vm-sim-entry";
          domain = "jura";
          title = "Jura 127.0.0.1";
          data = {
            host = "127.0.0.1";
            port = 51515;
            pin = "";
            conn_id = "vm-sim";
            machine_type = "EF566";
            auth_hash = seedHash;
          };
          options = {
            clock_sync = "manual";
            weekday_timers = true;
          };
          discovery_keys = { };
          subentries = { };
          pref_disable_new_entities = false;
          pref_disable_polling = false;
          source = "user";
          unique_id = "127.0.0.1|vm-sim";
          # Must match JuraConfigFlow.VERSION (2) / MINOR_VERSION (1):
          # the entry has no async_migrate_entry, so a mismatched version
          # aborts setup with "Migration handler not found".
          version = 2;
          minor_version = 1;
          created_at = "2026-01-01T00:00:00+00:00";
          modified_at = "2026-01-01T00:00:00+00:00";
          disabled_by = null;
        }
      ];
    };
  });
in
pkgs.testers.nixosTest {
  name = "jura-connect-ha-integration";

  nodes.machine =
    { pkgs, ... }:
    {
      environment.systemPackages = [
        pkgs.python3
        juraConnectPkg
      ];
      services.home-assistant = {
        enable = true;
        config = {
          homeassistant = {
            name = "Test";
            unit_system = "metric";
            # Drive the frontend in German so HA loads the de translations.
            language = "de";
          };
        };
        customComponents = [
          (pkgs.stdenvNoCC.mkDerivation {
            pname = "ha-jura-connect";
            inherit version;
            src = ../.;
            installPhase = ''
              mkdir -p $out/custom_components
              cp -r custom_components/jura $out/custom_components/
            '';
            passthru = {
              isHomeAssistantComponent = true;
              domain = "jura";
            };
          })
        ];
      };
      # Seed the config entry before home-assistant.service runs. The
      # ExecStartPre copies (rather than tmpfiles) because the .storage
      # dir is created by HA itself at first run, after tmpfiles fired.
      systemd.services.home-assistant.serviceConfig.ExecStartPre =
        pkgs.writeShellScript "seed-jura-config-entry" ''
          ${pkgs.coreutils}/bin/mkdir -p /var/lib/hass/.storage
          ${pkgs.coreutils}/bin/cp -f ${configEntriesJson} /var/lib/hass/.storage/core.config_entries
        '';

      # HA installs its runtime requirements via pip at startup; the
      # nixos-test skips that ("Skipping pip installation of required
      # modules"), so the component deps never reach the import path
      # (hass_frontend for frontend, jura_connect for
      # custom_components/jura -> CONFIG_SCHEMA stays None).
      # The module exports PYTHONPATH = package.pythonPath, which the
      # override already carries (frontend + jura_connect via the
      # passthru re-target below); mkForce re-asserts it so the test
      # cannot silently fall back to the bare interpreter path.
      # jura_connect is pure python, so the 3.13 -> 3.14 interpreter
      # shift is sound.
      services.home-assistant.extraPackages = ps: [
        pkgs.home-assistant.frontend
        (juraConnectPkg.overrideAttrs (old: {
          passthru = (old.passthru or { }) // {
            pythonModule = pkgs.home-assistant.python;
            requiredPythonModules = [ juraConnectPkg ];
          };
        }))
      ];
      systemd.services.home-assistant.environment.PYTHONPATH = pkgs.lib.mkForce
        (
          let
            ha = pkgs.home-assistant;
          in
          pkgs.lib.concatStringsSep ":" [
            ha.pythonPath
            (ha.frontend + "/${ha.python.sitePackages}")
            (juraConnectPkg + "/${juraConnectPkg.pythonModule.sitePackages}")
          ]
        );

      systemd.services.jura-simulator = {
        description = "Simulated JURA coffee machine for the HA VM test";
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        serviceConfig = {
          ExecStart = "${pkgs.python3.withPackages (ps: [ juraConnectPkg ])}/bin/python3 -u ${simScript}";
          Restart = "always";
        };
      };
    };

  testScript = ''
    machine.wait_for_unit("home-assistant.service")
    machine.wait_for_open_port(8123)

    # Verify the custom_components directory has our component
    machine.succeed("test -f /var/lib/hass/custom_components/jura/manifest.json")

    # Check that HA discovered our custom integration (no import errors)
    machine.wait_until_succeeds(
        "journalctl -u home-assistant.service | grep -q 'We found a custom integration jura'"
    )

    # Verify no import errors for our component
    machine.fail("journalctl -u home-assistant.service | grep -q 'Error loading.*jura'")
    machine.fail("journalctl -u home-assistant.service | grep -q 'ImportError.*jura'")

    # Translation files HA serves must be installed alongside the component.
    machine.succeed("test -f /var/lib/hass/custom_components/jura/strings.json")
    machine.succeed("test -f /var/lib/hass/custom_components/jura/translations/de.json")
    machine.succeed("test -f /var/lib/hass/custom_components/jura/translations/en.json")

    # End-to-end German translation check: every entity key has a German
    # name, placeholders survive, maintainer-reviewed strings landed.
    print(machine.succeed("python3 ${checkGerman}"))

    # The simulated machine must come up.
    machine.wait_for_unit("jura-simulator.service")
    machine.wait_for_open_port(51515)

    # The seeded entry must set up against the pre-paired simulator. The
    # clock sensors only exist when clock sync is enabled (the 1.9.0/1.10.0
    # regression surface), so their presence in the entity registry proves
    # the sensor platform completed setup; connectivity proves the entry set
    # up. "Setting up jura" is an INFO line the journal never carries
    # (WARNING+ only), so the registry is the reliable gate.
    machine.wait_until_succeeds(
        "grep -q jura_vm_sim_clock_sync_status /var/lib/hass/.storage/core.entity_registry"
    )
    machine.succeed("grep -q jura_vm_sim_clock_last_check /var/lib/hass/.storage/core.entity_registry")
    machine.succeed("grep -q jura_vm_sim_connectivity /var/lib/hass/.storage/core.entity_registry")

    # PR #37 regression class: a platform setup raising (e.g. the clock
    # status sensor writing state before HA attaches it) aborts the whole
    # sensor platform, so no clock sensor registers and the wait above fails.
    machine.fail("journalctl -u home-assistant.service | grep -q 'Error while setting up jura platform'")
  '';
}
