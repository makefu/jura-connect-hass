"""End-to-end backend tests using the jura_connect in-process simulator.

These exercise the real wire protocol — encoding, framing, handshake,
maintenance reads — without needing a physical coffee machine. If you
break the protocol contract between this integration and the library
these tests will catch it.
"""

from __future__ import annotations

import socket
import threading

import pytest

jura_connect = pytest.importorskip("jura_connect")
simulator = pytest.importorskip("jura_connect.simulator")

from jura_connect.client import HandshakeError  # noqa: E402

from custom_components.jura.backends import jura as jura_backend  # noqa: E402
from custom_components.jura.backends.base import JuraAuthError, JuraBackendError  # noqa: E402
from custom_components.jura.backends.jura import (  # noqa: E402
    JuraConnectBackend,
    machine_type_from_article,
)
from custom_components.jura.coordinator import _is_offline_error  # noqa: E402


@pytest.fixture
def running_simulator():
    cfg = simulator.SimulatorConfig(
        name="SimMachine",
        require_user_accept=False,
    )
    with simulator.run_in_thread(cfg) as sim:
        yield sim


async def test_fetch_round_trip(running_simulator):
    host, port = running_simulator.address
    backend = JuraConnectBackend(
        host,
        port,
        conn_id="ha-test",
        # auth_hash is empty but simulator allows it when require_user_accept=False
    )

    # First: pair to establish credentials (no human required in this config).
    new_hash = await backend.pair()
    assert len(new_hash) == 64

    snapshot = await backend.fetch()

    assert snapshot.address == host
    assert snapshot.handshake_state == "CORRECT"
    # Simulator's DEFAULT_MAINT_COUNTERS = "001500010008015 8 0E21 005B"
    assert snapshot.counters["cleaning"] == 0x0015
    assert snapshot.counters["filter_change"] == 0x0001
    assert snapshot.counters["descale"] == 0x0008
    # MAINT_PERCENT = "50FF1E" -> cleaning=80, filter=255, descale=30
    assert snapshot.percents["cleaning"] == 0x50
    assert snapshot.percents["filter_change"] == 0xFF
    assert snapshot.percents["descale"] == 0x1E
    assert snapshot.progress is None
    assert snapshot.blocked_products == ()


async def test_fetch_includes_brews_and_machine_type(running_simulator):
    """Simulator returns Kaffeebert's realistic product counter table."""
    host, port = running_simulator.address
    backend = JuraConnectBackend(
        host,
        port,
        conn_id="ha-test",
        machine_type="EF1091",
    )
    await backend.pair()

    snapshot = await backend.fetch()

    assert snapshot.brews_total == 3229
    # The EF1091 profile names slot 0x02 as "espresso"
    assert snapshot.brews.get("espresso") == 78
    assert snapshot.brews.get("coffee") == 595
    # Machine-type fields are populated from the EF code
    assert snapshot.machine_type == "EF1091"
    assert snapshot.machine_type_name  # friendly name resolved


async def test_fetch_marks_brews_unavailable_when_counter_read_fails(running_simulator, monkeypatch):
    """A @TR:32 read failure yields brews_total=None (unavailable), not a fake 0."""

    def raise_timeout(self, *args, **kwargs):
        raise TimeoutError("no reply to '@TR:32'")

    monkeypatch.setattr(jura_connect.JuraClient, "read_product_counters", raise_timeout)
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test", machine_type="EF1091")
    await backend.pair()

    snapshot = await backend.fetch()

    assert snapshot.brews_total is None
    assert snapshot.brews == {}
    # The rest of the snapshot is unaffected — maintenance counters still arrive.
    assert snapshot.counters["cleaning"] == 0x0015


async def test_fetch_without_machine_type_still_succeeds(running_simulator):
    """No EF code => baseline behavior, machine_type fields are None."""
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")
    await backend.pair()

    snapshot = await backend.fetch()

    assert snapshot.machine_type is None
    assert snapshot.machine_type_name is None
    # Brews still come back; names use the EF536 baseline map.
    assert snapshot.brews_total == 3229


