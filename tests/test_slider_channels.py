"""Test the lights for slider-only units (one light per slider channel)."""

from unittest.mock import AsyncMock

from CasambiBt import Unit, UnitControl, UnitControlType, UnitState, UnitType
from CasambiBt.errors import BluetoothError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .conftest import MockCasambi, make_unit

pytestmark = pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")


def _slider_unit(
    device_id: int,
    raw: bytes,
    *,
    length: int = 8,
    name: str = "Gateway",
    extra: list[UnitControlType] | None = None,
) -> Unit:
    """Create a unit with one slider control per byte of ``raw``."""
    controls = [
        UnitControl(
            type=UnitControlType.SLIDER,
            offset=i * 8,
            length=length,
            default=0,
            readonly=False,
        )
        for i in range(len(raw))
    ]
    controls += [
        UnitControl(type=t, offset=len(raw) * 8, length=8, default=0, readonly=False)
        for t in extra or []
    ]
    state = UnitState()
    state._raw_state = raw  # noqa: SLF001
    return Unit(
        _typeId=34960,
        deviceId=device_id,
        uuid=f"unit{device_id:08x}",
        address=f"00:00:00:00:00:{device_id:02x}",
        name=name,
        firmwareVersion="1.0",
        unitType=UnitType(
            id=34960,
            model="EN1812",
            manufacturer="Entity Elettronica",
            mode="Mode",
            stateLength=len(raw) + (1 if extra else 0),
            controls=controls,
        ),
        _state=state,
        _on=True,
        _online=True,
    )


async def _setup(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED


def _entity_id(hass: HomeAssistant, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id("light", "casambi_bt", unique_id)


async def test_one_light_per_channel(
    hass: HomeAssistant, mock_casambi: MockCasambi, config_entry: MockConfigEntry
) -> None:
    """Each slider channel is a dimmable light with its own level."""
    unit = _slider_unit(1, bytes([0, 128, 255]))
    mock_casambi.units = [unit]
    await _setup(hass, config_entry)
    prefix = f"{mock_casambi.networkId}-unit-{unit.uuid}"

    # Channel 0 keeps the unique ID a unit light would have.
    entity_ids = [
        _entity_id(hass, f"{prefix}-light"),
        _entity_id(hass, f"{prefix}-light_ch1"),
        _entity_id(hass, f"{prefix}-light_ch2"),
    ]
    assert entity_ids == [
        "light.gateway_channel_0",
        "light.gateway_channel_1",
        "light.gateway_channel_2",
    ]

    states = [hass.states.get(entity_id) for entity_id in entity_ids]
    assert [s.state for s in states] == ["off", "on", "on"]
    assert states[1].attributes[ATTR_BRIGHTNESS] == 128
    assert states[2].attributes[ATTR_BRIGHTNESS] == 255
    assert states[1].attributes["color_mode"] == ColorMode.BRIGHTNESS
    assert states[1].attributes["supported_color_modes"] == [ColorMode.BRIGHTNESS]


async def test_channel_commands_only_change_their_channel(
    hass: HomeAssistant, mock_casambi: MockCasambi, config_entry: MockConfigEntry
) -> None:
    """Commands write the value of one channel through setControlValue."""
    unit = _slider_unit(1, bytes([0, 128]))
    mock_casambi.units = [unit]
    await _setup(hass, config_entry)
    entity_id = "light.gateway_channel_1"
    channel_1 = unit.unitType.controls[1]

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": entity_id, ATTR_BRIGHTNESS: 64}, blocking=True
    )
    mock_casambi.setControlValue.assert_awaited_with(unit, channel_1, 64)

    await hass.services.async_call(
        "light", "turn_off", {"entity_id": entity_id}, blocking=True
    )
    mock_casambi.setControlValue.assert_awaited_with(unit, channel_1, 0)

    # Without a brightness the last level seen (128) is restored.
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": entity_id}, blocking=True
    )
    mock_casambi.setControlValue.assert_awaited_with(unit, channel_1, 128)


async def test_narrow_channels_are_scaled(
    hass: HomeAssistant, mock_casambi: MockCasambi, config_entry: MockConfigEntry
) -> None:
    """Channels with fewer than 8 bits are scaled to the brightness range."""
    unit = _slider_unit(1, bytes([0x0F]), length=4, name="Spot")
    mock_casambi.units = [unit]
    await _setup(hass, config_entry)

    # A single-channel unit is named after the unit itself.
    state = hass.states.get("light.spot")
    assert state.attributes[ATTR_BRIGHTNESS] == 0x0F << 4

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.spot", ATTR_BRIGHTNESS: 255},
        blocking=True,
    )
    mock_casambi.setControlValue.assert_awaited_with(
        unit, unit.unitType.controls[0], 0x0F
    )


async def test_unit_with_light_controls_gets_no_channel_lights(
    hass: HomeAssistant, mock_casambi: MockCasambi, config_entry: MockConfigEntry
) -> None:
    """Units with a dimmer stay a single unit light."""
    unit = _slider_unit(1, bytes([10, 20]), extra=[UnitControlType.DIMMER])
    mock_casambi.units = [unit]
    await _setup(hass, config_entry)
    prefix = f"{mock_casambi.networkId}-unit-{unit.uuid}"

    assert _entity_id(hass, f"{prefix}-light") is not None
    assert _entity_id(hass, f"{prefix}-light_ch1") is None


async def test_unknown_state_is_off(
    hass: HomeAssistant, mock_casambi: MockCasambi, config_entry: MockConfigEntry
) -> None:
    """Without a raw state the level is unknown and the light is off."""
    unit = _slider_unit(1, bytes([10, 20]))
    unit._state = None  # noqa: SLF001
    mock_casambi.units = [unit]
    await _setup(hass, config_entry)

    state = hass.states.get("light.gateway_channel_1")
    assert state.state == "off"
    assert state.attributes[ATTR_BRIGHTNESS] is None


async def test_failed_channel_command_raises(
    hass: HomeAssistant, mock_casambi: MockCasambi, config_entry: MockConfigEntry
) -> None:
    """A failed write is reported to the action (rule action-exceptions)."""
    mock_casambi.units = [_slider_unit(1, bytes([10, 20]))]
    mock_casambi.setControlValue = AsyncMock(side_effect=BluetoothError)
    await _setup(hass, config_entry)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "light", "turn_off", {"entity_id": "light.gateway_channel_1"}, blocking=True
        )


async def test_slider_units_added_at_runtime(
    hass: HomeAssistant, mock_casambi: MockCasambi, config_entry: MockConfigEntry
) -> None:
    """Slider units added in the Casambi app get lights without a reload."""
    mock_casambi.units = [make_unit(1, [UnitControlType.DIMMER])]
    await _setup(hass, config_entry)
    api = config_entry.runtime_data

    mock_casambi.units.append(_slider_unit(2, bytes([10, 20])))
    for notify in list(api._network_callbacks):  # noqa: SLF001
        notify()
    await hass.async_block_till_done()

    assert hass.states.get("light.gateway_channel_0") is not None
    assert hass.states.get("light.gateway_channel_1") is not None
