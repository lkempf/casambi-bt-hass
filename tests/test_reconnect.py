"""Test the reconnect task behaviour."""

import asyncio
from datetime import timedelta
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from CasambiBt.errors import AuthenticationError, BluetoothError, ProtocolError
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.casambi_bt import CasambiApi
from custom_components.casambi_bt.const import RECONNECT_BACKOFF_MAX
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .conftest import MockCasambi, drain, real_sleep


async def _setup(hass: HomeAssistant, config_entry: MockConfigEntry) -> CasambiApi:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    return config_entry.runtime_data


async def test_disconnect_schedules_reconnect(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    mock_bluetooth: AsyncMock,
    config_entry: MockConfigEntry,
    enable_bluetooth: None,
) -> None:
    """Regression test for lkempf/casambi-bt-hass#170.

    The library raises its disconnect callback while still reporting
    connected. The reconnect task must not be started eagerly in that
    callback, otherwise it returns without reconnecting and the
    integration stays dead forever.
    """
    api = await _setup(hass, config_entry)

    # Simulate the library state during its disconnect callback:
    # connected is still True while the callback runs.
    mock_casambi.connected = True
    api._casa_disconnect()  # noqa: SLF001
    await drain(hass)

    # The reconnect must have run despite the stale connected flag.
    mock_casambi.reconnect.assert_awaited_once()
    assert api.available


async def test_reconnect_retries_on_bluetooth_error(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    mock_bluetooth: AsyncMock,
    config_entry: MockConfigEntry,
    enable_bluetooth: None,
) -> None:
    """A bluetooth error during reconnect must be retried with backoff."""
    api = await _setup(hass, config_entry)

    attempts = []

    async def _reconnect(_device):
        attempts.append(_device)
        if len(attempts) == 1:
            raise BluetoothError
        mock_casambi.connected = True

    mock_casambi.connected = False
    mock_casambi.reconnect = AsyncMock(side_effect=_reconnect)

    with patch("custom_components.casambi_bt.asyncio.sleep", new=AsyncMock()):
        api._schedule_reconnect()  # noqa: SLF001
        await drain(hass)

    assert len(attempts) == 2
    assert api.available


async def test_reconnect_times_out_and_retries(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    mock_bluetooth: AsyncMock,
    config_entry: MockConfigEntry,
    enable_bluetooth: None,
) -> None:
    """A hanging reconnect attempt must be aborted after CONNECT_TIMEOUT."""
    api = await _setup(hass, config_entry)

    attempts = []

    async def _reconnect(_device):
        attempts.append(_device)
        if len(attempts) == 1:
            # Never resolves: must be aborted by the timeout wrapper.
            await real_sleep(10)
        mock_casambi.connected = True

    mock_casambi.connected = False
    mock_casambi.reconnect = AsyncMock(side_effect=_reconnect)

    with (
        patch("custom_components.casambi_bt.CONNECT_TIMEOUT", 0.05),
        patch("custom_components.casambi_bt.asyncio.sleep", new=AsyncMock()),
    ):
        api._schedule_reconnect()  # noqa: SLF001
        await drain(hass, rounds=50, tick=0.01)

    assert len(attempts) == 2
    assert api.available


async def test_disconnect_cancels_reconnect(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    mock_bluetooth: AsyncMock,
    config_entry: MockConfigEntry,
    enable_bluetooth: None,
) -> None:
    """An intentional disconnect must stop a pending reconnect loop."""
    api = await _setup(hass, config_entry)

    hanging = asyncio.Event()

    async def _reconnect(_device):
        await hanging.wait()
        mock_casambi.connected = True

    mock_casambi.connected = False
    mock_casambi.reconnect = AsyncMock(side_effect=_reconnect)

    api._schedule_reconnect()  # noqa: SLF001
    await drain(hass, rounds=5)

    await api.disconnect()
    await drain(hass, rounds=5)

    assert api._reconnect_task is None or api._reconnect_task.done()  # noqa: SLF001
    assert not api.available


async def test_reconnect_auth_error_starts_reauth(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    mock_bluetooth: AsyncMock,
    config_entry: MockConfigEntry,
    enable_bluetooth: None,
) -> None:
    """Rejected credentials while reconnecting must start the reauth flow."""
    api = await _setup(hass, config_entry)

    mock_casambi.connected = False
    mock_casambi.reconnect = AsyncMock(
        side_effect=AuthenticationError("rejected", status_code=401)
    )

    api._schedule_reconnect()  # noqa: SLF001
    await drain(hass)

    mock_casambi.reconnect.assert_awaited_once()
    flows = hass.config_entries.flow.async_progress()
    assert len(flows) == 1
    assert flows[0]["context"]["source"] == "reauth"
    assert not api.available

    # Advertisements and failed writes must not trigger further logins
    # with the rejected credentials until the entry is reloaded.
    for _ in range(3):
        api._bluetooth_callback(MagicMock(connectable=True), MagicMock())  # noqa: SLF001
        api._schedule_reconnect()  # noqa: SLF001
        await drain(hass, rounds=3)
    mock_casambi.reconnect.assert_awaited_once()


