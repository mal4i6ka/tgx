import argparse
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from telethon import functions, types

import tgx_sbp_handoff as sbp


class Client:
    def __init__(self):
        self.sends = []
        self.requirement = types.RequirementToContactEmpty()
        self.peer = 12
        self.ambiguous = False

    async def get_me(self):
        return types.User(10)

    async def disconnect(self):
        pass

    async def get_entity(self, peer):
        return types.User(self.peer, access_hash=123)

    async def get_messages(self, target, ids=None, limit=None):
        if limit:
            return [await self.get_messages(target, ids=9)]
        return types.Message(id=ids, peer_id=types.PeerUser(12), from_id=types.PeerUser(12), message='Please send the agreed SBP details')

    async def __call__(self, req, **kwargs):
        if isinstance(req, functions.users.GetRequirementsToContactRequest):
            return [self.requirement]
        self.sends.append(req)
        if self.ambiguous:
            raise OSError(req.message)
        return types.UpdateShortSentMessage(id=101, pts=1, pts_count=1, date=datetime.now(timezone.utc))


class Handoff(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sbp.worker.database(self.root / 'jobs.sqlite')
        self.addCleanup(self.db.close)
        sbp.worker.check_owner(self.db, 10, verified=True)
        with self.db:
            self.db.execute('''INSERT INTO pitches(account,peer,source,source_mid,brief_hash,kind,creative,case_url,price,body,state,random_id,created,sent_mid,sent_at,ordered_at,order_ref)
                VALUES(10,12,'source',1,'hash','slides','creative','case','quote','pitch','sent',1,1,3,1,2,'agreement')''')
        self.client = Client()
        self.make = AsyncMock(return_value=self.client)
        self.phone = '+10000000000'
        with patch.object(sbp, '_secret', side_effect=[self.phone]*2 + ['Test Bank']*2 + ['VERIFIED']):
            sbp._setup(self.root, 10)
        self.args = argparse.Namespace(operation='sbp-send', bot_id=None, order_id='order-a', order_mid=None, peer_id=12, request_mid=9, rub='56')

    async def send(self, confirm='order-a 12 9 56.00'):
        with patch.object(sbp, '_secret', return_value=confirm):
            return await sbp.command(self.args, self.root, {'account': 10, 'defaults': {}, 'model': False}, self.make)

    def test_setup_matching_details_only(self):
        for fields in ([self.phone, '+10000000001', 'Bank', 'Bank'], [self.phone]*2 + ['Bank', 'Other bank']):
            with patch.object(sbp, '_secret', side_effect=fields), self.assertRaises(ValueError) as cm:
                sbp._setup(self.root, 10)
            self.assertNotIn(self.phone, str(cm.exception))
            self.assertEqual(sbp._details(self.root, 10), (self.phone, 'Test Bank'))
        self.assertEqual((self.root / 'sbp-private.json').stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            sbp._details(self.root, 11)

    async def test_acceptance_is_not_settlement(self):
        result = await self.send()
        self.assertEqual(result, {'state': 'accepted', 'receipt_review': 'manual'})
        req, = self.client.sends
        self.assertEqual((req.peer.user_id, req.reply_to.reply_to_msg_id), (12, 9))
        self.assertFalse(getattr(req, 'allow_paid_stars', None))
        self.assertIn('56.00 RUB', req.message)
        self.assertIn(self.phone, req.message)
        self.assertNotIn(self.phone, repr(result))
        self.assertIsNone(self.db.execute('SELECT paid_at FROM pitches').fetchone()[0])
        self.args.order_id = 'alternate'
        with self.assertRaises(ValueError):
            await self.send()
        self.assertEqual(len(self.client.sends), 1)

    async def test_ambiguous_rpc_seals_reservation(self):
        self.client.ambiguous = True
        self.assertEqual(await self.send(), {'state': 'delivery_unknown', 'receipt_review': 'manual', 'resend': False})
        with self.assertRaises(ValueError):
            await self.send()
        self.assertEqual(len(self.client.sends), 1)
        self.assertNotIn(self.phone, repr(self.db.execute('SELECT * FROM sbp_handoffs').fetchall()))

    async def test_explicit_rub_and_partner_required(self):
        with self.assertRaises(ValueError):
            await self.send('order-a 12 9 55.00')
        self.make.assert_not_awaited()
        self.client.peer = 15
        with self.assertRaises(ValueError):
            await self.send()
        self.client.peer = 12
        self.client.requirement = types.RequirementToContactPaidMessages(stars_amount=1)
        with self.assertRaises(ValueError):
            await self.send()
        self.assertFalse(self.client.sends)

    async def test_existing_stars_route_blocks_same_order_evidence(self):
        with self.db:
            self.db.execute('CREATE TABLE stars_orders(account,peer,order_id,evidence)')
            self.db.execute("INSERT INTO stars_orders VALUES(10,12,'other-id','agreement')")
        with self.assertRaises(ValueError):
            await self.send()
        self.make.assert_not_awaited()

    async def test_manual_order_requires_enrollment_and_same_dialog_evidence(self):
        with self.db:
            self.db.execute('DELETE FROM pitches')
        self.args.order_mid = 7
        profiles = self.root / 'profiles.json'
        profiles.write_text('{}')
        with self.assertRaises(ValueError):
            await self.send('order-a 12 9 56.00 7')
        profiles.write_text('{"12":{"floor":0}}')
        actual = self.client.get_messages
        async def mixed(target, ids):
            msg = await actual(target, ids)
            if ids == 7:
                msg.peer_id = types.PeerUser(13)
            return msg
        with patch.object(self.client, 'get_messages', side_effect=mixed), self.assertRaises(ValueError):
            await self.send('order-a 12 9 56.00 7')
        self.assertFalse(self.client.sends)
        await self.send('order-a 12 9 56.00 7')
        self.assertEqual(self.db.execute('SELECT evidence FROM sbp_handoffs').fetchone()[0], 'telegram:12:7')
