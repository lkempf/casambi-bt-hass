"""Event entities for the buttons of Casambi switches."""

from collections.abc import Callable
import logging
import re
from typing import Final

from CasambiBt import Unit
from CasambiBt._switch import ButtonEventType, SwitchEvent

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN, CasambiApi
from .entities import CasambiUnitEntity, TypedEntityDescription

_LOGGER: Final = logging.getLogger(__name__)

# Standard button event types of Home Assistant (homeassistant.components.event.ButtonEventType).
# Plain strings keep the integration compatible with versions that do not have the enum.
PRESS_START: Final = "press_start"
PRESS_END: Final = "press_end"
LONG_PRESS_START: Final = "long_press_start"
LONG_PRESS_END: Final = "long_press_end"

EVENT_TYPE_MAP: Final[dict[ButtonEventType, str]] = {
    ButtonEventType.PRESS: PRESS_START,
    ButtonEventType.RELEASE: PRESS_END,
    ButtonEventType.HOLD: LONG_PRESS_START,
    ButtonEventType.RELEASE_AFTER_HOLD: LONG_PRESS_END,
}

_BUTTON_RE: Final = re.compile(r"^(?P<uuid>.+)-button_(?P<button>\d+)$")


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up event entities for switch buttons.

    The network configuration does not tell which units are switches or how many
    buttons they have. An entity is created when a button sends its first event
    and restored from the entity registry after a restart.
    """
    api: CasambiApi = hass.data[DOMAIN][config_entry.entry_id]
    entities: dict[tuple[int, int], CasambiButtonEvent] = {}

    @callback
    def remove_entity(key: tuple[int, int]) -> None:
        entities.pop(key, None)

    def create_entity(
        unit: Unit, button: int, event: ButtonEventType | None = None
    ) -> CasambiButtonEvent:
        key = (unit.deviceId, button)
        entity = CasambiButtonEvent(api, unit, button, event, remove_entity)
        entities[key] = entity
        return entity

    units = {unit.uuid: unit for unit in api.get_units()}
    prefix = f"{api.casa.networkId}-unit-"
    restored = []
    for entry in er.async_entries_for_config_entry(
        er.async_get(hass), config_entry.entry_id
    ):
        if entry.domain != Platform.EVENT or not entry.unique_id.startswith(prefix):
            continue
        if not (match := _BUTTON_RE.match(entry.unique_id.removeprefix(prefix))):
            continue
        if (unit := units.get(match["uuid"])) is None:
            continue
        restored.append(create_entity(unit, int(match["button"])))
    if restored:
        async_add_entities(restored)

    @callback
    def handle_switch_event(event: SwitchEvent, unit: Unit | None) -> None:
        if unit is None:
            return
        if (entity := entities.get((unit.deviceId, event.button))) is not None:
            entity.handle_switch_event(event.event)
            return
        if event.event not in EVENT_TYPE_MAP:
            return
        _LOGGER.debug(
            "Adding event entity for button %i of unit %i",
            event.button,
            unit.deviceId,
        )
        async_add_entities([create_entity(unit, event.button, event.event)])

    config_entry.async_on_unload(api.register_switch_listener(handle_switch_event))


class CasambiButtonEvent(CasambiUnitEntity, EventEntity):
    """Event entity for a button of a Casambi switch."""

    _attr_device_class = EventDeviceClass.BUTTON
    _attr_event_types = [PRESS_START, PRESS_END, LONG_PRESS_START, LONG_PRESS_END]

    def __init__(
        self,
        api: CasambiApi,
        unit: Unit,
        button: int,
        initial_event: ButtonEventType | None,
        on_remove: Callable[[tuple[int, int]], None],
    ) -> None:
        """Initialize the entity.

        :param initial_event: The event that caused this entity to be created.
            It is triggered when the entity has been added.
        :param on_remove: Called with the key of the entity when it is removed.
        """
        desc = TypedEntityDescription(
            key=f"button_{button}",
            name=f"Button {button}",
            entity_type=f"button_{button}",
        )
        super().__init__(api, desc, unit)
        self._key = (unit.deviceId, button)
        self._pending_event = initial_event
        self._remove_callback = on_remove
        self._added = False
        self._held = False

    @property
    def available(self) -> bool:
        """Return True if the network is connected.

        Switches can send events even if Casambi reports them as offline.
        """
        return self._api.available

    async def async_added_to_hass(self) -> None:
        """Trigger the event that created this entity."""
        await super().async_added_to_hass()
        self._added = True
        if (event := self._pending_event) is not None:
            self._pending_event = None
            self.handle_switch_event(event)

    async def async_will_remove_from_hass(self) -> None:
        """Stop handling events."""
        await super().async_will_remove_from_hass()
        self._added = False
        self._remove_callback(self._key)

    @callback
    def handle_switch_event(self, event: ButtonEventType) -> None:
        """Trigger the Home Assistant event type for a switch event."""
        if not self._added or (event_type := EVENT_TYPE_MAP.get(event)) is None:
            return
        # Only the first hold event starts a long press.
        if event == ButtonEventType.HOLD and self._held:
            return
        self._held = event == ButtonEventType.HOLD
        self._trigger_event(event_type)
        self.async_write_ha_state()