async def test_fetch_exposes_severity_tuples(running_simulator):
    """The library splits @TF: bits into errors/info/process by ALERT.Type."""
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test", machine_type="EF1091")
    await backend.pair()

    snapshot = await backend.fetch()
    # Simulator's DEFAULT_STATUS_PAYLOAD (v0.9.0): one "info" + one "process"
    # bit are set, both severities should be non-empty.
    assert snapshot.errors == ()
    assert snapshot.info  # tuple non-empty
    assert snapshot.process  # tuple non-empty
    # And the union should match active_alerts.
    assert set(snapshot.active_alerts) == set(snapshot.errors + snapshot.info + snapshot.process)


async def test_fetch_surfaces_blocked_products(running_simulator):
    """The default simulator frame sets bit 10 (no beans), which EF1091's
    profile declares as Blocked="C CM" — the profile-aware blocking must
    reach the snapshot so the brew button can gate on it."""
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test", machine_type="EF1091")
    await backend.pair()

    snapshot = await backend.fetch()

    assert "no_beans" in snapshot.active_alerts
    assert "espresso" in snapshot.blocked_products  # kind C
    assert "cappuccino" in snapshot.blocked_products  # kind CM also blocked by no_beans
    assert "milk_foam" not in snapshot.blocked_products  # kind M stays brewable
    # The reason travels along, for "not ready (no beans)" messages.
    assert "no_beans" in snapshot.blocking_alerts


async def test_follow_brew_progress():
    """@TP: ack + @TV: progress stream decode end-to-end through the backend."""
    from jura_connect import load_profile

    cfg = simulator.SimulatorConfig(require_user_accept=False, allow_brew=True)
    with simulator.run_in_thread(cfg) as sim:
        host, port = sim.address
        backend = JuraConnectBackend(host, port, conn_id="ha-test")
        await backend.pair()
        recipe = load_profile("EF1091").product_by_code[0x02].build_recipe_hex({})

        result = await backend.follow_brew(recipe)

    assert "ack" in result
    frames = result["frames"]
    assert frames
    assert frames[-1]["state"] == "ENJOY"
    for frame in frames:
        assert "percent" in frame
        assert "product" in frame


async def test_follow_brew_progress_with_bypass_override():
    """A cafe_barista recipe carrying a bypass override (byte 9) is accepted."""
    from jura_connect import KIND_BYPASS, load_profile

    cfg = simulator.SimulatorConfig(require_user_accept=False, allow_brew=True)
    with simulator.run_in_thread(cfg) as sim:
        host, port = sim.address
        backend = JuraConnectBackend(host, port, conn_id="ha-test")
        await backend.pair()
        recipe = load_profile("EF1091").product_by_code[0x28].build_recipe_hex({KIND_BYPASS: 60})
        assert bytes.fromhex(recipe)[9] == 0x0C  # 60 ml in 5 ml ticks

        result = await backend.follow_brew(recipe)

    assert "ack" in result
    frames = result["frames"]
    assert frames
    assert frames[-1]["state"] == "ENJOY"


async def test_follow_brew_refused(running_simulator):
    """Without allow_brew the simulator refuses @TP: — surfaced as an error."""
    from custom_components.jura.backends.base import JuraBackendError
    from jura_connect import load_profile

    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")
    await backend.pair()
    recipe = load_profile("EF1091").product_by_code[0x02].build_recipe_hex({})

    with pytest.raises(JuraBackendError, match="refused"):
        await backend.follow_brew(recipe)


async def test_run_named_special_counters_unsupported_machine(running_simulator):
    """No profile => the bank read is asked and @tr:00 means 'not implemented';
    the command degrades to a text explanation instead of raising."""
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")
    await backend.pair()

    result = await backend.run_named("special-counters")
    assert isinstance(result["value"], str)
    assert "does not implement" in result["value"]


