"""Sensor platform tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, time, timezone
from unittest.mock import MagicMock

from custom_components.jura import sensor as jura_sensor
from custom_components.jura.clock import ClockReading, ClockSyncStatus
from custom_components.jura.const import COUNTER_KEYS, DOMAIN, PERCENT_KEYS, STATE_IDLE
from custom_components.jura.coordinator import HANDSHAKE_STATE_OFFLINE
from custom_components.jura.sensor import (
    BrewCounterSensor,
    BrewProgressSensor,
    BrewTotalSensor,
    CounterSensor,
    JuraClockLastCheck,
    JuraClockSyncStatus,
    MachineTypeSensor,
    PercentSensor,
    StateSensor,
)
from homeassistant.const import EntityCategory


def _make_coordinator(snapshot):
    coordinator = MagicMock()
    coordinator.data = snapshot
    return coordinator


def test_state_sensor_priority(sample_snapshot, fake_config_entry):
    sensor = StateSensor(_make_coordinator(sample_snapshot), fake_config_entry)
    # heating_up is the only active alert in sample_snapshot
    assert sensor.native_value == "heating_up"


def test_state_sensor_priority_picks_first_match(fake_config_entry, sample_snapshot):
    from dataclasses import replace

    multi = replace(sample_snapshot, active_alerts=("coffee_ready", "fill_water", "please_wait"))
    sensor = StateSensor(_make_coordinator(multi), fake_config_entry)
    # please_wait wins over fill_water wins over coffee_ready (per STATE_PRIORITY)
    assert sensor.native_value == "please_wait"


def test_state_sensor_idle_when_no_alerts(empty_snapshot, fake_config_entry):
    sensor = StateSensor(_make_coordinator(empty_snapshot), fake_config_entry)
    assert sensor.native_value == STATE_IDLE


def test_state_sensor_none_without_data(fake_config_entry):
    coordinator = _make_coordinator(None)
    coordinator.brew_pending = False
    sensor = StateSensor(coordinator, fake_config_entry)
    assert sensor.native_value is None
    # Poll-health keys stay present even without a snapshot; the MagicMock
    # coordinator's own attributes ride through unchanged.
    attrs = sensor.extra_state_attributes
    assert set(attrs) == {
        "last_successful_update",
        "last_poll_success",
        "brew_ready",
        "brew_blocker",
        "brewing",
        "blocked_products",
        "blocking_alerts",
    }
    assert attrs["last_poll_success"] is sensor.coordinator.last_poll_success
    # No snapshot: nothing can be brewed, and nothing is brewing.
    assert attrs["brew_ready"] is False
    assert attrs["brewing"] is False
    assert attrs["blocked_products"] == []
    assert attrs["blocking_alerts"] == []


def test_state_sensor_attributes_include_snapshot(sample_snapshot, fake_config_entry):
    sensor = StateSensor(_make_coordinator(sample_snapshot), fake_config_entry)
    attrs = sensor.extra_state_attributes
    assert attrs["active_alerts"] == ["heating_up"]
    assert attrs["counters"]["cleaning"] == 21
    assert attrs["percents"]["filter_change"] is None


def test_counter_sensors_created_for_each_key(sample_snapshot, fake_config_entry):
    coordinator = _make_coordinator(sample_snapshot)
    for key in COUNTER_KEYS:
        s = CounterSensor(coordinator, fake_config_entry, key)
        assert s.native_value == sample_snapshot.counters[key]
        assert s.unique_id.endswith(f"counter_{key}")


def test_counter_sensor_none_without_data(fake_config_entry):
    s = CounterSensor(_make_coordinator(None), fake_config_entry, "cleaning")
    assert s.native_value is None


def test_counter_sensor_unreported_key_is_available_as_none(sample_snapshot, fake_config_entry):
    """A machine that reports only four counters: the missing key yields
    None (entity unavailable), NOT a wrong zero."""
    snap = replace(sample_snapshot, counters={k: v for k, v in sample_snapshot.counters.items() if k != "cappu_clean"})
    s = CounterSensor(_make_coordinator(snap), fake_config_entry, "cappu_clean")
    assert s.native_value is None
    # the reported ones still read through
    ok = CounterSensor(_make_coordinator(snap), fake_config_entry, "cleaning")
    assert ok.native_value == 21


def test_brew_progress_sensor_state_and_attrs(sample_snapshot, fake_config_entry):
    progress = {"state": "ENJOY", "percent": 100, "product": "espresso"}
    snap = replace(sample_snapshot, progress=progress)
    s = BrewProgressSensor(_make_coordinator(snap), fake_config_entry)
    assert s.native_value == "ENJOY"
    assert s.extra_state_attributes == progress
    assert s.unique_id.endswith("brew_progress")


def test_brew_progress_sensor_none_without_progress(sample_snapshot, fake_config_entry):
    s = BrewProgressSensor(_make_coordinator(sample_snapshot), fake_config_entry)
    assert s.native_value is None
    assert s.extra_state_attributes == {}


def test_percent_sensor_translates_absent_to_none(sample_snapshot, fake_config_entry):
    coordinator = _make_coordinator(sample_snapshot)
    s_filter = PercentSensor(coordinator, fake_config_entry, "filter_change")
    assert s_filter.native_value is None  # raw 0xFF -> None
    s_clean = PercentSensor(coordinator, fake_config_entry, "cleaning")
    assert s_clean.native_value == 80


def test_percent_sensor_full_set(sample_snapshot, fake_config_entry):
    coordinator = _make_coordinator(sample_snapshot)
    for key in PERCENT_KEYS:
        s = PercentSensor(coordinator, fake_config_entry, key)
        assert s.unique_id.endswith(f"percent_{key}")
        assert s.native_unit_of_measurement == "%"


# ---------------------------------------------------------------------------
# Naming + entity_category (device-card grouping)
# ---------------------------------------------------------------------------


def test_state_sensor_uses_status_translation_key(fake_config_entry, sample_snapshot):
    s = StateSensor(_make_coordinator(sample_snapshot), fake_config_entry)
    # Names are resolved by HA from translation strings; the entity only
    # carries has_entity_name + the translation key.
    assert s._attr_has_entity_name is True
    assert s._attr_translation_key == "status"
    assert s.entity_category is None


def test_counter_sensor_is_diagnostic_with_per_key_translation(sample_snapshot, fake_config_entry):
    s = CounterSensor(_make_coordinator(sample_snapshot), fake_config_entry, "cleaning")
    assert s.entity_category == EntityCategory.DIAGNOSTIC
    assert s._attr_translation_key == "counter_cleaning"


def test_percent_sensor_is_default_category_with_per_key_translation(sample_snapshot, fake_config_entry):
    s = PercentSensor(_make_coordinator(sample_snapshot), fake_config_entry, "descale")
    assert s.entity_category is None
    assert s._attr_translation_key == "percent_descale"


def test_brew_counter_uses_placeholder_for_product(sample_snapshot, fake_config_entry):
    s = BrewCounterSensor(_make_coordinator(sample_snapshot), fake_config_entry, "double_espresso")
    assert s.entity_category is None
    assert s._attr_translation_key == "brew_counter"
    # Underscores in the recipe code become spaces in the placeholder value.
    assert s._attr_translation_placeholders == {"product": "double espresso"}


def test_brew_total_uses_brew_total_translation_key(sample_snapshot, fake_config_entry):
    s = BrewTotalSensor(_make_coordinator(sample_snapshot), fake_config_entry)
    assert s.entity_category is None
    assert s._attr_translation_key == "brew_total"


def test_machine_type_is_diagnostic(sample_snapshot, fake_config_entry):
    s = MachineTypeSensor(_make_coordinator(sample_snapshot), fake_config_entry)
    assert s.entity_category == EntityCategory.DIAGNOSTIC


# ---------------------------------------------------------------------------
# Brew counters
# ---------------------------------------------------------------------------


def test_brew_counter_reports_per_product_count(sample_snapshot, fake_config_entry):
    coordinator = _make_coordinator(sample_snapshot)
    espresso = BrewCounterSensor(coordinator, fake_config_entry, "espresso")
    coffee = BrewCounterSensor(coordinator, fake_config_entry, "coffee")
    assert espresso.native_value == 412
    assert coffee.native_value == 287
    assert espresso.unique_id.endswith("brews_espresso")
    assert espresso.native_unit_of_measurement == "brews"


def test_brew_counter_none_for_unknown_product(sample_snapshot, fake_config_entry):
    coordinator = _make_coordinator(sample_snapshot)
    s = BrewCounterSensor(coordinator, fake_config_entry, "ristretto")
    assert s.native_value is None


def test_brew_counter_none_without_data(fake_config_entry):
    s = BrewCounterSensor(_make_coordinator(None), fake_config_entry, "espresso")
    assert s.native_value is None


def test_brew_total_sensor_reports_total(sample_snapshot, fake_config_entry):
    s = BrewTotalSensor(_make_coordinator(sample_snapshot), fake_config_entry)
    assert s.native_value == 809
    assert s.unique_id.endswith("brews_total")


def test_brew_total_zero_on_machines_without_statistics(empty_snapshot, fake_config_entry):
    """A successful poll whose statistics bank reads empty is a real 0."""
    s = BrewTotalSensor(_make_coordinator(empty_snapshot), fake_config_entry)
    assert s.native_value == 0


def test_brew_total_available_and_keeps_value_when_offline(sample_snapshot, fake_config_entry):
    """OFFLINE snapshot: entity keeps rendering the last-known total —
    the anti-0-spike invariant for total_increasing counters."""
    offline = replace(sample_snapshot, handshake_state=HANDSHAKE_STATE_OFFLINE)
    s = BrewTotalSensor(_make_coordinator(offline), fake_config_entry)
    assert s.available is True
    assert s.native_value == 809


def test_brew_counter_available_and_keeps_value_when_offline(sample_snapshot, fake_config_entry):
    offline = replace(sample_snapshot, handshake_state=HANDSHAKE_STATE_OFFLINE)
    s = BrewCounterSensor(_make_coordinator(offline), fake_config_entry, "espresso")
    assert s.available is True
    assert s.native_value == 412


def test_setup_entry_spawns_brew_sensors_when_machine_comes_online(fake_config_entry, empty_snapshot, sample_snapshot):
    """Regression: when first poll returns an offline/empty snapshot,
    BrewCounterSensor entities must still be created later, once the
    machine wakes up and product names start arriving."""
    coordinator = _make_coordinator(empty_snapshot)
    listeners: list = []
    coordinator.async_add_listener = lambda cb, context=None: listeners.append(cb) or (lambda: listeners.remove(cb))

    hass = MagicMock()
    hass.data = {DOMAIN: {fake_config_entry.entry_id: coordinator}}

    added: list = []

    def _async_add_entities(it):
        added.extend(it)

    asyncio.run(jura_sensor.async_setup_entry(hass, fake_config_entry, _async_add_entities))

    assert not [e for e in added if isinstance(e, BrewCounterSensor)]

    coordinator.data = sample_snapshot
    for cb in listeners:
        cb()

    products = {e._product for e in added if isinstance(e, BrewCounterSensor)}
    assert products == set(sample_snapshot.brews)

    # Subsequent identical updates don't re-add the same sensors.
    added_before = len(added)
    for cb in listeners:
        cb()
    assert len(added) == added_before


# ---------------------------------------------------------------------------
# Machine type
# ---------------------------------------------------------------------------


def test_machine_type_sensor_shows_friendly_name(sample_snapshot, fake_config_entry):
    s = MachineTypeSensor(_make_coordinator(sample_snapshot), fake_config_entry)
    assert s.native_value == "S8 (EB)"
    attrs = s.extra_state_attributes
    assert attrs["machine_type"] == "EF1091"
    assert attrs["machine_type_name"] == "S8 (EB)"


def test_machine_type_sensor_falls_back_to_code_without_friendly(sample_snapshot, fake_config_entry):
    snap = replace(sample_snapshot, machine_type_name=None)
    s = MachineTypeSensor(_make_coordinator(snap), fake_config_entry)
    assert s.native_value == "EF1091"


def test_machine_type_sensor_shows_unconfigured_when_unset(empty_snapshot, fake_config_entry):
    s = MachineTypeSensor(_make_coordinator(empty_snapshot), fake_config_entry)
    assert s.native_value == "unconfigured"


def test_machine_type_sensor_none_without_data(fake_config_entry):
    s = MachineTypeSensor(_make_coordinator(None), fake_config_entry)
    assert s.native_value is None
    assert s.extra_state_attributes == {}


# ---------------------------------------------------------------------------
# Clock synchronization diagnostics
# ---------------------------------------------------------------------------


def test_clock_sync_status_sensor_maps_result(fake_config_entry):
    reading = ClockReading(time(9, 20), date(2026, 11, 6), (), datetime(2026, 11, 6, 9, 20, 10, tzinfo=timezone.utc))
    coordinator = MagicMock()
    coordinator.clock_sync_status = ClockSyncStatus("synchronized", reading)
    s = JuraClockSyncStatus(coordinator, fake_config_entry)
    assert s.native_value == "synchronized"
    assert s.extra_state_attributes == {
        "jura_time": "09:20",
        "checked_at": "2026-11-06T09:20:10+00:00",
    }
    assert s.entity_category == EntityCategory.DIAGNOSTIC
    assert s.available is True


def test_clock_sync_status_sensor_reports_detail_without_reading(fake_config_entry):
    coordinator = MagicMock()
    coordinator.clock_sync_status = ClockSyncStatus("failed", detail="The JURA clock did not pass the running check")
    s = JuraClockSyncStatus(coordinator, fake_config_entry)
    assert s.native_value == "failed"
    assert s.extra_state_attributes == {"detail": "The JURA clock did not pass the running check"}


def test_clock_sync_status_sensor_only_writes_on_coordinator_update(fake_config_entry, monkeypatch):
    coordinator = MagicMock()
    coordinator.clock_sync_status = ClockSyncStatus()
    write_state = MagicMock()
    monkeypatch.setattr(JuraClockSyncStatus, "async_write_ha_state", write_state)

    # HA attaches the entity after construction, so an early state write would fail setup.
    s = JuraClockSyncStatus(coordinator, fake_config_entry)
    assert s.native_value == "not_run"
    write_state.assert_not_called()

    coordinator.clock_sync_status = ClockSyncStatus("synchronized")
    s._handle_coordinator_update()
    assert s.native_value == "synchronized"
    write_state.assert_called_once_with()


def test_clock_last_check_sensor_tracks_coordinator(fake_config_entry):
    checked = datetime(2026, 11, 6, 9, 20, 10, tzinfo=timezone.utc)
    coordinator = MagicMock()
    coordinator.clock_last_check = None
    s = JuraClockLastCheck(coordinator, fake_config_entry)
    assert s.native_value is None
    s.async_write_ha_state = MagicMock()
    coordinator.clock_last_check = checked
    s._handle_coordinator_update()
    assert s.native_value == checked
    s.async_write_ha_state.assert_called_once()
    assert s.entity_category == EntityCategory.DIAGNOSTIC
