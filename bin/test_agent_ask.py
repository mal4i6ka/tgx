import asyncio
import json
from pathlib import Path
import sqlite3
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

import tgx_agent as agent
from tgx_agent_ask import Questions, Form


HTML = '''<form><p>Как передать настройки?</p><fieldset><legend>Выберите способ</legend>
<label><input type="radio" name="choice" value="auto">Автоматически</label>
<label><input type="radio" name="choice" value="local" checked>Вручную</label></fieldset></form>'''


class LiveQuestions(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=TemporaryDirectory(dir='/tmp')
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.key='f'*16
        (self.root/'shared.id').write_text(self.key)
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        agent.setup(self.db,7)
        self.args=SimpleNamespace(owner=7,bot_id=10,once=False,live=None)
        self.args.questions=Questions(self.db,self,self.args,self.root)
        self.question=None
        self.final=None
        self.started=asyncio.Event()
        self.finish=asyncio.Event()
        self.posts=[]
        self.next_mid=12
        self.answers=[]
        self.requests=[]
        self.updates=[]
        self.seq=1
        self.user={'id':7,'is_bot':False}
        self.chat={'id':7,'type':'private'}
        server=await asyncio.start_unix_server(self.handle,self.root/(self.key+'.sock'))
        self.addCleanup(server.close)

    async def handle(self,reader,writer):
        try:
            request=json.loads(await reader.readline())
            if request.get('ask') is True:
                result={'question':self.question,'final':self.final}
            elif request.get('ask',{}).get('ack'):
                result={'accepted':True}
            elif request.get('ask'):
                result={'accepted':bool(self.question and self.question['id']==request['ask']['id'])}
                if result['accepted']:
                    self.answers.append(request['ask'])
                    self.question=None
                    self.finish.set()
            else:
                self.requests.append(request['text'])
                self.question={'id':'a'*16,'html':HTML}
                self.started.set()
                await self.finish.wait()
                result={'answer':'Завершено'}
            writer.write(json.dumps(result).encode()+b'\n')
        finally:
            writer.close()

    async def call(self,method,fields,**kwargs):
        if method=='getUpdates':
            result,self.updates=self.updates,[]
            return result
        if method in ('sendMessage','editMessageText','sendRichMessage'):
            self.posts.append(fields)
        if method=='sendMessage':
            self.next_mid+=1
            return {'message_id':self.next_mid-1}
        return {'message_id':fields.get('message_id',12)}

    async def update(self, text=None, data=None, sender=7, mid=12, reply=None):
        self.seq+=1
        if data:
            value={'callback_query':{'id':str(self.seq),'data':data,'from':dict(self.user,id=sender),
                   'message':{'chat':self.chat,'from':{'id':10},'message_id':mid}}}
        else:
            value={'message':{'chat':self.chat,'from':dict(self.user,id=sender),'message_id':self.seq+20,'text':text}}
            if reply:value['message']['reply_to_message']={'message_id':reply}
        self.updates.append(dict(update_id=self.seq,**value))
        await agent.poll(self.db,self,self.args,self.root)

    def button(self, text):
        return next(b['callback_data'] for row in self.posts[-1]['reply_markup']['inline_keyboard'] for b in row if text in b['text'])

    async def test_inflight_form_keeps_polling_and_only_owner_can_answer_once(self):
        await self.update('настрой вход')
        await asyncio.wait_for(self.started.wait(),2)
        await self.args.questions.refresh()
        self.assertIn('Как передать',self.posts[-1]['text'])
        submit=self.button('Отправить')
        await self.update(data=submit,sender=8)
        await self.update(data=submit,mid=11)
        await self.update(data=self.button('Автоматически'))
        self.assertFalse(self.answers)
        updated=self.button('Отправить')
        await self.update(data=submit)
        self.assertFalse(self.answers)
        await self.update(data=updated)
        await asyncio.wait_for(self.args.live,2)
        await self.update(data=submit)
        self.assertEqual(self.answers,[dict(id='a'*16,data={'choice':'auto'})])
        self.assertEqual(self.requests,['настрой вход'])
        self.assertIn('Завершено',str(self.posts))

    async def test_terminal_prompt_telegram_answer_gets_one_final_even_if_ack_lost(self):
        self.question={'id':'d'*16,'html':HTML}
        await self.args.questions.refresh()
        await self.update(data=self.button('Автоматически'))
        await self.update(data=self.button('Отправить'))
        self.final={'ticket':self.answers[0]['id'],'answer':'Настройки применены'}
        await self.args.questions.refresh()
        await self.args.questions.refresh()
        self.final={'ticket':'e'*16,'answer':'Чужой диалог'}
        await self.args.questions.refresh()
        self.assertEqual([p['rich_message']['markdown'] for p in self.posts if 'rich_message' in p],
                         ['Настройки применены'])
        self.assertFalse(self.requests)

    async def test_tui_wins_and_stale_text_is_not_a_new_prompt(self):
        self.question={'id':'a'*16,'html':HTML}
        await self.args.questions.refresh()
        old=self.button('Отправить')
        self.question=None
        await self.args.questions.refresh()
        self.assertFalse(self.posts[-1]['reply_markup']['inline_keyboard'])
        await self.update('запоздал',reply=12)
        await self.update(data=old)
        self.assertFalse(self.requests or self.answers)
        self.assertIsNone(self.args.live)

    async def test_free_text_confirm_and_cancel(self):
        self.question={'id':'c'*16,'html':HTML}
        await self.args.questions.refresh()
        await self.update('без доступа',reply=12)
        self.assertFalse(self.answers)
        await self.update(data=self.button('Отправить'))
        self.assertEqual(self.answers[0]['data'],{'choice':'без доступа'})
        self.question={'id':'b'*16,'html':HTML}
        await self.args.questions.refresh()
        await self.update(data=self.button('Отменить'),mid=13)
        self.assertEqual(self.answers[-1],dict(cancel=True,id='b'*16))

    async def test_wrong_session_and_private_fields(self):
        self.question={'id':'d'*16,'html':HTML}
        await self.args.questions.refresh()
        old=self.button('Отправить')
        (self.root/'shared.id').write_text('private')
        await self.update(data=old)
        self.assertFalse(self.answers)
        await self.args.questions.refresh()
        self.assertIsNone(self.args.questions.active)
        with self.assertRaises(ValueError):Form('<form><input name="token" type="password"></form>')

    async def second(self):
        key='b'*16
        self.other={'id':'a'*16,'html':HTML}
        self.other_answers=[]
        self.other_final=None
        async def handle(reader,writer):
            try:
                request=json.loads(await reader.readline())
                ask=request.get('ask')
                if ask is True:
                    result=dict(session=key,project='Studio',question=self.other,final=self.other_final)
                elif not ask:
                    result=dict(session=key,project='Studio',busy=True,supervision=True)
                elif ask.get('ack'):
                    result=dict(accepted=True)
                else:
                    self.other_answers.append(ask)
                    self.other=None
                    result=dict(accepted=True)
                writer.write(json.dumps(result).encode()+b'\n')
            finally: writer.close()
        server=await asyncio.start_unix_server(handle,self.root/(key+'.sock'))
        self.addCleanup(server.close)
        return key

    async def test_two_same_tickets_reply_and_final_are_session_scoped(self):
        key=await self.second()
        self.question={'id':'a'*16,'html':HTML}
        questions=self.args.questions
        await questions.refresh()
        self.assertEqual(len(self.posts),1)
        await agent.supervise(self.root,key,True)
        await questions.refresh()
        self.assertIn('Studio',self.posts[-1]['text'])
        self.assertIn('Вопросы omp: 2',questions.status())
        self.assertEqual(agent.current(self.root),self.key)
        await self.update('вариант для студии',reply=13)
        submit=self.button('Отправить')
        await self.update(data=submit,mid=12)
        self.assertFalse(self.answers or self.other_answers)
        await self.update(data=submit,mid=13)
        self.assertEqual(self.other_answers,[{'id':'a'*16,'data':{'choice':'вариант для студии'}}])
        self.assertFalse(self.answers)
        self.assertEqual(questions.active.mid,12)
        self.other_final={'ticket':'a'*16,'answer':'Студия готова'}
        await questions.refresh()
        await questions.refresh()
        finals=[p['rich_message']['markdown'] for p in self.posts if 'rich_message' in p]
        self.assertEqual(len(finals),1)
        self.assertIn('Studio',finals[0])
        self.assertIn('Студия готова',finals[0])
        await self.update('другой ответ',reply=12)
        await self.update(data=self.button('Отправить'))
        self.assertEqual(self.answers[0]['data']['choice'],'другой ответ')

    async def test_supervision_never_steals_chat_or_accepts_revoked_buttons(self):
        key=await self.second()
        await agent.supervise(self.root,key,True)
        questions=self.args.questions
        await questions.refresh()
        submit=self.button('Отправить')
        self.assertFalse(await questions.handle({'message':{'message_id':44,'text':'обычное сообщение'}}))
        self.assertIsNone(questions.active)
        await agent.supervise(self.root,key,False)
        await self.update(data=submit)
        await questions.refresh()
        await self.update('ответ',reply=12)
        self.assertFalse(self.other_answers or self.requests)
        self.assertEqual(agent.current(self.root),self.key)

    async def test_remind_once_across_restart_and_pause_private(self):
        key=await self.second()
        await agent.supervise(self.root,key,True)
        await self.args.questions.refresh()
        with self.db:
            self.db.execute('UPDATE ask_messages SET opened=?',(int(time.time())-310,))
        for _ in range(2):
            self.args.questions=Questions(self.db,self,self.args,self.root)
            await self.args.questions.refresh()
        self.assertEqual([p['reply_parameters'] for p in self.posts if 'reply_parameters' in p],[{'message_id':12}])
        self.assertIn('5 мин',self.args.questions.status())
        (self.root/'shared.id').write_text('private')
        await self.args.questions.refresh()
        self.assertFalse(self.args.questions.open)
        self.assertFalse(self.posts[-1]['reply_markup']['inline_keyboard'])

    def test_multiple_values(self):
        f=Form('<form><label><input type="checkbox" name="a" value="1" checked>A</label>'
               '<label><input type="checkbox" name="a" value="2">B</label><label>Цена<input type="number" name="n" value="123"></label>'
               '<label>Канал<select name="s"><option>ТГ</option><option selected value="web">Сайт</option></select></label></form>')
        self.assertEqual(f.submit(),{'a':['1'],'n':123,'s':'web'})
