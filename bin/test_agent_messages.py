import asyncio
import unittest
from unittest.mock import AsyncMock

from tgx_agent import callback
from tgx_agent_messages import Draft, send
from tgx_stars_transport import ApiError


class Messages(unittest.IsolatedAsyncioTestCase):
    async def test_owner_callback_requires_original_private_message(self):
        api = AsyncMock()
        source = {'chat':{'id':1,'type':'private'},'from':{'id':2},'message_id':3}
        q = {'id':'a','from':{'id':1,'is_bot':False},'message':source,'data':'agent:report'}
        self.assertEqual((await callback(api,q,1,2))['text'],'/report')
        for change in [{'from':{'id':4,'is_bot':False}}, {'message':{**source,'forward_origin':{}}},
                       {'message':{**source,'chat':{'id':1,'type':'group'}}}, {'data':'agent:/task unsafe'}]:
            self.assertIsNone(await callback(api,{**q,**change},1,2))

    async def test_draft_and_final(self):
        api=AsyncMock(); draft=Draft(api,1,False); sent=asyncio.Event()
        async def call(method,fields,**kw):
            if method=='sendRichMessageDraft':sent.set()
            return True
        api.call.side_effect=call
        async def generate():
            draft.add('**Заголовок**');await asyncio.wait_for(sent.wait(),2)
            return '**Заголовок** и ответ'
        reply=await draft.run(generate(),3);await send(api,1,reply)
        calls=api.call.call_args_list
        self.assertEqual(calls[-1].args[0],'sendRichMessage');self.assertEqual(calls[-1].args[1]['rich_message']['markdown'],reply)
        self.assertTrue(calls[-1].args[1]['reply_markup']['inline_keyboard'])
        drafts=[c.args[1] for c in calls if 'draft_id' in c.args[1]]
        self.assertEqual(drafts[0]['draft_id'],drafts[-1]['draft_id'])
        self.assertTrue(drafts[0]['text'])
        self.assertIn(('sendChatAction',{'chat_id':1,'action':'typing'}),[c.args for c in calls])

    async def test_checklist_edits_one_message_and_keeps_report_separate(self):
        api=AsyncMock()
        created=asyncio.Event()
        async def call(method,fields,**kw):
            if method=='sendMessage':
                created.set()
                return {'message_id':41}
            return True
        api.call.side_effect=call
        draft=Draft(api,1,False)
        async def generate():
            draft.add([{'tasks':[{'content':'A < B & C','status':'in_progress'}]}])
            await asyncio.wait_for(created.wait(),2)
            draft.add([{'tasks':[{'content':'A < B & C','status':'completed'}]}])
            return 'Отчёт'
        await send(api,1,await draft.run(generate(),2))
        posts=[c.args for c in api.call.call_args_list if c.args[0] in ('sendMessage','editMessageText','sendRichMessage')]
        self.assertEqual([m for m,_ in posts],['sendMessage','editMessageText','sendRichMessage'])
        self.assertIn('0/1',posts[0][1]['text'])
        pins=[(c.args[0],c.args[1]['message_id']) for c in api.call.call_args_list
              if c.args[0] in ('pinChatMessage','unpinChatMessage')]
        self.assertEqual(pins,[('pinChatMessage',41),('unpinChatMessage',41)])
        self.assertEqual(posts[1][1]['message_id'],41)
        self.assertIn('✅ <s>A &lt; B &amp; C</s>',posts[1][1]['text'])
        self.assertEqual(posts[2][1]['rich_message']['markdown'],'Отчёт')

    async def test_link_loss_is_not_a_completed_checklist(self):
        api=AsyncMock()
        api.call.return_value={'message_id':77}
        draft=Draft(api,1,False)
        async def generate():
            draft.add([{'tasks':[{'content':'Review','status':'in_progress'}]}])
            draft.add({'link':'interrupted'})
        await draft.run(generate(),1)
        text=[c.args[1]['text'] for c in api.call.call_args_list if c.args[0] in ('sendMessage','editMessageText')][-1]
        self.assertIn('Связь прервана',text)
        self.assertNotIn('Итог задач',text)

    async def test_native_plan_without_premium_falls_back_and_unpins(self):
        from tgx_agent_checklist import NativePlan
        api=AsyncMock()
        client=AsyncMock()
        client.get_me.return_value.id=1
        client.get_me.return_value.bot=False
        client.get_me.return_value.premium=False
        plan=NativePlan(AsyncMock(return_value=client),1,2,'test_bot')
        sent=asyncio.Event()
        async def call(method,fields,**kw):
            if method=='pinChatMessage':sent.set()
            return {'message_id':72}
        api.call.side_effect=call
        draft=Draft(api,1,False,native=plan)
        async def generate():
            draft.add([dict(tasks=[dict(content='Check',status='in_progress')])])
            await asyncio.wait_for(sent.wait(),2)
            raise ValueError('cancelled work')
        with self.assertRaises(ValueError):
            await draft.run(generate(),1)
        client.send_file.assert_not_awaited()
        self.assertIn(('unpinChatMessage',{'chat_id':1,'message_id':72}),[c.args for c in api.call.call_args_list])

    async def test_step_reports_survive_resets_and_finish_before_final(self):
        api=AsyncMock()
        draft=Draft(api,1,False)
        async def generate():
            draft.add('partial')
            draft.add({'report':'First step'})
            draft.add('')
            draft.add({'report':'Second step'})
            draft.add('')
            return 'Final'
        await send(api,1,await draft.run(generate(),1))
        messages=[c.args[1] for c in api.call.call_args_list if c.args[0]=='sendRichMessage']
        self.assertEqual([m['rich_message']['markdown'] for m in messages],['First step','Second step','Final'])
        self.assertNotIn('reply_markup',messages[0])
        self.assertIn('reply_markup',messages[-1])
        self.assertFalse(any(c.args[0] in ('deleteMessage','editMessageText') for c in api.call.call_args_list))

    async def test_only_current_draft_is_stoppable(self):
        api=AsyncMock();draft=Draft(api,1,True)
        async def call(method,fields,**kw):
            if method=='getUpdates':
                self.assertEqual(fields['offset'],42)
                return [{'message':{}},{'stopped_message_generation':{'draft_id':draft.id,'chat':{'type':'private','id':1}}}]
            return True
        api.call.side_effect=call
        answer,_=await draft.run(asyncio.sleep(4),42)
        self.assertIn('остановлен',answer)

    async def test_rejected_rich_report_keeps_formatting_without_local_paths(self):
        api=AsyncMock()
        api.call.side_effect=[ApiError('sendRichMessage',400,refused=True),{'message_id':16}]
        text=('## Release\n\n**Ready** [Site](https://example.org/)\n'
              '<img src="/private/x.png" alt="Demo">\n|Check|Status|\n|---|---|\n|ZIP|OK|\n`<test>`')
        await send(api,1,text)
        first,second=api.call.await_args_list
        self.assertNotIn('/private/',str(first.args[1]))
        fields=second.args[1]
        self.assertEqual(fields['parse_mode'],'HTML')
        for part in ('<b>Release</b>','<b>Ready</b>','<a href="https://example.org/">Site</a>',
                     'Demo','ZIP · OK','<code>&lt;test&gt;</code>'):
            self.assertIn(part,fields['text'])
        self.assertNotIn('/private/',fields['text'])
        self.assertTrue(fields['protect_content'])
        self.assertTrue(fields['reply_markup']['inline_keyboard'])

    async def test_only_staged_images_reach_multipart(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tgx_agent_output import RichFields,markdown
        with TemporaryDirectory() as tmp, TemporaryDirectory() as other:
            image=Path(tmp)/'demo.png'
            image.write_bytes(b'\x89PNG\r\n\x1a\npixels')
            link=Path(tmp)/'private.png'
            link.symlink_to(image)
            msg=f'<img src="{image}" alt="Demo">\n![link]({link})\n![remote](https://example.org/pic.png)'
            api=AsyncMock()
            api.exports=Path(tmp)
            await send(api,1,msg)
            fields=api.call.await_args.args[1]
            self.assertFalse(RichFields(msg,{'chat_id':2},Path(other)).uploads)
            wire,_=fields.multipart()
            self.assertEqual(wire.count(b'pixels'),1)
            self.assertIn(b'tg://photo?id=figure0',wire)
            self.assertIn(b'attach://figure0',wire)
            self.assertNotIn(tmp.encode(),wire)
            self.assertNotIn(b'example.org',wire)
            self.assertNotIn(tmp,markdown(msg))
            self.assertNotIn(tmp,markdown(f'Introduction\n<img src="{image}'))

    async def test_fallback_only_on_definite_refusal(self):
        api=AsyncMock();api.call.side_effect=[ApiError('sendRichMessage',400,refused=True),True]
        await send(api,1,'text');self.assertEqual(api.call.call_args.args[0],'sendMessage')
        api.call.reset_mock();api.call.side_effect=ApiError('sendRichMessage')
        with self.assertRaises(ApiError):await send(api,1,'text')
        self.assertEqual(api.call.await_count,1)
