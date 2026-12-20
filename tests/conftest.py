"""Shared fixtures for the Jura HA integration tests.

We stub the bits of Home Assistant we use so the integration code can
be imported and exercised without a real HA installation. This mirrors
the approach used by the ha_stadtbibliothek_opus template.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import sys
from enum import Enum
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock

import pytest
import voluptuous as vol

# ---------------------------------------------------------------------------
# Stub homeassistant modules
# ---------------------------------------------------------------------------


def _make_module(name: str, **attrs: object) -> ModuleType:
    mod = ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


# --- homeassistant.const ---
class Platform:
    SENSOR = "sensor"
    BINARY_SENSOR = "binary_sensor"
    SELECT = "select"
    NUMBER = "number"
    BUTTON = "button"
    TIME = "time"
    SWITCH = "switch"


class EntityCategory(str, Enum):
    CONFIG = "config"
    DIAGNOSTIC = "diagnostic"


_make_module("homeassistant.const", Platform=Platform, EntityCategory=EntityCategory)


# --- homeassistant.core ---
HomeAssistant = MagicMock
ServiceCall = MagicMock
ServiceResponse = dict | None


class SupportsResponse:
    NONE = "none"
    ONLY = "only"
    OPTIONAL = "optional"


def callback(func):
    """No-op stand-in for ``homeassistant.core.callback``."""
    return func


_make_module(
    "homeassistant.core",
    HomeAssistant=HomeAssistant,
    ServiceCall=ServiceCall,
    ServiceResponse=ServiceResponse,
    SupportsResponse=SupportsResponse,
    callback=callback,
)


# --- homeassistant.config_entries ---
class ConfigFlowResult(dict):
    pass


# --- homeassistant.data_entry_flow ---
class AbortFlow(Exception):
    def __init__(self, reason: str, description_placeholders: dict | None = None) -> None:
        super().__init__(f"Flow aborted: {reason}")
        self.reason = reason
        self.description_placeholders = description_placeholders or {}


_make_module("homeassistant.data_entry_flow", AbortFlow=AbortFlow)


class _ConfigFlowMeta(type):
    DOMAIN: str | None

    def __new__(mcs, name, bases, namespace, domain=None, **kwargs):
        cls = super().__new__(mcs, name, bases, namespace, **kwargs)
        if domain is not None:
            cls.DOMAIN = domain
        return cls


class _FakeConfigEntries:
    """The slice of ``hass.config_entries`` the config flow touches.

    Mirrors Home Assistant's semantics where they matter: ``async_update_entry``
    returns whether anything changed and, only then, calls the entry's update
    listeners; reloads are recorded instead of run.
    """

    def __init__(self, hass) -> None:
        self._hass = hass
        self._entries: dict[str, ConfigEntry] = {}
        self.reloads: list[str] = []

    def add(self, entry: ConfigEntry) -> None:
        self._entries[entry.entry_id] = entry

    def async_get_known_entry(self, entry_id: str) -> ConfigEntry:
        return self._entries[entry_id]

    def async_entries(self, domain: str | None = None) -> list[ConfigEntry]:
        entries = list(self._entries.values())
        if domain is not None:
            entries = [e for e in entries if getattr(e, "domain", DOMAIN) == domain]
        return entries

    def async_entry_for_domain_unique_id(self, domain: str, unique_id: str) -> ConfigEntry | None:
        return next((e for e in self._entries.values() if e.unique_id == unique_id), None)

    def async_update_entry(self, entry: ConfigEntry, *, data=None) -> bool:
        if data is None or dict(data) == dict(entry.data):
            return False
        entry.data = dict(data)
        for listener in list(entry.update_listeners):
            # HA schedules each listener as an eager task: it runs up to its
            # first await before async_update_entry returns.
            result = listener(self._hass, entry)
            if inspect.isawaitable(result):
                self._hass.async_create_task(result)
        return True

    def async_schedule_reload(self, entry_id: str) -> None:
        self.reloads.append(entry_id)


class _FakeHass:
    """Hass stub with just the bits the config flow needs."""

    def __init__(self) -> None:
        self.data: dict = {}
        self.config_entries = _FakeConfigEntries(self)

    def async_create_task(self, coro):
        import asyncio

        return asyncio.ensure_future(coro)


@pytest.fixture
def fake_hass() -> _FakeHass:
    """A fresh hass stub; the class-level ``ConfigFlow.hass`` is shared by every flow."""
    return _FakeHass()


class ConfigFlow(metaclass=_ConfigFlowMeta):
    DOMAIN: str | None = None
    hass = _FakeHass()

    @property
    def context(self) -> dict:
        # Home Assistant's flow manager gives every flow its own context.
        return self.__dict__.setdefault("_context", {})

    @context.setter
    def context(self, value: dict) -> None:
        self.__dict__["_context"] = value

    @property
    def source(self) -> str | None:
        # Home Assistant's FlowHandler.source is None until the flow manager
        # sets a context source; never invent "user" for an uninitialised flow.
        return self.context.get("source")

    def _get_reauth_entry(self) -> ConfigEntry:
        if self.source != "reauth":
            raise ValueError(f"Source is {self.source}, expected reauth")
        return self.hass.config_entries.async_get_known_entry(self.context["entry_id"])

    async def async_set_unique_id(self, unique_id: str) -> None:
        self._unique_id = unique_id

    def _async_current_entries(self, include_ignore: bool | None = None) -> list[ConfigEntry]:
        return self.hass.config_entries.async_entries(self.DOMAIN)

    def _abort_if_unique_id_configured(self) -> None:
        # Home Assistant raises AbortFlow; its flow manager turns that into
        # an abort result, so a step that raises it does nothing after.
        # Ignored entries never block a new one (real HA skips them for
        # user-sourced flows).
        unique_id = getattr(self, "_unique_id", None)
        if unique_id is None:
            return
        existing = self.hass.config_entries.async_entry_for_domain_unique_id(self.DOMAIN, unique_id)
        if existing is not None and getattr(existing, "source", "user") != "ignore":
            raise AbortFlow("already_configured")

    def async_show_form(self, *, step_id, data_schema=None, errors=None, description_placeholders=None):
        return ConfigFlowResult(
            type="form",
            step_id=step_id,
            data_schema=data_schema,
            errors=errors or {},
            description_placeholders=description_placeholders or {},
        )

    def async_show_progress(self, *, step_id, progress_action, progress_task, description_placeholders=None):
        return ConfigFlowResult(
            type="progress",
            step_id=step_id,
            progress_action=progress_action,
            progress_task=progress_task,
            description_placeholders=description_placeholders or {},
        )

    def async_show_progress_done(self, *, next_step_id):
        return ConfigFlowResult(type="progress_done", next_step_id=next_step_id)

    def async_create_entry(self, *, title, data):
        return ConfigFlowResult(type="create_entry", title=title, data=data)

    def async_abort(self, *, reason):
        return ConfigFlowResult(type="abort", reason=reason)


class OptionsFlow:
    pass


class OptionsFlowWithConfigEntry(OptionsFlow):
    def __init__(self, config_entry=None):
        self.config_entry = config_entry

    def async_show_form(self, *, step_id, data_schema=None, errors=None, description_placeholders=None):
        return ConfigFlowResult(
            type="form",
            step_id=step_id,
            data_schema=data_schema,
            errors=errors or {},
            description_placeholders=description_placeholders or {},
        )

    def async_create_entry(self, *, title, data):
        return ConfigFlowResult(type="create_entry", title=title, data=data)


# The integration's domain; ConfigEntry stubs need it before the metaclass
# assigns cls.DOMAIN on the stub ConfigFlow below.
DOMAIN = "jura"


class ConfigEntry:
    domain = DOMAIN

    def __init__(self, entry_id="test_entry_id", data=None, options=None, unique_id=None, source="user"):
        self.entry_id = entry_id
        self.title = "JURA"
        self.data = data or {}
        self.options = options or {}
        self.unique_id = unique_id
        # Real HA entries carry their source ("user", "ignore", ...); the
        # ignored-entry escape in _abort_if_unique_id_configured keys off it.
        self.source = source
        # Home Assistant fills this while the entry is loaded (add_update_listener).
        self.update_listeners: list = []
        self._unload_callbacks: list = []

    def async_on_unload(self, func):
        self._unload_callbacks.append(func)
        return func


_make_module(
    "homeassistant.config_entries",
    ConfigEntry=ConfigEntry,
    ConfigFlow=ConfigFlow,
    ConfigFlowResult=ConfigFlowResult,
    OptionsFlow=OptionsFlow,
    OptionsFlowWithConfigEntry=OptionsFlowWithConfigEntry,
)


class BooleanSelector(dict):
    def __init__(self, config=None):
        super().__init__(config or {})


class SelectSelector:
    def __init__(self, config):
        self.config = config

    def __call__(self, value):
        return vol.In(self.config["options"])(value)


class SelectSelectorMode(str, Enum):
    DROPDOWN = "dropdown"
    LIST = "list"


class NumberSelectorConfig(dict):
    def __init__(self, config=None, **kwargs):
        super().__init__(config or kwargs)


class NumberSelector(dict):
    def __init__(self, config=None):
        super().__init__(config if isinstance(config, dict) else {"config": config})


_make_module(
    "homeassistant.helpers.selector",
    BooleanSelector=BooleanSelector,
    SelectSelector=SelectSelector,
    SelectSelectorConfig=dict,
    SelectSelectorMode=SelectSelectorMode,
    NumberSelector=NumberSelector,
    NumberSelectorConfig=NumberSelectorConfig,
)


# --- homeassistant.exceptions ---
class HomeAssistantError(Exception):
    def __init__(self, *args, translation_domain=None, translation_key=None, translation_placeholders=None):
        super().__init__(*args)
        self.translation_domain = translation_domain
        self.translation_key = translation_key
        self.translation_placeholders = translation_placeholders
        if not args and translation_key is not None:
            # Mirrors HA: a translation-only error still carries a str() form
            # (the raw key) so test assertions can match it.
            self.args = (translation_key,)


class ConfigEntryAuthFailed(HomeAssistantError):
    pass


_make_module(
    "homeassistant.exceptions",
    HomeAssistantError=HomeAssistantError,
    ConfigEntryAuthFailed=ConfigEntryAuthFailed,
)


# --- homeassistant.helpers ---
_make_module("homeassistant.helpers")
_make_module("homeassistant.helpers.typing", ConfigType=dict)
_make_module(
    "homeassistant.helpers.config_validation",
    config_entry_only_config_schema=lambda domain: {"config_entry_only": domain},
)


# --- homeassistant.helpers.entity ---
class DeviceInfo(dict):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        for k, v in kwargs.items():
            setattr(self, k, v)


_make_module("homeassistant.helpers.entity", DeviceInfo=DeviceInfo)


# --- homeassistant.helpers.device_registry ---
class DeviceEntryType:
    SERVICE = "service"


_make_module(
    "homeassistant.helpers.device_registry",
    DeviceEntryType=DeviceEntryType,
)


# --- homeassistant.helpers.entity_registry ---
class _EntityRegistryEntry:
    def __init__(self, config_entry_id=None, device_id=None):
        self.config_entry_id = config_entry_id
        self.device_id = device_id


class _EntityRegistry:
    def __init__(self):
        self._entries: dict[str, _EntityRegistryEntry] = {}
        self._unique_ids: dict[tuple[str, str], str] = {}

    def async_get(self, entity_id: str) -> _EntityRegistryEntry | None:
        return self._entries.get(entity_id)

    def add(
        self,
        entity_id: str,
        config_entry_id: str | None = None,
        unique_id: str | None = None,
        device_id: str | None = None,
    ) -> None:
        self._entries[entity_id] = _EntityRegistryEntry(config_entry_id, device_id)
        if unique_id is not None:
            self._unique_ids[(entity_id.split(".", 1)[0], unique_id)] = entity_id

    def async_get_entity_id(self, domain: str, platform: str, unique_id: str) -> str | None:
        return self._unique_ids.get((domain, unique_id))


_entity_registry_instance = _EntityRegistry()


@pytest.fixture(autouse=True)
def _clear_entity_registry():
    """The stub registry is a process singleton; don't leak registrations."""
    _entity_registry_instance._entries.clear()
    _entity_registry_instance._unique_ids.clear()
    yield


