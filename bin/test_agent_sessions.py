import asyncio
import json
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from tgx_agent import callback, route
from tgx_agent_sessions import current, sessions


class SessionPicker(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.received = []

    async def terminal(self, key, project):
        async def handle(reader, writer):
            request = json.loads(await reader.readline())
            self.assertEqual(request['session'], key)
            if request['ping']:
                result = dict(project=project, session=key, busy=False)
            else:
                self.received.append((project, request['text']))
                result = dict(answer=project)
            writer.write(json.dumps(result).encode()+b'\n')
            writer.close()
        server = await asyncio.start_unix_server(handle, self.root/(key+'.sock'))
        self.addCleanup(server.close)
        return server

    async def request(self, **fields):
        return await route(None,None,None,dict(message_id=5,**fields),self.root)

    async def test_closed_target_never_redirects_message(self):
        a,b='a'*16,'b'*16
        await self.terminal(a,'first')
        second=await self.terminal(b,'second')
        _,rows=await sessions(self.root)
        self.assertEqual(len([r for r in rows if 'pick:' in r[0]['callback_data']]),2)
        await self.request(pick=b)
        self.assertEqual((await self.request(text='hello'))[0],'second')
        second.close();await second.wait_closed()
        self.assertIn('потеряна',(await self.request(text='not for first'))[0])
        await self.request(pick=a);await self.request(pick=b)
        self.assertEqual(current(self.root),a)
        await self.request(text='/private')
        self.assertIsNone(current(self.root))
        self.assertEqual(self.received,[('second','hello')])

    async def test_only_owner_can_choose(self):
        q={'from':{'id':7,'is_bot':False},'id':'q','data':'agent:pick:'+'a'*16,
           'message':{'chat':{'id':7,'type':'private'},'message_id':5,'from':{'id':10}}}
        self.assertIsNone(await callback(AsyncMock(),q,8,10))
        self.assertEqual((await callback(AsyncMock(),q,7,10))['pick'],'a'*16)
        self.assertIsNone(await callback(AsyncMock(),{**q,'data':'agent:pick:../other'},7,10))
