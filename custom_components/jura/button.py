"""Brew buttons and optional machine clock synchronization.

Pressing a brew button PHYSICALLY brews a drink. The panel button reads the
machine-wide ``coordinator.brew_selection`` (product plus optional recipe
parameters staged by the brew selects); each per-drink button instead brews
its own product with that product's saved prefs (``coordinator.brew_prefs``,
the values the brew selects remember per product). Both build the bare recipe
blob from the product's definition via the ``jura_connect`` library — a
``None`` parameter falls back to that product's XML default — and dispatch it
through ``coordinator.run_brew``, which follows the ``@TV:`` progress stream
until the machine reports ``ENJOY``.
"""

from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from jura_connect import (
    KIND_BYPASS,
    KIND_COFFEE_STRENGTH,
    KIND_GRINDER_RATIO,
    KIND_MILK_AMOUNT,
    KIND_MILK_FOAM_AMOUNT,
    KIND_TEMPERATURE,
    KIND_WATER_AMOUNT,
    ProductDef,
)

from .brew import product_prefs
from .const import DOMAIN
from .coordinator import HANDSHAKE_STATE_OFFLINE, JuraCoordinator, clock_sync_enabled
from .entity import JuraEntity

_LOGGER = logging.getLogger(__name__)

# Maps the component's brew_selection axis keys -> library recipe-param kinds.
_SELECTION_KINDS: dict[str, str] = {
    "strength": KIND_COFFEE_STRENGTH,
    "water_ml": KIND_WATER_AMOUNT,
    "temp": KIND_TEMPERATURE,
    "grinder_ratio": KIND_GRINDER_RATIO,
    "milk_s": KIND_MILK_AMOUNT,
    "milk_foam_s": KIND_MILK_FOAM_AMOUNT,
    "bypass_ml": KIND_BYPASS,
}


def _brew_available(coordinator: JuraCoordinator, product_name: str | None) -> bool:
    """Shared availability gate for every brew button."""
    # Never brewable while the machine is unreachable -- regardless of
    # "retain last values when offline", which keeps *readings* visible
    # but must not leave an action pressable that cannot work.
    if not coordinator.last_update_success:
        return False
    if product_name is None:
        return False
    data = coordinator.data
    if data is not None and data.handshake_state == HANDSHAKE_STATE_OFFLINE:
        return False
    # Not ready (heating up, rinsing, fill water, ...) or already brewing:
    # a press could not brew and would only block the dongle session.
    # The requested product blocked by the machine counts too.
    return not coordinator.brew_pending and coordinator.brew_blocker(product_name) is None


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: JuraCoordinator = hass.data[DOMAIN][config_entry.entry_id]
    if clock_sync_enabled(config_entry):
        async_add_entities([JuraClockSyncButton(coordinator, config_entry)])
    # No product table (missing jura_connect data / unknown machine type) ->
    # nothing brewable, so no buttons. Mirrors the select/number platforms.
    profile = coordinator.brew_profile
    if profile is None or not profile.products:
        return
    entities: list[ButtonEntity] = [JuraBrewButton(coordinator, config_entry)]
    entities.extend(JuraProductBrewButton(coordinator, config_entry, product) for product in profile.products)
    async_add_entities(entities)


class JuraBrewButton(JuraEntity, ButtonEntity):
    """Brews the currently-selected product. **Pressing this physically brews.**

    Resolves ``coordinator.brew_selection`` to a product and parameter set,
    builds the bare recipe blob (no ``@TP:`` prefix — the backend's
    follow-brew session adds it) and runs it via ``coordinator.run_brew``.
    The button goes unavailable while the machine blocks the product.
    """

    def __init__(self, coordinator: JuraCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)
        self._attr_name = "Brew"
        self._attr_unique_id = f"{DOMAIN}_{self._slug}_brew"

    @property
    def available(self) -> bool:
        product = self.coordinator.selected_product()
        return _brew_available(self.coordinator, product.name if product else None)

    async def async_press(self) -> None:
        product = self.coordinator.selected_product()
        if product is None:
            return
        selection = self.coordinator.brew_selection
        overrides: dict[str, int | str] = {}
        for axis, kind in _SELECTION_KINDS.items():
            value = selection.get(axis)
            if value is not None:
                overrides[kind] = value
        recipe = product.build_recipe_hex(overrides)
        await self.coordinator.run_brew(recipe, product=product.name)


class JuraProductBrewButton(JuraEntity, ButtonEntity):
    """Brews one fixed drink with its saved per-product prefs. **Press brews.**

    One button per product in the machine profile, hidden from the entity
    registry by default (a Z10 exposes ~25 drinks; visible-by-default would
    bury the rest of the device). Enable the ones you drink in the entity
    picker, then expose them in dashboard buttons or automations. Pressing
    reads ``coordinator.brew_prefs`` for this product — the values the brew
    selects remember — and does not touch the staged panel selection.
    """

    _attr_icon = "mdi:coffee"
    # Opt-in entities: registered but hidden until the user enables them.
    _attr_entity_registry_visible_default = False

    def __init__(
        self,
        coordinator: JuraCoordinator,
        config_entry: ConfigEntry,
        product: ProductDef,
    ) -> None:
        super().__init__(coordinator, config_entry)
        self._product = product
        # Product names are machine data, not a fixed enum: HA renders
        # entity.button.brew_product.name ("Brew {product}") and fills the
        # placeholder with the raw recipe name.
        self._attr_translation_key = "brew_product"
        self._attr_translation_placeholders = {"product": product.name.replace("_", " ")}
        self._attr_unique_id = f"{DOMAIN}_{self._slug}_brew_{product.name}"

    @property
    def available(self) -> bool:
        return _brew_available(self.coordinator, self._product.name)

    async def async_press(self) -> None:
        prefs = product_prefs(self.coordinator.brew_prefs, f"{self._product.code:02X}")
        overrides: dict[str, int | str] = {}
        for axis, kind in _SELECTION_KINDS.items():
            value = prefs.get(axis)
            if value is not None:
                overrides[kind] = value
        recipe = self._product.build_recipe_hex(overrides)
        await self.coordinator.run_brew(recipe, product=self._product.name)


class JuraClockSyncButton(JuraEntity, ButtonEntity):
    """Start one clock verification and, if needed, correction."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "clock_sync"
    _attr_icon = "mdi:clock-sync-outline"

    def __init__(self, coordinator: JuraCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)
        self._attr_unique_id = f"{DOMAIN}_{self._slug}_clock_sync"

    @property
    def available(self) -> bool:
        return self.coordinator.clock_sync_available

    async def async_press(self) -> None:
        self.coordinator.start_clock_sync()