def _er_async_get(hass):
    return _entity_registry_instance


_make_module(
    "homeassistant.helpers.entity_registry",
    async_get=_er_async_get,
)

_make_module("homeassistant.helpers.entity_platform", AddEntitiesCallback=list)


# --- homeassistant.helpers.update_coordinator ---
class UpdateFailed(Exception):
    pass


class DataUpdateCoordinator:
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, *, name, update_interval, config_entry=None):
        self.hass = hass
        self.logger = logger
        self.name = name
        self.update_interval = update_interval
        self.config_entry = config_entry
        self.data = None
        self.last_update_success = True
        self._listeners: list = []

    def _notify_listeners(self):
        for cb in list(self._listeners):
            cb()

    def async_add_listener(self, update_callback, context=None):
        self._listeners.append(update_callback)

        def _remove():
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return _remove

    async def async_config_entry_first_refresh(self):
        try:
            self.data = await self._async_update_data()
            self.last_update_success = True
            self._notify_listeners()
        except Exception:
            self.last_update_success = False
            raise

    async def async_request_refresh(self):
        try:
            self.data = await self._async_update_data()
            self.last_update_success = True
            self._notify_listeners()
        except Exception:
            self.last_update_success = False
            raise

    def async_set_updated_data(self, data):
        self.data = data
        self.last_update_success = True
        self._notify_listeners()

    def async_update_listeners(self):
        # Real HA pushes a state update to every registered CoordinatorEntity;
        # entities in tests read coordinator state live, so this is a no-op.
        pass

    async def _async_update_data(self):
        raise NotImplementedError


