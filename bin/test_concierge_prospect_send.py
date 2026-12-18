"""Solicited application delivery with real parser/SQLite, synthetic Telegram only."""

import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from telethon import errors, functions, types

import tgx_concierge_worker as worker
import tgx_prospect as prospect
import tgx_prospect_send as sender


ACCOUNT, CHANNEL, NOW = 100, 200, 2_000_000_000
SOURCE = 'fixture_jobs'
OFFER = {'id': 'sample-a', 'url': 'https://example.invalid/case-a', 'kind': 'slides',
         'price': '500 ₽ за слайд по готовому шаблону', 'intro': 'В примере — слайды, собранные из готового текста.'}


def date(at):
    return datetime.fromtimestamp(at, timezone.utc)


class OfflineTelegram:
    def __init__(self):
        self.now = NOW
        self.account = ACCOUNT
        self.channel = types.Channel(id=CHANNEL, title='Synthetic board', photo=types.ChatPhotoEmpty(),
                                     date=date(NOW), username=SOURCE, broadcast=True, access_hash=55)
        self.users, self.posts, self.history = {}, {}, {}
        self.requirements = [types.RequirementToContactEmpty()]
        self.full = SimpleNamespace(id=CHANNEL, about='', participants_count=876)
        self.after_requirements = None
        self.behavior = 'deliver'
        self.alter_receipt = None
        self.calls = []

    def lead(self, n):
        handle, peer, mid = f'fixture_buyer{n}', 300 + n, 20 + n
        user = types.User(id=peer, username=handle, access_hash=peer + 4000)
        self.users[handle] = user
        text = (f'Ищем дизайнера: сверстать презентацию из {n} слайдов по шаблону в Figma. '
                f'Текст готов. Оплата за проект. Для отклика пишите @{handle}')
        post = types.Message(id=mid, peer_id=types.PeerChannel(CHANNEL), post=True, date=date(NOW - 60), message=text)
        self.posts[mid] = post
        c = sender.parse_post(post, SOURCE, now=NOW)
        assert c is not None, 'fixture must be explicitly accepted by finder'
        return {**c, 'source_id': CHANNEL, 'peer_id': peer}

    async def get_me(self, input_peer=False):
        assert input_peer
        return types.InputPeerUser(self.account, 11)

    async def get_entity(self, username):
        assert username.startswith('@')
        return self.channel if username == '@' + SOURCE else self.users[username[1:]]

    async def get_input_entity(self, peer):
        assert isinstance(peer, types.PeerUser)
        return types.InputPeerUser(peer.user_id, peer.user_id + 4000)

    async def get_messages(self, target, *, ids=None, limit=None):
        if isinstance(target, types.Channel):
            return self.posts.get(ids)
        assert isinstance(target, types.InputPeerUser)
        history = self.history.get(target.user_id, [])
        if ids is None:
            await asyncio.sleep(0)  # Let concurrent preflights reach Telegram before either reservation.
            return history[:limit]
        msg = next((m for m in history if m.id == ids), None)
        if msg and self.alter_receipt:
            self.alter_receipt(msg)
        return msg

    async def __call__(self, req, *, flood_sleep_threshold):
        assert flood_sleep_threshold == 0
        if isinstance(req, functions.channels.GetFullChannelRequest):
            return SimpleNamespace(full_chat=self.full)
        if isinstance(req, functions.users.GetRequirementsToContactRequest):
            if self.after_requirements:
                self.after_requirements()
            return self.requirements
        assert isinstance(req, functions.messages.SendMessageRequest)
        self.calls.append(req)
        if self.behavior == 'flood':
            raise errors.FloodWaitError(req, capture=90)
        peer, mid = req.peer.user_id, 900 + len(self.calls)
        msg = types.Message(id=mid, peer_id=types.PeerUser(peer), from_id=types.PeerUser(ACCOUNT),
                            message=req.message, out=True, date=date(self.now + 1))
        self.history.setdefault(peer, []).insert(0, msg)
        if self.behavior == 'disconnect_after':
            raise ConnectionResetError()
        return types.Updates([types.UpdateMessageID(id=mid, random_id=req.random_id)], [], [], date(self.now), 1)


class ProspectSendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'jobs.sqlite'
        self.db = worker.database(self.path)
        self.addCleanup(self.db.close)
        worker.check_owner(self.db, ACCOUNT, verified=True)
        prospect.ensure_schema(self.db)
        self.tg = OfflineTelegram()
        self.c = self.tg.lead(8)
        clock = patch('time.time', side_effect=lambda: self.tg.now)
        clock.start()
        self.addCleanup(clock.stop)

    def apply(self, c=None, *, db=None, limit=2, gap=0, blocked=None, offer=OFFER):
        return sender.apply(self.tg, db or self.db, ACCOUNT, c or self.c, offer,
                            daily_limit=limit, min_gap=gap, blocked=blocked or set())

    async def test_verified_single_plain_free_application_and_all_duplicate_keys(self):
        first = await self.apply()
        self.assertEqual(first, {'state': 'sent', 'peer': self.c['peer_id'], 'mid': 901})
        req, = self.tg.calls
        self.assertTrue(req.no_webpage)
        self.assertIsNone(req.allow_paid_stars)
        self.assertFalse(req.allow_paid_floodskip)
        self.assertIsNone(req.reply_to)
        self.assertIn(self.c['summary'], req.message)
        self.assertIn(OFFER['price'], req.message)
        self.assertIn(OFFER['url'], req.message)
        self.assertNotIn('@', req.message)
        self.assertEqual(self.db.execute('SELECT state,body,creative,sent_mid,sent_at FROM pitches').fetchone(),
                         ('sent', req.message, OFFER['id'], 901, NOW + 1))
        for key in ('peer_id', 'source_mid', 'brief_hash'):
            other = self.tg.lead(9)
            other[key] = self.c[key]
            self.assertEqual((await self.apply(other))['state'], 'duplicate')
        self.assertEqual(len(self.tg.calls), 1)

    async def test_registration_after_discovery_blocks_contact_before_reservation(self):
        self.tg.full.bot_verification = SimpleNamespace(description=types.TextWithEntities('Регистрация в РКН', []))
        self.assertEqual((await self.apply())['reason'], 'source_rkn')
        self.assertFalse(self.tg.calls)
        self.assertEqual(self.db.execute('SELECT count(*) FROM pitches').fetchone()[0], 0)

    async def test_denied_recipients_and_free_access_fail_closed(self):
        user = self.tg.users[self.c['handle']]
        for flag in ('is_self', 'bot', 'contact', 'mutual_contact', 'scam', 'deleted', 'support', 'fake',
                     'contact_require_premium', 'send_paid_messages_stars'):
            with self.subTest(flag=flag):
                setattr(user, flag, True)
                self.assertEqual((await self.apply())['state'], 'skipped')
                setattr(user, flag, None)
        self.tg.requirements = [types.RequirementToContactPaidMessages(stars_amount=5)]
        self.assertEqual((await self.apply())['reason'], 'contact_requirement')
        self.tg.requirements = []
        self.assertEqual((await self.apply())['reason'], 'contact_requirement')
        self.assertFalse(self.tg.calls)

    async def test_changed_ad_or_recipient_identity_never_delivers(self):
        peer = self.c['peer_id']
        for key in ('peer_id', 'source_id'):
            self.assertEqual((await self.apply({**self.c, key: 789}))['state'], 'skipped')
        self.tg.users[self.c['handle']].username = 'new_alias'
        self.assertEqual((await self.apply())['state'], 'skipped')
        self.tg.users[self.c['handle']].username = self.c['handle']
        self.assertEqual((await self.apply(offer={**OFFER, 'kind': 'carousel'}))['state'], 'skipped')
        for key in ('brief_hash', 'summary'):
            self.assertEqual((await self.apply({**self.c, key: 'not the post'}))['reason'], 'post_changed')
        post = self.tg.posts[self.c['source_mid']]
        old = post.message
        for text in (old + '\nЗаказ закрыт.', old.replace(self.c['handle'], 'other_fixture')):
            post.message = text
            self.assertEqual((await self.apply())['reason'], 'post_changed')
        post.message = old
        post.peer_id = types.PeerChannel(CHANNEL + 1)
        self.assertEqual((await self.apply())['reason'], 'post_missing')
        self.assertEqual((await self.apply(blocked={peer}))['reason'], 'protected_peer')
        self.tg.account = 88
        self.assertEqual((await self.apply())['reason'], 'account_mismatch')
        self.assertFalse(self.tg.calls)

    async def test_existing_or_new_history_and_durable_exclusions_protect_peer(self):
        peer = self.c['peer_id']
        prior = types.Message(id=4, peer_id=types.PeerUser(peer), out=True, message='A personal conversation')
        self.tg.after_requirements = lambda: self.tg.history.update({peer: [prior]})
        self.assertEqual((await self.apply())['reason'], 'prior_history')
        self.tg.history.clear()
        self.tg.after_requirements = None
        for table, rest in [('baseline', ''), ('enrolled', ",'new_job'"), ('closed', ''), ('progress', ',4')]:
            with self.db:
                self.db.execute(f'INSERT INTO {table} VALUES(?{rest})', (peer,))
            self.assertEqual((await self.apply())['reason'], 'protected_peer')
            with self.db:
                self.db.execute(f'DELETE FROM {table} WHERE peer=?', (peer,))
        def close_during_preflight():
            with self.db:
                self.db.execute('INSERT INTO closed VALUES(?)', (peer,))
        self.tg.after_requirements = close_during_preflight
        self.assertEqual((await self.apply())['reason'], 'protected_peer')
        self.assertFalse(self.tg.calls)

    async def test_racing_connections_share_rolling_cap_and_cooldown(self):
        other_db = worker.database(self.path)
        self.addCleanup(other_db.close)
        c2 = self.tg.lead(12)
        results = await asyncio.gather(self.apply(limit=1), self.apply(c2, db=other_db, limit=1))
        self.assertCountEqual([r['state'] for r in results], ['sent', 'cap'])
        remaining = self.c if results[0]['state'] == 'cap' else c2
        self.tg.now += 20
        self.assertEqual((await self.apply(remaining, limit=2, gap=60))['state'], 'cooldown')
        self.tg.now = NOW + 86400
        self.assertEqual((await self.apply(remaining, limit=1))['state'], 'cap')  # first receipt at NOW+1
        self.tg.now += 1
        self.assertEqual((await self.apply(remaining, limit=1))['state'], 'sent')
        self.assertEqual(len(self.tg.calls), 2)

    async def test_ambiguous_send_only_reconciles_by_reading_pinned_peer(self):
        self.tg.behavior = 'disconnect_after'
        self.assertEqual((await self.apply())['state'], 'review')
        self.assertEqual(self.db.execute('SELECT sent_mid,sent_at FROM pitches').fetchone(), (None, None))
        self.assertEqual((await self.apply(self.tg.lead(9), limit=1))['state'], 'cap')
        self.assertEqual((await self.apply())['state'], 'duplicate')
        reopened = worker.database(self.path)
        self.addCleanup(reopened.close)
        peer = self.c['peer_id']
        self.assertEqual(await sender.reconcile(self.tg, reopened, ACCOUNT, peer),
                         {'state': 'sent', 'peer': peer, 'mid': 901})
        self.assertEqual(len(self.tg.calls), 1)

    async def test_wrong_receipt_cannot_be_credited(self):
        for i, (field, value) in enumerate([('peer_id', types.PeerUser(999)), ('id', 99), ('out', False),
                                             ('from_id', types.PeerUser(999)), ('message', 'different'),
                                             ('date', date(NOW - 10)), ('date', date(NOW + 3600))], 1):
            with self.subTest(field=field, value=value):
                c = self.tg.lead(i)
                self.tg.alter_receipt = lambda msg: setattr(msg, field, value)
                self.assertEqual((await self.apply(c, limit=10))['state'], 'review')
        self.assertFalse(self.db.execute('SELECT 1 FROM pitches WHERE sent_mid IS NOT NULL OR sent_at IS NOT NULL').fetchone())

    async def test_dispatch_flood_propagates_without_releasing_slot(self):
        self.tg.behavior = 'flood'
        with self.assertRaises(errors.FloodWaitError):
            await self.apply()
        self.assertEqual((await self.apply())['state'], 'duplicate')
        self.assertEqual((await self.apply(self.tg.lead(9), limit=1))['state'], 'cap')
        self.assertEqual(len(self.tg.calls), 1)
