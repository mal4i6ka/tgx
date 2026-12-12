"""Private SQLite, real ledger/quote math, no network or Telegram credentials."""
import asyncio
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import tgx_quote as quote
import tgx_stars_drafts as drafts
import tgx_stars_ledger as ledger
import tgx_stars_transport as transport
from tgx_concierge_worker import database
from tgx_sbp_handoff import _reserve

OWNER, BOT, BUYER = 120001, 120002, 120003


def message(who=OWNER, **fields):
    return {'message_id': 31, 'chat': {'type': 'private', 'id': who}, 'from': {'id': who, 'is_bot': False}, **fields}


def form(terms):
    return message(web_app_data={'button_text': '➕ Новый заказ', 'data': json.dumps(terms)})


class InvoiceOnly:
    def __init__(self):
        self.calls = []
        self.error = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def call(self, method, fields):
        if method != 'sendInvoice':
            raise AssertionError(method)
        self.calls.append(fields)
        self.entered.set()
        await self.release.wait()
        if self.error:
            raise self.error
        return {'message_id': 92, 'chat': {'id': fields['chat_id'], 'type': 'private'},
                'from': {'id': BOT, 'is_bot': True},
                'invoice': {'currency': 'XTR', 'total_amount': fields['prices'][0]['amount']}}


