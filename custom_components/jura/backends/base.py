"""Abstract backend interface for talking to a Jura machine.

A backend hides the synchronous nature of the ``jura_connect`` library
from the rest of the integration; concrete implementations are
responsible for marshalling blocking I/O onto a thread executor so the
coordinator/config-flow code stays naturally async.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import time
from typing import Any

from ..clock import ClockReading, ClockReference, ClockUpdate
from ..timers import TimerAction, TimerSlot, TimerUpdate


@dataclass(frozen=True)
class MachineSnapshot:
    """One snapshot of all read-only state we pull on each poll."""

    address: str
    conn_id: str
    handshake_state: str
    active_alerts: tuple[str, ...]
    counters: dict[str, int] = field(default_factory=dict)
    percents: dict[str, int] = field(default_factory=dict)
    raw_status_hex: str = ""
    # jura_connect 0.7+ splits the active alerts by severity (lifted
    # from the per-machine ALERT.Type XML attribute). Surface them so
    # entities can drive state and grouping off the cleaner split.
    errors: tuple[str, ...] = field(default_factory=tuple)
    info: tuple[str, ...] = field(default_factory=tuple)
    process: tuple[str, ...] = field(default_factory=tuple)
    # Per-product brew counts. ``brews`` is keyed by product name (e.g.
    # "espresso"); ``brews_total`` is the global counter from slot 0.
    # Empty dict if the machine doesn't support the @TR:32 statistics
    # bank (e.g. TT237W V06.11 reports zero pages).
    brews: dict[str, int] = field(default_factory=dict)
    # None when the @TR:32 statistics bank could not be read this poll
    # (machine asleep mid-standby, unsupported firmware, read timeout) —
    # the entity goes unavailable instead of reporting a false 0.
    brews_total: int | None = None
    # Machine variant identification. ``machine_type`` is the EF code
    # ("EF1091" for an S8 EB) configured for the integration;
    # ``machine_type_name`` is the catalogue's friendly name
    # ("S8 (EB)"). Both are ``None`` when the user picked the baseline.
    machine_type: str | None = None
    machine_type_name: str | None = None
    # Current value of each machine setting, keyed by setting name.
    # The value is the raw hex string read from the wire — entities
    # decode it back to a friendly name via the profile's SettingDef.
    # Empty if no profile is configured or the machine doesn't expose
    # the requested setting.
    settings: dict[str, str] = field(default_factory=dict)
    # Lowercase profile product names the machine refuses right now
    # (derived by the library from profile-declared blocking alerts).
    # Used to gate the brew button so it goes unavailable instead of
    # erroring when the machine won't dispense the selected product.
    blocked_products: tuple[str, ...] = ()
    # Active alerts that block at least one product kind (profile metadata);
    # the reason shown when a requested product is in blocked_products.
    blocking_alerts: tuple[str, ...] = ()
    # Last @TV: ProductProgress.to_dict() seen from a followed brew
    # (see coordinator.run_brew). None until a brew has been followed.
    progress: dict[str, Any] | None = None
    timers: dict[str, TimerSlot] = field(default_factory=dict)


@dataclass(frozen=True)
class DiscoveredMachine:
    """A machine surfaced by discovery (UDP broadcast or TCP fallback)."""

    address: str
    name: str
    fw: str = ""
    via: str = "udp"  # "udp" | "tcp"
    article_number: int | None = None  # from UDP broadcast; None for TCP-only hits


class JuraBackendError(Exception):
    """Base for backend-level failures."""


class JuraAuthError(JuraBackendError):
    """Pairing / handshake rejected by the machine (re-auth required)."""


class JuraBrewNotStartedError(JuraBackendError):
    """The machine ACKed the recipe but showed no brew progress in time.

    Typical while it is still heating up: it accepts ``@TP:`` and never
    dispenses. The follow stops early instead of holding the session.
    """


class ClockWriteUnverified(JuraBackendError):
    """The clock may have been written; no automatic retry is safe."""


class JuraBackend(ABC):
    """Async-facing protocol used by the coordinator and config flow."""

    async def start_clock_sync(self, reference: ClockReference) -> ClockUpdate:
        raise JuraBackendError("This backend does not support JURA clock synchronization")

    async def read_clock(self, reference: ClockReference) -> ClockReading:
        raise JuraBackendError("This backend does not support JURA clock verification")

    @abstractmethod
    async def pair(self, on_prompt: Callable[[str], None] | None = None) -> str:
        """Run the pair flow. Returns the new auth-hash to persist."""

    @abstractmethod
    async def check_pairing(self) -> None:
        """Open one session with the stored pairing and hang up.

        Raises :class:`JuraAuthError` when the machine refuses the
        handshake and plain :class:`JuraBackendError` when it cannot be
        reached, so callers can tell a refusal from silence.
        """

    @abstractmethod
    async def fetch(self) -> MachineSnapshot:
        """Read status + maintenance counters + percents in one round."""

    @abstractmethod
    async def lock(self) -> None:
        """Lock the front-panel display."""

    @abstractmethod
    async def unlock(self) -> None:
        """Unlock the front-panel display."""

    @abstractmethod
    async def follow_brew(
        self,
        recipe_hex: str,
        *,
        follow_seconds: float = 120.0,
        start_timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Start a brew from a raw recipe hex and follow its ``@TV:`` progress stream.

        Raises :class:`JuraBrewNotStartedError` when no progress frame arrives
        within ``start_timeout`` seconds after the ACK.
        Returns ``{"ack": str, "frames": [ProductProgress.to_dict()...]}``.
        """

    @abstractmethod
    async def run_named(
        self,
        name: str,
        args: list[str] | tuple[str, ...] = (),
        *,
        allow_destructive: bool = False,
    ) -> dict[str, Any]:
        """Dispatch a named command from the library's registry."""

    @abstractmethod
    async def write_setting(self, name: str, value: str) -> str:
        """Write one machine setting by snake_case name + user-facing value.

        Implementations are responsible for validating ``value`` against
        the active machine profile and translating to the wire-format
        hex string. Returns the canonical stored value as read back
        from the dongle after the write — for most settings this is
        the same hex that was written, but for ItemSlider settings
        like AutoOFF the dongle stores a stripped form (``211E`` ->
        ``1E``) and the caller needs the stored form to update the
        in-memory snapshot.
        """

    async def update_timer(self, slot: str, action: TimerAction, value: time | None) -> TimerUpdate:
        """Read the timer block and verify a single weekday change."""
        raise JuraBackendError("Weekday timers are not supported by this backend")
