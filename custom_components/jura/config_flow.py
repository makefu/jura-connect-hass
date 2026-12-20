"""Config flow for the Jura integration.

Step graph::

    user ─────► discovery_progress ─► select ─► pair_progress ─► finish
       │                │ (no hits)                  │ (fail)
       │                ▼                            ▼
       └────────────► manual ────────────────────► pair_failed ─► (retry)

Re-authentication, started by Home Assistant when the machine refuses
the stored pairing::

    reauth ─► reauth_confirm ─► reauth_progress ─► reauth_finish
                   ▲    │  (refused)      │ (fail or accepted)
                   │    ▼                 ▼
                   └── reauth_pair ◄──────┘ (back to the form)

The stored pairing is checked first; a refusal sends the user back to the
form (never straight to a form-less spinner) before the re-pairing stage,
because the machine's "Connect" prompt needs a human standing by.

Discovery and pairing are both background tasks shown via
``async_show_progress`` so the user sees a spinner and clear text while
the machine is being contacted instead of an empty submit-only form.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithConfigEntry,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig, SelectSelectorMode
from jura_connect.clock import SUPPORTED_CLOCK_PROFILES

from .backends.base import DiscoveredMachine, JuraAuthError, JuraBackendError
from .backends.jura import JuraConnectBackend, discover_machines, machine_type_from_article
from .clock import CLOCK_SYNC_MODES, CONF_CLOCK_SYNC
from .const import (
    CONF_AUTH_HASH,
    CONF_BREW_FOLLOW_SECONDS,
    CONF_CONN_ID,
    CONF_HOST,
    CONF_MACHINE_TYPE,
    CONF_PIN,
    CONF_PORT,
    CONF_RETAIN_WHEN_OFFLINE,
    CONF_SESSION_COOLDOWN_SECONDS,
    DEFAULT_PORT,
    DEFAULT_RETAIN_WHEN_OFFLINE,
    DOMAIN,
    MACHINE_TYPE_NONE,
    SELECTION_MANUAL,
)
from .coordinator import SESSION_COOLDOWN_SECONDS, entry_seconds
from .entity import conn_id_slug
from .timers import CONF_WEEKDAY_TIMERS, SUPPORTED_TIMER_PROFILES

# Narrow seam so tests can record the quiet period instead of waiting it out.
_sleep = asyncio.sleep

_LOGGER = logging.getLogger(__name__)

MODE_DISCOVERY = "discovery"
MODE_MANUAL = "manual"

# Setup-flow error codes whose text would mislead during re-authentication:
# wrong_pin sends the user back to manual setup (the PIN field is right on
# the reauth form), and pairing_aborted blames a Cancel press, but a dongle
# may refuse to pair again under a connection name it still holds without
# ever showing a prompt (PROTOCOL.md section 4.5).
_REAUTH_ERRORS = {"wrong_pin": "reauth_wrong_pin", "pairing_aborted": "reauth_pairing_aborted"}


def _default_conn_id() -> str:
    return f"homeassistant-{uuid.uuid4().hex[:8]}"


def _unique_id(connection: Mapping[str, Any]) -> str:
    return f"{connection[CONF_HOST]}|{connection[CONF_CONN_ID]}"


class JuraConfigFlow(ConfigFlow, domain=DOMAIN):
    """UI-driven setup for one Jura machine."""

    # Bumped to 2 in v0.3.0: config entries gained a machine_type field
    # and there's deliberately no migration path — old entries will fail
    # to load and prompt the user to re-add.
    VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> OptionsFlow:
        """Expose the hidden advanced options under the integration card."""
        return JuraOptionsFlow(config_entry)

    def __init__(self) -> None:
        self._discovered: list[DiscoveredMachine] = []
        self._connection: dict[str, Any] = {}
        self._discover_task: asyncio.Task | None = None
        self._pair_task: asyncio.Task | None = None
        self._last_error_message: str = ""
        self._last_error_code: str = "unknown"
        self._auth_hash: str = ""
        self._auto_machine_type: str | None = None
        self._reauth_error: str | None = None
        self._stored_pin: str = ""

    # ------------------------------------------------------------------ #
    # Step 1: choose discovery vs manual
    # ------------------------------------------------------------------ #
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            if user_input["mode"] == MODE_DISCOVERY:
                return await self.async_step_discovery_progress()
            return await self.async_step_manual()

        schema = vol.Schema(
            {
                vol.Required("mode", default=MODE_DISCOVERY): vol.In(
                    {
                        MODE_DISCOVERY: "Search for machines on the network",
                        MODE_MANUAL: "Enter the machine's IP address manually",
                    }
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    # ------------------------------------------------------------------ #
    # Step 2a: discovery with progress spinner
    # ------------------------------------------------------------------ #
    async def async_step_discovery_progress(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._discover_task is None:
            self._discover_task = self.hass.async_create_task(discover_machines())

        if not self._discover_task.done():
            return self.async_show_progress(
                step_id="discovery_progress",
                progress_action="discovering",
                progress_task=self._discover_task,
            )

        try:
            self._discovered = self._discover_task.result()
        except Exception as err:
            _LOGGER.exception("discovery failed")
            self._last_error_message = str(err)
            self._discover_task = None
            return self.async_show_progress_done(next_step_id="manual")

        self._discover_task = None
        if not self._discovered:
            return self.async_show_progress_done(next_step_id="no_machines_found")
        return self.async_show_progress_done(next_step_id="select")

    async def async_step_no_machines_found(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Tell the user discovery turned up nothing; offer manual fallback."""
        if user_input is not None:
            return await self.async_step_manual()
        return self.async_show_form(
            step_id="no_machines_found",
            data_schema=vol.Schema({}),
        )

    # ------------------------------------------------------------------ #
    # Step 2b: pick from the discovered list
    # ------------------------------------------------------------------ #
    async def async_step_select(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            choice = user_input["address"]
            if choice == SELECTION_MANUAL:
                return await self.async_step_manual()
            for machine in self._discovered:
                if machine.address == choice:
                    self._connection = {
                        CONF_HOST: machine.address,
                        CONF_PORT: DEFAULT_PORT,
                        CONF_PIN: "",
                        CONF_CONN_ID: _default_conn_id(),
                    }
                    # Best-effort: derive the EF code from the discovery
                    # broadcast's article number so the machine_type
                    # step can default to the right value.
                    self._auto_machine_type = await machine_type_from_article(machine.article_number)
                    return await self.async_step_pair_progress()
            return await self.async_step_manual()

        options = {m.address: f"{m.name} ({m.address}, via {m.via})" for m in self._discovered}
        options[SELECTION_MANUAL] = "None of these — enter manually"
        return self.async_show_form(
            step_id="select",
            data_schema=vol.Schema({vol.Required("address"): vol.In(options)}),
        )

    # ------------------------------------------------------------------ #
    # Step 3: manual IP entry
    # ------------------------------------------------------------------ #
    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._connection = {
                CONF_HOST: user_input[CONF_HOST],
                CONF_PORT: user_input.get(CONF_PORT, DEFAULT_PORT),
                CONF_PIN: user_input.get(CONF_PIN, ""),
                CONF_CONN_ID: user_input.get(CONF_CONN_ID) or _default_conn_id(),
            }
            return await self.async_step_pair_progress()

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
                vol.Optional(CONF_PIN, default=""): str,
                vol.Optional(CONF_CONN_ID, default=_default_conn_id()): str,
            }
        )
        return self.async_show_form(step_id="manual", data_schema=schema)

    # ------------------------------------------------------------------ #
    # Step 4: pairing with progress spinner
    # ------------------------------------------------------------------ #
    async def async_step_pair_progress(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._pair_task is None:
            # Before pairing, not only at the end: pairing an already
            # configured conn_id makes the machine issue a new hash, and the
            # existing entry's hash would be stale once this flow aborts.
            await self.async_set_unique_id(_unique_id(self._connection))
            self._abort_if_unique_id_configured()
            if self._conn_id_configured():
                return self.async_abort(reason="conn_id_configured")
            backend = JuraConnectBackend(
                address=self._connection[CONF_HOST],
                port=self._connection[CONF_PORT],
                pin=self._connection[CONF_PIN],
                conn_id=self._connection[CONF_CONN_ID],
            )
            self._pair_task = self.hass.async_create_task(backend.pair())

        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="pair_progress",
                progress_action="pairing",
                progress_task=self._pair_task,
                description_placeholders={"host": self._connection[CONF_HOST]},
            )

        # Task complete — capture the outcome before nulling out the slot
        # so the next attempt creates a fresh task.
        task = self._pair_task
        self._pair_task = None

        exc = task.exception()
        if exc is not None:
            self._classify_pair_error(exc)
            return self.async_show_progress_done(next_step_id="pair_failed")

        new_hash = task.result()
        if not new_hash:
            self._last_error_code = "unknown"
            self._last_error_message = "pairing returned no auth hash"
            return self.async_show_progress_done(next_step_id="pair_failed")
        self._auth_hash = new_hash
        return self.async_show_progress_done(next_step_id="machine_type")

    def _conn_id_configured(self) -> bool:
        """Whether an entry already uses this connection name, under any host.

        Entity unique IDs are derived from the connection name alone, so a
        different spelling of the host, or a new DHCP address, does not make
        it a different connection.
        """
        slug = conn_id_slug(self._connection[CONF_CONN_ID])
        return any(conn_id_slug(entry.data.get(CONF_CONN_ID, "")) == slug for entry in self._async_current_entries())

    def _classify_pair_error(self, err: BaseException) -> None:
        """Map the backend exception to a user-facing error code + message.

        Note: JuraAuthError is a subclass of JuraBackendError, so it must
        be checked first.
        """
        self._last_error_message = str(err)
        if isinstance(err, JuraAuthError):
            msg = str(err).lower()
            if "timed out" in msg or "timeout" in msg:
                self._last_error_code = "pairing_timeout"
            elif "aborted" in msg or "rejected: aborted" in msg:
                self._last_error_code = "pairing_aborted"
            elif "wrong_pin" in msg:
                self._last_error_code = "wrong_pin"
            elif "wrong_hash" in msg:
                self._last_error_code = "wrong_hash"
            elif "rejected" in msg:
                self._last_error_code = "pairing_rejected"
            else:
                self._last_error_code = "unknown"
            return
        if isinstance(err, JuraBackendError):
            self._last_error_code = "cannot_connect"
            return
        self._last_error_code = "unknown"

    async def async_step_pair_failed(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the failure with a descriptive message; submitting retries."""
        if user_input is not None:
            return await self.async_step_pair_progress()
        return self.async_show_form(
            step_id="pair_failed",
            data_schema=vol.Schema({}),
            errors={"base": self._last_error_code},
            description_placeholders={
                "error": self._last_error_message or "(no details)",
                "host": self._connection.get(CONF_HOST, "?"),
            },
        )

    async def async_step_machine_type(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask the user to pick a machine variant (or accept the auto-detected one)."""
        from jura_connect import known_machine_names

        if user_input is not None:
            choice = user_input[CONF_MACHINE_TYPE]
            self._connection[CONF_MACHINE_TYPE] = None if choice == MACHINE_TYPE_NONE else choice
            return await self.async_step_finish()

        options: dict[str, str] = {MACHINE_TYPE_NONE: "Use baseline (no profile)"}
        for friendly, code in known_machine_names():
            options[code] = f"{friendly} [{code}]"

        default = self._auto_machine_type if self._auto_machine_type in options else MACHINE_TYPE_NONE

        schema = vol.Schema(
            {
                vol.Required(CONF_MACHINE_TYPE, default=default): vol.In(options),
            }
        )
        return self.async_show_form(
            step_id="machine_type",
            data_schema=schema,
            description_placeholders={
                "detected": self._auto_machine_type or "none",
            },
        )

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Final transition: persist the entry."""
        await self.async_set_unique_id(_unique_id(self._connection))
        self._abort_if_unique_id_configured()

        data = {**self._connection, CONF_AUTH_HASH: self._auth_hash}
        title = f"Jura {self._connection[CONF_HOST]}"
        return self.async_create_entry(title=title, data=data)

    # ------------------------------------------------------------------ #
    # Re-authentication: the machine refused the stored pairing
    # ------------------------------------------------------------------ #
    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Entry point Home Assistant calls after ConfigEntryAuthFailed."""
        self._connection = {
            CONF_HOST: entry_data[CONF_HOST],
            CONF_PORT: entry_data.get(CONF_PORT, DEFAULT_PORT),
            CONF_PIN: entry_data.get(CONF_PIN, ""),
            CONF_CONN_ID: entry_data[CONF_CONN_ID],
        }
        self._auth_hash = entry_data.get(CONF_AUTH_HASH, "")
        self._stored_pin = entry_data.get(CONF_PIN, "")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Explain the refusal and let the user retry once the machine is ready.

        Nothing touches the machine until the user submits: it may be
        switched off, or another app may be holding the dongle's only
        session.
        """
        if user_input is not None:
            # Per attempt: a mistyped PIN must not stick to a retry that
            # leaves the field empty.
            self._connection[CONF_PIN] = user_input.get(CONF_PIN) or self._stored_pin
            # A refusal already classified in this flow: the stored pairing
            # was checked and refused, so skip straight to the re-pairing
            # stage instead of checking the same refused hash again.
            if self._reauth_error == "reauth_pair_now":
                self._reauth_error = None
                return await self.async_step_reauth_pair()
            return await self.async_step_reauth_progress()

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_PIN): str}),
            errors={"base": self._reauth_error} if self._reauth_error else {},
            description_placeholders={"host": self._connection[CONF_HOST]},
        )

    async def async_step_reauth_progress(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """First stage: try the stored pairing, pair again only if refused."""
        if self._pair_task is None:
            self._reauth_error = None
            self._pair_task = self.hass.async_create_task(self._async_check_stored_pairing())

        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="reauth_progress",
                progress_action="reauth",
                progress_task=self._pair_task,
                description_placeholders={"host": self._connection[CONF_HOST]},
            )

        task = self._pair_task
        self._pair_task = None

        exc = task.exception()
        if exc is not None:
            self._classify_pair_error(exc)
            self._reauth_error = _REAUTH_ERRORS.get(self._last_error_code, self._last_error_code)
            _LOGGER.warning("re-authenticating with %s failed: %s", self._connection[CONF_HOST], exc)
            return self.async_show_progress_done(next_step_id="reauth_confirm")

        if task.result():
            # The stored pairing still works: no walk to the machine needed.
            return self.async_show_progress_done(next_step_id="reauth_finish")

        # Refused, but not unreachable. Re-pairing waits for the machine's
        # "Connect" prompt, so send the user back to the form first: a
        # form-less spinner step would hide the moment to press OK.
        self._reauth_error = "reauth_pair_now"
        return self.async_show_progress_done(next_step_id="reauth_confirm")

    async def async_step_reauth_pair(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Second stage: pair again, reached only via the reauth_confirm form."""
        if self._pair_task is None:
            self._reauth_error = None
            self._pair_task = self.hass.async_create_task(self._async_pair_again())

        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="reauth_pair",
                progress_action="reauth_pair",
                progress_task=self._pair_task,
                description_placeholders={"host": self._connection[CONF_HOST]},
            )

        task = self._pair_task
        self._pair_task = None

        exc = task.exception()
        if exc is not None:
            self._classify_pair_error(exc)
            code = _REAUTH_ERRORS.get(self._last_error_code, self._last_error_code)
            if code == "reauth_pairing_aborted":
                # The stored hash is still refused; a failed pair attempt
                # (e.g. a Cancel press) must not send the user back to a
                # re-check of it. Keep asking them to pair.
                code = "reauth_pair_now"
            self._reauth_error = code
            _LOGGER.warning("re-pairing with %s failed: %s", self._connection[CONF_HOST], exc)
            return self.async_show_progress_done(next_step_id="reauth_confirm")

        self._auth_hash = task.result()
        return self.async_show_progress_done(next_step_id="reauth_finish")

    def _make_reauth_backend(self) -> JuraConnectBackend:
        return JuraConnectBackend(
            address=self._connection[CONF_HOST],
            port=self._connection[CONF_PORT],
            pin=self._connection[CONF_PIN],
            conn_id=self._connection[CONF_CONN_ID],
            auth_hash=self._auth_hash,
        )

    def _reauth_quiet_period(self) -> float:
        """The dongle's quiet period for this flow's sessions.

        Wi-Fi Connect may reset a session opened right after the previous
        one closed. Every session here is followed by it, including the
        last: the entry reloaded on success polls straight away, and its
        new coordinator does not know about this flow's sessions.
        """
        return entry_seconds(self._get_reauth_entry(), CONF_SESSION_COOLDOWN_SECONDS, SESSION_COOLDOWN_SECONDS)

    async def _async_check_stored_pairing(self) -> bool:
        """True if the stored pairing is still accepted; False on a refusal.

        A refused handshake does not prove the pairing is gone, so the stored
        hash is tried first. Only an explicit refusal leads to a new pairing;
        an unreachable or silent machine raises instead.
        """
        backend = self._make_reauth_backend()
        quiet = self._reauth_quiet_period()
        try:
            await backend.check_pairing()
        except JuraAuthError as err:
            _LOGGER.info("%s still refuses the stored pairing (%s); pairing again", self._connection[CONF_HOST], err)
            await _sleep(quiet)
            return False
        await _sleep(quiet)
        return True

    async def _async_pair_again(self) -> str:
        """Run a fresh pairing, with the dongle's quiet periods around it."""
        backend = self._make_reauth_backend()
        quiet = self._reauth_quiet_period()
        await _sleep(quiet)
        new_hash = await backend.pair()
        await _sleep(quiet)
        return new_hash

    async def async_step_reauth_finish(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        data = {**entry.data, CONF_PIN: self._connection[CONF_PIN], CONF_AUTH_HASH: self._auth_hash}
        # Read before updating: Home Assistant runs the listener eagerly, and
        # the reload it starts has removed it by the time the update returns.
        listener_reloads = bool(entry.update_listeners)
        if not (self.hass.config_entries.async_update_entry(entry, data=data) and listener_reloads):
            # A loaded entry's own update listener reloads it on a data
            # change. Otherwise -- the stored pairing works again, or setup
            # never finished -- nothing else restarts polling. (Not
            # async_update_reload_and_abort: with an update listener present
            # the entry would be reloaded twice, once by the listener and
            # once by the helper.)
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="reauth_successful")


