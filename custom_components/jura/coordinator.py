"""DataUpdateCoordinator for the Jura integration."""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from datetime import time as local_time
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from jura_connect import MachineProfile, ProductDef, load_profile
from jura_connect.clock import SUPPORTED_CLOCK_PROFILES

from .backends.base import (
    ClockWriteUnverified,
    JuraAuthError,
    JuraBackend,
    JuraBackendError,
    JuraBrewNotStartedError,
    MachineSnapshot,
)
from .backends.jura import JuraConnectBackend
from .brew import remember_param, selection_for_product
from .clock import (
    CLOCK_AUTO_RETRY_SECONDS,
    CLOCK_CHECK_SECONDS,
    CONF_CLOCK_SYNC,
    ClockReference,
    ClockSyncStatus,
    ClockUpdate,
    clock_auto_period,
    clock_machine_ready,
)
from .const import (
    BREW_BLOCKING_ALERTS,
    BREW_START_TIMEOUT,
    BUSY_ALERTS,
    BUSY_SCAN_INTERVAL,
    CONF_AUTH_HASH,
    CONF_BREW_FOLLOW_SECONDS,
    CONF_CONN_ID,
    CONF_HOST,
    CONF_MACHINE_TYPE,
    CONF_PIN,
    CONF_PORT,
    CONF_SESSION_COOLDOWN_SECONDS,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    STATE_PRIORITY,
)
from .timers import (
    CONF_WEEKDAY_TIMERS,
    SUPPORTED_TIMER_PROFILES,
    TIMER_SLOTS,
    WEEKDAY_SLOTS,
    TimerAction,
    TimerSlot,
    timer_minute,
)

# Narrow seam so cooldown tests can fake sleeping without proxying asyncio.
_sleep = asyncio.sleep

_LOGGER = logging.getLogger(__name__)


def clock_sync_enabled(entry: ConfigEntry) -> bool:
    options = getattr(entry, "options", None) or {}
    return entry.data.get(CONF_MACHINE_TYPE) in SUPPORTED_CLOCK_PROFILES and options.get(CONF_CLOCK_SYNC) in (
        "manual",
        "automatic",
    )


def automatic_clock_sync_enabled(entry: ConfigEntry) -> bool:
    return clock_sync_enabled(entry) and entry.options.get(CONF_CLOCK_SYNC) == "automatic"


# Persisted brew-preferences store. Bump the version only on an incompatible
# on-disk schema change. Saves are debounced by this many seconds so a flurry
# of select changes collapses into a single write.
BREW_PREFS_STORAGE_VERSION = 1
BREW_PREFS_SAVE_DELAY = 1.0

# Sentinel surfaced in MachineSnapshot.handshake_state when the machine
# is powered off / unreachable. Entities that care about reachability
# (ConnectivityBinarySensor) key off this value.
HANDSHAKE_STATE_OFFLINE = "OFFLINE"

# The Jura dongle serves only ONE TCP session at a time. A poll that races
# a brew/command session — or hits the machine while it is busy dispensing —
# gets a transient connection refusal. Tolerate this many consecutive failed
# polls before surfacing OFFLINE: below the threshold we keep serving the last
# good snapshot (connectivity stays on), so a single blip during brewing does
# not flap the connectivity sensor. A real outage still flips after N polls.
OFFLINE_TOLERANCE = 2

# A followed brew keeps its TCP session open for the whole dispense, so
# polls during that window hit a busy dongle and fail — that is our own
# session, not an outage. See _handle_offline_poll.
FOLLOW_BREW_SECONDS = 120.0

# Wi-Fi Connect may reject a new TCP session immediately after one closes.
# Apply the quiet period to every coordinator I/O path, including failures.
SESSION_COOLDOWN_SECONDS = 10.0

# A refused handshake (@hp5:01, WRONG_HASH) does not prove the pairing is
# gone: the answer is the same for a forgotten, a stale and a briefly
# refused pairing, and whether a dongle refuses while another client such
# as J.O.E. holds its only session is unverified. ConfigEntryAuthFailed
# stops Home Assistant's polling for good, so a refusal is retried like an
# unreachable machine. Re-authentication is requested only once the machine
# has refused at least this many times over at least this long, with no
# successful poll in between. Switched-off periods do not reset the count:
# a machine that is only ever on briefly must still get there.
REFUSED_PAIRING_GRACE_SECONDS = 600.0
REFUSED_PAIRING_MIN_ATTEMPTS = 3

# errno values that mean "the machine isn't answering" — connection
# refused, host/network unreachable, timeouts. Anything else (EACCES,
# EBADF, …) is a programming error and should still surface as
# UpdateFailed so HA logs and retries it loudly.
_OFFLINE_ERRNOS: frozenset[int] = frozenset(
    {
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.ECONNABORTED,
        errno.ETIMEDOUT,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.EHOSTDOWN,
        errno.ENETDOWN,
        errno.ENOTCONN,
    }
)