class OwnerDrafts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'jobs.sqlite'
        self.db = database(self.path)
        self.addCleanup(self.db.close)
        ledger.ensure(self.db)
        transport.ensure(self.db)
        self.fetch = patch.object(quote, '_fetch', side_effect=AssertionError('Unexpected rate request'))
        self.network = self.fetch.start()
        self.addCleanup(self.fetch.stop)
        self.api = InvoiceOnly()
        self.terms = {'v': 1, 'nonce': str(uuid4()), 'peer': str(BUYER), 'title': 'Cover <X>',
                      'evidence': 'brief:A&B', 'amount': '1.00', 'src': 'USD', 'dst': 'XTR'}

    def start(self, peer=BUYER, bot=BOT, kind='start', status='replied', uid=1):
        transport.record(self.db, bot, uid, kind, status, peer, 6)

    async def handle(self, msg, *, db=None, account=OWNER, bot=BOT):
        return await drafts.handle(db or self.db, self.api, account, bot, msg)

    async def preview(self, **fields):
        return await self.handle(form(self.terms | fields))

    async def press(self, key, **scope):
        return await self.handle(message(scope.get('account', OWNER), text=key), **scope)

    def orders(self):
        return self.db.execute('SELECT order_id,peer,stars,title,evidence FROM stars_orders ORDER BY rowid').fetchall()

    async def test_unrelated_messages_and_spoofed_envelopes_do_not_enter_owner_flow(self):
        good = form(self.terms)
        messages = [message(text='/orders'), message(text=json.dumps(self.terms)), {'edited_message': good},
                    {**good, 'from': {'id': BUYER, 'is_bot': False}}, {**good, 'from': {'id': OWNER, 'is_bot': True}},
                    {**good, 'chat': {'id': BUYER, 'type': 'private'}}, {**good, 'chat': {'id': OWNER, 'type': 'group'}},
                    {**good, 'message_id': 0}]
        for k in ('edit_date', 'forward_origin', 'forward_from', 'is_automatic_forward', 'sender_chat', 'via_bot', 'business_connection_id'):
            messages.append({**good, k: 1})
        for msg in messages:
            with self.subTest(msg=msg):
                self.assertIsNone(await self.handle(msg))
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='stars_drafts'").fetchone())
        self.assertEqual(self.api.calls, [])

    async def test_only_this_bots_successful_start_or_self_can_be_selected(self):
        self.start(bot=BOT + 9)
        self.start(status='command_delivery_pending', uid=2)
        self.start(kind='orders', uid=3)
        text, keys = await self.preview()
        self.assertIn('Старт', text)
        self.assertFalse(keys[0][0].startswith('✅'))
        text, keys = await self.preview(peer=str(OWNER))
        self.assertIn(str(OWNER), text)
        self.assertTrue(keys[0][0].startswith('✅'))
        self.assertEqual(self.orders(), [])

    async def test_schema_and_amounts_fail_closed_including_browser_prices(self):
        self.start()
        bad = [{'v': True}, {'v': '1'}, {'v': 2}, {'stars': 1}, {'estimate': '1'}, {'nonce': '123'},
               {'peer': BUYER}, {'peer': str(2**52)}, {'peer': '00112'}, {'peer': '-12'},
               {'title': 'x' * 33}, {'evidence': ' x'}, {'evidence': 'A\u202eB'}, {'evidence': ''},
               {'amount': 1}, {'amount': 'nan'}, {'amount': '-1'}, {'amount': '1e1'}, {'amount': '0'},
               {'amount': '0.0000000000000000001'}, {'amount': '0.5', 'src': 'XTR'},
               {'src': 'UNKNOWN'}, {'dst': 'RUB'}, {'amount': '10001', 'src': 'XTR'}]
        messages = [form(self.terms | item) for item in bad]
        messages.extend(form({k: v for k, v in self.terms.items() if k != field}) for field in self.terms)
        raw = json.dumps(self.terms)
        for data in (raw[:-1] + ',"v":1}', raw + ' ' * 4096, '[' * 1500 + ']' * 1500):
            messages.append(message(web_app_data={'data': data}))
        for msg in messages:
            with self.subTest(data=msg['web_app_data']['data'][:220]):
                _, keys = await self.handle(msg)
                self.assertFalse(any(k.startswith('✅') for row in keys for k in row))
        self.assertEqual(self.orders(), [])
        self.assertEqual(self.api.calls, [])

    async def test_authoritative_quote_is_off_loop_escaped_and_frozen_across_restart(self):
        self.start()
        main_thread = threading.get_ident()
        def fetch(url):
            self.assertNotEqual(threading.get_ident(), main_thread)
            self.assertNotIn(self.terms['evidence'], url)
            return {'tether': {'usd': 1, 'rub': 100, 'last_updated_at': int(time.time())}}
        self.network.side_effect = fetch
        args = dict(src='RUB', amount='100')
        preview = await self.preview(**args)
        text, keys = preview
        for value in ('100 RUB', '77 ⭐', 'Cover &lt;X&gt;', 'brief:A&amp;B', str(BUYER), 'UTC', 'CoinGecko', 'не цена покупки'):
            self.assertIn(value, text)
        self.assertEqual(self.orders(), [])
        self.assertEqual(self.api.calls, [])
        self.network.side_effect = AssertionError('Immutable preview must not be repriced')
        with closing(sqlite3.connect(self.path)) as after_restart:
            self.assertEqual(await self.handle(form(self.terms | args), db=after_restart), preview)
            self.assertNotEqual(await self.preview(amount='2'), preview)
            result, _ = await self.press(keys[0][0], db=after_restart)
        self.assertIn('отправлен', result)
        order, = self.orders()
        self.assertIn(order[0], text)
        self.assertEqual(order[1:], (BUYER, 77, self.terms['title'], self.terms['evidence']))
        send, = self.api.calls
        self.assertEqual((send['chat_id'], send['title'], send['currency'], send['prices'][0]['amount']),
                         (BUYER, self.terms['title'], 'XTR', 77))

    async def test_stale_market_data_and_quote_outage_never_offer_approval(self):
        self.start()
        for response in ({'tether': {'usd': 1, 'rub': 100, 'last_updated_at': int(time.time()) - 7200}},
                         OSError('private details not for the chat')):
            self.network.side_effect = [response]
            text, keys = await self.preview(src='RUB')
            self.assertIn('котировку', text)
            self.assertNotIn('private details', text)
            self.assertFalse(keys[0][0].startswith('✅'))
        self.assertEqual(self.orders(), [])

    async def test_expired_cancelled_and_cross_scope_keys_never_send(self):
        self.start()
        with patch.object(drafts, '_now', return_value=100):
            _, keys = await self.preview()
            approve, cancel = keys[0][0], keys[1][0]
            for action in (self.press(approve, account=OWNER + 9), self.press(approve, bot=BOT + 9),
                           self.press(approve + '0'), self.handle(message(BUYER, text=approve)),
                           self.handle(message(text=approve, forward_from={'id': OWNER}))):
                await action
            _, keys2 = await self.preview(nonce=str(uuid4()), evidence='other')
            await self.press(keys2[1][0])
            self.assertIn('отменён', (await self.press(keys2[0][0]))[0])
        with patch.object(drafts, '_now', return_value=700):
            for action in (self.press(approve), self.press(cancel), self.preview()):
                text, keys = await action
                self.assertIn('истекла', text)
                self.assertFalse(keys[0][0].startswith('✅'))
        self.assertEqual(self.orders(), [])
        self.assertEqual(self.api.calls, [])

    async def test_concurrent_submit_and_approval_are_idempotent_across_connections(self):
        self.start()
        with closing(sqlite3.connect(self.path)) as other:
            both = await asyncio.gather(self.preview(), self.handle(form(self.terms), db=other))
            self.assertEqual(*both)
            key = both[0][1][0][0]
            self.api.release.clear()
            first = asyncio.create_task(self.press(key))
            try:
                await asyncio.wait_for(self.api.entered.wait(), 2)
                text, _ = await self.press(key, db=other)
                self.assertNotIn('Счёт отправлен.', text)
            finally:
                self.api.release.set()
                await first
            self.assertIn('отправлен', (await self.press(key, db=other))[0])
        self.assertEqual(len(self.api.calls), 1)
        self.assertEqual(len(self.orders()), 1)

    async def test_same_evidence_aliases_share_one_invoice_but_case_is_significant(self):
        self.start()
        for evidence in ('RefA', 'RefA', 'refa'):
            _, keys = await self.preview(nonce=str(uuid4()), evidence=evidence)
            text, _ = await self.press(keys[0][0])
            self.assertIn('отправлен', text)
        self.assertEqual(len(self.api.calls), 2)
        self.assertEqual([o[-1] for o in self.orders()], ['RefA', 'refa'])

    async def test_explicit_refusal_rotates_approval_and_never_retries_from_replay(self):
        self.start()
        _, keys = await self.preview()
        first = keys[0][0]
        self.api.error = transport.ApiError('sendInvoice', 403, refused=True)
        text, keys = await self.press(first)
        self.assertIn('отклонил', text)
        self.assertIn('77 ⭐', text)
        second = keys[0][0]
        self.assertNotEqual(first, second)
        self.api.error = None
        await self.press(first)
        self.assertEqual((await self.preview())[1][0][0], second)
        self.assertEqual(len(self.api.calls), 1)
        self.assertIn('отправлен', (await self.press(second))[0])
        await self.press(second)
        self.assertEqual(self.api.calls, [self.api.calls[0], self.api.calls[0]])
        self.assertEqual(len(self.orders()), 1)

    async def test_lost_receipt_not_retried_after_restart_or_new_nonce(self):
        self.start()
        _, keys = await self.preview()
        key = keys[0][0]
        self.api.error = transport.ApiError('sendInvoice')
        self.assertIn('не подтверждена', (await self.press(key))[0])
        self.api.error = None
        with closing(sqlite3.connect(self.path)) as after_restart:
            self.assertIn('не подтверждена', (await self.press(key, db=after_restart))[0])
        _, new = await self.preview(nonce=str(uuid4()))
        self.assertIn('не подтверждена', (await self.press(new[0][0]))[0])
        self.assertEqual(len(self.api.calls), 1)

    async def test_conflicting_payment_routes_checked_at_approval_not_just_preview(self):
        self.start()
        evidence = f'telegram:{BUYER}:5'
        _, keys = await self.preview(evidence=evidence)
        _reserve(self.db, OWNER, None, BUYER, 'other-route', 9, '56.00', 5)
        self.assertIn('СБП', (await self.press(keys[0][0]))[0])
        self.assertEqual(self.orders(), [])
        self.assertEqual(self.api.calls, [])
        _, keys = await self.preview(evidence='confirmed', nonce=str(uuid4()))
        self.api.error = transport.ApiError('sendInvoice', 403, refused=True)
        _, retry = await self.press(keys[0][0])
        self.api.error = None
        with self.db:
            self.db.execute('''INSERT INTO pitches(account,peer,source,source_mid,brief_hash,kind,creative,case_url,
                 price,body,state,random_id,created,sent_mid,sent_at,ordered_at,order_ref,paid_at,payment_ref)
                 VALUES(?,?,'src',1,'hash','slides','fixture','url','rub','body','sent',1,1,1,2,3,'confirmed',4,'paid')''',
                            (OWNER, BUYER))
        self.assertIn('уже зафиксирована', (await self.press(retry[0][0]))[0])
        self.assertEqual(len(self.api.calls), 1)
        self.assertEqual([r[-1] for r in self.orders()], ['confirmed'])


if __name__ == '__main__':
    unittest.main()