class JuraOptionsFlow(OptionsFlowWithConfigEntry):
    """Hidden advanced options.

    HA hides fields whose voluptuous description declares ``advanced: true``
    behind the "Advanced settings" disclosure in the config UI, so the toggle
    stays out of the way until someone opens it.
    """

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=dict(user_input))

        current = bool(
            self.config_entry.options.get(
                CONF_RETAIN_WHEN_OFFLINE,
                self.config_entry.data.get(CONF_RETAIN_WHEN_OFFLINE, DEFAULT_RETAIN_WHEN_OFFLINE),
            )
        )
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_RETAIN_WHEN_OFFLINE,
                    default=current,
                    description={
                        "advanced": True,
                        "selector": {"boolean": {}},
                    },
                ): bool,
                vol.Optional(
                    CONF_SESSION_COOLDOWN_SECONDS,
                    default=self._current_seconds(CONF_SESSION_COOLDOWN_SECONDS, 10.0),
                    description={
                        "advanced": True,
                        "selector": {
                            "number": {
                                "min": 0,
                                "max": 120,
                                "step": 1,
                                "unit_of_measurement": "s",
                            }
                        },
                    },
                ): float,
                vol.Optional(
                    CONF_BREW_FOLLOW_SECONDS,
                    default=self._current_seconds(CONF_BREW_FOLLOW_SECONDS, 120.0),
                    description={
                        "advanced": True,
                        "selector": {
                            "number": {
                                "min": 10,
                                "max": 600,
                                "step": 5,
                                "unit_of_measurement": "s",
                            }
                        },
                    },
                ): float,
            }
        )
        if self.config_entry.data.get(CONF_MACHINE_TYPE) in SUPPORTED_TIMER_PROFILES:
            schema = schema.extend(
                {
                    vol.Optional(
                        CONF_WEEKDAY_TIMERS,
                        default=self.config_entry.options.get(CONF_WEEKDAY_TIMERS) is True,
                        description={"advanced": True, "selector": {"boolean": {}}},
                    ): bool,
                }
            )
        if self.config_entry.data.get(CONF_MACHINE_TYPE) in SUPPORTED_CLOCK_PROFILES:
            schema = schema.extend(
                {
                    vol.Optional(
                        CONF_CLOCK_SYNC,
                        default=self.config_entry.options.get(CONF_CLOCK_SYNC, "off"),
                        description={"advanced": True},
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=list(CLOCK_SYNC_MODES),
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key="clock_sync_mode",
                        )
                    ),
                }
            )
        return self.async_show_form(step_id="init", data_schema=schema)

    def _current_seconds(self, key: str, default: float) -> float:
        return entry_seconds(self.config_entry, key, default)
