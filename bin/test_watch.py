import contextlib
import io
import json
import pathlib
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telethon import errors, types
import tgx_watch


class History:
    flood_sleep_threshold = 60

    def __init__(self):
        self.items = []
        self.account = 9
        self.disconnect = AsyncMock()

    async def get_me(self):
        return NS(id=self.account)

    async def get_messages(self, peer, limit):
        return self.items[-limit:]

    async def iter_messages(self, peer, *, min_id, reverse, limit):
        assert reverse
        for m in [x for x in self.items if x.id > min_id][:limit]:
            yield m


class WatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = History()
        self.args = NS(peers=['one'], interval=1, once=True, text=False)

    async def scan(self, partial=False):
        async def resolve(client, name):
            if name == 'bad':
                raise ValueError('missing peer')
            if name == 'flood':
                raise errors.FloodWaitError(None, capture=20)
            return types.InputPeerUser(42, 100)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            call = tgx_watch.watch(self.args, pathlib.Path(self.tmp.name), AsyncMock(return_value=self.client), resolve, ValueError)
            if partial:
                with self.assertRaises(SystemExit) as ex:
                    await call
                self.assertEqual(ex.exception.code, 1)
            else:
                await call
        return [json.loads(s) for s in buf.getvalue().splitlines()]

    async def test_resume_backlog_filter_and_privacy(self):
        self.client.items = [NS(id=1)]
        self.assertEqual(len(await self.scan()), 1)
        self.client.items.extend(NS(id=i, out=i==2, raw_text='private') for i in range(2, 105))
        msgs = [e for e in await self.scan() if e['event']=='message']
        self.assertEqual([e['message_id'] for e in msgs], list(range(3,102)))
        self.assertNotIn('text',msgs[0]); self.args.text=True
        self.assertEqual([e['text'] for e in await self.scan() if e['event']=='message'], ['private']*3)
        self.assertEqual(len(await self.scan()),1)
        self.client.account=10
        self.assertEqual(len(await self.scan()),1)

    async def test_error_in_one_peer_does_not_skip_next(self):
        await self.scan(); self.args.peers=['bad','one'];self.client.items=[NS(id=8,out=False,raw_text='')]
        result=await self.scan(partial=True)
        self.assertEqual([e['event'] for e in result],['error','message','scan'])
        self.assertEqual(result[-1]['checked'],1)

    async def test_flood_wait_postpones_account(self):
        self.args.peers=['flood','one'];result=await self.scan(partial=True)
        self.assertEqual(result[0]['retry_seconds'],21);self.assertEqual(result[-1]['checked'],0)
        self.client.disconnect.assert_awaited_once()
