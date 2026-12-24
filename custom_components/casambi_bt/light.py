"""Support for Casambi compatible lights."""

from abc import ABCMeta
from copy import copy
import logging
from typing import Any, Final

from CasambiBt import ColorSource, Group, Unit, UnitControl, UnitControlType, UnitState

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_RGBW_COLOR,
    ATTR_XY_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
    filter_supported_color_modes,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import CasambiApi, CasambiConfigEntry
from .const import CONF_IMPORT_GROUPS
from .entity import (
    CasambiEntity,
    CasambiNetworkGroup,
    CasambiUnitEntity,
    TypedEntityDescription,
)

CASA_LIGHT_CTRL_TYPES: Final[list[UnitControlType]] = [
    UnitControlType.DIMMER,
    UnitControlType.RGB,
    UnitControlType.WHITE,
    UnitControlType.ONOFF,
    UnitControlType.TEMPERATURE,
    UnitControlType.XY,
]

_LOGGER = logging.getLogger(__name__)


def is_light_unit(unit: Unit) -> bool:
    """Return True if the unit has a control of a light."""
    return any(
        control.type in CASA_LIGHT_CTRL_TYPES for control in unit.unitType.controls
    )


def unit_color_modes(unit: Unit) -> set[ColorMode]:
    """Return the color modes a unit supports.

    Every unit can be switched on and off, so ONOFF is the fallback for
    units without a dimmer or color control (e.g. a white channel only).
    """
    supported: set[ColorMode] = set()
    unit_modes = [uc.type for uc in unit.unitType.controls]

    if UnitControlType.RGB in unit_modes and UnitControlType.WHITE in unit_modes:
        supported.add(ColorMode.RGBW)
    elif UnitControlType.RGB in unit_modes:
        supported.add(ColorMode.RGB)
    if UnitControlType.TEMPERATURE in unit_modes:
        supported.add(ColorMode.COLOR_TEMP)
    if UnitControlType.XY in unit_modes:
        supported.add(ColorMode.XY)

    if not supported:
        if UnitControlType.DIMMER in unit_modes:
            supported.add(ColorMode.BRIGHTNESS)
        else:
            supported.add(ColorMode.ONOFF)

    return supported


# Commands share one bluetooth connection which the library already
# serializes, so don't add another limit on top.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: CasambiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create the Casambi light entities."""
    casa_api = config_entry.runtime_data
    known_units: set[int] = set()
    known_groups: set[int] = set()

    @callback
    def _add_new_entities() -> None:
        light_entities: list[CasambiLight] = [
            CasambiLightUnit(casa_api, u)
            for u in casa_api.get_units(CASA_LIGHT_CTRL_TYPES)
            if u.deviceId not in known_units
        ]

        # Units dimmed only through slider controls get one light per slider
        # channel, e.g. the Entity Elettronica EN1812 DALI gateway (8 channels).
        for unit in casa_api.get_units([UnitControlType.SLIDER]):
            if unit.deviceId in known_units or is_light_unit(unit):
                continue
            sliders = sorted(
                (c for c in unit.unitType.controls if c.type == UnitControlType.SLIDER),
                key=lambda c: c.offset,
            )
            light_entities.extend(
                CasambiSliderChannelLight(casa_api, unit, control, index, len(sliders))
                for index, control in enumerate(sliders)
            )
        known_units.update(u.deviceId for u in casa_api.get_units())

        group_entities: list[CasambiLight] = []
        if config_entry.options.get(CONF_IMPORT_GROUPS, True):
            group_entities = [
                CasambiLightGroup(casa_api, g)
                for g in casa_api.get_groups()
                if g.groudId not in known_groups
                and any(is_light_unit(u) for u in g.units)
            ]
        known_groups.update(g.groudId for g in casa_api.get_groups())

        if light_entities or group_entities:
            async_add_entities(light_entities + group_entities)

    _add_new_entities()
    # Units and groups added in the Casambi app (rule dynamic-devices).
    config_entry.async_on_unload(casa_api.register_network_updates(_add_new_entities))


