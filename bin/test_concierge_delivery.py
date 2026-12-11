"""Offline delivery tests. No Telethon session, network or real recipient."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telethon import errors, functions, types

import tgx_concierge_delivery as delivery


PEER, MID = 101, 9
TEXT = 'Спасибо! Пришлите, пожалуйста, бриф.'


def message(mid=MID, *, out=False, parent=None, text='Есть вопрос', peer=PEER):
    return types.Message(id=mid, peer_id=types.PeerUser(peer), message=text, out=out,
                         reply_to=types.MessageReplyHeader(reply_to_msg_id=parent) if parent else None)


class OfflineTelegram:
    def __init__(self):
        self.entity = types.User(id=PEER, access_hash=31)
        self.history = [message()]
        self.requirement = types.RequirementToContactEmpty()
        self.during_preflight = None
        self.behavior = 'deliver'
        self.calls = []
        self.receipts = {}
        self.read_error = False

    async def get_entity(self, peer):
        assert isinstance(peer, types.PeerUser) and peer.user_id == PEER
        return self.entity

    async def get_messages(self, target, limit):
        assert isinstance(target, types.InputPeerUser) and target.user_id == PEER
        if self.read_error:
            raise ConnectionResetError()
        return self.history[:limit]

    async def __call__(self, req, *, flood_sleep_threshold):
        assert flood_sleep_threshold == 0
        if isinstance(req, functions.users.GetRequirementsToContactRequest):
            if self.during_preflight:
                self.during_preflight()
            return [self.requirement]
        assert isinstance(req, functions.messages.SendMessageRequest)
        assert req.peer.user_id == PEER and req.reply_to.reply_to_peer_id is None
        assert req.allow_paid_stars is None and not req.allow_paid_floodskip
        self.calls.append(req)
        if self.behavior == 'stars_required':
            raise errors.RPCError(req, 'ALLOW_PAYMENT_REQUIRED_5', code=402)
        if self.behavior == 'flood':
            raise errors.FloodWaitError(req, capture=600)
        if self.behavior == 'disconnect_before':
            raise ConnectionResetError()
        if self.behavior == 'duplicate' or req.random_id in self.receipts:
            raise errors.RandomIdDuplicateError(req)
        reply = message(self.history[0].id + 1, out=True, parent=req.reply_to.reply_to_msg_id,
                        text=req.message)
        self.receipts[req.random_id] = reply
        if self.behavior != 'invisible':
            self.history.insert(0, reply)
        if self.behavior == 'disconnect_after':
            raise ConnectionResetError()
        return object()  # An RPC acknowledgment alone proves nothing.


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / 'queue.db'
        self.reopen()
        self.addCleanup(lambda: self.db.close())
        self.client = OfflineTelegram()

    def reopen(self):
        if hasattr(self, 'db'):
            self.db.close()
        self.db = sqlite3.connect(self.file)
        delivery.ensure_schema(self.db)

    def send(self, mid=MID, text=TEXT):
        return delivery.deliver(self.client, self.db, PEER, mid, text)

    async def test_disconnect_after_acceptance_restart_finds_reply_even_below_new_inbound(self):
        self.client.behavior = 'disconnect_after'
        with self.assertRaises(ConnectionResetError):
            await self.send()
        self.reopen()
        self.assertEqual(delivery.pending(self.db), [(PEER, MID, TEXT)])
        self.client.history.insert(0, message(MID + 2))
        self.assertEqual(await self.send(text='Изменённый черновик'), 'sent')
        self.assertEqual(await self.send(), 'sent')
        self.assertFalse(delivery.pending(self.db))
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(self.db.execute('SELECT verified_mid FROM reply_outbox').fetchone(), (MID + 1,))

    async def test_disconnect_before_server_uses_same_durable_id_and_text(self):
        self.client.behavior = 'disconnect_before'
        with self.assertRaises(ConnectionResetError):
            await self.send()
        self.reopen()
        self.client.behavior = 'deliver'
        self.assertEqual(await self.send(text='Другой ответ'), 'sent')
        first, retry = self.client.calls
        self.assertEqual((retry.random_id, retry.message, retry.reply_to.reply_to_msg_id),
                         (first.random_id, TEXT, MID))
        self.assertEqual(len(self.client.receipts), 1)

    async def test_human_reply_supersedes_even_if_identical_before_first_attempt(self):
        self.client.history.insert(0, message(MID + 1, out=True, parent=MID, text=TEXT))
        self.assertEqual(await self.send(), 'superseded')
        self.assertFalse(self.client.calls)

    async def test_new_incoming_during_last_preflight_stops_send(self):
        self.client.during_preflight = lambda: self.client.history.insert(0, message(MID + 1))
        self.assertEqual(await self.send(), 'superseded')
        self.assertFalse(self.client.calls)

    async def test_duplicate_ack_waits_for_retrievable_reply_without_resending(self):
        self.client.behavior = 'duplicate'
        with self.assertRaises(delivery.DeliveryPending):
            await self.send()
        self.reopen()
        with self.assertRaises(delivery.DeliveryPending):
            await self.send()
        self.client.history.insert(0, message(MID + 1, out=True, parent=MID, text=TEXT))
        self.assertEqual(await self.send(), 'sent')
        self.assertEqual(len(self.client.calls), 1)

    async def test_rpc_success_and_same_text_on_different_parent_are_not_delivery(self):
        self.client.behavior = 'invisible'
        with self.assertRaises(delivery.DeliveryPending):
            await self.send()
        self.client.history.insert(0, message(MID + 2, out=True, parent=MID - 1, text=TEXT))
        self.assertEqual(await self.send(), 'review')
        self.assertEqual(self.db.execute('SELECT verified_mid FROM reply_outbox').fetchone(), (None,))
        self.assertEqual(len(self.client.calls), 1)

    async def test_paid_requirement_refuses_before_dispatch(self):
        self.client.requirement = types.RequirementToContactPaidMessages(stars_amount=2)
        self.assertEqual(await self.send(), 'review')
        self.assertFalse(self.client.calls)

    async def test_new_price_at_dispatch_never_authorizes_or_retries_payment(self):
        self.client.behavior = 'stars_required'
        self.assertEqual(await self.send(), 'review')
        self.reopen()
        self.assertEqual(await self.send(), 'review')
        self.assertEqual(len(self.client.calls), 1)
        self.assertIsNone(self.client.calls[0].allow_paid_stars)
        self.assertFalse(self.client.receipts)

    async def test_price_on_entity_refuses_even_with_empty_requirement(self):
        self.client.entity.send_paid_messages_stars = 5
        self.assertEqual(await self.send(), 'review')
        self.assertFalse(self.client.calls)

    async def test_wrong_peer_bot_group_or_outgoing_target_never_receives_reply(self):
        for i, (entity, anchor) in enumerate([
                (types.User(PEER, bot=True, access_hash=1), message()),
                (types.ChatEmpty(PEER), message()),
                (self.client.entity, message(peer=PEER + 1)),
                (self.client.entity, message(out=True)),
        ]):
            with self.subTest(i=i):
                anchor.id = MID + i
                self.client.entity, self.client.history = entity, [anchor]
                self.assertEqual(await self.send(MID + i), 'review')
        self.assertFalse(self.client.calls)

    async def test_flood_wait_survives_restart_even_beyond_uncertain_retry_window(self):
        self.client.behavior = 'flood'
        with patch.object(delivery.time, 'time', return_value=100), self.assertRaises(errors.FloodWaitError):
            await self.send()
        self.reopen()
        self.client.behavior = 'deliver'
        with patch.object(delivery.time, 'time', return_value=1000):
            self.assertEqual(await self.send(), 'sent')
        first, retry = self.client.calls
        self.assertEqual(first.random_id, retry.random_id)

    async def test_stale_uncertain_send_and_following_message_go_to_review(self):
        self.client.behavior = 'disconnect_before'
        with patch.object(delivery.time, 'time', return_value=100), self.assertRaises(ConnectionResetError):
            await self.send()
        self.reopen()
        with patch.object(delivery.time, 'time', return_value=1000):
            self.assertEqual(await self.send(), 'review')
        self.client.history.insert(0, message(MID + 1))
        self.assertEqual(await self.send(MID + 1), 'review')
        self.assertEqual(len(self.client.calls), 1)

    async def test_repeated_unavailable_history_escalates_without_sending(self):
        self.client.read_error = True
        for _ in range(delivery._MAX_ERRORS - 1):
            with self.assertRaises(ConnectionResetError):
                await self.send()
        self.assertEqual(await self.send(), 'review')
        self.assertFalse(self.client.calls)
