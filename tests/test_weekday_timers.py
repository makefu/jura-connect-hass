"""Weekday timer safety and real wire round trips."""

import dataclasses
from datetime import UTC, time
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError
from jura_connect.simulator import SimulatorConfig, run_in_thread

from custom_components.jura.backends.base import JuraBackendError, MachineSnapshot
from custom_components.jura.backends.jura import JuraConnectBackend
from custom_components.jura.const import CONF_CONN_ID, CONF_HOST, CONF_MACHINE_TYPE, CONF_RETAIN_WHEN_OFFLINE
from custom_components.jura.coordinator import HANDSHAKE_STATE_OFFLINE, JuraCoordinator, weekday_timers_enabled
from custom_components.jura.switch import WeekdayTimerSwitch
from custom_components.jura.time import WeekdayTimerTime
from custom_components.jura.timers import CONF_WEEKDAY_TIMERS, TIMER_SLOTS, TimerSlot, TimerUpdate

RAW = dict(
    zip(
        TIMER_SLOTS,
        (
            "24061E8000",
            "24061E8000",
            "2406328000",
            "2406328000",
            "2406328000",
            "2407288000",
            "2407288000",
            "2480008000",
        ),
        strict=True,
    )
)


def timer_entry(model="EF566", enabled=True, retain=True):
    return ConfigEntry(
        data={CONF_HOST: "127.0.0.1", CONF_CONN_ID: "giga", CONF_MACHINE_TYPE: model},
        options={CONF_WEEKDAY_TIMERS: enabled, "session_cooldown_seconds": 0, CONF_RETAIN_WHEN_OFFLINE: retain},
    )


def snapshot(timers):
    return MachineSnapshot("127.0.0.1", "giga", "CORRECT", (), timers=timers)


def test_slot_codec_and_minute_precision():
    raw = "240000173B"
    slot = TimerSlot.parse(raw)
    assert slot.on == time(0) and slot.off == time(23, 59)
    assert slot.with_on(None).encode() == "248000173B"
    assert slot.with_on(time(6, 35)).encode() == "240623173B"
    for malformed in ("", "240623", "2206238000", "2480018000", "2418008000", "24063C8000"):
        with pytest.raises(ValueError):
            TimerSlot.parse(malformed)
    for invalid in (time(6, 35, 1), time(6, 35, tzinfo=UTC)):
        with pytest.raises(ValueError):
            slot.with_on(invalid).encode()


@pytest.mark.parametrize("model", ["EF566", "EF1065"])
async def test_wire_roundtrip_keeps_other_days_and_switch_off(model):
    raw = {**RAW, "14": "24061E1405"}  # The existing 20:05 switch-off must survive.
    config = SimulatorConfig(require_user_accept=False, allow_setting_writes=True)
    config.settings.update(raw)
    with run_in_thread(config) as sim:
        backend = JuraConnectBackend(*sim.address, conn_id="timer-test", machine_type=model, weekday_timers=True)
        await backend.pair()
        assert (await backend.fetch()).timers["14"] == TimerSlot(time(6, 30), time(20, 5))
        await backend.update_timer("14", "set_time", time(6, 35))
        assert {s: config.settings[s] for s in TIMER_SLOTS} == {**raw, "14": "2406231405"}
        disabled = await backend.update_timer("14", "disable", None)
        assert disabled.previous_on == time(6, 35) and config.settings["14"] == "2480001405"
        await backend.update_timer("14", "set_time", time(6, 40))
        assert config.settings["14"] == "2480001405"
        await backend.update_timer("14", "enable", time(6, 40))
        assert {s: config.settings[s] for s in TIMER_SLOTS} == {**raw, "14": "2406281405"}
        config.settings["1B"] = "2407008000"
        with pytest.raises(JuraBackendError, match="all-days"):
            await backend.update_timer("14", "disable", None)
        assert config.settings["14"] == "2406281405"


@pytest.mark.parametrize(
    "model,enabled,expected",
    [
        ("EF566", True, True),
        ("EF1065", True, True),
        ("EF1065", False, False),
        ("EF1091", True, False),
    ],
)
def test_timers_need_the_option_on_a_library_supported_profile(model, enabled, expected):
    assert weekday_timers_enabled(timer_entry(model, enabled)) is expected
    backend = JuraConnectBackend("127.0.0.1", conn_id="timer-test", machine_type=model, weekday_timers=enabled)
    assert backend.weekday_timers is expected


@pytest.mark.parametrize(
    "model,enabled,slot",
    [
        ("EF1091", True, "14"),
        ("EF566", False, "14"),
        ("EF566", True, "1B"),
        ("EF566", True, "05"),
        ("EF566", True, "06"),
    ],
)
async def test_wrong_model_disabled_feature_and_nonweekday_addresses_never_connect(monkeypatch, model, enabled, slot):
    backend = JuraConnectBackend("127.0.0.1", conn_id="timer-test", machine_type=model, weekday_timers=enabled)
    connect = MagicMock()
    monkeypatch.setattr(backend, "_make_client", connect)
    with pytest.raises(JuraBackendError, match="not enabled"):
        await backend.update_timer(slot, "enable", time(6, 35))
    connect.assert_not_called()


async def test_library_timer_failure_invalidates_the_backend_result(monkeypatch):
    backend = JuraConnectBackend("127.0.0.1", conn_id="timer-test", machine_type="EF566", weekday_timers=True)
    client = MagicMock()
    client.connect.return_value.state = "CORRECT"
    client.read_weekday_timers.return_value = {slot: TimerSlot.parse(value) for slot, value in RAW.items()}
    client.set_weekday_timer.side_effect = ValueError("Machine timer readback unconfirmed")
    monkeypatch.setattr(backend, "_make_client", lambda: client)
    with pytest.raises(JuraBackendError, match="readback unconfirmed"):
        await backend.update_timer("14", "set_time", time(6, 35))
    client.set_weekday_timer.assert_called_once_with("monday", time(6, 35))
    client.close.assert_called_once()