async def test_run_named_special_counters_decodes_bank():
    """EF1106 declares the @TR:52 bank; the served slots decode to the named sums."""
    host_cfg = simulator.SimulatorConfig(
        require_user_accept=False,
        # Slots per SPECIAL_COUNTER_SLOTS: sweet_foam=(3,), cold_brew=(4,5,6),
        # strong_cold_brew=(9,), light_brew=(12,13,14). 0xFFFF = unconfigured.
        special_counters=[0xFFFF, 0xFFFF, 0xFFFF, 3, 4, 5, 5, 0xFFFF, 0xFFFF, 9, 0xFFFF, 0xFFFF, 13, 14, 12],
    )
    with simulator.run_in_thread(host_cfg) as sim:
        host, port = sim.address
        backend = JuraConnectBackend(host, port, conn_id="ha-test", machine_type="EF1106")
        await backend.pair()

        result = await backend.run_named("special-counters")

    value = result["value"]
    assert isinstance(value, dict), value
    assert value["by_name"] == {"sweet_foam": 3, "cold_brew": 14, "strong_cold_brew": 9, "light_brew": 39}


async def test_run_named_milk_cooler_status(running_simulator):
    """@HU? stays ungated; the decode lands in the service response shape."""
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")
    await backend.pair()

    result = await backend.run_named("milk-cooler-status")
    assert result["value"]["raw"] == "800"
    assert result["value"]["state"] == "no_cooler"


async def test_fetch_reads_settings_when_profile_configured(running_simulator):
    """With EF1091 loaded, the backend reads all seven machine settings."""
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test", machine_type="EF1091")
    await backend.pair()

    snapshot = await backend.fetch()
    # EF1091 exposes seven settings; the simulator defaults them all.
    expected = {"hardness", "auto_off", "units", "language", "milk_rinsing", "frother_instructions"}
    assert expected.issubset(set(snapshot.settings.keys()))


async def test_fetch_no_profile_no_settings(running_simulator):
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")
    await backend.pair()
    snapshot = await backend.fetch()
    assert snapshot.settings == {}


async def test_write_setting_round_trip_hex_step_slider(running_simulator):
    """Step-slider writes accept hex form (matching set_setting's contract)."""
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test", machine_type="EF1091")
    await backend.pair()

    # Hardness is a step_slider on EF1091. 18 dec -> 12 hex on the wire.
    await backend.write_setting("hardness", "12")

    snapshot = await backend.fetch()
    assert snapshot.settings.get("hardness", "").upper() == "12"


async def test_write_setting_round_trip_item_name(running_simulator):
    """ItemSlider / combobox writes accept the catalogue ITEM name."""
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test", machine_type="EF1091")
    await backend.pair()

    await backend.write_setting("language", "english")

    snapshot = await backend.fetch()
    # English's catalogue value is "02" on EF1091.
    assert snapshot.settings.get("language", "").upper() == "02"


async def test_write_setting_rejects_unknown_value(running_simulator):
    from custom_components.jura.backends.base import JuraBackendError

    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test", machine_type="EF1091")
    await backend.pair()

    # The library's set_setting raises ValueError on unknown values; the
    # backend wraps it as JuraBackendError so it routes through the
    # coordinator's UpdateFailed branch and HA shows a clean error.
    with pytest.raises(JuraBackendError):
        await backend.write_setting("language", "klingon")


async def test_write_setting_requires_profile(running_simulator):
    from custom_components.jura.backends.base import JuraBackendError

    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")  # no machine_type
    await backend.pair()

    with pytest.raises(JuraBackendError):
        await backend.write_setting("hardness", "18")


