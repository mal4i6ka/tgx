from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
import sqlite3
import tempfile
import tgx_agent as a


class Bridge(IsolatedAsyncioTestCase):
    async def test_menu_edits_only_its_own_message(self):
        from unittest.mock import AsyncMock
        api=AsyncMock()
        api.call.return_value={'message_id':55}
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        a.setup(db,33)
        await a.panel(db,api,33,'menu',a.menu(False))
        stale=api.call.call_args.args[1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        a.setup(db,33)
        await a.panel(db,api,33,'tasks',None)
        method,fields=api.call.call_args.args
        self.assertEqual((method,fields['message_id']),('editMessageText',55))
        q={'id':'a','data':stale,'from':{'id':33,'is_bot':False},
           'message':{'message_id':55,'chat':{'id':33,'type':'private'},'from':{'id':77}}}
        self.assertIsNone(await a.callback(api,q,33,77,db))
        await a.panel(db,api,33,'running',[])
        self.assertEqual(api.call.call_args.args[1]['reply_markup']['inline_keyboard'],[])
        self.assertEqual(sum(c.args[0]=='sendRichMessage' for c in api.call.call_args_list),1)
    async def test_menu_from_answer_moves_only_panel(self):
        from unittest.mock import AsyncMock
        api=AsyncMock()
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        a.setup(db,33)
        api.call.return_value={'message_id':55}
        await a.panel(db,api,33,'menu',a.menu(False))
        api.call.return_value={'message_id':101}
        q={'id':'q','from':{'id':33,'is_bot':False},'data':'agent:start',
           'message':{'message_id':99,'chat':{'type':'private','id':33},'from':{'id':77}}}
        msg=await a.callback(api,q,33,77,db)
        with tempfile.TemporaryDirectory() as tmp:
            await a.respond(db,api,SimpleNamespace(owner=33),msg,Path(tmp),1)
        self.assertEqual(db.execute('select mid from panel').fetchone()[0],101)
        api.call.assert_called_with('deleteMessage',{'chat_id':33,'message_id':55})

    def test_private(self):
        msg={'chat':{'id':33,'type':'private'},'from':{'id':33,'is_bot':False}}
        self.assertTrue(a.authorized(msg,33))
        self.assertFalse(a.authorized(msg,34))
        for field in ({'forward_origin':{}},{'chat':{'id':33,'type':'group'}},{'via_bot':{'id':1}}):
            self.assertFalse(a.authorized({**msg,**field},33))

    async def test_selected_caption_in_private_turn_and_approved_reply(self):
        with tempfile.TemporaryDirectory() as tmp,patch('tgx_agent_turn.turn',return_value='ok') as turn:
            root=Path(tmp);db=sqlite3.connect(':memory:');self.addCleanup(db.close);a.setup(db,33)
            args=SimpleNamespace(omp='omp',cwd=root)
            msg={'message_id':9,'text':'уточни','quote':{'text':'второй','position':4},
                 'reply_to_message':{'message_id':7,'caption':'🖼️ второй вариант'}}
            await a.route(db,None,args,msg,root)
            prompt=turn.await_args.args[4]
            self.assertIn('🖼️ второй вариант',prompt)
            self.assertIn('Цитата из сообщения:\n> второй',prompt)
            self.assertTrue(prompt.endswith('уточни'))
            preview,keys=await a.route(db,None,args,{**msg,'text':'/task уточни'},root)
            self.assertIn('второй вариант',preview)
            self.assertEqual(turn.await_count,1)
            await a.route(db,None,args,{'message_id':10,'approval':keys[0][0]['callback_data'][6:]},root)
            self.assertEqual(turn.await_args.args[4],prompt)

    async def test_approval_once(self):
        with tempfile.TemporaryDirectory() as tmp,patch('tgx_agent_turn.turn',return_value='ok') as turn:
            root=Path(tmp);db=sqlite3.connect(root/'db');self.addCleanup(db.close);a.setup(db,33)
            async def send(i,text):
                fields={'text':text} if isinstance(text,str) else {'approval':text['callback_data'][6:]}
                return await a.route(db,None,SimpleNamespace(omp='omp',cwd=root),{'message_id':i,**fields},root)
            _,keys=await send(1,'/task demo');turn.assert_not_called()
            await send(2,keys[0][0]);await send(3,keys[0][0]);turn.assert_awaited_once()
            _,keys=await send(4,'/task another');await send(5,'/new');await send(6,keys[0][0]);turn.assert_awaited_once()
            with self.assertRaises(ValueError):a.setup(db,34)
