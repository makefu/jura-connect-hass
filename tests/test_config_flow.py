"""Config-flow tests covering the user-choice / discovery / manual / pair graph."""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.data_entry_flow import AbortFlow

from custom_components.jura import config_flow as config_flow_module
from custom_components.jura.backends.base import JuraAuthError, JuraBackendError
from custom_components.jura.config_flow import (
    MODE_DISCOVERY,
    MODE_MANUAL,
    JuraConfigFlow,
)
from custom_components.jura.const import (
    CONF_AUTH_HASH,
    CONF_CONN_ID,
    CONF_HOST,
    CONF_MACHINE_TYPE,
    CONF_PIN,
    CONF_PORT,
    CONF_SESSION_COOLDOWN_SECONDS,
    MACHINE_TYPE_NONE,
    SELECTION_MANUAL,
)


@pytest.fixture
def flow() -> JuraConfigFlow:
    return JuraConfigFlow()


# ---------------------------------------------------------------------------
# Step 1: user-choice
# ---------------------------------------------------------------------------


async def test_user_step_shows_mode_choice(flow):
    result = await flow.async_step_user()
    assert result["type"] == "form"
    assert result["step_id"] == "user"


async def test_user_step_discovery_choice_runs_discovery(flow, discovered_machines):
    async def fake_discover():
        return discovered_machines

    with patch("custom_components.jura.config_flow.discover_machines", fake_discover):
        # First call: progress (task not yet awaited)
        result = await flow.async_step_user({"mode": MODE_DISCOVERY})
        assert result["type"] == "progress"
        # Drive the task to completion, then re-enter the progress step.
        await result["progress_task"]
        result = await flow.async_step_discovery_progress()
        assert result["type"] == "progress_done"
        assert result["next_step_id"] == "select"


async def test_user_step_manual_choice_goes_to_manual_form(flow):
    result = await flow.async_step_user({"mode": MODE_MANUAL})
    assert result["type"] == "form"
    assert result["step_id"] == "manual"


# ---------------------------------------------------------------------------
# Step 2a: discovery progress
# ---------------------------------------------------------------------------


async def test_discovery_progress_finds_machines(flow, discovered_machines):
    async def fake_discover():
        return discovered_machines

    with patch("custom_components.jura.config_flow.discover_machines", fake_discover):
        first = await flow.async_step_discovery_progress()
        assert first["type"] == "progress"
        await first["progress_task"]
        second = await flow.async_step_discovery_progress()
        assert second["type"] == "progress_done"
        assert second["next_step_id"] == "select"
        assert flow._discovered == discovered_machines


async def test_discovery_progress_no_machines_routes_to_no_machines_found(flow):
    async def fake_discover():
        return []

    with patch("custom_components.jura.config_flow.discover_machines", fake_discover):
        first = await flow.async_step_discovery_progress()
        await first["progress_task"]
        second = await flow.async_step_discovery_progress()
        assert second["next_step_id"] == "no_machines_found"


async def test_discovery_progress_exception_routes_to_manual(flow):
    async def boom():
        raise RuntimeError("network down")

    with patch("custom_components.jura.config_flow.discover_machines", boom):
        first = await flow.async_step_discovery_progress()
        # Drive the failing task to completion (await captures the exception).
        try:
            await first["progress_task"]
        except RuntimeError:
            pass
        second = await flow.async_step_discovery_progress()
        assert second["next_step_id"] == "manual"


async def test_no_machines_found_advances_to_manual(flow):
    result = await flow.async_step_no_machines_found()
    assert result["type"] == "form"
    assert result["step_id"] == "no_machines_found"

    result = await flow.async_step_no_machines_found({})
    assert result["step_id"] == "manual"


# ---------------------------------------------------------------------------
# Step 2b: select
# ---------------------------------------------------------------------------


