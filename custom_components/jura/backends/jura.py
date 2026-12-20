"""Concrete backend bridging the integration to the ``jura_connect`` library.

The library is synchronous and serves one TCP session at a time. We open
a fresh :class:`jura_connect.JuraClient` for every operation and ferry
all blocking I/O through :func:`asyncio.to_thread` so the coordinator
keeps running on the event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from datetime import time as local_time
from threading import Event
from typing import Any, TypeVar

from jura_connect import (
    DestructiveCommandError,
    HandshakeError,
    JuraClient,
    MachineProfile,
    PairingTimeout,
    discover,
    load_profile,
    lookup_by_article_number,
    run_named,
    scan_tcp,
    tcp_probe,
)
from jura_connect.client import BREW_REPLY_MATCH
from jura_connect.clock import SUPPORTED_CLOCK_PROFILES

from ..clock import ClockReading, ClockReference, ClockUpdate
from ..timers import (
    ALL_DAYS_SLOT,
    SUPPORTED_TIMER_PROFILES,
    WEEKDAY_SLOTS,
    TimerAction,
    TimerSlot,
    TimerUpdate,
    target_timer,
)
from .base import (
    DiscoveredMachine,
    JuraAuthError,
    JuraBackend,
    JuraBackendError,
    JuraBrewNotStartedError,
    MachineSnapshot,
)
from .clock import read_clock, start_clock_sync

_LOGGER = logging.getLogger(__name__)
_ClockResult = TypeVar("_ClockResult", ClockReading, ClockUpdate)

# Slack on top of follow + start + read timeouts before a brew session that
# is still blocked counts as stuck and its socket gets closed.
_BREW_BUDGET_MARGIN = 15.0


def _resolve_profile_and_name(machine_type: str | None) -> tuple[MachineProfile | None, str | None]:
    """Load the per-machine profile + look up its friendly name.

    Returns ``(None, None)`` for an unset or unknown machine_type so the
    backend silently falls through to the EF536 baseline.
    """
    if not machine_type:
        return None, None
    try:
        profile = load_profile(machine_type)
    except KeyError:
        _LOGGER.warning("unknown machine_type %r, falling through to baseline", machine_type)
        return None, None
    # Friendly-name lookup: walk the catalogue once.
    friendly: str | None = None
    from jura_connect import known_machine_names

    for name, code in known_machine_names():
        if code == machine_type:
            friendly = name
            break
    return profile, friendly


def _open_session(client: JuraClient) -> None:
    """Handshake with the stored pairing, telling a refusal from silence.

    ``PairingTimeout`` (no ``@hp4``/``@hp5`` at all) is a ``HandshakeError``
    in the library, but nothing refused anything: report it as unreachable
    -- "timed out" is what the coordinator's offline classifier keys on --
    and keep :class:`JuraAuthError` for an actual ``@hp5`` refusal.
    """
    try:
        handshake = client.connect()
    except PairingTimeout as err:
        raise JuraBackendError(f"handshake timed out: {err}") from err
    if handshake.state != "CORRECT":
        raise JuraAuthError(f"handshake state {handshake.state}")


class JuraConnectBackend(JuraBackend):
    """Async wrapper around ``jura_connect.JuraClient``."""

    def __init__(
        self,
        address: str,
        port: int = 51515,
        *,
        pin: str = "",
        conn_id: str,
        auth_hash: str = "",
        machine_type: str | None = None,
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
        weekday_timers: bool = False,
        clock_sync: bool = False,
    ) -> None:
        self.address = address
        self.port = port
        self.pin = pin
        self.conn_id = conn_id
        self.auth_hash = auth_hash
        self.machine_type = machine_type or None
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.weekday_timers = weekday_timers and self.machine_type in SUPPORTED_TIMER_PROFILES
        self.clock_sync = clock_sync and self.machine_type in SUPPORTED_CLOCK_PROFILES
        self._profile, self._machine_type_name = _resolve_profile_and_name(self.machine_type)

    def _make_client(self) -> JuraClient:
        return JuraClient(
            self.address,
            self.port,
            pin=self.pin,
            conn_id=self.conn_id,
            auth_hash=self.auth_hash,
            connect_timeout=self.connect_timeout,
            read_timeout=self.read_timeout,
            profile=self._profile,
        )

    async def pair(self, on_prompt: Callable[[str], None] | None = None) -> str:
        def _do() -> str:
            client = self._make_client()
            try:
                result = client.pair(on_user_prompt=on_prompt)
            except PairingTimeout as err:
                # Silence, not a refusal: same invariant as _open_session.
                # The config flow's timeout classifier keys on "timed out"
                # in the message; JuraBackendError keeps the pair-failed
                # screen's wording ("press OK when prompted") accurate.
                raise JuraBackendError(f"pairing timed out: {err}") from err
            except HandshakeError as err:
                raise JuraAuthError(f"handshake failed: {err}") from err
            except OSError as err:
                raise JuraBackendError(f"connection failed: {err}") from err
            finally:
                client.close()
            if result.state != "CORRECT" or not result.new_hash:
                raise JuraAuthError(f"pairing rejected: {result.state}")
            return result.new_hash

        new_hash = await asyncio.to_thread(_do)
        self.auth_hash = new_hash
        return new_hash

    async def check_pairing(self) -> None:
        def _do() -> None:
            client = self._make_client()
            try:
                _open_session(client)
            except HandshakeError as err:
                raise JuraAuthError(str(err)) from err
            except OSError as err:
                raise JuraBackendError(f"I/O error talking to machine: {err}") from err
            finally:
                client.close()

        await asyncio.to_thread(_do)

    async def fetch(self) -> MachineSnapshot:
        def _do() -> MachineSnapshot:
            client = self._make_client()
            try:
                _open_session(client)
                info = client.read_machine_info()
                # Brew counters are optional — older firmware doesn't
                # populate the @TR:32 statistics bank, and per the
                # library docs returns empty pages. Tolerate any
                # failure here and ship the rest of the snapshot.
                try:
                    counters = client.read_product_counters()
                    brews_total = counters.total
                    brews = dict(counters.by_name)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("product counters unavailable: %s", err)
                    brews_total = None
                    brews = {}
                # Settings (per profile). One batch @TM:00,FC bank read
                # with per-setting fallback inside the library — a single
                # round trip for profiles that declare the bank. Skip
                # cleanly when no profile is configured (read_all_settings
                # raises RuntimeError without one).
                settings_values: dict[str, str] = {}
                if self._profile is not None:
                    try:
                        snap = client.read_all_settings()
                        settings_values = {r.name: r.raw for r in snap.readings if r.name}
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug("settings read unavailable: %s", err)
                timers: dict[str, TimerSlot] = {}
                if self.weekday_timers:
                    try:
                        timers = self._read_timers(client)
                    except (ValueError, OSError) as err:
                        _LOGGER.debug("weekday timer read unavailable: %s", err)
            except HandshakeError as err:
                raise JuraAuthError(str(err)) from err
            except OSError as err:
                raise JuraBackendError(f"I/O error talking to machine: {err}") from err
            finally:
                client.close()
            return MachineSnapshot(
                address=self.address,
                conn_id=info.conn_id,
                handshake_state=info.handshake_state,
                active_alerts=info.status.active_alerts,
                errors=info.status.errors,
                info=info.status.info,
                process=info.status.process,
                # Wire-order decoded name/value pairs; counters the
                # machine doesn't report are simply absent (not zero).
                counters=dict(info.maintenance_counters.counters),
                percents=dict(info.maintenance_percent.percent),
                raw_status_hex=info.status.raw.hex().upper(),
                brews=brews,
                brews_total=brews_total,
                machine_type=self.machine_type,
                machine_type_name=self._machine_type_name,
                settings=settings_values,
                blocked_products=tuple(info.status.blocked_products),
                blocking_alerts=tuple(info.status.blocking_alerts),
                progress=None,
                timers=timers,
            )

        return await asyncio.to_thread(_do)

    async def lock(self) -> None:
        await self.run_named("lock")

    async def unlock(self) -> None:
        await self.run_named("unlock")

    async def _clock_operation(self, operation: Callable[[JuraClient, Event], _ClockResult]) -> _ClockResult:
        if not self.clock_sync:
            raise JuraBackendError("Clock synchronization is not enabled for this JURA")
        stop = Event()

        def _do() -> _ClockResult:
            client = self._make_client()
            try:
                if client.connect().state != "CORRECT":
                    raise JuraAuthError("JURA authentication rejected")
                return operation(client, stop)
            except HandshakeError as err:
                raise JuraAuthError(str(err)) from err
            except (OSError, ValueError) as err:
                raise JuraBackendError(f"JURA clock operation failed: {err}") from err
            finally:
                try:
                    client.close()
                except OSError:
                    # Preserve the write outcome, especially an uncertain ACK.
                    _LOGGER.debug("Closing the JURA clock session failed", exc_info=True)

        task = asyncio.create_task(asyncio.to_thread(_do))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            # Do not give up the coordinator's session while the worker
            # is still holding the dongle or sending the keypad release.
            try:
                await task
            except (JuraBackendError, OSError, TimeoutError):
                _LOGGER.debug("JURA clock session ended after cancellation", exc_info=True)
            raise

    async def start_clock_sync(self, reference: ClockReference) -> ClockUpdate:
        return await self._clock_operation(lambda client, stop: start_clock_sync(client, reference, stop))

    async def read_clock(self, reference: ClockReference) -> ClockReading:
        return await self._clock_operation(lambda client, stop: read_clock(client, reference, stop))

    async def write_setting(self, name: str, value: str) -> str:
        """Write a setting and return the post-write stored hex.

        Validation happens inside :meth:`JuraClient.set_setting` —
        the library accepts either an ITEM name (``"30min"``,
        ``"english"``) or the wire-format hex, refuses anything else
        before the request hits the wire, and raises :class:`ValueError`
        on rejection.

        Returns the canonical read-back hex so the coordinator can
        update the in-memory snapshot without waiting for the next
        poll. For ItemSlider settings the dongle stores a stripped
        suffix (writing ``211E`` reads back ``1E``); the caller's
        :meth:`SettingDef.item_from_hex` resolves it for display.
        """
        if self._profile is None:
            raise JuraBackendError("no machine profile loaded; cannot write settings")
        if self._profile.setting_by_name.get(name) is None:
            raise JuraBackendError(f"setting {name!r} not in profile {self._profile.code}")

        def _do() -> str:
            client = self._make_client()
            try:
                _open_session(client)
                try:
                    client.set_setting(name, value)
                except ValueError as err:
                    raise JuraBackendError(f"setting {name!r}: {err}") from err
                # Read back via the name-based API for the canonical
                # stored form. ``get_setting`` returns a SettingValue
                # whose ``raw`` is what's actually on the dongle
                # (post type-tag strip on AutoOFF etc.).
                stored = client.get_setting(name).raw
            except HandshakeError as err:
                raise JuraAuthError(str(err)) from err
            except OSError as err:
                raise JuraBackendError(f"I/O error talking to machine: {err}") from err
            finally:
                client.close()
            return stored

        return await asyncio.to_thread(_do)

    @staticmethod
    def _read_timers(client: JuraClient) -> dict[str, TimerSlot]:
        return client.read_weekday_timers()

    async def update_timer(self, slot: str, action: TimerAction, value: local_time | None) -> TimerUpdate:
        if not self.weekday_timers or slot not in WEEKDAY_SLOTS.values():
            raise JuraBackendError("Weekday timer address is not enabled for this machine")

        def _do() -> TimerUpdate:
            client = self._make_client()
            try:
                if client.connect().state != "CORRECT":
                    raise JuraAuthError("JURA authentication rejected")
                before = self._read_timers(client)
                if before[ALL_DAYS_SLOT] != TimerSlot(None, None):
                    raise JuraBackendError("Clear the all-days timer on the JURA before editing weekdays")
                desired = target_timer(before[slot], action, value)
                if desired == before[slot]:
                    return TimerUpdate(before, before[slot].on)
                day = next(day for day, address in WEEKDAY_SLOTS.items() if address == slot)
                return client.set_weekday_timer(day, desired.on)
            except HandshakeError as err:
                raise JuraAuthError(str(err)) from err
            except (OSError, ValueError) as err:
                raise JuraBackendError(f"Weekday timer operation failed: {err}") from err
            finally:
                client.close()

        # Cancellation of the caller must not release the coordinator's
        # session lock while the executor still owns the dongle.
        task = asyncio.create_task(asyncio.to_thread(_do))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            except (JuraBackendError, OSError, TimeoutError):
                _LOGGER.debug("Weekday timer operation ended after cancellation", exc_info=True)
            raise

    async def run_named(
        self,
        name: str,
        args: list[str] | tuple[str, ...] = (),
        *,
        allow_destructive: bool = False,
    ) -> dict[str, Any]:
        arg_tuple = tuple(args)

        def _do() -> dict[str, Any]:
            client = self._make_client()
            try:
                _open_session(client)
                result = run_named(
                    client,
                    name,
                    arg_tuple,
                    allow_destructive=allow_destructive,
                )
            except DestructiveCommandError:
                raise
            except HandshakeError as err:
                raise JuraAuthError(str(err)) from err
            except OSError as err:
                raise JuraBackendError(f"I/O error talking to machine: {err}") from err
            finally:
                client.close()
            return result.to_dict()

        return await asyncio.to_thread(_do)

    async def follow_brew(
        self,
        recipe_hex: str,
        *,
        follow_seconds: float = 120.0,
        start_timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Send ``@TP:<recipe>`` and watch ``@TV:`` progress until ENJOY/timeout.

        The session stays open for the whole dispense, so the coordinator
        suppresses offline classification while this runs. Returns
        ``{"ack": str, "frames": [ProductProgress.to_dict()...]}``.

        Bounded twice, because the dongle serves one session at a time and
        everything else (polls, other commands) waits for this one:

        * no progress frame within ``start_timeout`` after the ACK -> the
          machine did not start (e.g. heating up; it ACKs and ignores the
          recipe) -> :class:`JuraBrewNotStartedError`;
        * a hard overall budget; if the worker thread is still blocked after
          it, its socket is closed so the thread ends and the session frees.
        """
        holder: dict[str, Any] = {}

        def _do() -> dict[str, Any]:
            client = self._make_client()
            holder["client"] = client
            try:
                _open_session(client)
                ack = client.request(f"@TP:{recipe_hex}", match=BREW_REPLY_MATCH, timeout=self.read_timeout)
                if ack.lower().startswith("@an:error"):
                    raise JuraBackendError(f"machine refused brew: {ack}")
                first = next(iter(client.iter_progress(timeout=min(start_timeout, follow_seconds))), None)
                if first is None:
                    raise JuraBrewNotStartedError(f"no brew progress within {start_timeout:.0f}s after {ack!r}")
                frames = [first.to_dict()]
                if not first.is_complete:
                    # Follow window measured from the first frame: the ACK
                    # wait and the start probe must not eat into it, else a
                    # slow brew is reported finished before ENJOY.
                    deadline = time.monotonic() + follow_seconds
                    for update in client.iter_progress(until=deadline):
                        frames.append(update.to_dict())
                        if update.is_complete:
                            break
            except HandshakeError as err:
                raise JuraAuthError(str(err)) from err
            except OSError as err:
                raise JuraBackendError(f"I/O error talking to machine: {err}") from err
            finally:
                client.close()
            return {"ack": ack, "frames": frames}

        budget = follow_seconds + start_timeout + 3 * self.read_timeout + _BREW_BUDGET_MARGIN
        try:
            return await asyncio.wait_for(asyncio.to_thread(_do), budget)
        except TimeoutError:
            client = holder.get("client")
            if client is not None:
                with contextlib.suppress(Exception):
                    client.conn.close()
            # `from None`: a stuck session is not proof the machine is off.
            raise JuraBackendError(f"brew session did not finish within {budget:.0f}s") from None