class CasambiLight(CasambiEntity, LightEntity, metaclass=ABCMeta):
    """Defines a Casambi light entity base class.

    This class contains common functionality for units and groups.
    """

    def __init__(
        self, api: CasambiApi, description: TypedEntityDescription, obj: Group | Unit
    ) -> None:
        """Initialize a Casambi light entity base class."""

        # Effects and transitions aren't supported
        self._attr_supported_features = LightEntityFeature(0)

        self._default_color_mode = self._mode_helper(self.supported_color_modes)

        self._obj: Group | Unit
        super().__init__(api, description, obj)

    def _mode_helper(self, modes: set[ColorMode] | set[str] | None) -> ColorMode:
        if modes:
            if ColorMode.RGBW in modes:
                return ColorMode.RGBW
            if ColorMode.RGB in modes:
                return ColorMode.RGB
            if ColorMode.XY in modes:
                return ColorMode.XY
            if ColorMode.COLOR_TEMP in modes:
                return ColorMode.COLOR_TEMP
            if ColorMode.BRIGHTNESS in modes:
                return ColorMode.BRIGHTNESS
        return ColorMode.ONOFF

    def _color_mode_for(self, state: UnitState | None) -> ColorMode:
        """Return the color mode matching the active color source of a state.

        Lights with several color controls report the control that is
        currently driving the output through the color source. Fall back to
        the default mode if the source is unknown or not supported.
        """
        modes = self.supported_color_modes or set()
        source = state.colorsource if state is not None else None
        if source is ColorSource.TEMPERATURE and ColorMode.COLOR_TEMP in modes:
            return ColorMode.COLOR_TEMP
        if source is ColorSource.XY and ColorMode.XY in modes:
            return ColorMode.XY
        if source is ColorSource.RGB:
            if ColorMode.RGBW in modes:
                return ColorMode.RGBW
            if ColorMode.RGB in modes:
                return ColorMode.RGB
        return self._default_color_mode

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the entity of."""
        await self._api.async_send(self._api.casa.turnOff, self._obj)


class CasambiLightUnit(CasambiLight, CasambiUnitEntity):
    """Defines a Casambi light entity."""

    def __init__(self, api: CasambiApi, unit: Unit) -> None:
        """Initialize a Casambi light entity."""
        self._attr_supported_color_modes = filter_supported_color_modes(
            unit_color_modes(unit)
        )

        temp_control = unit.unitType.get_control(UnitControlType.TEMPERATURE)
        if temp_control is not None:
            self._attr_min_color_temp_kelvin = temp_control.min  # type: ignore[assignment]
            self._attr_max_color_temp_kelvin = temp_control.max  # type: ignore[assignment]

        desc = TypedEntityDescription(key=unit.uuid, name=None, entity_type="light")

        self._obj: Unit
        super().__init__(api, desc, unit)

    @property
    def is_on(self) -> bool:
        """Return True if the unit is on."""
        return self._obj.is_on

    @property
    def color_mode(self) -> ColorMode:
        """Return the color mode of the unit."""
        return self._color_mode_for(self._obj.state)

    @property
    def brightness(self) -> int | None:
        """Return the brightness of the unit."""
        unit = self._obj
        if unit.state is not None:
            return unit.state.dimmer
        return None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Return the rgb color of the unit."""
        unit = self._obj
        if unit.state is not None:
            return unit.state.rgb
        return None

    @property
    def rgbw_color(self) -> tuple[int, int, int, int] | None:
        """Return the rgbw color of the unit."""
        unit = self._obj
        if (
            unit.state is not None
            and unit.state.rgb is not None
            and unit.state.white is not None
        ):
            return (*unit.state.rgb, unit.state.white)
        return None

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in Kelvin."""
        unit = self._obj
        if unit.state is not None:
            return unit.state.temperature
        return None

    @property
    def xy_color(self) -> tuple[float, float] | None:
        """Return the XY color value."""
        unit = self._obj
        if unit.state is not None:
            return unit.state.xy
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the unit."""
        unit = self._obj
        state = copy(unit.state)
        if not state:
            state = UnitState()

        # According to docs (https://developers.home-assistant.io/docs/core/entity/light#turn-on-light-device)
        # we only ever get a single color attribute but there may be other non-color ones.
        set_state = False
        if ATTR_BRIGHTNESS in kwargs:
            state.dimmer = kwargs[ATTR_BRIGHTNESS]
            set_state = True
        if ATTR_RGBW_COLOR in kwargs:
            state.rgb = kwargs[ATTR_RGBW_COLOR][:3]
            state.white = kwargs[ATTR_RGBW_COLOR][3]
            state.colorsource = ColorSource.RGB
            set_state = True
        if ATTR_RGB_COLOR in kwargs:
            state.rgb = kwargs[ATTR_RGB_COLOR]
            state.colorsource = ColorSource.RGB
            set_state = True
        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            state.temperature = kwargs[ATTR_COLOR_TEMP_KELVIN]
            state.colorsource = ColorSource.TEMPERATURE
            set_state = True
        if ATTR_XY_COLOR in kwargs:
            state.xy = kwargs[ATTR_XY_COLOR]
            state.colorsource = ColorSource.XY
            set_state = True

        if not set_state:
            await self._api.async_send(self._api.casa.turnOn, unit)
            return

        # The state is sent as a whole, so it must say "on". The copy of an
        # off unit carries onoff=False and a level of 0, which would keep the
        # unit off although only the color was meant to change.
        if unit.unitType.get_control(UnitControlType.ONOFF) is not None:
            state.onoff = True
        await self._api.async_send(self._api.casa.setUnitState, unit, state)
        if (
            ATTR_BRIGHTNESS not in kwargs
            and not state.dimmer
            and unit.unitType.get_control(UnitControlType.DIMMER) is not None
        ):
            # No level known: restore the last level like a plain turn on.
            await self._api.async_send(self._api.casa.turnOn, unit)