@pytest.fixture
def silent_dongle():
    """Accepts TCP connections and never answers, like a dongle holding a socket open (PROTOCOL.md §4.5)."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    server.settimeout(0.05)
    held: list[socket.socket] = []
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except OSError:
                continue
            held.append(conn)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield server.getsockname()
    stop.set()
    thread.join()
    for conn in held:
        conn.close()
    server.close()


@pytest.fixture
def quick_handshake(monkeypatch):
    """The library waits 15 s for a handshake reply; these tests need not."""
    real_connect = jura_connect.JuraClient.connect
    monkeypatch.setattr(
        jura_connect.JuraClient, "connect", lambda self, *, timeout=15.0: real_connect(self, timeout=0.3)
    )


@pytest.mark.parametrize("operation", ["check_pairing", "fetch", "run_named", "write_setting", "follow_brew"])
async def test_a_silent_handshake_is_unreachable_not_refused(silent_dongle, quick_handshake, operation):
    """No answer is not the machine saying no: only a refusal may count toward re-authentication."""
    host, port = silent_dongle
    backend = JuraConnectBackend(host, port, conn_id="ha-test", auth_hash="a" * 64, machine_type="EF1091")
    calls = {
        "check_pairing": backend.check_pairing,
        "fetch": backend.fetch,
        "run_named": lambda: backend.run_named("status"),
        "write_setting": lambda: backend.write_setting("hardness", "12"),
        "follow_brew": lambda: backend.follow_brew("00", follow_seconds=1, start_timeout=1),
    }

    with pytest.raises(JuraBackendError) as excinfo:
        await calls[operation]()

    assert not isinstance(excinfo.value, JuraAuthError)
    assert _is_offline_error(excinfo.value)


async def test_fetch_with_a_refused_hash_raises_auth_error(running_simulator):
    """The coordinator tells a refusal from an outage by this exception type."""
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")
    await backend.pair()
    backend.auth_hash = "0" * 64

    with pytest.raises(JuraAuthError, match="WRONG_HASH"):
        await backend.fetch()


async def test_check_pairing_accepts_the_stored_hash(running_simulator):
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")
    await backend.pair()

    await backend.check_pairing()


async def test_check_pairing_reports_a_refused_hash_as_auth_error(running_simulator):
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")
    await backend.pair()
    backend.auth_hash = "0" * 64

    with pytest.raises(JuraAuthError, match="WRONG_HASH"):
        await backend.check_pairing()


async def test_check_pairing_reports_an_unreachable_machine_as_backend_error():
    """No answer is not a refusal: only the machine saying no may lead to re-pairing."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    backend = JuraConnectBackend("127.0.0.1", closed_port, conn_id="ha-test", auth_hash="a" * 64)

    with pytest.raises(JuraBackendError) as excinfo:
        await backend.check_pairing()
    assert not isinstance(excinfo.value, JuraAuthError)


async def test_check_pairing_reports_a_handshake_error_as_auth_error(silent_dongle, quick_handshake, monkeypatch):
    """The library's HandshakeError re-wrap leg: a non-PairingTimeout handshake
    failure is still the machine saying no, never an unreachable machine."""

    def refuse(self, *, timeout=15.0):
        raise HandshakeError("no @hp4/@hp5 answer")

    monkeypatch.setattr(jura_connect.JuraClient, "connect", refuse)
    host, port = silent_dongle
    backend = JuraConnectBackend(host, port, conn_id="ha-test", auth_hash="a" * 64)

    with pytest.raises(JuraAuthError, match="no @hp4/@hp5 answer"):
        await backend.check_pairing()


async def test_lock_unlock_round_trip(running_simulator):
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")
    await backend.pair()

    await backend.lock()
    await backend.unlock()


async def test_run_named_status(running_simulator):
    host, port = running_simulator.address
    backend = JuraConnectBackend(host, port, conn_id="ha-test")
    await backend.pair()

    result = await backend.run_named("status")
    assert result["name"] == "status"
    assert "active_alerts" in result["value"]


async def test_machine_type_from_article_none_returns_none():
    """A missing article number resolves to no EF code without touching disk."""
    assert await machine_type_from_article(None) is None