# --------------------------------------------------------------------- #
# Discovery helpers (async-friendly wrappers around the library)
# --------------------------------------------------------------------- #


async def discover_machines(
    *,
    udp_timeout: float = 3.0,
    tcp_timeout: float = 0.4,
) -> list[DiscoveredMachine]:
    """Run UDP broadcast first, fall back to a TCP sweep.

    Returns the union of both, deduplicated by address. Empty list if
    nothing was found or discovery raised — discovery should never break
    the config flow.
    """

    def _udp() -> list[DiscoveredMachine]:
        try:
            return [
                DiscoveredMachine(
                    address=m.address,
                    name=m.name,
                    fw=m.fw,
                    via="udp",
                    article_number=m.article_number or None,
                )
                for m in discover(timeout=udp_timeout)
            ]
        except OSError as err:
            _LOGGER.debug("UDP discovery failed: %s", err)
            return []

    def _tcp(skip: set[str]) -> list[DiscoveredMachine]:
        try:
            return [
                DiscoveredMachine(address=addr, name=addr, via="tcp")
                for addr in scan_tcp(timeout=tcp_timeout)
                if addr not in skip
            ]
        except OSError as err:
            _LOGGER.debug("TCP discovery failed: %s", err)
            return []

    udp_hits = await asyncio.to_thread(_udp)
    skip = {m.address for m in udp_hits}
    tcp_hits = await asyncio.to_thread(_tcp, skip)
    return udp_hits + tcp_hits


async def probe_address(address: str, port: int = 51515) -> bool:
    """Return True if ``address`` accepts TCP/51515."""

    def _do() -> bool:
        try:
            return tcp_probe(address, port=port)
        except OSError:
            return False

    return await asyncio.to_thread(_do)


async def machine_type_from_article(article_number: int | None) -> str | None:
    """Map a UDP-discovered article number to an EF code, if known.

    ``lookup_by_article_number`` reads the bundled machine catalogue off
    disk, so the lookup runs in a worker thread to keep the config-flow
    event loop unblocked — the same convention as the other helpers here.
    """
    if not article_number:
        return None

    def _do() -> str | None:
        entry = lookup_by_article_number(article_number)
        return entry.ef_code if entry else None

    return await asyncio.to_thread(_do)
