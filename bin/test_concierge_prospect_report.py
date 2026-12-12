"""Synthetic Telegram objects and a fresh concierge database; no sessions or network."""

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from telethon import types

import tgx_prospect_report as tracking
from tgx_concierge_worker import database


ACCOUNT, PEER, SENT = 1, 101, 40
WHEN = 1_700_000_000
CASE = 'https://example.invalid/creative-a'


def message(mid, peer=PEER, text='Example response', when=WHEN, **kwargs):
    return types.Message(id=mid, peer_id=types.PeerUser(peer), message=text,
                         date=datetime.fromtimestamp(when, timezone.utc), **kwargs)


class ReadOnlyClient:
    def __init__(self):
        self.users = {}
        self.messages = {}
        self.reads = []

    async def get_entity(self, target):
        assert isinstance(target, types.PeerUser)
        return self.users[target.user_id]

    async def get_messages(self, target, *, min_id, reverse, limit):
        assert isinstance(target, types.InputPeerUser) and reverse is True and limit > 0
        peer = target.user_id
        self.reads.append((peer, min_id))
        return sorted((m for m in self.messages[peer] if m.id > min_id), key=lambda m: m.id)[:limit]


class EvidenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = database(Path(directory.name) / 'jobs.sqlite')
        self.addCleanup(self.db.close)
        self.client = ReadOnlyClient()

    def pitch(self, peer=PEER, *, account=ACCOUNT, state='sent', kind='slides', creative='A', url=CASE,
              sent_mid=SENT, sent_at=WHEN):
        with self.db:
            self.db.execute('''INSERT INTO pitches(account,peer,source,source_mid,brief_hash,kind,
                creative,case_url,price,body,state,random_id,created,sent_mid,sent_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                            (account, peer, 'example_jobs', peer, str(peer), kind, creative, url,
                             'sample quote', 'sample application', state, peer, WHEN-1, sent_mid, sent_at))

    def watch(self, peer, *messages, **user_fields):
        self.client.users[peer] = types.User(id=peer, access_hash=99, **user_fields)
        self.client.messages[peer] = messages

    def stored(self, fields, peer=PEER):
        return self.db.execute(f'SELECT {fields} FROM pitches WHERE account=? AND peer=?',
                               (ACCOUNT, peer)).fetchone()

    def refresh(self):
        return tracking.refresh(self.client, self.db, ACCOUNT)

    async def test_first_direct_human_response_not_order_intent(self):
        self.pitch()
        self.pitch(102, state='reserved', sent_mid=None, sent_at=None)
        self.pitch(103, state='review')
        self.pitch(104, sent_mid=None)
        self.pitch(105, account=ACCOUNT+1)
        self.pitch(106)
        self.watch(106, message(60, peer=106), bot=True)
        self.watch(PEER, message(39), message(41, out=True),
                   types.MessageService(id=42, peer_id=types.PeerUser(PEER),
                                        date=datetime.fromtimestamp(WHEN, timezone.utc),
                                        action=types.MessageActionHistoryClear()),
                   message(43, via_bot_id=222), message(44, media=types.MessageMediaContact(
                       phone_number='', first_name='', last_name='', vcard='', user_id=0)),
                   message(45, from_id=types.PeerUser(222)), message(46, peer=222),
                   message(47, via_business_bot_id=222), message(48, offline=True),
                   message(49, when=WHEN-1), message(50, text='  '),
                   message(51, fwd_from=types.MessageFwdHeader(date=datetime.fromtimestamp(WHEN, timezone.utc))),
                   message(52, text='Order confirmed and payment sent', when=WHEN+10),
                   message(53, when=WHEN+11))
        self.assertEqual(await self.refresh(), 1)
        self.assertEqual(await self.refresh(), 0)
        self.assertEqual(self.client.reads, [(PEER, SENT)])
        self.assertEqual(self.stored('reply_mid,reply_at,ordered_at,paid_at'), (52, WHEN+10, None, None))

    async def test_inbox_pages_and_peers_make_progress_with_a_small_read_budget(self):
        self.pitch()
        self.pitch(102)
        self.watch(PEER, message(41, out=True), message(42, out=True), message(50))
        self.watch(102, message(44, peer=102, from_id=types.PeerUser(102)))
        with patch.object(tracking, '_PEERS_PER_REFRESH', 1), patch.object(tracking, '_MESSAGES_PER_PEER', 2):
            self.assertEqual(await self.refresh(), 0)
            self.assertEqual(await self.refresh(), 1)
            self.assertEqual(await self.refresh(), 1)
        self.assertEqual(self.client.reads, [(PEER, SENT), (102, SENT), (PEER, 42)])
        self.assertEqual(self.stored('reply_mid'), (50,))
        self.assertEqual(self.stored('reply_mid', 102), (44,))

    def test_manual_evidence_is_sequenced_scoped_and_immutable(self):
        self.pitch()
        self.pitch(102, state='review')
        self.pitch(103, sent_at=None)
        self.pitch(104, account=ACCOUNT+1)
        for stage, ref, peer in [('order', '  ', PEER), ('order', None, PEER), ('unknown', 'a', PEER),
                                 ('paid', 'a', PEER), ('order', 'a', 102), ('order', 'a', 103),
                                 ('order', 'a', 104)]:
            with self.subTest(stage=stage, ref=ref, peer=peer), self.assertRaises(ValueError):
                tracking.mark(self.db, ACCOUNT, peer, stage, ref)
        self.assertEqual(self.stored('ordered_at,paid_at'), (None, None))
        for stage, field, ref in [('order', 'ordered_at,order_ref', 'order-example'),
                                  ('paid', 'paid_at,payment_ref', 'receipt-example')]:
            with patch('tgx_prospect_report.time.time', return_value=WHEN+60):
                self.assertEqual(tracking.mark(self.db, ACCOUNT, PEER, stage, ' '+ref+' '),
                                 {'stage': stage, 'changed': True})
            self.assertEqual(tracking.mark(self.db, ACCOUNT, PEER, stage, 'another'),
                             {'stage': stage, 'changed': False})
            self.assertEqual(self.stored(field), (WHEN+60, ref))
        self.assertEqual(self.stored('reply_mid'), (None,))

    async def test_report_keeps_case_versions_accounts_and_denominators_separate(self):
        self.pitch()
        self.pitch(102)
        self.pitch(103, state='reserved', sent_mid=None, sent_at=None)
        self.pitch(104, state='review')
        self.pitch(105, sent_at=None)  # no delivery proof; must not inflate sent
        self.pitch(106, account=ACCOUNT+1)
        self.pitch(107, url=CASE+'/v2', state='review')
        self.pitch(108, creative='B', state='reserved')
        self.pitch(109, kind='email', state='reserved')
        self.watch(PEER, message(41))
        self.watch(102)
        await self.refresh()
        # A separate manually-evidenced deal need not have an observed Telegram reply.
        tracking.mark(self.db, ACCOUNT, 102, 'order', 'order-example')
        tracking.mark(self.db, ACCOUNT, 102, 'paid', 'receipt-example')
        result = tracking.report(self.db, ACCOUNT)
        self.assertEqual(len(result), 4)
        main, = [r for r in result if (r['kind'], r['creative'], r['case_url']) == ('slides', 'A', CASE)]
        self.assertEqual(main, dict(kind='slides', creative='A', case_url=CASE, reserved=1, review=2,
                                    sent=2, replied=1, ordered=1, paid=1, reply_rate=0.5, order_rate=0.5))
        for row in result:
            if row != main:
                self.assertEqual((row['sent'], row['reply_rate'], row['order_rate']), (0, None, None))
        self.assertEqual(tracking.report(self.db, 300), [])