class CoordinatorEntity:
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, coordinator):
        self.coordinator = coordinator

    def async_write_ha_state(self):
        # Real HA pushes the new state to the state machine; the test stub
        # only needs the method to exist so entities can call it.
        pass

    def _handle_coordinator_update(self):
        self.async_write_ha_state()


_make_module(
    "homeassistant.helpers.update_coordinator",
    DataUpdateCoordinator=DataUpdateCoordinator,
    UpdateFailed=UpdateFailed,
    CoordinatorEntity=CoordinatorEntity,
)


# --- homeassistant.helpers.storage ---
class Store:
    """Minimal persistent Store stub.

    Mimics enough of ``homeassistant.helpers.storage.Store`` for the brew-prefs
    persistence path: a process-wide, key-addressed backing dict stands in for
    on-disk JSON. ``async_delay_save`` resolves and stores the data immediately
    (the real one debounces) so load/save round-trips are deterministic in
    tests. Values are deep-copied in/out to mimic JSON (de)serialisation, so the
    in-memory caller dict and the "stored" copy never alias.
    """

    _backing: dict[str, object] = {}

    def __init__(self, hass, version, key, **kwargs):
        self.hass = hass
        self.version = version
        self.key = key

    async def async_load(self):
        import copy

        return copy.deepcopy(Store._backing.get(self.key))

    def async_delay_save(self, data_func, delay=0):
        import copy

        Store._backing[self.key] = copy.deepcopy(data_func())

    async def async_save(self, data):
        import copy

        Store._backing[self.key] = copy.deepcopy(data)