async def test_unsupported_timer_reply_does_not_break_regular_poll():
    config = SimulatorConfig(require_user_accept=False, allow_setting_writes=True)
    config.settings.update({**RAW, "1A": "bad"})
    with run_in_thread(config) as sim:
        backend = JuraConnectBackend(*sim.address, conn_id="timer-test", machine_type="EF566", weekday_timers=True)
        await backend.pair()
        result = await backend.fetch()
        assert result.handshake_state == "CORRECT"
        assert result.timers == {}
        assert result.counters


async def test_staged_time_survives_reload_and_invalidates_stale_snapshot():
    entry = timer_entry()
    backend = MagicMock()
    backend.update_timer = AsyncMock()
    c = JuraCoordinator(MagicMock(), entry, backend=backend)
    await c.async_load_timer_times()
    timers = {slot: TimerSlot.parse(raw) for slot, raw in RAW.items()}
    timers["14"] = TimerSlot(None, time(20, 5))
    c.data = snapshot(timers)
    c.last_poll_success = True
    c.last_update_success = True
    clock = WeekdayTimerTime(c, entry, "monday")
    switch = WeekdayTimerSwitch(c, entry, "monday")
    c.async_add_listener(clock._handle_coordinator_update)
    c.async_add_listener(switch._handle_coordinator_update)
    assert clock.available and switch.is_on is False and clock.native_value is None
    with pytest.raises(HomeAssistantError) as exc:
        await switch.async_turn_on()
    assert exc.value.translation_key == "timer_enable_without_time"
    backend.update_timer.assert_not_awaited()

    backend.update_timer.return_value = TimerUpdate(timers, None)
    await clock.async_set_value(time(7, 15))
    backend.update_timer.assert_awaited_once_with("14", "set_time", time(7, 15))
    assert clock.native_value == time(7, 15) and switch.is_on is False
    restored = JuraCoordinator(c.hass, entry, backend=backend)
    await restored.async_load_timer_times()
    assert restored.timer_times["14"] == time(7, 15)

    backend.update_timer.return_value = TimerUpdate({**timers, "14": TimerSlot(time(7, 15), time(20, 5))}, None)
    await switch.async_turn_on()
    backend.update_timer.assert_awaited_with("14", "enable", time(7, 15))
    assert switch.is_on and clock.native_value == time(7, 15)

    backend.update_timer.side_effect = JuraBackendError("readback not confirmed")
    with pytest.raises(HomeAssistantError, match="timer_failed") as exc:
        await switch.async_turn_off()
    assert exc.value.translation_key == "timer_failed"
    assert not clock.available and not switch.available and not c.data.timers
    with pytest.raises(HomeAssistantError, match="timer_unavailable"):
        await switch.async_turn_on()

    # The cleared block stays hidden through a failed poll on top: only a
    # fresh, complete timer read brings the controls back.
    c.last_poll_success = False
    assert not clock.available and not switch.available


async def timer_controls(entry):
    backend = MagicMock()
    backend.update_timer = AsyncMock()
    c = JuraCoordinator(MagicMock(), entry, backend=backend)
    await c.async_load_timer_times()
    c.data = snapshot({slot: TimerSlot.parse(raw) for slot, raw in RAW.items()})
    c.last_poll_success = True
    c.last_update_success = True
    clock, switch = WeekdayTimerTime(c, entry, "monday"), WeekdayTimerSwitch(c, entry, "monday")
    c.async_add_listener(clock._handle_coordinator_update)
    c.async_add_listener(switch._handle_coordinator_update)
    return c, backend, clock, switch


async def test_failed_poll_keeps_showing_the_last_read_but_refuses_changes():
    # A failed poll keeps the previous snapshot, timer block included
    # (pdecat saw ~11 a day on a GIGA 10). The controls keep showing it like
    # every other entity, and only writes wait for a fresh read.
    c, backend, clock, switch = await timer_controls(timer_entry())
    assert switch.is_on and clock.native_value == time(6, 30)
    c.last_poll_success = False
    assert clock.available and switch.available
    assert switch.is_on and clock.native_value == time(6, 30)
    with pytest.raises(HomeAssistantError, match="timer_unavailable"):
        await switch.async_turn_off()
    with pytest.raises(HomeAssistantError, match="timer_unavailable"):
        await clock.async_set_value(time(6, 45))
    backend.update_timer.assert_not_awaited()

    # Past the tolerated blips the snapshot turns OFFLINE, still holding the block.
    c.data = dataclasses.replace(c.data, handshake_state=HANDSHAKE_STATE_OFFLINE)
    assert clock.available and switch.available

    c.last_poll_success = True
    c.data = dataclasses.replace(c.data, handshake_state="CORRECT")
    backend.update_timer.return_value = TimerUpdate({**c.data.timers, "14": TimerSlot(None, None)}, time(6, 30))
    await switch.async_turn_off()
    backend.update_timer.assert_awaited_once_with("14", "disable", None)
    assert switch.is_on is False and clock.native_value == time(6, 30)


@pytest.mark.parametrize("retain,expected_available", [(True, True), (False, False)])
async def test_offline_timer_controls_follow_the_retain_option(retain, expected_available):
    c, _, clock, switch = await timer_controls(timer_entry(retain=retain))
    c.last_poll_success = False
    c.data = dataclasses.replace(c.data, handshake_state=HANDSHAKE_STATE_OFFLINE)
    assert clock.available is expected_available and switch.available is expected_available