async def test_select_picking_discovered_starts_pair(flow, discovered_machines):
    flow._discovered = discovered_machines

    backend = MagicMock()
    backend.pair = AsyncMock(return_value="a" * 64)
    with patch("custom_components.jura.config_flow.JuraConnectBackend", return_value=backend):
        result = await flow.async_step_select({"address": "192.0.2.10"})
    assert result["type"] == "progress"
    assert result["step_id"] == "pair_progress"
    assert flow._connection[CONF_HOST] == "192.0.2.10"


async def test_select_manual_option_routes_to_manual(flow, discovered_machines):
    flow._discovered = discovered_machines
    result = await flow.async_step_select({"address": SELECTION_MANUAL})
    assert result["step_id"] == "manual"


async def test_select_form_lists_discovered_plus_manual_fallback(flow, discovered_machines):
    flow._discovered = discovered_machines
    result = await flow.async_step_select()
    assert result["type"] == "form"
    assert result["step_id"] == "select"


# ---------------------------------------------------------------------------
# Step 3: manual
# ---------------------------------------------------------------------------


async def test_manual_step_collects_connection_and_starts_pair(flow):
    backend = MagicMock()
    backend.pair = AsyncMock(return_value="a" * 64)
    with patch("custom_components.jura.config_flow.JuraConnectBackend", return_value=backend):
        result = await flow.async_step_manual(
            {
                CONF_HOST: "192.0.2.30",
                CONF_PORT: 51515,
                CONF_PIN: "",
                CONF_CONN_ID: "homeassistant-abcdef",
            }
        )
    assert result["type"] == "progress"
    assert result["step_id"] == "pair_progress"
    assert flow._connection[CONF_HOST] == "192.0.2.30"


async def test_manual_setup_of_a_configured_connection_aborts_before_pairing(flow, fake_hass):
    """Pairing first would make the machine issue a new hash, leaving the existing entry's stale."""
    fake_hass.config_entries.add(ConfigEntry(entry_id="existing", unique_id="192.0.2.30|homeassistant-abcdef"))
    flow.hass = fake_hass

    with (
        patch("custom_components.jura.config_flow.JuraConnectBackend") as factory,
        pytest.raises(AbortFlow, match="already_configured"),
    ):
        await flow.async_step_manual(
            {CONF_HOST: "192.0.2.30", CONF_PORT: 51515, CONF_PIN: "", CONF_CONN_ID: "homeassistant-abcdef"}
        )

    factory.assert_not_called()


async def test_the_same_connection_name_under_another_host_aborts_before_pairing(flow, fake_hass):
    """Entity unique IDs come from the connection name alone, so a host spelling or a new DHCP
    address is not a new connection: pairing would stale the existing entry, and every entity
    of the new one would clash with it."""
    fake_hass.config_entries.add(
        ConfigEntry(
            entry_id="existing",
            unique_id="192.0.2.30|homeassistant-abcdef",
            data={CONF_HOST: "192.0.2.30", CONF_CONN_ID: "homeassistant-abcdef"},
        )
    )
    flow.hass = fake_hass

    with patch("custom_components.jura.config_flow.JuraConnectBackend") as factory:
        result = await flow.async_step_manual(
            {CONF_HOST: "jura.local", CONF_PORT: 51515, CONF_PIN: "", CONF_CONN_ID: "Homeassistant_ABCDEF"}
        )

    assert result["type"] == "abort"
    assert result["reason"] == "conn_id_configured"
    factory.assert_not_called()


async def test_same_machine_under_another_connection_name_still_pairs(flow, fake_hass):
    fake_hass.config_entries.add(ConfigEntry(entry_id="existing", unique_id="192.0.2.30|homeassistant-abcdef"))
    flow.hass = fake_hass
    backend = MagicMock()
    backend.pair = AsyncMock(return_value="a" * 64)

    with patch("custom_components.jura.config_flow.JuraConnectBackend", return_value=backend):
        result = await flow.async_step_manual(
            {CONF_HOST: "192.0.2.30", CONF_PORT: 51515, CONF_PIN: "", CONF_CONN_ID: "homeassistant-other"}
        )
        await result["progress_task"]

    assert result["step_id"] == "pair_progress"
    backend.pair.assert_awaited_once()