_make_module("homeassistant.helpers.storage", Store=Store)


@pytest.fixture(autouse=True)
def _clear_store_backing():
    """Isolate persistence tests: wipe the Store's backing between tests."""
    Store._backing.clear()
    yield
    Store._backing.clear()


# --- homeassistant.components.sensor ---
class SensorEntity:
    @property
    def unique_id(self):
        return getattr(self, "_attr_unique_id", None)

    @property
    def name(self):
        return getattr(self, "_attr_name", None)

    @property
    def icon(self):
        return getattr(self, "_attr_icon", None)

    @property
    def native_unit_of_measurement(self):
        return getattr(self, "_attr_native_unit_of_measurement", None)

    @property
    def device_class(self):
        return getattr(self, "_attr_device_class", None)

    @property
    def native_value(self):
        return getattr(self, "_attr_native_value", None)

    @property
    def extra_state_attributes(self):
        return getattr(self, "_attr_extra_state_attributes", None)

    @property
    def entity_category(self):
        return getattr(self, "_attr_entity_category", None)


class SensorDeviceClass:
    MONETARY = "monetary"
    ENUM = "enum"
    TIMESTAMP = "timestamp"


_make_module(
    "homeassistant.components.sensor",
    SensorEntity=SensorEntity,
    SensorDeviceClass=SensorDeviceClass,
)


