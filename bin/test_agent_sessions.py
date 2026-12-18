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
                result = dict(project=project, session=key, busy=False, supervision=True)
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

    async def test_whole_reply_and_rich_selection_reach_selected_terminal(self):
        key='d'*16
        await self.terminal(key,'design')
        await self.request(pick=key)
        await self.request(text='проверь',reply_to_message={'message_id':12,'text':'Отчёт\nВторая строка'})
        await self.request(text='почему?',reply_to_message={'message_id':13,'rich_message':{'blocks':[
            {'type':'section_heading','text':'Сводка'},
            {'type':'list','items':[{'blocks':[{'type':'paragraph','text':['Один ',{'type':'bold','text':'пункт'}]}]}]},
            {'type':'thinking','text':'private'}]}},
            quote={'text':'','rich_texts':[['Один ',{'type':'bold','text':'пункт'}]],'position':8})
        first,second=[text for _,text in self.received]
        self.assertIn('Отчёт\n> Вторая строка',first)
        self.assertTrue(first.endswith('проверь'))
        self.assertIn('Сводка',second)
        self.assertIn('Цитата из сообщения:\n> Один пункт',second)
        self.assertNotIn('private',second)
        self.assertTrue(second.endswith('почему?'))

    async def test_missing_parent_and_checklist_item(self):
        key='e'*16
        await self.terminal(key,'design')
        await self.request(pick=key)
        await self.request(text='продолжи',quote={'text':'фрагмент'})
        await self.request(text='готово?',reply_to_checklist_task_id=2,
            reply_to_message={'message_id':7,'checklist':{'title':'План','tasks':[
                {'id':1,'text':'Разбор','completion_date':10},{'id':2,'text':'Сборка'}]}})
        first,second=[text for _,text in self.received]
        self.assertIn('фрагмент',first)
        self.assertTrue(first.endswith('продолжи'))
        self.assertIn('[x] Разбор',second)
        self.assertIn('Цитата из сообщения:\n> Сборка',second)

    async def test_live_step_is_delivered_before_terminal_answer(self):
        key='f'*16
        progress=[]
        async def handle(reader,writer):
            await reader.readline()
            for event in [{'delta':'draft'},{'report':'Saved step'},{'delta':''},{'answer':'Done'}]:
                writer.write(json.dumps(event).encode()+b'\n')
            writer.close()
        async with await asyncio.start_unix_server(handle,self.root/(key+'.sock')):
            (self.root/'shared.id').write_text(key)
            result,_=await route(None,None,None,dict(message_id=2,text='check'),self.root,progress.append)
        self.assertEqual(result,'Done')
        self.assertEqual(progress,['draft',{'report':'Saved step'},''])

    async def test_silent_socket_resumes_without_sending_twice(self):
        from unittest.mock import patch
        key='e'*16
        resume=asyncio.Event()
        updates=[]
        def receive(event):
            updates.append(event)
            if event=={'link':'waiting'}:resume.set()
        async def handle(reader,writer):
            self.received.append(await reader.readline())
            await resume.wait()
            writer.write(b'{"report":"step"}\n{"answer":"ok"}\n')
            writer.close()
        async with await asyncio.start_unix_server(handle,self.root/(key+'.sock')):
            (self.root/'shared.id').write_text(key)
            with patch('tgx_agent_sessions.QUIET_SECONDS',.02):
                answer,_=await asyncio.wait_for(route(None,None,None,dict(message_id=2,text='check'),self.root,receive),2)
        self.assertEqual(answer,'ok')
        self.assertEqual(len(self.received),1)
        self.assertEqual(updates,[{'link':'waiting'},{'link':'live'},{'report':'step'}])

    async def test_watch_toggle_preserves_selection_and_page(self):
        a,b='a'*16,'b'*16
        await self.terminal(a,'main')
        await self.terminal(b,'other')
        await self.request(pick=a)
        for verb in ('watch','unwatch'):
            _,rows=await sessions(self.root)
            data=next(btn['callback_data'] for row in rows for btn in row if f'{verb}:{b}:' in btn['callback_data'])
            q={'from':{'id':7,'is_bot':False},'id':'q','data':data,
               'message':{'chat':{'id':7,'type':'private'},'message_id':5,'from':{'id':10}}}
            self.assertIsNone(await callback(AsyncMock(),q,8,10))
            msg=await callback(AsyncMock(),q,7,10)
            self.assertEqual(msg['page'],0)
            await route(None,None,None,msg,self.root)
            self.assertEqual((self.root/('watch-'+b)).exists(),verb=='watch')
            self.assertEqual(current(self.root),a)
        self.assertFalse(self.received)

    async def test_only_owner_can_choose(self):
        q={'from':{'id':7,'is_bot':False},'id':'q','data':'agent:pick:'+'a'*16,
           'message':{'chat':{'id':7,'type':'private'},'message_id':5,'from':{'id':10}}}
        self.assertIsNone(await callback(AsyncMock(),q,8,10))
        self.assertEqual((await callback(AsyncMock(),q,7,10))['pick'],'a'*16)
        self.assertIsNone(await callback(AsyncMock(),{**q,'data':'agent:pick:../other'},7,10))