# ---------------------------------------------------------------------------
# Step 4: pair progress + result handling
# ---------------------------------------------------------------------------


async def _drive_pair(flow, backend_factory):
    """Run pair_progress through the spinner -> task completion -> done flow."""
    with patch("custom_components.jura.config_flow.JuraConnectBackend", side_effect=backend_factory):
        first = await flow.async_step_pair_progress()
        if first["type"] == "progress":
            try:
                await first["progress_task"]
            except Exception:
                pass
        return await flow.async_step_pair_progress()


async def test_pair_progress_success_advances_to_machine_type(flow):
    flow._connection = {
        CONF_HOST: "192.0.2.10",
        CONF_PORT: 51515,
        CONF_PIN: "",
        CONF_CONN_ID: "homeassistant-test",
    }

    def factory(**_kw):
        backend = MagicMock()
        backend.pair = AsyncMock(return_value="a" * 64)
        return backend

    result = await _drive_pair(flow, factory)
    assert result["type"] == "progress_done"
    assert result["next_step_id"] == "machine_type"
    assert flow._auth_hash == "a" * 64


async def test_finish_step_creates_entry(flow):
    flow._connection = {
        CONF_HOST: "192.0.2.10",
        CONF_PORT: 51515,
        CONF_PIN: "",
        CONF_CONN_ID: "homeassistant-test",
        CONF_MACHINE_TYPE: "EF1091",
    }
    flow._auth_hash = "a" * 64
    result = await flow.async_step_finish()
    assert result["type"] == "create_entry"
    assert result["data"][CONF_AUTH_HASH] == "a" * 64
    assert result["data"][CONF_HOST] == "192.0.2.10"
    assert result["data"][CONF_MACHINE_TYPE] == "EF1091"


# ---------------------------------------------------------------------------
# machine_type step
# ---------------------------------------------------------------------------


async def test_machine_type_step_form_lists_options(flow):
    flow._connection = {
        CONF_HOST: "192.0.2.10",
        CONF_PORT: 51515,
        CONF_PIN: "",
        CONF_CONN_ID: "homeassistant-test",
    }
    result = await flow.async_step_machine_type()
    assert result["type"] == "form"
    assert result["step_id"] == "machine_type"


async def test_machine_type_step_uses_auto_detected_default(flow):
    flow._connection = {
        CONF_HOST: "192.0.2.10",
        CONF_PORT: 51515,
        CONF_PIN: "",
        CONF_CONN_ID: "homeassistant-test",
    }
    flow._auto_machine_type = "EF1091"
    result = await flow.async_step_machine_type()
    assert result["description_placeholders"]["detected"] == "EF1091"


async def test_machine_type_step_submission_advances_to_finish(flow):
    flow._connection = {
        CONF_HOST: "192.0.2.10",
        CONF_PORT: 51515,
        CONF_PIN: "",
        CONF_CONN_ID: "homeassistant-test",
    }
    flow._auth_hash = "a" * 64
    result = await flow.async_step_machine_type({CONF_MACHINE_TYPE: "EF1091"})
    assert result["type"] == "create_entry"
    assert result["data"][CONF_MACHINE_TYPE] == "EF1091"


async def test_machine_type_step_baseline_sets_none(flow):
    flow._connection = {
        CONF_HOST: "192.0.2.10",
        CONF_PORT: 51515,
        CONF_PIN: "",
        CONF_CONN_ID: "homeassistant-test",
    }
    flow._auth_hash = "a" * 64
    result = await flow.async_step_machine_type({CONF_MACHINE_TYPE: MACHINE_TYPE_NONE})
    assert result["type"] == "create_entry"
    assert result["data"][CONF_MACHINE_TYPE] is None


