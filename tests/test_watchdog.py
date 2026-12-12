"""Exercise recovery without a physical Bluetooth adapter."""

import asyncio
from datetime import UTC, datetime
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from custom_components import casambi_bt


class WatchdogTests(IsolatedAsyncioTestCase):
    """Use an actual reconnect task with a simulated Casambi link."""

    async def asyncSetUp(self):
        """Connect a simulated config entry."""
        self.client = Mock(connected=True, connect=AsyncMock(), disconnect=AsyncMock())
        self.entry = Mock()
        self.entry.async_create_background_task.side_effect = (
            lambda _hass, coro, name: asyncio.create_task(coro, name=name)
        )
        for name in ("get_async_client", "get_cache_dir", "bluetooth"):
            self.enterContext(patch.object(casambi_bt, name))
        self.enterContext(patch.object(casambi_bt, "Casambi", return_value=self.client))
        self.api = casambi_bt.CasambiApi(Mock(), self.entry, "address", "password")
        await self.api.connect()
        self.now = datetime.now(UTC)

    async def test_missed_disconnect(self):
        """Recover without SDK callbacks or new advertisements, once per loss."""
        self.api.check_connection(self.now)
        create = self.entry.async_create_background_task
        create.assert_not_called()
        self.client.connected = False
        ready = asyncio.Event()

        async def recover(_device):
            await ready.wait()
            self.client.connected = True

        self.client.reconnect = AsyncMock(side_effect=recover)
        self.api.check_connection(self.now)
        await asyncio.sleep(0)
        self.api.check_connection(self.now)
        create.assert_called_once()
        ready.set()
        await asyncio.sleep(0)
        assert self.api.available
        self.client.connected = False
        self.api.check_connection(self.now)
        await asyncio.sleep(0)
        assert self.api.available
        await self.api.disconnect()

    async def test_unload(self):
        """Ignore late ticks and SDK callbacks after intentional disconnect."""
        await self.api.disconnect()
        self.client.connected = False
        self.api.check_connection(self.now)
        self.client.registerDisconnectCallback.call_args.args[0]()
        self.entry.async_create_background_task.assert_not_called()

    async def test_terminal_error(self):
        """Leave terminal failures to the existing error policy."""
        self.client.connected = False
        self.client.reconnect = AsyncMock(side_effect=RuntimeError)
        self.api.check_connection(self.now)
        await asyncio.sleep(0)
        self.api.check_connection(self.now)
        self.entry.async_create_background_task.assert_called_once()
        await self.api.disconnect()