class CasambiSliderChannelLight(CasambiLight, CasambiUnitEntity):
    """One slider channel of a slider-only unit, exposed as a dimmable light.

    The channel level is read from the unit's raw state and written with
    ``setControlValue`` so the other channels of the unit keep their values.
    """

    def __init__(
        self,
        api: CasambiApi,
        unit: Unit,
        control: UnitControl,
        index: int,
        channel_count: int,
    ) -> None:
        """Initialize a light for one slider channel of a unit."""
        self._control = control
        self._last_on_value = 255
        self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        self._attr_color_mode = ColorMode.BRIGHTNESS

        # A single-channel unit is named after the unit itself.
        if channel_count == 1:
            desc = TypedEntityDescription(
                key=f"{unit.uuid}-slider{index}", name=None, entity_type="light"
            )
        else:
            desc = TypedEntityDescription(
                key=f"{unit.uuid}-slider{index}",
                translation_key="channel",
                translation_placeholders={"channel": str(index)},
                entity_type="light" if index == 0 else f"light_ch{index}",
            )

        self._obj: Unit
        super().__init__(api, desc, unit)

    @property
    def _scale(self) -> int:
        return max(0, UnitState.SLIDER_RESOLUTION - self._control.length)

    def _value(self) -> int | None:
        unit = self._obj
        if unit.state is None or unit.state.raw_state is None:
            return None
        raw = unit.state.raw_state
        bits = int.from_bytes(raw, byteorder="little") >> self._control.offset
        return (bits & ((1 << self._control.length) - 1)) << self._scale

    @property
    def is_on(self) -> bool:
        """Return True if this channel is above 0."""
        return self._obj.is_on and bool(self._value())

    @property
    def brightness(self) -> int | None:
        """Return the channel level as brightness."""
        value = self._value()
        if value:
            self._last_on_value = value
        return value

    async def _set_value(self, value: int) -> None:
        raw_value = max(0, min(255, value)) >> self._scale
        await self._api.async_send(
            self._api.casa.setControlValue, self._obj, self._control, raw_value
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the channel, restoring its last level unless one is given."""
        await self._set_value(
            max(1, int(kwargs.get(ATTR_BRIGHTNESS, self._last_on_value)))
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the channel."""
        await self._set_value(0)


class CasambiLightGroup(CasambiLight, CasambiNetworkGroup):
    """Defines a Casambi group entity."""

    def __init__(self, api: CasambiApi, group: Group) -> None:
        """Initialize a Casambi group entity."""

        # The union of the units' modes can be an invalid combination such as
        # BRIGHTNESS and RGB for a group of dimmers and color lights, which
        # Home Assistant refuses. Reduce it to a valid set; ONOFF and
        # BRIGHTNESS are implied by the color modes.
        supported_modes: set[ColorMode] = set()
        for unit in group.units:
            if is_light_unit(unit):
                supported_modes |= unit_color_modes(unit)
        self._attr_supported_color_modes = filter_supported_color_modes(supported_modes)

        desc = TypedEntityDescription(
            key=str(group.groudId), name=group.name, entity_type="light"
        )

        super().__init__(api, desc, group)

    @property
    def is_on(self) -> bool:
        """Return True if any unit in the group is on."""
        return any(u.is_on for u in self._unit_map.values())

    @property
    def color_mode(self) -> ColorMode:
        """Return the color mode of the first unit with a known color source."""
        for unit in self._unit_map.values():
            if unit.state is not None and unit.state.colorsource is not None:
                return self._color_mode_for(unit.state)
        return self._default_color_mode

    @property
    def brightness(self) -> int | None:
        """Return the brightness of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.DIMMER)
                and unit.state is not None
            ):
                return unit.state.dimmer
        return None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Return the rgb color of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.RGB)
                and unit.state is not None
            ):
                return unit.state.rgb
        return None

    @property
    def rgbw_color(self) -> tuple[int, int, int, int] | None:
        """Return the rgw color of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.RGB)
                and unit.unitType.get_control(UnitControlType.WHITE)
                and unit.state is not None
                and unit.state.rgb is not None
                and unit.state.white is not None
            ):
                return (*unit.state.rgb, unit.state.white)
        return None

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in Kelvin of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.TEMPERATURE)
                and unit.state is not None
            ):
                return unit.state.temperature
        return None

    @property
    def xy_color(self) -> tuple[float, float] | None:
        """Return the XY color value of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if unit.unitType.get_control(UnitControlType.XY) and unit.state is not None:
                return unit.state.xy
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on all units in the group."""
        was_set = False
        if ATTR_BRIGHTNESS in kwargs:
            await self._api.async_send(
                self._api.casa.setLevel, self._obj, kwargs[ATTR_BRIGHTNESS]
            )
            was_set = True
        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            await self._api.async_send(
                self._api.casa.setTemperature, self._obj, kwargs[ATTR_COLOR_TEMP_KELVIN]
            )
            was_set = True
        if ATTR_RGB_COLOR in kwargs:
            await self._api.async_send(
                self._api.casa.setColor, self._obj, kwargs[ATTR_RGB_COLOR]
            )
            was_set = True
        elif ATTR_RGBW_COLOR in kwargs:
            rgb, w = kwargs[ATTR_RGBW_COLOR][:3], kwargs[ATTR_RGBW_COLOR][3]
            await self._api.async_send(self._api.casa.setColor, self._obj, rgb)
            await self._api.async_send(self._api.casa.setWhite, self._obj, w)
            was_set = True
        elif ATTR_XY_COLOR in kwargs:
            await self._api.async_send(
                self._api.casa.setColorXY, self._obj, kwargs[ATTR_XY_COLOR]
            )
            was_set = True

        if not was_set:
            await self._api.async_send(self._api.casa.turnOn, self._obj)
        elif ATTR_BRIGHTNESS not in kwargs:
            if level := self.brightness:
                # Sync the level of the group so that all units turn on.
                await self._api.async_send(self._api.casa.setLevel, self._obj, level)
            else:
                # The group is off: setting the color alone keeps it off and
                # syncing a level of 0 would turn it off again.
                await self._api.async_send(self._api.casa.turnOn, self._obj)