@pytest.mark.parametrize(
    ("err", "expected_code"),
    [
        (JuraAuthError("pairing timed out: no @hp4/@hp5 reply within 60.0s"), "pairing_timeout"),
        (JuraAuthError("pairing rejected: ABORTED"), "pairing_aborted"),
        (JuraAuthError("pairing rejected: WRONG_PIN"), "wrong_pin"),
        (JuraAuthError("pairing rejected: WRONG_HASH"), "wrong_hash"),
        (JuraAuthError("pairing rejected: SOMETHING_ELSE"), "pairing_rejected"),
        (JuraBackendError("connection refused"), "cannot_connect"),
        (RuntimeError("unexpected"), "unknown"),
    ],
)
async def test_pair_progress_classifies_errors(flow, err, expected_code):
    flow._connection = {
        CONF_HOST: "192.0.2.10",
        CONF_PORT: 51515,
        CONF_PIN: "",
        CONF_CONN_ID: "homeassistant-test",
    }

    def factory(**_kw):
        backend = MagicMock()
        backend.pair = AsyncMock(side_effect=err)
        return backend

    result = await _drive_pair(flow, factory)
    assert result["type"] == "progress_done"
    assert result["next_step_id"] == "pair_failed"
    assert flow._last_error_code == expected_code
    assert flow._last_error_message  # non-empty


async def test_pair_failed_form_surfaces_error_message(flow):
    flow._connection = {CONF_HOST: "192.0.2.10"}
    flow._last_error_code = "pairing_timeout"
    flow._last_error_message = "no @hp4/@hp5 reply within 60.0s"
    result = await flow.async_step_pair_failed()
    assert result["type"] == "form"
    assert result["step_id"] == "pair_failed"
    assert result["errors"]["base"] == "pairing_timeout"
    assert "no @hp4/@hp5 reply" in result["description_placeholders"]["error"]
    assert result["description_placeholders"]["host"] == "192.0.2.10"


async def test_pair_failed_submit_retries(flow):
    flow._connection = {
        CONF_HOST: "192.0.2.10",
        CONF_PORT: 51515,
        CONF_PIN: "",
        CONF_CONN_ID: "homeassistant-test",
    }
    backend = MagicMock()
    # Use a never-completing future so we capture the "progress" return.
    pending = asyncio.get_event_loop().create_future()
    backend.pair = AsyncMock(return_value=pending)
    with patch("custom_components.jura.config_flow.JuraConnectBackend", return_value=backend):
        result = await flow.async_step_pair_failed({})
    assert result["type"] == "progress"
    assert result["step_id"] == "pair_progress"
    pending.cancel()


# ---------------------------------------------------------------------------
# Re-authentication: the machine refused the stored pairing
# ---------------------------------------------------------------------------

REFUSED = JuraAuthError("handshake state WRONG_HASH")


@pytest.fixture
def quiet_period(monkeypatch) -> list:
    """Record the flow's sleeps instead of waiting them out."""
    sleeps: list = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(config_flow_module, "_sleep", fake_sleep)
    return sleeps


@pytest.fixture
def reauth_flow(fake_hass, fake_config_entry, quiet_period) -> JuraConfigFlow:
    fake_hass.config_entries.add(fake_config_entry)
    flow = JuraConfigFlow()
    flow.hass = fake_hass
    flow.context = {"source": "reauth", "entry_id": fake_config_entry.entry_id}
    return flow


def _reauth_backend(*, check=None, pair="b" * 64) -> MagicMock:
    """``check``/``pair``: an exception to raise or a coroutine function to run; ``pair`` may also be the hash."""
    backend = MagicMock()
    backend.check_pairing = AsyncMock(side_effect=check)
    if isinstance(pair, str):
        backend.pair = AsyncMock(return_value=pair)
    else:
        backend.pair = AsyncMock(side_effect=pair)
    return backend


