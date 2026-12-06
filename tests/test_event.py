"""Tests for the event entities of Casambi switch buttons."""

from unittest.mock import AsyncMock, MagicMock, patch

from CasambiBt._switch import ButtonEventType, SwitchEvent
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.casambi_bt import CasambiApi
from custom_components.casambi_bt.const import DOMAIN
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_track_state_change_event,
)

UNIQUE_ID = "network-id-unit-unit-uuid-button_2"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable loading the integration."""


@pytest.fixture
async def entry(hass: HomeAssistant) -> MockConfigEntry:
    """Set up the integration with only the event platform and a mocked network."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ADDRESS: "00:11:22:33:44:55", CONF_PASSWORD: "secret"},
    )
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "network-id")}
    )
    unit = MagicMock(deviceId=7, uuid="unit-uuid", firmwareVersion="1.0")
    unit.name = "Hallway switch"
    unit.unitType.manufacturer = "Casambi"
    unit.unitType.model = "Switch"
    with (
        patch("custom_components.casambi_bt.Casambi") as casambi_cls,
        patch("custom_components.casambi_bt.get_async_client"),
        patch("custom_components.casambi_bt.PLATFORMS", [Platform.EVENT]),
        patch.object(CasambiApi, "connect", AsyncMock()),
    ):
        casa = casambi_cls.return_value
        casa.networkId = "network-id"
        casa.connected = True
        casa.disconnect = AsyncMock()
        casa.units = [unit]
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry


def _press(hass: HomeAssistant, entry: MockConfigEntry, *events, unit_id=7) -> None:
    api: CasambiApi = hass.data[DOMAIN][entry.entry_id]
    for event in events:
        api._switch_event_handler(  # noqa: SLF001
            SwitchEvent(
                button_event_index=1,
                button=2,
                unit_id=unit_id,
                target_type=0x06,
                event=event,
                flags=0,
                extra_data=b"",
            )
        )


def _entity_id(hass: HomeAssistant) -> str | None:
    return er.async_get(hass).async_get_entity_id(Platform.EVENT, DOMAIN, UNIQUE_ID)


async def test_entity_created_on_first_event(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """A button entity is created by its first event and triggers that event."""
    assert _entity_id(hass) is None

    _press(hass, entry, ButtonEventType.PRESS)
    await hass.async_block_till_done()

    state = hass.states.get(_entity_id(hass))
    assert state.attributes["device_class"] == "button"
    assert state.attributes["event_types"] == [
        "press_start",
        "press_end",
        "long_press_start",
        "long_press_end",
    ]
    assert state.attributes["event_type"] == "press_start"


async def test_event_types_are_mapped(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Every press is triggered and repeated hold events start a long press once."""
    _press(hass, entry, ButtonEventType.PRESS)
    await hass.async_block_till_done()
    entity_id = _entity_id(hass)
    seen: list[str] = []

    @callback
    def record(event: Event[EventStateChangedData]) -> None:
        seen.append(event.data["new_state"].attributes["event_type"])

    unsub = async_track_state_change_event(hass, entity_id, record)

    _press(
        hass,
        entry,
        ButtonEventType.RELEASE,
        ButtonEventType.PRESS,
        ButtonEventType.RELEASE,
        ButtonEventType.PRESS,
        ButtonEventType.HOLD,
        ButtonEventType.HOLD,
        ButtonEventType.RELEASE_AFTER_HOLD,
        ButtonEventType.UNKNOWN,
        ButtonEventType.HOLD,
        ButtonEventType.RELEASE,
        ButtonEventType.HOLD,
    )
    await hass.async_block_till_done()

    assert seen == [
        "press_end",
        "press_start",
        "press_end",
        "press_start",
        "long_press_start",
        "long_press_end",
        "long_press_start",
        "press_end",
        "long_press_start",
    ]
    unsub()


async def test_unknown_unit_creates_no_entity(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Events from units that are not in the network create no entity."""
    _press(hass, entry, ButtonEventType.PRESS, unit_id=99)
    await hass.async_block_till_done()

    assert hass.states.async_entity_ids(Platform.EVENT) == []


async def test_entity_restored_after_reload(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Known button entities are created again when the entry is set up."""
    _press(hass, entry, ButtonEventType.PRESS)
    await hass.async_block_till_done()
    entity_id = _entity_id(hass)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state.state != "unavailable"
    assert state.attributes["event_type"] == "press_start"

    _press(hass, entry, ButtonEventType.RELEASE)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).attributes["event_type"] == "press_end"