# --- homeassistant.components.select ---
class SelectEntity:
    @property
    def unique_id(self):
        return getattr(self, "_attr_unique_id", None)

    @property
    def name(self):
        return getattr(self, "_attr_name", None)

    @property
    def options(self):
        return getattr(self, "_attr_options", [])

    @property
    def entity_category(self):
        return getattr(self, "_attr_entity_category", None)


_make_module("homeassistant.components.select", SelectEntity=SelectEntity)


# --- homeassistant.components.number ---
class NumberEntity:
    @property
    def unique_id(self):
        return getattr(self, "_attr_unique_id", None)

    @property
    def name(self):
        return getattr(self, "_attr_name", None)

    @property
    def native_min_value(self):
        return getattr(self, "_attr_native_min_value", None)

    @property
    def native_max_value(self):
        return getattr(self, "_attr_native_max_value", None)

    @property
    def native_step(self):
        return getattr(self, "_attr_native_step", None)

    @property
    def mode(self):
        return getattr(self, "_attr_mode", None)

    @property
    def entity_category(self):
        return getattr(self, "_attr_entity_category", None)


_make_module("homeassistant.components.number", NumberEntity=NumberEntity)


# --- homeassistant.components.button ---
class ButtonEntity:
    @property
    def unique_id(self):
        return getattr(self, "_attr_unique_id", None)

    @property
    def name(self):
        return getattr(self, "_attr_name", None)

    @property
    def entity_category(self):
        return getattr(self, "_attr_entity_category", None)


_make_module("homeassistant.components.button", ButtonEntity=ButtonEntity)


# --- dashboard plumbing: http / frontend / websocket_api ---
class StaticPathConfig:
    def __init__(self, url_path, path, cache_headers=True):
        self.url_path = url_path
        self.path = path
        self.cache_headers = cache_headers


def _add_extra_js_url(hass, url, es5=False):
    key = "frontend_extra_js_url_es5" if es5 else "frontend_extra_module_url"
    hass.data.setdefault(key, []).append(url)


def _websocket_command(schema):
    def decorator(func):
        func.ws_type = next(iter(schema.values()))
        return func

    return decorator


def _ws_register_command(hass, handler):
    hass.data.setdefault("websocket_api", {})[handler.ws_type] = handler


async def _get_translations(hass, language, category, integrations):
    assert integrations == {"jura"}
    name = "de" if language == "de" else "en"
    path = Path(__file__).parents[1] / "custom_components" / "jura" / "translations" / f"{name}.json"
    catalog = json.loads(path.read_text(encoding="utf-8"))
    return {f"component.jura.{category}.{key}": value for key, value in catalog.get(category, {}).items()}


_make_module("homeassistant.helpers.translation", async_get_translations=_get_translations)
_make_module("homeassistant.components")
_make_module("homeassistant.components.persistent_notification", async_create=MagicMock())
_make_module("homeassistant.components.http", StaticPathConfig=StaticPathConfig)
_make_module("homeassistant.components.frontend", add_extra_js_url=_add_extra_js_url)
_make_module(
    "homeassistant.components.websocket_api",
    websocket_command=_websocket_command,
    async_response=lambda func: func,
    async_register_command=_ws_register_command,
)


# --- homeassistant.components.binary_sensor ---
class BinarySensorEntity:
    @property
    def unique_id(self):
        return getattr(self, "_attr_unique_id", None)

    @property
    def name(self):
        return getattr(self, "_attr_name", None)

    @property
    def device_class(self):
        return getattr(self, "_attr_device_class", None)

    @property
    def entity_category(self):
        return getattr(self, "_attr_entity_category", None)


class BinarySensorDeviceClass(str, Enum):
    PROBLEM = "problem"
    RUNNING = "running"
    CONNECTIVITY = "connectivity"


_make_module(
    "homeassistant.components.binary_sensor",
    BinarySensorEntity=BinarySensorEntity,
    BinarySensorDeviceClass=BinarySensorDeviceClass,
)


# ---------------------------------------------------------------------------
# Now we can import our integration code
# ---------------------------------------------------------------------------

from custom_components.jura.backends.base import (  # noqa: E402
    DiscoveredMachine,
    JuraBackend,
    MachineSnapshot,
)
from custom_components.jura.const import (  # noqa: E402
    CONF_AUTH_HASH,
    CONF_CONN_ID,
    CONF_HOST,
    CONF_MACHINE_TYPE,
    CONF_PIN,
    CONF_PORT,
)