async def _drive_reauth(flow, backend, user_input=None, pair_step="reauth_progress"):
    """Submit the confirm form and run one progress step to completion."""
    with patch("custom_components.jura.config_flow.JuraConnectBackend", return_value=backend) as factory:
        progress = await flow.async_step_reauth_confirm(user_input if user_input is not None else {})
        assert progress["type"] == "progress"
        assert progress["step_id"] == pair_step
        with contextlib.suppress(Exception):
            await progress["progress_task"]
        done = await getattr(flow, f"async_step_{pair_step}")()
    assert done["type"] == "progress_done"
    return factory, done


async def _drive_full_reauth(flow, backend, user_input=None):
    """Run the whole flow: confirm -> check -> (form) -> pair -> finish."""
    factory, done = await _drive_reauth(flow, backend, user_input)
    if done["next_step_id"] == "reauth_confirm":
        # Refusal: the form comes back; its submit runs the pair stage.
        _, done = await _drive_reauth(flow, backend, {}, pair_step="reauth_pair")
    return factory, done


async def test_reauth_asks_before_touching_the_machine(reauth_flow, fake_config_entry):
    with patch("custom_components.jura.config_flow.JuraConnectBackend") as factory:
        result = await reauth_flow.async_step_reauth(fake_config_entry.data)

    assert result["type"] == "form"
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {}
    assert result["description_placeholders"]["host"] == "192.0.2.10"
    assert CONF_PIN in result["data_schema"].schema
    factory.assert_not_called()


async def test_reauth_keeps_a_pairing_the_machine_accepts_again(reauth_flow, fake_hass, fake_config_entry):
    """A refusal can be temporary; re-pairing then would only cost a walk to the machine."""
    stored = dict(fake_config_entry.data)
    await reauth_flow.async_step_reauth(fake_config_entry.data)
    backend = _reauth_backend()

    factory, done = await _drive_reauth(reauth_flow, backend)
    result = await reauth_flow.async_step_reauth_finish()

    assert done["next_step_id"] == "reauth_finish"
    factory.assert_called_once_with(
        address="192.0.2.10", port=51515, pin="", conn_id="homeassistant-test", auth_hash="a" * 64
    )
    backend.check_pairing.assert_awaited_once()
    backend.pair.assert_not_awaited()
    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert fake_config_entry.data == stored
    # Nothing changed, so no update listener fires: the flow must reload the
    # entry itself or polling stays stopped after the auth failure.
    assert fake_hass.config_entries.reloads == [fake_config_entry.entry_id]


@pytest.mark.parametrize("loaded", [True, False], ids=["loaded", "setup-failed"])
async def test_reauth_pairs_again_when_the_machine_still_refuses(reauth_flow, fake_hass, fake_config_entry, loaded):
    # Like the integration's real listener: Home Assistant runs it eagerly, so
    # the reload it starts has already unloaded the entry -- and removed the
    # listener -- by the time async_update_entry returns.
    listener = MagicMock(side_effect=lambda _hass, entry: entry.update_listeners.clear())
    if loaded:
        fake_config_entry.update_listeners.append(listener)
    await reauth_flow.async_step_reauth(fake_config_entry.data)
    backend = _reauth_backend(check=REFUSED, pair="b" * 64)

    # Stage 1: the stored hash is refused. The flow goes back to the form
    # (never straight to a spinner) so the user can stand by the machine's
    # "Connect" prompt.
    _, done = await _drive_reauth(reauth_flow, backend)
    assert done["next_step_id"] == "reauth_confirm"
    form = await reauth_flow.async_step_reauth_confirm()
    assert form["errors"] == {"base": "reauth_pair_now"}

    # Stage 2: submitting pairs again.
    _, done = await _drive_reauth(reauth_flow, backend, {}, pair_step="reauth_pair")
    result = await reauth_flow.async_step_reauth_finish()

    assert done["next_step_id"] == "reauth_finish"
    backend.pair.assert_awaited_once()
    assert result["reason"] == "reauth_successful"
    assert fake_config_entry.data[CONF_AUTH_HASH] == "b" * 64
    # Same connection name: same slot on the dongle, same unique_id.
    assert fake_config_entry.data[CONF_CONN_ID] == "homeassistant-test"
    # Exactly one reload. A loaded entry's own update listener reloads it on
    # the data change; an entry whose setup failed has no listener.
    if loaded:
        listener.assert_called_once_with(fake_hass, fake_config_entry)
        assert fake_hass.config_entries.reloads == []
    else:
        assert fake_hass.config_entries.reloads == [fake_config_entry.entry_id]


