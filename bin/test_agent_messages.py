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

    async def test_fallback_only_on_definite_refusal(self):
        api=AsyncMock();api.call.side_effect=[ApiError('sendRichMessage',400,refused=True),True]
        await send(api,1,'text');self.assertEqual(api.call.call_args.args[0],'sendMessage')
        api.call.reset_mock();api.call.side_effect=ApiError('sendRichMessage')
        with self.assertRaises(ApiError):await send(api,1,'text')
        self.assertEqual(api.call.await_count,1)