# Substrings used as a last-resort classifier when the cause chain has
# been stripped (defensive — the backend currently re-raises ``from err``
# so the typed path covers both library-raised TimeoutError and
# socket-level OSError).
_OFFLINE_MESSAGE_HINTS: tuple[str, ...] = (
    "no reply to",
    "timed out",
    "timeout",
    "connection refused",
    "no route to host",
    "host is down",
    "network is unreachable",
    "no pushed @tf:",
)


def _is_offline_error(err: BaseException) -> bool:
    """True if ``err`` represents an unreachable / powered-down machine.

    Walks the ``__cause__`` chain — the backend wraps OSError /
    TimeoutError (both the socket-level ``timed out`` and the
    library-level ``no reply to '@HU?' within 6.0s``) into a
    JuraBackendError via ``raise ... from err``, so the original type
    is preserved on ``__cause__``.
    """
    seen: set[int] = set()
    cur: BaseException | None = err
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, TimeoutError):
            return True
        if isinstance(cur, ConnectionError):
            return True
        if isinstance(cur, OSError) and cur.errno in _OFFLINE_ERRNOS:
            return True
        cur = cur.__cause__ or cur.__context__
    text = str(err).lower()
    return any(hint in text for hint in _OFFLINE_MESSAGE_HINTS)


def _first_by_priority(alerts: set[str]) -> str | None:
    """The alert the status sensor would show first; unknown ones last, sorted."""
    for name in STATE_PRIORITY:
        if name in alerts:
            return name
    return next(iter(sorted(alerts)), None)


def weekday_timers_enabled(entry: ConfigEntry) -> bool:
    """Require explicit opt-in on a hardware-tested profile (GIGA 6, GIGA 10)."""
    options = getattr(entry, "options", None) or {}
    return entry.data.get(CONF_MACHINE_TYPE) in SUPPORTED_TIMER_PROFILES and options.get(CONF_WEEKDAY_TIMERS) is True


def entry_seconds(config_entry: ConfigEntry, key: str, default: float) -> float:
    """A user-tunable duration from entry options, falling back to entry data.

    Shared by the coordinator and the config / options flows so all of them
    read the same value with the same precedence.
    """
    options = getattr(config_entry, "options", None) or {}
    if key in options:
        return float(options[key])
    return float(config_entry.data.get(key, default))