@pytest.mark.parametrize(
    ("options", "gap"),
    [({}, 10.0), ({CONF_SESSION_COOLDOWN_SECONDS: 25.0}, 25.0)],
    ids=["default", "user-tuned"],
)
@pytest.mark.parametrize("stored_accepted", [True, False], ids=["stored-accepted", "re-paired"])
async def test_reauth_keeps_the_dongle_quiet_between_sessions(
    reauth_flow, fake_config_entry, monkeypatch, options, gap, stored_accepted
):
    """Wi-Fi Connect may reset a session opened right after the previous one closed.

    That includes the first poll of the entry the flow reloads when it finishes.
    """
    fake_config_entry.options = options
    events: list = []

    async def check():
        events.append("check")
        if not stored_accepted:
            raise REFUSED

    async def pair():
        events.append("pair")
        return "b" * 64

    async def sleep(seconds):
        events.append(("sleep", seconds))

    monkeypatch.setattr(config_flow_module, "_sleep", sleep)
    backend = _reauth_backend(check=check, pair=pair)
    await reauth_flow.async_step_reauth(fake_config_entry.data)

    if stored_accepted:
        await _drive_reauth(reauth_flow, backend)
        assert events == ["check", ("sleep", gap)]
    else:
        await _drive_full_reauth(reauth_flow, backend)
        assert events == ["check", ("sleep", gap), ("sleep", gap), "pair", ("sleep", gap)]


@pytest.mark.parametrize(
    ("user_input", "expected_pin"),
    [({}, "1234"), ({CONF_PIN: ""}, "1234"), ({CONF_PIN: "4321"}, "4321")],
    ids=["no-field", "left-empty", "new-pin"],
)
async def test_reauth_pin_field_replaces_the_stored_pin_only_when_filled(
    reauth_flow, fake_config_entry, user_input, expected_pin
):
    fake_config_entry.data[CONF_PIN] = "1234"
    await reauth_flow.async_step_reauth(fake_config_entry.data)
    backend = _reauth_backend(check=JuraAuthError("handshake state WRONG_PIN"))

    factory, _ = await _drive_reauth(reauth_flow, backend, user_input)
    await reauth_flow.async_step_reauth_finish()

    assert factory.call_args.kwargs["pin"] == expected_pin
    assert fake_config_entry.data[CONF_PIN] == expected_pin


async def test_reauth_retry_with_the_pin_left_empty_uses_the_stored_pin(reauth_flow, fake_config_entry):
    """A mistyped PIN must not stick to later attempts that leave the field empty."""
    fake_config_entry.data[CONF_PIN] = "1234"
    await reauth_flow.async_step_reauth(fake_config_entry.data)
    wrong_pin = JuraAuthError("pairing rejected: WRONG_PIN")
    await _drive_full_reauth(
        reauth_flow,
        _reauth_backend(check=JuraAuthError("handshake state WRONG_PIN"), pair=wrong_pin),
        {CONF_PIN: "9999"},
    )

    factory, _ = await _drive_reauth(reauth_flow, _reauth_backend(), {})
    await reauth_flow.async_step_reauth_finish()

    assert factory.call_args.kwargs["pin"] == "1234"
    assert fake_config_entry.data[CONF_PIN] == "1234"


