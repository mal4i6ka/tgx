"""Exercise the worker with a temporary state root and no Telegram session."""

from contextlib import closing
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from telethon import errors, functions, types

import tgx_concierge_worker as worker


ACCOUNT, CUSTOMER = 10, 11
NOW = 2_000_000_000


def message(peer, mid, text, **kwargs):
    return types.Message(id=mid, peer_id=types.PeerUser(peer), message=text,
                         date=datetime.fromtimestamp(NOW - 30, timezone.utc), **kwargs)


class Telegram:
    def __init__(self):
        self.account = ACCOUNT
        self.users = {}
        self.history = {}
        self.sends = []
        self.folders = []
        self.during_preflight = None
        self.flood = False
        self.active = False

    def receive(self, peer, mid, text, **kwargs):
        self.users.setdefault(peer, types.User(peer, access_hash=peer + 1))
        self.history.setdefault(peer, []).insert(0, message(peer, mid, text, **kwargs))

    async def connect(self, *, receive_updates):
        assert not receive_updates and not self.active
        self.active = True
        return self

    async def get_me(self):
        return types.User(self.account, is_self=True)

    async def disconnect(self):
        self.active = False

    async def iter_dialogs(self, folder):
        self.folders.append(folder)
        if folder == 0:
            for peer, msgs in self.history.items():
                yield SimpleNamespace(entity=self.users[peer], id=peer, date=msgs[0].date,
                                      pinned=False, message=msgs[0])

    async def get_entity(self, peer):
        return self.users[peer.user_id]

    async def get_messages(self, peer, limit):
        return self.history[peer.user_id][:limit]

    async def __call__(self, req, *, flood_sleep_threshold):
        assert self.active and flood_sleep_threshold == 0 and self.flood_sleep_threshold == 0
        if isinstance(req, functions.users.GetRequirementsToContactRequest):
            if self.during_preflight:
                self.during_preflight()
            return [types.RequirementToContactEmpty()]
        assert isinstance(req, functions.messages.SendMessageRequest)
        if self.flood:
            raise errors.FloodWaitError(req, capture=600)
        peer = req.peer.user_id
        parent = req.reply_to.reply_to_msg_id
        self.sends.append((peer, parent, req.message))
        self.receive(peer, self.history[peer][0].id + 1, req.message, out=True,
                     reply_to=types.MessageReplyHeader(reply_to_msg_id=parent))


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.client = Telegram()
        self.settings = {'account': ACCOUNT, 'discover': False, 'campaigns': [],
                         'defaults': {}, 'model': False}
        self.configure({})
        clock = patch.object(worker.time, 'time', return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        log = patch.object(worker, 'event')
        log.start()
        self.addCleanup(log.stop)

    def configure(self, profiles):
        (self.root / 'profiles.json').write_text(json.dumps(profiles))

    def add_manual(self, **fields):
        self.configure({CUSTOMER: {'kind': 'generic', 'floor': 4, **fields}})

    def database(self):
        return closing(worker.database(self.root / 'jobs.sqlite'))

    async def poll(self):
        await worker.run(self.root, self.settings, self.client.connect, once=True)
        self.assertFalse(self.client.active)

    async def test_floor_does_not_answer_history_and_terms_are_scoped(self):
        self.settings['defaults'] = {'location': 'Shared remote terms.', 'price': 'Default estimate.'}
        self.configure({CUSTOMER: {'kind': 'generic', 'floor': 4, 'price': 'Case A estimate.'},
                        12: {'kind': 'generic', 'floor': 4}})
        self.client.receive(CUSTOMER, 4, 'Где вы находитесь?')
        self.client.receive(12, 4, 'Сколько стоит?')
        await self.poll()
        self.assertFalse(self.client.sends)
        self.client.receive(CUSTOMER, 5, 'Сколько стоит?')
        self.client.receive(12, 5, 'Какая цена?')
        self.client.receive(13, 5, 'Сколько стоит?')
        await self.poll()
        await self.poll()
        self.assertEqual(self.client.sends, [(CUSTOMER, 5, 'Case A estimate.'), (12, 5, 'Default estimate.')])
        self.assertFalse(self.client.folders)

    async def test_missing_floor_fails_without_historical_reply(self):
        self.configure({CUSTOMER: {'kind': 'generic'}})
        self.client.receive(CUSTOMER, 5, 'Сколько стоит?')
        with self.assertRaises(ValueError):
            await self.poll()
        self.assertFalse(self.client.sends)

    async def test_account_binding_survives_session_and_config_switch(self):
        self.client.account += 1
        with self.assertRaises(worker.AccountMismatch):
            await self.poll()
        self.client.account = ACCOUNT
        await self.poll()
        self.settings['account'] = self.client.account = ACCOUNT + 1
        with self.assertRaises(worker.AccountMismatch):
            await self.poll()
        self.assertFalse(self.client.active)
        with self.database() as db:
            self.assertEqual(worker.setting(db, 'account'), ACCOUNT)

    async def test_populated_unbound_database_requires_explicit_migration(self):
        with self.database() as db, db:
            db.execute('INSERT INTO progress VALUES(?,4)', (CUSTOMER,))
        with self.assertRaisesRegex(worker.AccountMismatch, 'no verified account'):
            await self.poll()
        with self.database() as db:
            self.assertIsNone(worker.setting(db, 'account'))

    async def test_lock_refuses_overlapping_workers(self):
        with (self.root / 'agent.lock').open('a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            with self.assertRaisesRegex(RuntimeError, 'another concierge'):
                await self.poll()
        await self.poll()

    async def test_discover_baselines_existing_and_only_admits_buyer_or_named_hiring(self):
        self.settings.update(discover=True, model=True, campaigns=[
            {'name': 'Example Studio', 'kind': 'campaign', 'price': 'Campaign terms.', 'case': 'example'}])
        self.client.receive(21, 1, 'Нужна презентация.')
        await self.poll()
        for peer, text in [(21, 'Нужны слайды.'), (22, 'Привет!'), (23, 'Example Studio'),
                           (24, 'Нужна презентация, есть образец.'),
                           (25, 'Example Studio по вашей заявке.'), (26, 'Нужна презентация.'),
                           (27, 'Нужна презентация.'), (28, 'По вашей заявке.'),
                           (29, 'NotExample Studio по заявке.'), (30, 'Как мама? Нужна презентация.')]:
            self.client.receive(peer, 2, text)
        self.client.users[26].bot = True
        self.client.users[27].contact = True
        with patch.object(worker.policy, 'decide', return_value=('review', 'test')) as decide:
            await self.poll()
        with self.database() as db:
            self.assertEqual(db.execute('SELECT peer,kind FROM enrolled ORDER BY peer').fetchall(),
                             [(24, 'new_job'), (25, 'Example Studio')])
        received = {call.args[0]['kind']: call.args[0] for call in decide.call_args_list}
        self.assertEqual(received['campaign']['price'], 'Campaign terms.')
        self.assertNotIn('price', received['new_job'])
        self.assertTrue(received['new_job']['model'])

    async def test_flood_wait_and_reconciliation_after_restart(self):
        self.add_manual(price='Test estimate.')
        self.client.receive(CUSTOMER, 5, 'Сколько стоит?')
        self.client.flood = True
        await self.poll()
        self.client.flood = False
        with self.database() as db:
            until = worker.setting(db, 'flood_until')
            self.assertGreaterEqual(until, NOW + 600)
        await self.poll()
        self.assertFalse(self.client.sends)
        self.clock.return_value = until + 1
        await self.poll()
        await self.poll()
        self.assertEqual(self.client.sends, [(CUSTOMER, 5, 'Test estimate.')])
        with self.database() as db:
            self.assertEqual(db.execute('SELECT status,verified_mid FROM reply_outbox').fetchall(), [('sent', 6)])

    async def test_removed_or_disabled_discovery_peer_never_replays_outbox(self):
        self.add_manual(price='Test estimate.')
        self.client.receive(CUSTOMER, 5, 'Сколько стоит?')
        self.client.flood = True
        await self.poll()
        self.client.flood = False
        self.configure({})
        with self.database() as db, db:
            db.execute('INSERT INTO enrolled VALUES(?,?)', (12, 'new_job'))
            db.execute('INSERT INTO reply_outbox(peer,mid,text,random_id) VALUES(12,7,?,456)', ('Test draft.',))
            self.clock.return_value = worker.setting(db, 'flood_until') + 1
        await self.poll()
        self.assertFalse(self.client.sends)
        with self.database() as db:
            self.assertEqual(db.execute('SELECT DISTINCT status FROM reply_outbox').fetchall(), [('review',)])

    async def test_opt_out_during_preflight_is_permanent(self):
        self.add_manual(price='Test estimate.')
        self.client.receive(CUSTOMER, 5, 'Сколько стоит?')
        def remove():
            with self.database() as db, db:
                db.execute('INSERT INTO closed VALUES(?)', (CUSTOMER,))
        self.client.during_preflight = remove
        await self.poll()
        self.client.receive(CUSTOMER, 9, 'Сколько стоит?')
        await self.poll()
        self.assertFalse(self.client.sends)

    async def test_decline_closes_conversation_beyond_visible_history(self):
        self.add_manual(price='Test estimate.')
        self.client.receive(CUSTOMER, 5, 'Нужен дизайнер только вручную, без использования ИИ.')
        await self.poll()
        for mid in range(7, 20):
            self.client.receive(CUSTOMER, mid, 'Сколько стоит?')
        await self.poll()
        self.assertEqual(self.client.sends, [(CUSTOMER, 5, worker.policy.DECLINE)])
        with self.database() as db:
            self.assertTrue(worker.closed(db, CUSTOMER))

    async def test_crash_gap_preserves_verified_send_cap_after_restart(self):
        self.add_manual(price='Test estimate.')
        self.client.receive(CUSTOMER, 8, 'Сколько стоит?')
        with self.database() as db, db:
            worker.put_setting(db, 'account', ACCOUNT)
            for mid in range(1, 7):
                db.execute('INSERT INTO reply_outbox(peer,mid,text,random_id,status,verified_mid) VALUES(?,?,?,?,?,?)',
                           (CUSTOMER, mid, 'Test reply.', mid, 'sent', mid + 20))
        await self.poll()
        self.assertFalse(self.client.sends)
        with self.database() as db:
            self.assertEqual(db.execute('SELECT reason FROM decisions WHERE peer=? AND mid=8', (CUSTOMER,)).fetchone(), ('rate-cap',))
            self.assertFalse(worker.capped(db, CUSTOMER + 1, NOW))
            self.assertFalse(worker.capped(db, CUSTOMER, NOW + 86401))

    async def test_changed_profile_terms_cancel_a_stored_retry(self):
        self.add_manual(price='Original estimate.')
        self.client.receive(CUSTOMER, 5, 'Сколько стоит?')
        self.client.flood = True
        await self.poll()
        self.client.flood = False
        self.add_manual(price='Revised estimate.')
        with self.database() as db:
            self.clock.return_value = worker.setting(db, 'flood_until') + 1
        await self.poll()
        self.assertFalse(self.client.sends)
        with self.database() as db:
            self.assertEqual(db.execute('SELECT state,reason FROM decisions').fetchall(),
                             [('review', 'profile terms changed')])