class JuraCoordinator(DataUpdateCoordinator[MachineSnapshot]):
    """Polls one Jura machine and serves snapshots to entities."""

    config_entry: ConfigEntry
    backend: JuraBackend

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        *,
        backend: JuraBackend | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{config_entry.entry_id}",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
            config_entry=config_entry,
        )
        # JuraConnectBackend.__init__ loads the per-machine XML profile,
        # which is a blocking filesystem read. Defer construction to
        # _async_setup so it runs in an executor instead of the event loop.
        # Tests inject a pre-built backend and skip _async_setup; honor it
        # by assigning eagerly when provided.
        if backend is not None:
            self.backend = backend
        # The machine's brewable-product table, resolved once from the
        # jura_connect library so the brew control-panel entities and the brew
        # button can enumerate products + parameter ranges without re-parsing.
        # ``async_setup_entry`` primes load_profile's cache in an executor
        # first, so this @lru_cache'd call is a pure cache hit — no blocking
        # disk I/O in the event loop. (Tests warm the cache at import.)
        self.brew_profile: MachineProfile | None = self._load_brew_profile(config_entry)
        # The single staged "next brew" selection shared by the whole machine.
        # ``product`` is a product Code as a 2-hex-uppercase string (JSON-safe;
        # ``ProductDef.code`` is an int, so convert on lookup). ``None`` for a
        # parameter means "Factory Default" — the recipe builder falls back to
        # that product's XML default. It does NOT mean "use whatever the machine
        # currently has stored": JURA WiFi exposes no such mechanism. The brew
        # control-panel selects write here; the brew button reads from here.
        # Purely local — nothing is sent to the machine until the user presses
        # the button or calls the brew service.
        self.brew_selection: dict[str, int | str | None] = {
            "product": None,
            "strength": None,
            "water_ml": None,
            "temp": None,
            "grinder_ratio": None,
            "milk_s": None,
            "milk_foam_s": None,
            "bypass_ml": None,
        }
        if self.brew_profile is not None and self.brew_profile.products:
            self.brew_selection["product"] = f"{self.brew_profile.products[0].code:02X}"
        # Persistent per-product brew preferences: product Code (2-hex string) ->
        # {"strength"|"water_ml"|"temp"|"grinder_ratio"|"milk_s"|
        #  "milk_foam_s"|"bypass_ml": int | None},
        # where ``None`` == Factory
        # Default. Loaded from disk by ``async_load_brew_prefs`` at setup and
        # written back (debounced) by ``save_brew_prefs``.
        self.brew_prefs: dict[str, dict[str, int | None]] = {}
        self._brew_prefs_store: Store | None = None
        # ConfigEntry.options can already contain the new options when the old
        # coordinator is unloaded. Keep the platforms for this setup stable.
        self.timers_enabled = weekday_timers_enabled(config_entry)
        self.timer_times: dict[str, local_time] = {}
        self._timer_times_store: Store | None = None
        self.clock_sync_status = ClockSyncStatus()
        self.clock_last_check: datetime | None = None
        self._clock_last_check_store: Store[str] | None = None
        self._clock_sync_task: asyncio.Task[None] | None = None
        self._clock_auto_store: Store | None = None
        self._clock_auto_zone: ZoneInfo | None = None
        self._clock_auto_periods: list[str] = []
        self._clock_auto_retry_at = 0.0
        self._clock_shutting_down = False
        # Serialise all machine I/O (polls + commands + setting writes) so the
        # coordinator never opens a second TCP session while one is in flight —
        # the dongle only serves one at a time. The lock also covers the quiet
        # period before the next backend call. Followed brews hold their session
        # until the progress stream ends or times out. Both durations are
        # user-tunable via the hidden options-flow fields (entry.options wins
        # over entry.data); read once at setup, changes reload the entry.
        self._session_lock = asyncio.Lock()
        self._last_session_end: float | None = None
        self.session_cooldown_seconds = entry_seconds(
            config_entry, CONF_SESSION_COOLDOWN_SECONDS, SESSION_COOLDOWN_SECONDS
        )
        self.brew_follow_seconds = entry_seconds(config_entry, CONF_BREW_FOLLOW_SECONDS, FOLLOW_BREW_SECONDS)
        # Consecutive offline-classified poll failures; see OFFLINE_TOLERANCE.
        self._consecutive_offline = 0
        # True while a followed brew holds the session; suppresses offline
        # classification for polls that collide with it.
        self._follow_brew_active = False
        # True from accepting a brew until it is done (including the wait for
        # the session lock): a second brew is refused, never queued.
        self.brew_pending = False
        # Poll health is separate from the retained last-known snapshot: a
        # tolerated offline poll must not look like a fresh successful read.
        self.last_successful_update: str | None = None
        self.last_poll_success = False
        # Refused handshakes since the last successful poll; see
        # REFUSED_PAIRING_GRACE_SECONDS.
        self._refused_since: float | None = None
        self._refusals = 0

    @staticmethod
    def _load_brew_profile(config_entry: ConfigEntry) -> MachineProfile | None:
        """Resolve the machine's product profile from the library, or ``None``.

        An unknown / unset machine type is a configuration condition, not a
        hard error: the brew control panel simply isn't created (mirrors the
        select / number platforms).
        """
        machine_type = config_entry.data.get(CONF_MACHINE_TYPE)
        if not machine_type:
            return None
        try:
            return load_profile(machine_type)
        except KeyError:
            _LOGGER.warning("no profile for machine_type %s; brew panel disabled", machine_type)
            return None

    def selected_product(self) -> ProductDef | None:
        """Return the currently-staged :class:`ProductDef`, or ``None``."""
        if self.brew_profile is None:
            return None
        code = self.brew_selection.get("product")
        if code is None:
            return None
        return self.brew_profile.product_by_code.get(int(str(code), 16))

    # --- persistent per-product brew preferences -------------------------
    def _brew_prefs_storage_key(self) -> str:
        return f"{DOMAIN}.brew_prefs.{self.config_entry.entry_id}"

    async def async_load_brew_prefs(self) -> None:
        """Wire the Store and load persisted brew prefs into ``brew_prefs``.

        Called once at config-entry setup. After loading, the staged selection
        is re-hydrated from the currently-selected (first) product's prefs so a
        fresh Home Assistant start shows remembered values rather than blanks.
        """
        self._brew_prefs_store = Store(self.hass, BREW_PREFS_STORAGE_VERSION, self._brew_prefs_storage_key())
        data = await self._brew_prefs_store.async_load()
        self.brew_prefs = data or {}
        code = self.brew_selection.get("product")
        if code is not None:
            self.brew_selection.update(selection_for_product(self.brew_prefs, str(code)))

    async def async_load_timer_times(self) -> None:
        """Restore staged switch-on times without writing to the machine."""
        if not self.timers_enabled:
            return
        self._timer_times_store = Store(self.hass, 1, f"{DOMAIN}.timer_times.{self.config_entry.entry_id}")
        data = await self._timer_times_store.async_load()
        if not isinstance(data, dict):
            return
        for slot in WEEKDAY_SLOTS.values():
            raw = data.get(slot)
            if isinstance(raw, str) and re.fullmatch(r"[0-9]{2}:[0-9]{2}", raw):
                try:
                    self.timer_times[slot] = local_time.fromisoformat(raw)
                except ValueError:
                    pass

    async def _remember_timer_times(
        self, slots: dict[str, TimerSlot], staged: tuple[str, local_time] | None = None
    ) -> None:
        observed = {
            slot: value.on for slot, value in slots.items() if slot in WEEKDAY_SLOTS.values() and value.on is not None
        }
        if staged is not None:
            observed[staged[0]] = staged[1]
        if any(self.timer_times.get(slot) != value for slot, value in observed.items()):
            self.timer_times.update(observed)
            if self._timer_times_store is not None:
                await self._timer_times_store.async_save(
                    {slot: value.isoformat(timespec="minutes") for slot, value in self.timer_times.items()}
                )

    @property
    def weekday_timers_known(self) -> bool:
        """A complete timer block is on hand to show, fresh or kept through a failed poll.

        A failed poll keeps the previous snapshot, so the block it holds is
        still the last one read from the machine. A write that could not be
        confirmed clears it, because that write may have reached the machine.
        """
        snapshot = self.data
        return bool(self.timers_enabled and snapshot is not None and snapshot.timers.keys() == set(TIMER_SLOTS))

    @property
    def weekday_timers_available(self) -> bool:
        """Writes need the block from the latest poll, which must have succeeded, and no clock sync running."""
        return bool(
            self.weekday_timers_known
            and self._clock_sync_task is None
            and self.last_poll_success
            and self.last_update_success
            and self.data.handshake_state == "CORRECT"
        )

    async def update_weekday_timer(self, slot: str, action: TimerAction, value: local_time | None = None) -> None:
        """Apply one requested operation against a fresh timer block."""
        if slot not in WEEKDAY_SLOTS.values() or action not in ("set_time", "enable", "disable"):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="timer_invalid_operation")
        if action == "set_time":
            if value is None:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="timer_set_time_required")
            try:
                timer_minute(value)
            except ValueError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="timer_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
        async with self._machine_session():
            # Recheck after any queued poll, write or cooldown.
            if not self.weekday_timers_available:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="timer_unavailable")
            if action == "enable":
                value = self.timer_times.get(slot)
                if value is None:
                    raise HomeAssistantError(translation_domain=DOMAIN, translation_key="timer_enable_without_time")
            try:
                result = await self.backend.update_timer(slot, action, value)
            except (JuraBackendError, asyncio.CancelledError) as err:
                # A failed or interrupted write may have reached the machine.
                # Hide stale controls until a poll obtains a fresh block.
                if self.data is not None:
                    self.async_set_updated_data(dataclasses.replace(self.data, timers={}))
                if isinstance(err, JuraAuthError):
                    # Deliberately exempt from the poll path's refusal grace:
                    # the user is watching this write right now, so asking to
                    # re-authenticate immediately is honest feedback, not a
                    # premature give-up. See _pairing_refused_for_good.
                    raise ConfigEntryAuthFailed(f"authentication failed: {err}") from err
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="timer_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
            staged = None
            if result.slots[slot].on is None:
                remembered = value if action == "set_time" else result.previous_on
                if remembered is not None:
                    staged = (slot, remembered)
            await self._remember_timer_times(result.slots, staged)
            if self.data is not None:
                self.async_set_updated_data(dataclasses.replace(self.data, timers=result.slots))

    async def save_brew_prefs(self) -> None:
        """Schedule a debounced write of ``brew_prefs`` to disk.

        No-op until ``async_load_brew_prefs`` has wired the Store. The data
        callback returns the live dict so the most recent edits are captured
        when the delayed save fires.
        """
        if self._brew_prefs_store is None:
            return
        self._brew_prefs_store.async_delay_save(lambda: self.brew_prefs, BREW_PREFS_SAVE_DELAY)

    def select_brew_product(self, code: str) -> None:
        """Make ``code`` the staged product, hydrating its saved prefs.

        Each parameter is loaded from the product's saved prefs (missing ->
        ``None`` == Factory Default), replacing whatever was staged for the
        previous product.
        """
        self.brew_selection.update(selection_for_product(self.brew_prefs, code))

    def set_brew_param(self, param: str, value: int | None) -> None:
        """Stage ``value`` for ``param`` and remember it for the current product.

        ``value`` is ``None`` for Factory Default, else the chosen value. Both
        the live selection and the persisted prefs for the current product are
        updated; callers schedule the disk write via :meth:`save_brew_prefs`.
        """
        self.brew_selection[param] = value
        code = self.brew_selection.get("product")
        if code is not None:
            remember_param(self.brew_prefs, str(code), param, value)

    async def _async_setup(self) -> None:
        if hasattr(self, "backend"):
            return
        self.backend = await asyncio.to_thread(self._build_backend, self.config_entry)

    @property
    def clock_sync_available(self) -> bool:
        return self._clock_ready() and self._clock_sync_task is None

    def _clock_ready(self) -> bool:
        return bool(
            clock_sync_enabled(self.config_entry)
            and self.last_poll_success
            and self.last_update_success
            and self.data is not None
            and self.data.handshake_state == "CORRECT"
            and clock_machine_ready(self.data.active_alerts, self.data.errors)
            and not self.brew_pending
            and not self._clock_shutting_down
        )

    async def async_load_clock_last_check(self) -> None:
        self._clock_last_check_store = Store(self.hass, 1, f"{DOMAIN}.clock_last_check.{self.config_entry.entry_id}")
        value = await self._clock_last_check_store.async_load()
        if isinstance(value, str):
            try:
                checked_at = datetime.fromisoformat(value)
            except ValueError:
                return
            if checked_at.utcoffset() is not None:
                self.clock_last_check = checked_at

    async def _async_record_clock_check(self, checked_at: datetime) -> None:
        self.clock_last_check = checked_at
        if self._clock_last_check_store is not None:
            try:
                await self._clock_last_check_store.async_save(checked_at.isoformat())
            except (OSError, HomeAssistantError):
                _LOGGER.warning("Could not save the last successful JURA clock check", exc_info=True)

    async def async_load_clock_auto_state(self) -> None:
        self._clock_auto_zone = await self.hass.async_add_executor_job(ZoneInfo, self.hass.config.time_zone)
        self._clock_auto_store = Store(self.hass, 1, f"{DOMAIN}.clock_sync.{self.config_entry.entry_id}")
        data = await self._clock_auto_store.async_load()
        if isinstance(data, list):
            self._clock_auto_periods = [period for period in data[-4:] if isinstance(period, str)]

    @callback
    def maybe_auto_clock_sync(self) -> None:
        if not automatic_clock_sync_enabled(self.config_entry) or not self.clock_sync_available:
            return
        if time.monotonic() < self._clock_auto_retry_at:
            return
        zone = self._clock_auto_zone
        if zone is not None and zone.key == self.hass.config.time_zone:
            local = datetime.now(zone)
            if clock_auto_period(local) in self._clock_auto_periods:
                return
        self._clock_auto_retry_at = time.monotonic() + CLOCK_AUTO_RETRY_SECONDS
        self._start_clock_sync(automatic=True)

    @callback
    def start_clock_sync(self) -> None:
        """Start an explicit one-off sync, tied to the entry lifecycle."""
        if not self.clock_sync_available:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="clock_sync_unavailable")
        self._start_clock_sync(automatic=False)

    @callback
    def _start_clock_sync(self, *, automatic: bool) -> None:
        self.clock_sync_status = ClockSyncStatus("checking")
        self._clock_sync_task = self.config_entry.async_create_background_task(
            self.hass, self._async_clock_sync(automatic=automatic), "jura_clock_sync", eager_start=False
        )
        self._clock_sync_task.add_done_callback(self._clock_sync_done)
        self.async_update_listeners()

    @callback
    def _clock_sync_done(self, task: asyncio.Task[None]) -> None:
        if self._clock_sync_task is task:
            self._clock_sync_task = None
            self.async_update_listeners()

    async def async_cancel_clock_sync(self) -> None:
        self._clock_shutting_down = True
        task = self._clock_sync_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _async_clock_sync(self, *, automatic: bool = False) -> None:
        reserved_period: str | None = None
        update: ClockUpdate | None = None
        try:
            async with self._machine_session():
                zone = await self.hass.async_add_executor_job(ZoneInfo, self.hass.config.time_zone)
                self._clock_auto_zone = zone
                reference = ClockReference.capture(zone)
                period = clock_auto_period(reference.now())
                if automatic and period in self._clock_auto_periods:
                    self.clock_sync_status = ClockSyncStatus()
                    return
                if automatic_clock_sync_enabled(self.config_entry) and period not in self._clock_auto_periods:
                    # A button press also counts towards today's automatic
                    # check. Reserve before a shutdown or lost reply can
                    # leave the outcome of a write unknown.
                    reserved_period = period
                    await self._save_clock_auto_periods([*self._clock_auto_periods, period][-4:])
                # A brew or option change can arrive while queued for the dongle.
                if not self._clock_ready() or (automatic and not automatic_clock_sync_enabled(self.config_entry)):
                    raise JuraBackendError("The JURA is no longer ready for clock synchronization")
                update = await self.backend.start_clock_sync(reference)
            if not update.wrote:
                self.clock_sync_status = ClockSyncStatus("already_aligned", update.reading)
                await self._async_record_clock_check(update.reading.observed_at)
                return

            self.clock_sync_status = ClockSyncStatus("verifying", update.reading)
            self.async_update_listeners()
            # Leave the dongle available for normal polling and brewing
            # between the settled readback and the running-clock check.
            await asyncio.sleep(CLOCK_CHECK_SECONDS)
            async with self._machine_session():
                running = await self.backend.read_clock(reference)
            if (
                not running.same_schedule(update.reading)
                or running.observed_at.utcoffset() != update.reading.observed_at.utcoffset()
                or running.clock <= update.reading.clock
                or not running.matches_ha()
            ):
                raise ValueError("The JURA clock did not pass the running check")
            self.clock_sync_status = ClockSyncStatus("synchronized", running)
            await self._async_record_clock_check(running.observed_at)
            await self._async_notify_clock(automatic, update.reading.observed_at, update)
        except (JuraBackendError, ValueError, KeyError, OSError, HomeAssistantError) as err:
            self.clock_sync_status = ClockSyncStatus("failed", detail=str(err))
            zone = self._clock_auto_zone
            if zone is None:
                zone = await self.hass.async_add_executor_job(ZoneInfo, self.hass.config.time_zone)
                self._clock_auto_zone = zone
            attempted_at = update.reading.observed_at if update is not None else datetime.now(zone)
            if isinstance(err, ClockWriteUnverified) or (update is not None and update.wrote):
                await self._async_notify_clock(automatic, attempted_at)
            elif reserved_period is not None:
                # The backend failed before a possible write. Permit a
                # later ready poll to try after the conservative backoff.
                self._clock_auto_retry_at = time.monotonic() + CLOCK_AUTO_RETRY_SECONDS
                await self._save_clock_auto_periods([p for p in self._clock_auto_periods if p != reserved_period])
        finally:
            if reserved_period in self._clock_auto_periods:
                self._clock_auto_retry_at = 0.0
            self.async_update_listeners()

    async def _async_notify_clock(
        self, automatic: bool, attempted_at: datetime, confirmed: ClockUpdate | None = None
    ) -> None:
        """Keep the latest correction or warning in the HA notification panel."""
        try:
            translations = await async_get_translations(self.hass, self.hass.config.language, "common", {DOMAIN})

            def text(key: str) -> str:
                return translations[f"component.{DOMAIN}.common.clock_{key}"]

            trigger = text("automatic" if automatic else "manual")
            when = attempted_at.isoformat(sep=" ", timespec="minutes")
            if confirmed is not None and confirmed.previous_clock is not None:
                title = text("corrected")
                message = text("correction").format(
                    previous=confirmed.previous_clock.isoformat(timespec="minutes"),
                    current=confirmed.reading.clock.isoformat(timespec="minutes"),
                )
            else:
                title = text("unconfirmed")
                message = text("next_auto" if automatic_clock_sync_enabled(self.config_entry) else "next_manual")
            persistent_notification.async_create(
                self.hass,
                f"{trigger} · {when}\n\n{message}",
                title=f"{self.config_entry.title} – {title}",
                notification_id=f"{DOMAIN}_clock_sync_{self.config_entry.entry_id}",
            )
        except (KeyError, ValueError, OSError, HomeAssistantError):
            # A presentation problem must never change the outcome of a write.
            _LOGGER.warning("Could not display the JURA clock notification", exc_info=True)

    async def _save_clock_auto_periods(self, periods: list[str]) -> None:
        if self._clock_auto_store is not None:
            await self._clock_auto_store.async_save(periods)
        self._clock_auto_periods = periods

    @staticmethod
    def _build_backend(config_entry: ConfigEntry) -> JuraBackend:
        data = config_entry.data
        return JuraConnectBackend(
            address=data[CONF_HOST],
            port=data.get(CONF_PORT, DEFAULT_PORT),
            pin=data.get(CONF_PIN, ""),
            conn_id=data[CONF_CONN_ID],
            auth_hash=data.get(CONF_AUTH_HASH, ""),
            machine_type=data.get(CONF_MACHINE_TYPE),
            weekday_timers=weekday_timers_enabled(config_entry),
            clock_sync=clock_sync_enabled(config_entry),
        )

    def _offline_snapshot(self) -> MachineSnapshot:
        """Synthesise an OFFLINE snapshot.

        Reuses the prior snapshot (counters, brews, settings, identity)
        when one exists so last-known values are retained internally, and
        flips ``handshake_state`` to the OFFLINE sentinel: entities render
        that as ``unavailable`` (never as zeros), while the connectivity
        binary_sensor surfaces the reachability flip. On the very first
        poll (no prior data) we return a minimal snapshot keyed by the
        configured address + conn_id — with ``brews_total`` left at its
        ``None`` default rather than a fabricated 0.
        """
        prior = self.data
        if prior is not None:
            return dataclasses.replace(prior, handshake_state=HANDSHAKE_STATE_OFFLINE)
        data = self.config_entry.data
        return MachineSnapshot(
            address=data.get(CONF_HOST, ""),
            conn_id=data.get(CONF_CONN_ID, ""),
            handshake_state=HANDSHAKE_STATE_OFFLINE,
            active_alerts=(),
            machine_type=data.get(CONF_MACHINE_TYPE),
        )

    @asynccontextmanager
    async def _machine_session(self) -> AsyncIterator[None]:
        """Serialize I/O and leave the dongle quiet after the previous session.

        Cancellation during the cooldown opens no connection and does not move
        the previous end time. Once I/O starts, errors and cancellation still
        require a quiet period before the next attempt. No command is retried.
        """
        async with self._session_lock:
            if self._last_session_end is not None:
                remaining = self.session_cooldown_seconds - (time.monotonic() - self._last_session_end)
                if remaining > 0:
                    await _sleep(remaining)
            try:
                yield
            finally:
                self._last_session_end = time.monotonic()

    async def _async_update_data(self) -> MachineSnapshot:
        try:
            async with self._machine_session():
                snapshot = await self.backend.fetch()
                await self._remember_timer_times(snapshot.timers)
        except JuraAuthError as err:
            self.last_poll_success = False
            if self._pairing_refused_for_good(err):
                raise ConfigEntryAuthFailed(f"authentication failed: {err}") from err
            # Also at setup: failing setup here would retry it with a fresh
            # coordinator, restarting the grace every time.
            return self._handle_offline_poll(err)
        except JuraBackendError as err:
            self.last_poll_success = False
            if _is_offline_error(err):
                return self._handle_offline_poll(err)
            raise UpdateFailed(f"backend error: {err}") from err
        except Exception as err:
            self.last_poll_success = False
            raise UpdateFailed(f"unexpected error: {err}") from err
        self.last_successful_update = datetime.now(UTC).isoformat()
        self.last_poll_success = True
        self._consecutive_offline = 0
        if self._refused_since is not None:
            _LOGGER.info("%s accepted the stored pairing again", self.config_entry.data.get(CONF_HOST))
            self._refused_since = None
            self._refusals = 0
        # Heating up / rinsing: poll faster so the Brew button returns soon.
        busy = bool(BUSY_ALERTS.intersection(snapshot.active_alerts))
        self.update_interval = timedelta(seconds=BUSY_SCAN_INTERVAL if busy else DEFAULT_SCAN_INTERVAL)
        return snapshot

    def _pairing_refused_for_good(self, err: JuraAuthError) -> bool:
        """Count a refused handshake; True once re-authentication is due.

        Home Assistant logs nothing for the refusals before that, since they
        return a snapshot like an offline poll, so the first one is logged
        here. Its own error at the escalation lacks how long the refusals
        lasted, which is what tells a lost pairing from a passing one.
        """
        now = time.monotonic()
        host = self.config_entry.data.get(CONF_HOST)
        if self._refused_since is None:
            self._refused_since = now
            _LOGGER.warning(
                "%s refused the stored pairing (%s); retrying on every poll, and asking to re-authenticate "
                "if it is still refused after %d minutes",
                host,
                err,
                REFUSED_PAIRING_GRACE_SECONDS // 60,
            )
        self._refusals += 1
        elapsed = now - self._refused_since
        if self._refusals < REFUSED_PAIRING_MIN_ATTEMPTS or elapsed < REFUSED_PAIRING_GRACE_SECONDS:
            return False
        _LOGGER.warning(
            "%s refused the stored pairing %d times over %d minutes, with no successful poll in between; "
            "asking to re-authenticate",
            host,
            self._refusals,
            elapsed // 60,
        )
        return True

    def _handle_offline_poll(self, err: BaseException) -> MachineSnapshot:
        """Classify an offline poll: tolerate a transient blip, else go OFFLINE.

        While our own followed-brew session owns the socket, a failed poll
        is expected — keep serving the last snapshot (or synthesise one if
        there is none yet) instead of counting it toward the outage streak.

        The dongle serves one TCP session at a time, so a poll that races a
        brew/command session (or hits the machine mid-dispense) fails even
        though the machine is reachable. Below OFFLINE_TOLERANCE we keep serving
        the last good snapshot so connectivity does not flap; only a sustained
        failure (or no prior data) surfaces the OFFLINE snapshot.
        """
        if self._follow_brew_active:
            if self.data is not None:
                return self.data
            return self._offline_snapshot()
        self._consecutive_offline += 1
        if self._consecutive_offline < OFFLINE_TOLERANCE and self.data is not None:
            _LOGGER.debug(
                "transient machine blip (%d/%d), keeping last snapshot: %s",
                self._consecutive_offline,
                OFFLINE_TOLERANCE,
                err,
            )
            return self.data
        _LOGGER.debug(
            "machine unreachable (%d consecutive), surfacing OFFLINE snapshot: %s",
            self._consecutive_offline,
            err,
        )
        return self._offline_snapshot()

    async def run_command(
        self,
        name: str,
        args: list[str] | tuple[str, ...] = (),
        *,
        allow_destructive: bool,
    ) -> dict[str, Any]:
        """Dispatch a named command, then refresh state so HA reflects the change."""
        try:
            async with self._machine_session():
                result = await self.backend.run_named(
                    name,
                    args,
                    allow_destructive=allow_destructive,
                )
        except JuraAuthError as err:
            # No refusal grace here: the user is watching this command right
            # now, so an immediate re-authenticate request is honest feedback.
            # The grace exists for unattended polls.
            raise ConfigEntryAuthFailed(f"authentication failed: {err}") from err
        except JuraBackendError as err:
            raise UpdateFailed(f"backend error: {err}") from err

        await self.async_request_refresh()
        return result

    def brew_blocker(self, product: str | None = None) -> str | None:
        """The active alert that prevents brewing right now, or ``None``.

        Machine-wide blockers first (:data:`BREW_BLOCKING_ALERTS`, e.g.
        heating up, switch-off delay), then -- for ``product`` -- the
        profile's per-product blocking reported by the machine
        (``blocked_products``, e.g. no milk drinks while the milk system
        needs cleaning). Highest-priority alert first, same order as the
        status sensor. ``None`` without a snapshot or while OFFLINE:
        reachability is judged separately.
        """
        snapshot = self.data
        if snapshot is None or snapshot.handshake_state == HANDSHAKE_STATE_OFFLINE:
            return None
        blocker = _first_by_priority(set(snapshot.active_alerts) & BREW_BLOCKING_ALERTS)
        if blocker is not None:
            return blocker
        if product is not None and product.casefold() in {p.casefold() for p in snapshot.blocked_products}:
            return _first_by_priority(set(snapshot.blocking_alerts)) or "product_blocked"
        return None

    def _set_brew_pending(self, pending: bool) -> None:
        self.brew_pending = pending
        self.async_update_listeners()

    async def run_brew(
        self,
        recipe: str,
        *,
        follow_seconds: float | None = None,
        product: str | None = None,
    ) -> dict[str, Any]:
        """Start a brew and follow its progress stream, then refresh state.

        Blocks for the duration of the dispense (bounded by
        ``follow_seconds``) because the ``@TV:`` stream needs the session
        open. Defaults to the ``brew_follow_seconds`` entry option. Polls
        colliding with it are not treated as an outage.

        Refused up front (translated ``HomeAssistantError``) while another
        brew runs (``brew_in_progress``) or the machine is not ready
        (``machine_not_ready``, e.g. heating up, switching off, or the
        requested ``product`` blocked by the machine): the machine ACKs a
        recipe it cannot brew and silently ignores it. Failures surface as translated
        errors too: ``machine_unreachable`` (and the machine is marked
        OFFLINE at once), ``brew_not_started`` (no progress after the ACK),
        ``brew_failed``.

        A snapshot whose handshake state is OFFLINE is *not* refused up
        front on this service/card path: the attempt doubles as the
        reachability probe, so a machine that woke since the last poll can
        still brew instead of waiting for the next poll to clear OFFLINE.
        (The Brew *button* is gated on OFFLINE; this is the deliberate
        asymmetry between a visible press and an explicit service call.)
        ``machine_unreachable`` plus the immediate OFFLINE marking cover
        the genuinely-off case.
        """
        if self.brew_pending:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="brew_in_progress")
        blocker = self.brew_blocker(product)
        if blocker is not None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="machine_not_ready",
                translation_placeholders={"state": blocker.replace("_", " ")},
            )
        if follow_seconds is None:
            follow_seconds = self.brew_follow_seconds
        self._set_brew_pending(True)
        try:
            async with self._machine_session():
                self._follow_brew_active = True
                try:
                    result = await self.backend.follow_brew(
                        recipe, follow_seconds=follow_seconds, start_timeout=BREW_START_TIMEOUT
                    )
                finally:
                    self._follow_brew_active = False
        except JuraAuthError as err:
            # No refusal grace here: the user is watching this brew right now,
            # so an immediate re-authenticate request is honest feedback. The
            # grace below exists for unattended polls.
            raise ConfigEntryAuthFailed(f"authentication failed: {err}") from err
        except JuraBrewNotStartedError as err:
            await self.async_request_refresh()
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="brew_not_started") from err
        except JuraBackendError as err:
            if _is_offline_error(err):
                self.mark_offline(err)
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="machine_unreachable",
                ) from err
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="brew_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        finally:
            self._set_brew_pending(False)
        await self.async_request_refresh()
        frames = result.get("frames") or []
        if self.data is not None:
            self.async_set_updated_data(dataclasses.replace(self.data, progress=frames[-1] if frames else None))
        return result

    def mark_offline(self, err: BaseException) -> None:
        """A command proved the machine unreachable: surface OFFLINE now.

        Skips the poll tolerance (meant for polls racing our own sessions);
        the next successful poll brings the machine back as usual.
        """
        self._consecutive_offline = max(self._consecutive_offline, OFFLINE_TOLERANCE - 1)
        self.async_set_updated_data(self._handle_offline_poll(err))

    async def write_setting(self, name: str, value: str) -> None:
        """Write a machine setting (validated by the profile) and reflect it
        in coordinator state immediately.

        ``async_request_refresh`` is debounced — relying on it alone
        leaves the writable entities showing the stale value for up to
        the polling interval. The backend's post-write read-back gives
        us the canonical stored form, so we push it into ``self.data``
        via ``async_set_updated_data`` and notify listeners in one
        shot.
        """
        try:
            async with self._machine_session():
                new_hex = await self.backend.write_setting(name, value)
        except JuraAuthError as err:
            # No refusal grace here: the user is watching this write right now,
            # so an immediate re-authenticate request is honest feedback. The
            # grace below exists for unattended polls.
            raise ConfigEntryAuthFailed(f"authentication failed: {err}") from err
        except JuraBackendError as err:
            raise UpdateFailed(f"backend error: {err}") from err

        if self.data is not None and new_hex:
            updated_settings = {**self.data.settings, name: new_hex}
            self.async_set_updated_data(dataclasses.replace(self.data, settings=updated_settings))