@pytest.mark.parametrize(
    ("check", "pair", "expected_code"),
    [
        (REFUSED, JuraAuthError("pairing timed out: no @hp4/@hp5 reply within 60.0s"), "pairing_timeout"),
        # Not the setup text ("you pressed Cancel"): a refused stored hash
        # keeps the pair-now instruction, so the user tries pairing again
        # instead of re-checking the hash they already know is refused.
        (REFUSED, JuraAuthError("pairing rejected: ABORTED"), "reauth_pair_now"),
        # Not the setup flow's "go back to manual setup": the PIN field is right here.
        (JuraAuthError("handshake state WRONG_PIN"), JuraAuthError("pairing rejected: WRONG_PIN"), "reauth_wrong_pin"),
        (JuraBackendError("I/O error talking to machine: [Errno 61] Connection refused"), None, "cannot_connect"),
    ],
    ids=["timeout", "aborted", "wrong-pin", "unreachable"],
)
async def test_reauth_failure_returns_to_the_form_with_the_reason(
    reauth_flow, fake_hass, fake_config_entry, check, pair, expected_code
):
    stored = dict(fake_config_entry.data)
    await reauth_flow.async_step_reauth(fake_config_entry.data)
    backend = _reauth_backend(check=check, pair=pair)

    if expected_code == "cannot_connect":
        # The stored-hash check itself fails; no re-pairing is attempted.
        _, done = await _drive_reauth(reauth_flow, backend)
    else:
        _, done = await _drive_full_reauth(reauth_flow, backend)
    form = await reauth_flow.async_step_reauth_confirm()

    assert done["next_step_id"] == "reauth_confirm"
    assert form["type"] == "form"
    assert form["errors"] == {"base": expected_code}
    assert fake_config_entry.data == stored
    assert fake_hass.config_entries.reloads == []
    if expected_code == "cannot_connect":
        # No answer is not a refusal: never ask for a new pairing then.
        backend.pair.assert_not_awaited()


async def test_reauth_can_be_retried_after_a_failure(reauth_flow, fake_config_entry):
    """A failed pair stage leaves the flow able to try again."""
    await reauth_flow.async_step_reauth(fake_config_entry.data)
    # Stage 1 refuses -> back to the form.
    _, done = await _drive_reauth(reauth_flow, _reauth_backend(check=REFUSED))
    assert done["next_step_id"] == "reauth_confirm"
    # Stage 2 fails on the machine -> back to the form again. The stored
    # pairing was already refused, so submitting goes straight to pairing.
    _, done = await _drive_reauth(
        reauth_flow,
        _reauth_backend(check=REFUSED, pair=JuraAuthError("pairing rejected: ABORTED")),
        {},
        pair_step="reauth_pair",
    )
    assert done["next_step_id"] == "reauth_confirm"

    # Third submit: the pair-now instruction survived the failed attempt,
    # so this goes straight to the pair stage without re-checking.
    _, done = await _drive_reauth(
        reauth_flow, _reauth_backend(check=REFUSED, pair="c" * 64), {}, pair_step="reauth_pair"
    )
    result = await reauth_flow.async_step_reauth_finish()

    assert done["next_step_id"] == "reauth_finish"
    assert result["reason"] == "reauth_successful"
    assert fake_config_entry.data[CONF_AUTH_HASH] == "c" * 64


# ---------------------------------------------------------------------------
# options flow (hidden advanced settings)
# ---------------------------------------------------------------------------


async def test_options_flow_form_shows_advanced_retention_field(fake_config_entry):
    from custom_components.jura.config_flow import JuraOptionsFlow
    from custom_components.jura.const import CONF_RETAIN_WHEN_OFFLINE

    flow = JuraOptionsFlow(fake_config_entry)
    result = await flow.async_step_init()
    assert result["type"] == "form"
    assert result["step_id"] == "init"
    schema = result["data_schema"]
    field = next(v for v in schema.schema if v == CONF_RETAIN_WHEN_OFFLINE)
    assert field.description["advanced"] is True
    assert result  # hidden behind the Advanced disclosure, default on


