"""A refused handshake is retried before Home Assistant is asked to re-authenticate.

``@hp5:01`` (WRONG_HASH) cannot tell a forgotten pairing from a stale or
briefly refused one, and ConfigEntryAuthFailed stops Home Assistant's polling
for good. All machine I/O is mocked; only the coordinator's own clock is
replaced.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.jura import coordinator as coordinator_module
from custom_components.jura.backends.base import JuraAuthError, JuraBackendError
from custom_components.jura.coordinator import (
    HANDSHAKE_STATE_OFFLINE,
    REFUSED_PAIRING_GRACE_SECONDS,
    REFUSED_PAIRING_MIN_ATTEMPTS,
    JuraCoordinator,
)

REFUSED = JuraAuthError("handshake state WRONG_HASH")
UNREACHABLE = JuraBackendError("connection refused")


@pytest.fixture
def clock(monkeypatch) -> SimpleNamespace:
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


@pytest.fixture
def coordinator(mock_backend, fake_config_entry) -> JuraCoordinator:
    return JuraCoordinator(AsyncMock(), fake_config_entry, backend=mock_backend)


async def poll(coordinator: JuraCoordinator):
    """One poll, storing the result the way DataUpdateCoordinator does."""
    coordinator.data = await coordinator._async_update_data()
    return coordinator.data


async def refuse_at(coordinator, mock_backend, clock, *times):
    mock_backend.fetch.side_effect = REFUSED
    for t in times:
        clock.now = t
        await poll(coordinator)


def test_grace_is_ten_minutes_and_three_attempts():
    assert REFUSED_PAIRING_GRACE_SECONDS == 600
    assert REFUSED_PAIRING_MIN_ATTEMPTS == 3


async def test_a_refusal_is_retried_like_an_unreachable_machine(coordinator, mock_backend, clock, sample_snapshot):
    await poll(coordinator)
    mock_backend.fetch.side_effect = REFUSED

    first = await poll(coordinator)
    second = await poll(coordinator)

    # Same tolerance as an offline blip: the last snapshot, then OFFLINE.
    assert first is sample_snapshot
    assert second.handshake_state == HANDSHAKE_STATE_OFFLINE
    assert coordinator.last_poll_success is False


async def test_a_refusal_at_setup_does_not_fail_setup(coordinator, mock_backend, clock):
    """Like a switched-off machine at startup; failing setup here would restart the grace on every retry."""
    mock_backend.fetch.side_effect = REFUSED

    snapshot = await poll(coordinator)

    assert snapshot.handshake_state == HANDSHAKE_STATE_OFFLINE


@pytest.mark.parametrize(("last_refusal", "escalates"), [(1599.0, False), (1600.0, True)])
async def test_refusals_for_the_whole_grace_ask_to_re_authenticate(
    coordinator, mock_backend, clock, last_refusal, escalates
):
    await refuse_at(coordinator, mock_backend, clock, 1000.0, 1060.0)
    clock.now = last_refusal

    if escalates:
        with pytest.raises(ConfigEntryAuthFailed, match="WRONG_HASH"):
            await poll(coordinator)
    else:
        await poll(coordinator)


async def test_refusals_far_apart_ask_on_the_third(coordinator, mock_backend, clock):
    """Two refusals a day apart are not enough on their own; a third, with none accepted, is."""
    await refuse_at(coordinator, mock_backend, clock, 1000.0, 90_000.0)

    clock.now = 90_060.0
    with pytest.raises(ConfigEntryAuthFailed):
        await poll(coordinator)


async def test_an_accepted_handshake_starts_over(coordinator, mock_backend, clock):
    await refuse_at(coordinator, mock_backend, clock, *(1000.0 + 60 * i for i in range(9)))
    mock_backend.fetch.side_effect = None
    clock.now = 1540.0
    await poll(coordinator)

    await refuse_at(coordinator, mock_backend, clock, 1600.0, 1660.0, 1720.0)

    assert coordinator.last_poll_success is False


async def test_a_switched_off_machine_does_not_reset_the_count(coordinator, mock_backend, clock):
    """A pairing that is really gone must still be reported if the machine is only ever on briefly."""
    await refuse_at(coordinator, mock_backend, clock, 1000.0, 1060.0)
    mock_backend.fetch.side_effect = UNREACHABLE
    for t in (1120.0, 1180.0, 5000.0):
        clock.now = t
        await poll(coordinator)
    mock_backend.fetch.side_effect = REFUSED

    clock.now = 50_000.0
    with pytest.raises(ConfigEntryAuthFailed):
        await poll(coordinator)


async def test_refusing_and_recovering_are_each_logged_once(coordinator, mock_backend, clock, caplog):
    caplog.set_level(logging.INFO, logger=coordinator_module.__name__)
    await refuse_at(coordinator, mock_backend, clock, 1000.0, 1060.0, 1120.0)
    mock_backend.fetch.side_effect = None
    await poll(coordinator)
    await poll(coordinator)

    messages = [r.getMessage() for r in caplog.records if r.name == coordinator_module.__name__]
    refused = [m for m in messages if "refused the stored pairing" in m]
    accepted = [m for m in messages if "accepted the stored pairing again" in m]
    assert len(refused) == 1
    assert "WRONG_HASH" in refused[0]
    assert len(accepted) == 1


async def test_asking_to_re_authenticate_is_logged(coordinator, mock_backend, clock, caplog):
    """With how long the machine refused: Home Assistant's own error does not say."""
    await refuse_at(coordinator, mock_backend, clock, 1000.0, 1300.0)
    clock.now = 1600.0

    with pytest.raises(ConfigEntryAuthFailed):
        await poll(coordinator)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("re-authenticat" in m and "3 times" in m for m in warnings), warnings