@pytest.fixture
def sample_snapshot() -> MachineSnapshot:
    return MachineSnapshot(
        address="192.0.2.10",
        conn_id="homeassistant-test",
        handshake_state="CORRECT",
        active_alerts=("heating_up",),
        counters={
            "cleaning": 21,
            "filter_change": 1,
            "descale": 8,
            "cappu_rinse": 344,
            "coffee_rinse": 3617,
            "cappu_clean": 91,
        },
        percents={
            "cleaning": 80,
            "filter_change": 255,
            "descale": 30,
        },
        raw_status_hex="0010000000000000",
        brews={
            "espresso": 412,
            "coffee": 287,
            "cappuccino": 96,
            "macchiato": 14,
        },
        brews_total=809,
        machine_type="EF1091",
        machine_type_name="S8 (EB)",
        errors=(),
        info=("heating_up",),
        process=(),
        settings={
            "hardness": "10",
            "language": "02",
        },
    )


@pytest.fixture
def ready_snapshot(sample_snapshot) -> MachineSnapshot:
    """``sample_snapshot`` with the machine ready to brew.

    ``sample_snapshot`` reports ``heating_up``, during which brewing is
    refused (the machine ACKs a recipe but never brews it).
    """
    return dataclasses.replace(sample_snapshot, active_alerts=("coffee_ready",))


@pytest.fixture
def empty_snapshot() -> MachineSnapshot:
    return MachineSnapshot(
        address="192.0.2.10",
        conn_id="homeassistant-test",
        handshake_state="CORRECT",
        active_alerts=(),
        counters=dict.fromkeys(
            ("cleaning", "filter_change", "descale", "cappu_rinse", "coffee_rinse", "cappu_clean"),
            0,
        ),
        percents={"cleaning": 100, "filter_change": 100, "descale": 100},
        raw_status_hex="0000000000000000",
        brews={},
        brews_total=0,
        machine_type=None,
        machine_type_name=None,
    )


@pytest.fixture
def mock_backend(sample_snapshot) -> JuraBackend:
    backend = AsyncMock(spec=JuraBackend)
    backend.fetch = AsyncMock(return_value=sample_snapshot)
    backend.pair = AsyncMock(return_value="a" * 64)
    backend.lock = AsyncMock()
    backend.unlock = AsyncMock()
    backend.run_named = AsyncMock(return_value={"name": "test", "value": "ok"})
    # write_setting returns the canonical read-back hex by default.
    backend.write_setting = AsyncMock(return_value="00")
    return backend


@pytest.fixture
def config_entry_data() -> dict:
    return {
        CONF_HOST: "192.0.2.10",
        CONF_PORT: 51515,
        CONF_PIN: "",
        CONF_CONN_ID: "homeassistant-test",
        CONF_AUTH_HASH: "a" * 64,
        CONF_MACHINE_TYPE: "EF1091",
    }


@pytest.fixture
def fake_config_entry(config_entry_data) -> ConfigEntry:
    return ConfigEntry(entry_id="test_entry_id", data=config_entry_data)


@pytest.fixture
def discovered_machines() -> list[DiscoveredMachine]:
    return [
        DiscoveredMachine(
            address="192.0.2.10",
            name="Kitchen Jura",
            fw="TT237W V06.11",
            via="udp",
            article_number=15396,
        ),
        DiscoveredMachine(address="192.0.2.11", name="192.0.2.11", via="tcp"),
    ]


@pytest.fixture(autouse=True)
def no_wall_clock_session_gap(monkeypatch):
    """Keep mocked legacy operations fast; session tests install their own clock."""
    from custom_components.jura import coordinator as coordinator_module

    monkeypatch.setattr(coordinator_module, "SESSION_COOLDOWN_SECONDS", 0)


# Native weekday timer platforms.
class TimeEntity:
    @property
    def native_value(self):
        return self._attr_native_value

    @property
    def entity_category(self):
        return getattr(self, "_attr_entity_category", None)


class SwitchEntity:
    @property
    def is_on(self):
        return self._attr_is_on

    @property
    def entity_category(self):
        return getattr(self, "_attr_entity_category", None)


_make_module("homeassistant.components.time", TimeEntity=TimeEntity)
_make_module("homeassistant.components.switch", SwitchEntity=SwitchEntity)