async def test_options_flow_submit_persists_option(fake_config_entry):
    from custom_components.jura.config_flow import JuraOptionsFlow
    from custom_components.jura.const import CONF_RETAIN_WHEN_OFFLINE

    flow = JuraOptionsFlow(fake_config_entry)
    result = await flow.async_step_init({CONF_RETAIN_WHEN_OFFLINE: False})
    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_RETAIN_WHEN_OFFLINE: False}


async def test_options_flow_defaults_from_data_override(fake_config_entry):
    """Entries that carry the flag in data (YAML-era override) pre-select it."""
    from custom_components.jura.config_flow import JuraOptionsFlow
    from custom_components.jura.const import CONF_RETAIN_WHEN_OFFLINE

    fake_config_entry.data[CONF_RETAIN_WHEN_OFFLINE] = False
    flow = JuraOptionsFlow(fake_config_entry)
    result = await flow.async_step_init()
    schema = result["data_schema"]
    field = next(v for v in schema.schema if v == CONF_RETAIN_WHEN_OFFLINE)
    default = field.default() if callable(field.default) else field.default
    assert default is False


def test_options_flow_schema_is_json_serializable(fake_config_entry):
    """HA serializes flow schemas to JSON for the websocket API.

    Selector *instances* in `description` are not JSON-serializable (the
    options form used to 500 with `Unable to serialize to JSON. Bad data
    found at $.data_schema[0].description.selector=<BooleanSelector ...>`),
    so descriptions must carry plain JSON-native selector config dicts.
    """
    import asyncio
    import json

    from custom_components.jura.config_flow import JuraOptionsFlow
    from custom_components.jura.const import (
        CONF_BREW_FOLLOW_SECONDS,
        CONF_RETAIN_WHEN_OFFLINE,
        CONF_SESSION_COOLDOWN_SECONDS,
    )

    flow = JuraOptionsFlow(fake_config_entry)
    result = asyncio.run(flow.async_step_init())
    schema = result["data_schema"]
    expected = {
        CONF_RETAIN_WHEN_OFFLINE: {"boolean": {}},
        CONF_SESSION_COOLDOWN_SECONDS: {"number": {"min": 0, "max": 120, "step": 1, "unit_of_measurement": "s"}},
        CONF_BREW_FOLLOW_SECONDS: {"number": {"min": 10, "max": 600, "step": 5, "unit_of_measurement": "s"}},
    }
    for key, selector in expected.items():
        field = next(v for v in schema.schema if v == key)
        description = field.description
        assert description["advanced"] is True
        # Plain dict, not a Selector instance: `type` guard catches the regression.
        assert type(description["selector"]) is dict
        assert description["selector"] == selector
        json.dumps(description)


def test_config_flow_registers_options_flow(fake_config_entry):
    from custom_components.jura.config_flow import JuraOptionsFlow

    flow = JuraOptionsFlow(fake_config_entry)
    assert flow.config_entry is fake_config_entry


@pytest.mark.parametrize("model", ["EF566", "EF1065"])
async def test_clock_option_is_independent_of_weekday_timers(fake_config_entry, model):
    from custom_components.jura.config_flow import JuraOptionsFlow

    fake_config_entry.data["machine_type"] = model
    fake_config_entry.options = {"weekday_timers": True}
    flow = JuraOptionsFlow(fake_config_entry)
    form = await flow.async_step_init()
    schema = form["data_schema"]
    assert schema({})["clock_sync"] == "off"
    submitted = schema({"clock_sync": "automatic"})
    saved = await flow.async_step_init(submitted)
    assert saved["data"]["clock_sync"] == "automatic"
    assert saved["data"]["weekday_timers"] is True


async def test_unsupported_model_has_no_clock_option(fake_config_entry):
    from custom_components.jura.config_flow import JuraOptionsFlow

    fake_config_entry.data["machine_type"] = "EF1091"
    form = await JuraOptionsFlow(fake_config_entry).async_step_init()
    assert "clock_sync" not in form["data_schema"].schema
