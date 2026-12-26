"""Real order ledger, durable SQLite and synthetic Bot API. No Telegram calls."""
import argparse
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import tgx_bots
import tgx_concierge_worker as worker
import tgx_stars_ledger as ledger
import tgx_stars_transport as t


A, B, U, N = 600001, 600002, 600003, 12
NAME, CONTACT, ORDER, CHARGE = 'fixture_bot', '@fixture_help', 'job-17', 'opaque-test-charge'
BUYER = {'id':U, 'is_bot':False}
BOT = {'id':B, 'is_bot':True, 'username':NAME}
CHAT = {'id':U, 'type':'private'}


class Server:
    def __init__(self):
        self.calls = []
        self.updates = []
        self.replies = {}

    async def call(self, method, fields, timeout=None):
        self.calls.append((method, fields, timeout))
        if self.replies.get(method):
            result = self.replies[method].pop(0)
            if isinstance(result, Exception): raise result
            return result
        if method == 'getMe': return BOT
        if method == 'getWebhookInfo': return {'url':''}
        if method == 'getUpdates': return [u for u in self.updates if u['update_id'] >= fields['offset']]
        if method in ('sendMessage','sendPhoto'): return {'message_id':91,'chat':CHAT}
        if method == 'sendInvoice':
            return {'chat':CHAT,'from':BOT,'message_id':78,'invoice':{'currency':'XTR','total_amount':N}}
        if method in ('answerPreCheckoutQuery', 'refundStarPayment'): return True
        raise AssertionError(method)

    def sent(self, method): return [fields for m, fields, _ in self.calls if m == method]


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(); self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.db = worker.database(self.root/'jobs.sqlite'); self.addCleanup(self.db.close)
        worker.check_owner(self.db,A,verified=True)
        ledger.ensure(self.db); t.ensure(self.db)
        order = ledger.create(self.db,A,B,U,ORDER,N,'Fixture design','confirmed fixture-17')
        self.fields = {'invoice_payload':order['payload'],'currency':'XTR','total_amount':N}
        self.cfg = {'account':A, 'payment_support':CONTACT}
        self.api = Server()
        self.events = self.enter_patch(patch.object(worker,'event'))

    def enter_patch(self, patcher):
        value = patcher.start(); self.addCleanup(patcher.stop); return value

    async def test_voice_only_for_direct_private_messages_and_never_twice(self):
        voice = {'file_id': 'fixture-note', 'duration': 6}
        hook = AsyncMock(return_value=None)
        note = self.msg(3, voice=voice)
        self.api.updates = [self.msg(1, voice=voice, forward_origin={'type':'user'}),
                            self.msg(2, voice=voice, chat={'id':-42,'type':'group'}),
                            note, self.query(4)]
        await t.poll(self.db,self.api,A,B,NAME,CONTACT,True,store_voice=hook)
        await t.process(self.db,self.api,A,B,NAME,CONTACT,note,store_voice=hook)
        hook.assert_awaited_once_with(U, voice)
        self.assertTrue(self.api.sent('answerPreCheckoutQuery')[0]['ok'])
        self.assertFalse(self.api.sent('sendMessage'))

    async def test_private_photo_only_once(self):
        photos = [{'file_id':'private'}]
        accept = AsyncMock(return_value=None)
        note = self.msg(3, photo=photos)
        self.api.updates = [self.msg(1,photo=photos,forward_origin={'type':'user'}),
                            self.msg(2,photo=photos,chat={'id':-42,'type':'group'}),note,
                            self.msg(4,photo=photos,chat={'id':-1,'type':'channel'})]
        await t.poll(self.db,self.api,A,B,NAME,CONTACT,True,store_photo=accept)
        await t.process(self.db,self.api,A,B,NAME,CONTACT,note,store_photo=accept)
        accept.assert_awaited_once_with(U,photos)
        self.assertFalse(self.api.sent('sendPhoto'))

    def test_preview_preserves_jpeg_caption_and_buttons(self):
        from email.parser import BytesParser
        from email.policy import default
        photo = b'\xff\xd8\xff\r\n\x00\x01\xff\xd9'
        buttons = {'inline_keyboard':[[{'text':'Открыть','web_app':{'url':'https://example.org/'}}]]}
        body,ctype = t._media_form(dict(chat_id=U,photo=photo,caption='Тест',reply_markup=buttons,protect_content=True),'photo')
        msg = BytesParser(policy=default).parsebytes(f'Content-Type: {ctype}\r\n\r\n'.encode()+body)
        parts = {p.get_param('name',header='content-disposition'):p.get_payload(decode=True) for p in msg.iter_parts()}
        self.assertEqual(parts['photo'],photo)
        self.assertEqual(parts['caption'].decode(),'Тест')
        self.assertIs(json.loads(parts['protect_content']),True)
        self.assertEqual(json.loads(parts['reply_markup']),buttons)
        self.assertEqual(parts['chat_id'],str(U).encode())

    def test_document_sent_as_binary_zip(self):
        from email.parser import BytesParser
        from email.policy import default
        data=b'PK\x03\x04\x00\xff\r\n'
        body,ctype=t._media_form(dict(chat_id=U,document=data,caption='PNG'),'document')
        msg=BytesParser(policy=default).parsebytes(f'Content-Type: {ctype}\r\n\r\n'.encode()+body)
        part, = [p for p in msg.iter_parts() if p.get_param('name',header='content-disposition')=='document']
        self.assertEqual(part.get_filename(),'Studio.zip')
        self.assertEqual(part.get_payload(decode=True),data)

    async def test_checkout_click_from_original_private_message_only(self):
        from unittest.mock import Mock
        checkout=Mock()
        checkout.click.return_value='OK'
        for uid,change in enumerate(({'chat':{'id':-1,'type':'group'}},{'from':BUYER},
                                     {'forward_origin':{'type':'user'}},{'chat':{'id':A,'type':'private'}},{}),1):
            message={'message_id':11,'from':BOT,'chat':CHAT,**change}
            update={'update_id':uid,'callback_query':{'id':str(uid),'from':BUYER,'message':message,'data':'pay'}}
            self.api.replies['answerCallbackQuery']=[True]
            for _ in range(2):
                await t.process(self.db,self.api,A,B,NAME,CONTACT,update,checkout=checkout)
        checkout.click.assert_called_once_with(U,11,'pay')
        self.assertEqual(len(self.api.sent('answerCallbackQuery')),5)

    def query(self, uid=41, **fields):
        return {'update_id':uid, 'pre_checkout_query':{'id':'q-fixture','from':BUYER,**self.fields,**fields}}

    def msg(self, uid, **fields):
        return {'update_id':uid, 'message':{'message_id':uid+20,'from':BUYER,'chat':CHAT,**fields}}

    def service(self, refund=False, **fields):
        return {'refunded_payment' if refund else 'successful_payment':{**self.fields,'telegram_payment_charge_id':CHARGE,**fields}}

    async def step(self, u):
        await t.process(self.db,self.api,A,B,NAME,CONTACT,u)

    async def poll(self): return await t.poll(self.db,self.api,A,B,NAME,CONTACT,True)

    def state(self): return ledger.get(self.db,A,B,ORDER)['state']

    async def paid(self):
        await self.step(self.query()); await self.step(self.msg(42,**self.service()))
        self.assertEqual(self.state(),'paid')

    async def invoke(self, *args):
        parser = argparse.ArgumentParser(); t.register(parser.add_subparsers(dest='operation'))
        params = parser.parse_args([*args, '--as',NAME]); real_lock = t.listener_lock
        local_lock = lambda bot: real_lock(bot,self.root/'locks')
        with patch.object(t,'credentials',return_value=(self.api,B,NAME)), patch.object(t,'listener_lock',local_lock):
            return await t.command(params,self.root,self.cfg,None)

    async def test_invoice_evidence_bound_to_order_and_durable_on_retry(self):
        first = await self.invoke('stars-invoice',ORDER)
        again = await self.invoke('stars-invoice',ORDER)
        self.assertEqual(first,{'status':'invoice_sent','order_id':ORDER,'bot_id':B,'peer':U,'message_id':78,
                                'currency':'XTR','stars':N,'reused':False})
        self.assertEqual(again,{**first,'reused':True})
        one, = self.api.sent('sendInvoice')
        self.assertEqual((one['chat_id'],one['currency'],one['prices'][0]['amount'],one['payload']),
                         (U,'XTR',N,self.fields['invoice_payload']))
        self.assertTrue(one['protect_content'] and one['start_parameter'])

    async def test_native_link_binds_one_payer_and_cannot_be_reissued_as_chat(self):
        url = 'https://t.me/$Test_9-1'
        self.api.replies['createInvoiceLink'] = [url]
        args = self.db, self.api, A, B, ORDER
        await t.invoice(*args, link=True)
        t.ensure(self.db)
        self.assertTrue((await t.invoice(*args, link=True))['reused'])
        with self.assertRaises(ValueError):
            await t.invoice(*args)
        self.assertEqual(self.api.sent('sendInvoice'), [])
        fields, = self.api.sent('createInvoiceLink')
        self.assertNotIn('chat_id', fields)
        self.assertEqual((fields['payload'],fields['currency'],fields['prices'][0]['amount']),
                         (self.fields['invoice_payload'],'XTR',N))
        self.assertEqual(t.invoice_receipt(self.db,A,B,ORDER)[1], url)
        await self.step(self.query(40, **{'from': {'id': U+1, 'is_bot': False}, 'id':'other'}))
        self.assertFalse(self.api.sent('answerPreCheckoutQuery')[-1]['ok'])
        await self.paid()
        with self.assertRaises(ValueError):
            await t.invoice(*args, link=True)
        await self.step(self.msg(43, **self.service(refund=True)))
        self.assertEqual(self.state(), 'refunded')

    async def test_ambiguous_link_never_becomes_a_second_invoice(self):
        self.api.replies['createInvoiceLink'] = ['https://t.me.example.org/$bad']
        args = self.db, self.api, A, B, ORDER
        with self.assertRaisesRegex(RuntimeError, 'mismatch'):
            await t.invoice(*args, link=True)
        for link in [True, False]:
            with self.assertRaisesRegex(RuntimeError, 'unknown'):
                await t.invoice(*args, link=link)
        self.assertEqual(len(self.api.sent('createInvoiceLink')),1)
        self.assertFalse(self.api.sent('sendInvoice'))

    async def test_lost_invoice_receipt_blocks_another_send(self):
        self.api.replies['sendInvoice'] = [t.ApiError('sendInvoice')]
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, 'unknown'):
                await self.invoke('stars-invoice',ORDER)
        self.assertEqual(len(self.api.sent('sendInvoice')),1)

    async def test_wrong_invoice_peer_never_counts_as_a_receipt(self):
        self.api.replies['sendInvoice'] = [{'chat':{'type':'private','id':U+1},'from':BOT,'message_id':81,
                                            'invoice':{'currency':'XTR','total_amount':N}}]
        with self.assertRaisesRegex(RuntimeError,'receipt mismatch'): await self.invoke('stars-invoice',ORDER)
        with self.assertRaisesRegex(RuntimeError,'unknown'): await self.invoke('stars-invoice',ORDER)
        self.assertEqual(len(self.api.sent('sendInvoice')),1)

    async def test_receipt_refusal_allows_new_explicit_attempt(self):
        self.api.replies['sendInvoice'] = [t.ApiError('sendInvoice',403,refused=True)]
        with self.assertRaises(t.ApiError): await self.invoke('stars-invoice',ORDER)
        self.assertEqual((await self.invoke('stars-invoice',ORDER))['message_id'],78)

    async def test_wrong_authentication_webhook_and_missing_support_never_poll(self):
        self.api.replies['getMe'] = [{**BOT,'id':B+1}]
        with self.assertRaisesRegex(ValueError,'Authenticated'): await self.invoke('stars-listen','--once')
        self.api.replies['getWebhookInfo'] = [{'url':'https://example.invalid/private'}]
        with self.assertRaisesRegex(RuntimeError,'webhook'): await self.invoke('stars-listen','--once')
        self.cfg.pop('payment_support')
        with self.assertRaisesRegex(ValueError,'payment-support'): await self.invoke('stars-listen','--once')
        self.assertFalse(self.api.sent('getUpdates'))

    async def test_exclusive_consumer_no_webhook_mutation(self):
        with t.listener_lock(B,self.root/'locks'):
            with self.assertRaisesRegex(RuntimeError,'Another listener'): await self.invoke('stars-listen','--once')
        self.assertFalse(self.api.sent('getUpdates'))
        self.assertEqual((await self.invoke('stars-listen','--once'))['updates'],0)
        self.events.assert_any_call('stars_ready',bot_id=B,bot=NAME)
        self.assertFalse(self.api.sent('deleteWebhook'))

    async def test_private_success_only_and_no_duplicate_paid_alert(self):
        await self.step(self.query())
        answer, = self.api.sent('answerPreCheckoutQuery')
        self.assertTrue(answer['ok'])
        self.assertLess(next(d for m,_,d in self.api.calls if m=='answerPreCheckoutQuery'),10)
        for i, changed in enumerate([{'from':BOT},{'chat':{'id':U,'type':'group'}},{'from':{**BUYER,'id':U+1}},
                                     {'forward_origin':{'type':'user'}},{'via_bot':BOT},{'business_connection_id':'business'}],50):
            await self.step(self.msg(i,**changed,**self.service())); self.assertEqual(self.state(),'reserved')
        await self.step(self.msg(60,**self.service(total_amount=N+1))); self.assertEqual(self.state(),'reserved')
        self.events.assert_any_call('stars_review',bot_id=B,update_id=60,kind='successful_payment',status='unmatched')
        await self.step(self.msg(61,**self.service(telegram_payment_charge_id='valid-charge')))
        await self.step(self.msg(62,**self.service(telegram_payment_charge_id='valid-charge')))
        self.assertEqual(self.state(),'paid')
        self.assertEqual([c.args for c in self.events.call_args_list if c.args[0]=='stars_paid'],[('stars_paid',)])

    async def test_checkout_mismatch_and_forwards_denied(self):
        for i, fields in enumerate([{'from':BOT},{'forward_origin':{}},{'from':{**BUYER,'id':U+1}},
                                    {'currency':'USD'},{'total_amount':N+1},{'chat':{'id':U,'type':'group'}}],50):
            await self.step(self.query(i,**fields))
            self.assertFalse(self.api.sent('answerPreCheckoutQuery')[-1]['ok']); self.assertEqual(self.state(),'open')

    async def test_transient_and_expired_query_preserve_reservation_and_cursor(self):
        self.api.updates = [self.query(),self.msg(42,text='private corpus')]
        self.api.replies['answerPreCheckoutQuery'] = [t.ApiError('answerPreCheckoutQuery'),
                                                      t.ApiError('answerPreCheckoutQuery',400,expired=True)]
        with self.assertRaises(t.ApiError): await self.poll()
        self.assertEqual(self.state(),'reserved')
        self.assertEqual(await self.poll(),2); self.assertEqual(await self.poll(),0)
        self.assertEqual([p['offset'] for p in self.api.sent('getUpdates')],[0,0,43])
        journal = await self.invoke('stars-events')
        self.assertEqual({r['status'] for r in journal},{'expired_or_already_answered','unhandled'})
        self.assertNotIn('private corpus',json.dumps(journal))
        await self.step(self.query(45,id='different')); self.assertFalse(self.api.sent('answerPreCheckoutQuery')[-1]['ok'])

    async def test_command_replies_are_private_and_do_not_duplicate_on_replay(self):
        self.api.updates = [self.msg(10,text='/start order'), self.msg(11,text='/paysupport@fixture_bot'),
                            self.msg(12,text='/paysupport',forward_origin={'type':'user'}),
                            self.msg(13,text='/paysupport@someone_else')]
        await self.poll(); await self.step(self.api.updates[0]); await self.poll()
        self.assertEqual([(p['chat_id'], CONTACT in p['text']) for p in self.api.sent('sendMessage')],[(U,True),(U,True)])

    async def test_full_refund_is_confirmed_once_and_never_echoes_charge(self):
        await self.paid()
        with patch.object(t,'confirm',return_value=True) as confirm:
            result = await self.invoke('stars-refund',ORDER)
            again = await self.invoke('stars-refund',ORDER)
        confirm.assert_called_once_with(ORDER,U,N)
        self.assertEqual((result['status'],again['status'],again['reused']),('refunded','refunded',True))
        self.assertNotIn(CHARGE,json.dumps(result))
        self.assertEqual(self.api.sent('refundStarPayment'),[{'user_id':U,'telegram_payment_charge_id':CHARGE}])
        await self.step(self.msg(99,**{'from':BOT},**self.service(refund=True)))
        self.assertEqual(sum(c.args==('stars_refunded',) for c in self.events.call_args_list),1)

    async def test_ambiguous_refund_never_resends_and_recovers_from_native_event(self):
        await self.paid()
        self.api.replies['refundStarPayment'] = [t.ApiError('refundStarPayment')]
        with patch.object(t,'confirm',return_value=True):
            with self.assertRaisesRegex(RuntimeError,'not confirmed'): await self.invoke('stars-refund',ORDER)
            self.assertEqual((await self.invoke('stars-refund',ORDER))['status'],'refund_pending')
        self.assertEqual(len(self.api.sent('refundStarPayment')),1)
        await self.step(self.msg(90,**{'from':BOT},**self.service(refund=True)))
        self.assertEqual(self.state(),'refunded')

    async def test_unauthentic_or_mismatched_refunds_do_not_reverse_a_sale(self):
        await self.paid()
        for uid, msg in enumerate([self.msg(90,forward_date=111,**self.service(refund=True)),
                self.msg(90,**{'from':{**BOT,'id':B+1}},**self.service(refund=True)),
                self.msg(90,chat={'type':'private','id':U+1},**self.service(refund=True)),
                self.msg(90,**self.service(refund=True,total_amount=N+1)),
                self.msg(90,text='refunded_payment'),self.msg(90,**self.service(refund=True,telegram_payment_charge_id='not-this-charge'))],90):
            await self.step({**msg,'update_id':uid}); self.assertEqual(self.state(),'paid')
        self.assertFalse(self.api.sent('refundStarPayment'))

    async def test_independent_bot_refund_event_reverses_a_sale_without_api_action(self):
        await self.paid()
        for uid in (99,100):
            await self.step(self.msg(uid,**{'from':BOT},**self.service(refund=True)))
        self.assertEqual(self.state(),'refunded')
        self.assertEqual(sum(c.args==('stars_refunded',) for c in self.events.call_args_list),1)
        self.assertFalse(self.api.sent('refundStarPayment'))

    async def test_typed_confirmation_binds_order_customer_and_whole_amount(self):
        class Terminal(io.StringIO):
            def isatty(self): return True
        await self.paid()
        for text, outcome in [(f'REFUND {ORDER} {U} {N+1} XTR','cancelled'),('yes','cancelled'),
                              (f'REFUND {ORDER} {U} {N} XTR','refunded')]:
            with patch.object(t.sys,'stdin',Terminal(text+'\n')), patch.object(t.sys,'stderr',Terminal()) as prompt:
                self.assertEqual((await self.invoke('stars-refund',ORDER))['status'],outcome)
                self.assertNotIn(CHARGE,prompt.getvalue())
        self.assertEqual(len(self.api.sent('refundStarPayment')),1)

    async def test_ineligible_and_unconfirmed_orders_never_issue_refunds(self):
        with self.assertRaisesRegex(ValueError,'settled'): await self.invoke('stars-refund',ORDER)
        await self.paid()
        with patch.object(t.sys,'stdin',io.StringIO('yes\n')):
            with self.assertRaisesRegex(ValueError,'terminal'): await self.invoke('stars-refund',ORDER)
        with patch.object(t,'confirm',return_value=False):
            self.assertEqual((await self.invoke('stars-refund',ORDER))['status'],'cancelled')
        self.assertEqual(self.state(),'paid'); self.assertFalse(self.api.sent('refundStarPayment'))

    async def test_registered_token_is_bound_to_authenticated_numeric_id(self):
        with patch.dict(t.os.environ,{'TGX_HOME':str(self.root)}):
            tgx_bots.Registry().add(tgx_bots.Bot(username=NAME,token=f'{B}:'+'x'*32))
            _, expected, name = t.credentials('@'+NAME)
        self.api.replies['getMe'] = [{**BOT,'id':B+1}]
        with self.assertRaisesRegex(ValueError,'Authenticated'):
            await t.identify(self.api,expected,name)

    async def test_public_api_error_hides_url_token_and_description(self):
        dummy = '000000:synthetic-not-a-secret'
        with patch.object(t.tgx_net,'context',return_value=None), patch.object(t,'HTTPSConnection',side_effect=OSError('diagnostic contains '+dummy)):
            with self.assertRaises(t.ApiError) as err: await t.BotAPI(dummy).call('getMe',{})
        self.assertNotIn(dummy,str(err.exception))
        with self.assertRaises(ValueError) as err: t.credentials(dummy)
        self.assertNotIn(dummy,str(err.exception))

    async def test_retry_recovers_only_transient_errors(self):
        retry = AsyncMock(side_effect=[t.ApiError('getUpdates',429,retry_after=2), ['recovered']])
        with patch.object(t.asyncio,'sleep',new_callable=AsyncMock) as sleep:
            self.assertEqual(await t.recovering(retry,False), ['recovered'])
            sleep.assert_awaited_once_with(2)
            with self.assertRaises(t.ApiError): await t.recovering(AsyncMock(side_effect=t.ApiError('getUpdates',409)),False)


if __name__ == '__main__': unittest.main()