@pytest.mark.parametrize(
    "errors",
    [
        [ProtocolError(), ProtocolError()],
        [RuntimeError("boom"), RuntimeError("boom")],
    ],
)
@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_reconnect_survives_persistent_errors(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
    errors: list[Exception],
) -> None:
    """Persistent errors must not kill the reconnect loop."""
    api = await _setup(hass, config_entry)

    attempts = []
    sleeps: list[float] = []

    async def _reconnect(_device):
        attempts.append(_device)
        if len(attempts) <= len(errors):
            raise errors[len(attempts) - 1]
        mock_casambi.connected = True

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    mock_casambi.connected = False
    mock_casambi.reconnect = AsyncMock(side_effect=_reconnect)

    with patch("custom_components.casambi_bt.asyncio.sleep", new=_sleep):
        api._schedule_reconnect()  # noqa: SLF001
        await drain(hass)

    assert len(attempts) == len(errors) + 1
    assert api.available
    # The second failure falls back to the maximum backoff.
    assert max(sleeps) >= RECONNECT_BACKOFF_MAX


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_connection_changes_logged_once(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Losing and regaining the connection must be logged once at info level."""
    api = await _setup(hass, config_entry)
    caplog.set_level(logging.INFO, logger="custom_components.casambi_bt")

    mock_casambi.connected = False
    api._casa_disconnect()  # noqa: SLF001
    # A second disconnect notification while down must not log again.
    api._casa_disconnect()  # noqa: SLF001
    await drain(hass)

    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert infos.count("Lost connection to Casambi network AA:BB:CC:DD:EE:FF") == 1
    assert infos.count("Reconnected to Casambi network AA:BB:CC:DD:EE:FF") == 1


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_reconnect_edge_cases(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
) -> None:
    """A missing device and a reconnect without connection must be retried."""
    api = await _setup(hass, config_entry)

    attempts = []

    async def _reconnect(_device):
        attempts.append(_device)
        # The first call returns without connecting.
        mock_casambi.connected = len(attempts) > 1

    sleeps: list[float] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    mock_casambi.connected = False
    mock_casambi.reconnect = AsyncMock(side_effect=_reconnect)
    device = MagicMock()

    with (
        patch("custom_components.casambi_bt.asyncio.sleep", new=_sleep),
        patch(
            "homeassistant.components.bluetooth.async_ble_device_from_address",
            side_effect=[None, device, device],
        ),
    ):
        api._schedule_reconnect()  # noqa: SLF001
        await drain(hass)

    assert len(attempts) == 2
    assert api.available
    # A missing device backs off for at least a minute.
    assert any(delay >= 60 for delay in sleeps)


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_bluetooth_advertisement_triggers_reconnect(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
) -> None:
    """An advertisement of the unavailable network must start a reconnect."""
    api = await _setup(hass, config_entry)

    service_info = MagicMock(connectable=True)
    api._bluetooth_callback(service_info, MagicMock())  # noqa: SLF001
    await drain(hass)
    mock_casambi.reconnect.assert_not_awaited()

    api._link_up = False  # noqa: SLF001
    mock_casambi.connected = False
    api._bluetooth_callback(service_info, MagicMock())  # noqa: SLF001
    await drain(hass)
    mock_casambi.reconnect.assert_awaited_once()
    assert api.available


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_no_reconnect_after_disconnect(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Once disconnected on purpose no reconnect may be scheduled."""
    api = await _setup(hass, config_entry)

    hanging = asyncio.Event()

    async def _reconnect(_device):
        await hanging.wait()

    mock_casambi.connected = False
    mock_casambi.reconnect = AsyncMock(side_effect=_reconnect)
    mock_casambi.disconnect = AsyncMock(side_effect=RuntimeError("boom"))

    api._schedule_reconnect()  # noqa: SLF001
    await drain(hass, rounds=5)
    await api.disconnect()

    assert "Error during disconnect." in caplog.text
    api._schedule_reconnect()  # noqa: SLF001
    await drain(hass, rounds=5)
    assert mock_casambi.reconnect.await_count == 1


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_reconnect_rate_limited_keeps_retrying(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
) -> None:
    """A transient auth error while reconnecting must back off, not reauth."""
    api = await _setup(hass, config_entry)

    attempts = []
    sleeps: list[float] = []

    async def _reconnect(_device):
        attempts.append(_device)
        if len(attempts) == 1:
            raise AuthenticationError("Not authenticated!")
        mock_casambi.connected = True

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    mock_casambi.connected = False
    mock_casambi.reconnect = AsyncMock(side_effect=_reconnect)

    with patch("custom_components.casambi_bt.asyncio.sleep", new=_sleep):
        api._schedule_reconnect()  # noqa: SLF001
        await drain(hass)

    assert len(attempts) == 2
    assert api.available
    assert not hass.config_entries.flow.async_progress()
    assert max(sleeps) >= RECONNECT_BACKOFF_MAX


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_advertisement_ends_backoff_early(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
) -> None:
    """A network seen again during a long backoff is reconnected right away."""
    api = await _setup(hass, config_entry)

    attempts = []

    async def _reconnect(_device):
        attempts.append(_device)
        if len(attempts) == 1:
            raise BluetoothError
        mock_casambi.connected = True

    api._link_up = False  # noqa: SLF001
    mock_casambi.connected = False
    mock_casambi.reconnect = AsyncMock(side_effect=_reconnect)

    with (
        patch("custom_components.casambi_bt.RECONNECT_BACKOFF_START", 3600),
        patch("custom_components.casambi_bt.RECONNECT_WAKEUP_MIN_INTERVAL", 0),
    ):
        api._schedule_reconnect()  # noqa: SLF001
        await drain(hass)
        # The first attempt failed and the loop waits for an hour.
        assert len(attempts) == 1
        assert api._backoff_sleep is not None  # noqa: SLF001

        api._bluetooth_callback(MagicMock(connectable=True), MagicMock())  # noqa: SLF001
        await drain(hass)

    assert len(attempts) == 2
    assert api.available
    assert api._backoff_sleep is None  # noqa: SLF001


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_advertisement_right_after_attempt_keeps_backoff(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
) -> None:
    """Advertisements can't make the loop retry in quick succession."""
    api = await _setup(hass, config_entry)

    mock_casambi.connected = False
    api._link_up = False  # noqa: SLF001
    mock_casambi.reconnect = AsyncMock(side_effect=BluetoothError)

    with patch("custom_components.casambi_bt.RECONNECT_BACKOFF_START", 3600):
        api._schedule_reconnect()  # noqa: SLF001
        await drain(hass)
        api._bluetooth_callback(MagicMock(connectable=True), MagicMock())  # noqa: SLF001
        await drain(hass)

        assert mock_casambi.reconnect.await_count == 1
        assert api._backoff_sleep is not None  # noqa: SLF001

    await api.disconnect()
    assert api._backoff_sleep is None  # noqa: SLF001


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_silently_lost_connection_is_recovered(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A connection lost without a disconnect callback is reconnected.

    Regression test for the case of lkempf/casambi-bt-hass#190: nothing
    else would start a reconnect until the entry is reloaded.
    """
    api = await _setup(hass, config_entry)
    connection_updates = MagicMock()
    api.register_connection_updates(connection_updates)

    # The library drops the connection without calling back.
    mock_casambi.connected = False
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=1, seconds=1))
    await drain(hass)

    mock_casambi.reconnect.assert_awaited_once()
    assert api.available
    # Unavailable and available again.
    assert connection_updates.call_count == 2
    assert "Lost connection to Casambi network" in caplog.text


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_disconnect_check_leaves_running_reconnect_alone(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
) -> None:
    """The check never starts a second reconnect next to a running one."""
    api = await _setup(hass, config_entry)
    hanging = asyncio.Event()

    async def _reconnect(_device, **_kwargs):
        await hanging.wait()

    mock_casambi.connected = False
    mock_casambi.reconnect = AsyncMock(side_effect=_reconnect)
    api.async_check_disconnected()
    await drain(hass, rounds=5)
    task = api._reconnect_task  # noqa: SLF001

    api.async_check_disconnected()
    await drain(hass, rounds=5)

    assert api._reconnect_task is task  # noqa: SLF001
    mock_casambi.reconnect.assert_awaited_once()
    await api.disconnect()


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_disconnect_check_does_nothing_while_connected(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
) -> None:
    """A connected network isn't touched."""
    api = await _setup(hass, config_entry)

    api.async_check_disconnected()
    await drain(hass)

    mock_casambi.reconnect.assert_not_awaited()
    assert api.available


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_failed_command_reconnects_a_lost_connection(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
) -> None:
    """A command whose reconnect failed in the library starts a reconnect."""
    api = await _setup(hass, config_entry)

    async def _command() -> None:
        # The library's own reconnect for the command failed.
        mock_casambi.connected = False
        raise ProtocolError("Invalid key exchange initiation.")

    with pytest.raises(HomeAssistantError):
        await api.async_send(_command)
    await drain(hass)

    mock_casambi.reconnect.assert_awaited_once()
    assert mock_casambi.connected


@pytest.mark.usefixtures("mock_bluetooth", "enable_bluetooth")
async def test_no_reconnect_after_intentional_disconnect_without_task(
    hass: HomeAssistant,
    mock_casambi: MockCasambi,
    config_entry: MockConfigEntry,
) -> None:
    """Late checks or failures after an unload don't start a reconnect."""
    api = await _setup(hass, config_entry)
    assert api._reconnect_task is None  # noqa: SLF001

    await api.disconnect()
    mock_casambi.connected = False
    api.async_check_disconnected()
    api._schedule_reconnect()  # noqa: SLF001
    await drain(hass)

    assert api._reconnect_task is None  # noqa: SLF001
    mock_casambi.reconnect.assert_not_awaited()