async def test_machine_type_from_article_offloads_blocking_lookup(monkeypatch):
    """Regression: the catalogue lookup reads JOE_MACHINES.TXT off disk and
    used to run inline in the config-flow event loop, which Home Assistant
    flags as a blocking call. It must be a coroutine that offloads the lookup
    to a worker thread.
    """
    import inspect
    import threading

    assert inspect.iscoroutinefunction(machine_type_from_article)

    class _Entry:
        ef_code = "EF545"

    lookup_threads: list[threading.Thread] = []

    def _fake_lookup(_n):
        lookup_threads.append(threading.current_thread())
        return _Entry()

    monkeypatch.setattr(jura_backend, "lookup_by_article_number", _fake_lookup)
    assert await machine_type_from_article(15001) == "EF545"
    # The catalogue read must have run on a worker thread, not the loop.
    assert lookup_threads and lookup_threads[0] is not threading.current_thread()

    monkeypatch.setattr(jura_backend, "lookup_by_article_number", lambda _n: None)
    assert await machine_type_from_article(15001) is None


async def test_follow_brew_stops_when_the_machine_never_starts():
    """Regression: a heating machine ACKs the recipe but never brews. The
    follow used to wait the whole follow window (120 s) holding the only
    dongle session, so polls queued and HA showed "heating_up" forever."""
    import time

    from jura_connect import load_profile

    from custom_components.jura.backends.base import JuraBrewNotStartedError

    # ACK + brew-start marker, then only the periodic @TF: status pushes.
    cfg = simulator.SimulatorConfig(
        require_user_accept=False, allow_brew=True, brew_script=["@TB"], status_interval=0.2
    )
    with simulator.run_in_thread(cfg) as sim:
        host, port = sim.address
        backend = JuraConnectBackend(host, port, conn_id="ha-test")
        await backend.pair()
        recipe = load_profile("EF1091").product_by_code[0x02].build_recipe_hex({})

        started = time.monotonic()
        with pytest.raises(JuraBrewNotStartedError):
            await backend.follow_brew(recipe, follow_seconds=60, start_timeout=1.0)
        assert time.monotonic() - started < 10

        # The session is free again: a poll goes through right away.
        snapshot = await backend.fetch()
        assert snapshot.handshake_state == "CORRECT"


async def test_follow_brew_follow_window_starts_at_the_first_frame():
    """Regression: the follow deadline used to be computed *before* the @TP:
    ACK and the start probe, so the dispense window silently shrank by that
    much and a slow brew got reported finished without ever seeing ENJOY."""
    from jura_connect import load_profile

    cfg = simulator.SimulatorConfig(
        require_user_accept=False,
        allow_brew=True,
        brew_progress_steps=4,
        brew_progress_interval=0.6,
    )
    with simulator.run_in_thread(cfg) as sim:
        host, port = sim.address
        backend = JuraConnectBackend(host, port, conn_id="ha-test")
        await backend.pair()
        recipe = load_profile("EF1091").product_by_code[0x02].build_recipe_hex({})

        # First @TV: lands ~1.2 s after the request; the full stream ~3.6 s.
        # A follow window of 2.6 s measured from the request would cut off
        # before ENJOY; measured from the first frame it covers the brew.
        result = await backend.follow_brew(recipe, follow_seconds=2.6, start_timeout=2.0)

    frames = result["frames"]
    assert len(frames) == 5  # 4 progress steps + ENJOY
    assert frames[-1]["state"] == "ENJOY"


async def test_follow_brew_hard_budget_closes_a_stuck_session(monkeypatch):
    """Last line of defence: a worker blocked past the budget gets its socket
    closed and the coordinator gets an error instead of waiting forever."""
    import threading

    from custom_components.jura.backends.base import JuraBackendError

    released = threading.Event()

    class StuckConn:
        def close(self):
            released.set()

    class StuckClient:
        conn = StuckConn()

        def connect(self):
            released.wait(5)  # blocks until the socket is closed
            raise OSError("socket closed")

        def close(self):
            pass

    backend = JuraConnectBackend("192.0.2.10", 51515, conn_id="ha-test", read_timeout=0.01)
    monkeypatch.setattr(backend, "_make_client", StuckClient)
    monkeypatch.setattr(jura_backend, "_BREW_BUDGET_MARGIN", 0.1)
    with pytest.raises(JuraBackendError, match="did not finish"):
        await backend.follow_brew("02", follow_seconds=0.01, start_timeout=0.01)
    assert released.is_set()
