import asyncio
import pathlib
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from telethon import TelegramClient
from tgx_session import SessionClient


class SessionLockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.connect = patch.object(TelegramClient, 'connect', new_callable=AsyncMock).start()
        self.disconnect = patch.object(TelegramClient, 'disconnect', new_callable=AsyncMock).start()
        self.addCleanup(patch.stopall)

    def client(self, name='same', timeout=1):
        return SessionClient(None, 123, 'hash', lock_path=str(pathlib.Path(self.tmp.name)/name), lock_timeout=timeout)

    async def test_same_authorization_waits_until_disconnect(self):
        a, b = self.client(), self.client()
        await a.connect()
        started = asyncio.Event()
        async def next_connection():
            started.set()
            await b.connect()
        task = asyncio.create_task(next_connection())
        await started.wait()
        self.assertFalse(task.done())
        self.assertEqual(self.connect.await_count, 1)
        await a.disconnect()
        await asyncio.wait_for(task, 1)
        self.assertEqual(self.connect.await_count, 2)
        await b.disconnect()
        await b.disconnect()

    async def test_different_sessions_are_independent(self):
        a, b = self.client('one'), self.client('two')
        await a.connect()
        await asyncio.wait_for(b.connect(), .5)
        await a.disconnect()
        await b.disconnect()

    async def test_connect_failure_releases_lock(self):
        a = self.client()
        self.connect.side_effect = RuntimeError('network failure')
        with self.assertRaises(RuntimeError):
            await a.connect()
        self.connect.side_effect = None
        b = self.client(timeout=0)
        await b.connect()
        await b.disconnect()

    async def test_busy_lock_has_clear_error_without_network(self):
        a = self.client()
        await a.connect()
        with self.assertRaisesRegex(SystemExit, 'сессия занята'):
            await self.client(timeout=0).connect()
        self.assertEqual(self.connect.await_count, 1)
        await a.disconnect()

    async def test_cancelled_wait_does_not_release_owner_lock(self):
        a = self.client()
        await a.connect()
        task = asyncio.create_task(self.client().connect())
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        with self.assertRaises(SystemExit):
            await self.client(timeout=0).connect()
        await a.disconnect()
        b = self.client(timeout=0)
        await b.connect()
        await b.disconnect()


    async def test_handshake_timeout_cancels_transport_and_releases_session(self):
        async def stalled():
            await asyncio.Event().wait()
        self.connect.side_effect = stalled
        a = SessionClient(None, 123, 'hash', lock_path=str(pathlib.Path(self.tmp.name)/'same'),
                          connect_timeout=.01)
        with self.assertRaisesRegex(SystemExit, 'MTProto'):
            await a.connect()
        self.disconnect.assert_awaited()
        self.connect.side_effect = None
        b = self.client(timeout=0)
        await b.connect()
        await b.disconnect()
if __name__ == '__main__':
    unittest.main()
