"""Offline checks: python -m unittest discover -s bin -p test_channel_info.py."""
import types
import unittest
from unittest.mock import AsyncMock, patch

import tgx


class ChannelInfoTests(unittest.TestCase):
    def test_missing_fields_stay_unknown(self):
        row = tgx.channel_row(types.SimpleNamespace(id=1), types.SimpleNamespace())
        for key in ('monoforum', 'linked_monoforum_id', 'broadcast_messages_allowed',
                    'send_paid_messages_stars', 'paid_messages_available', 'stargifts_available'):
            self.assertIsNone(row[key], key)

    def test_gifts_do_not_imply_an_inbox(self):
        row = tgx.channel_row(types.SimpleNamespace(id=1, linked_monoforum_id=None),
                              types.SimpleNamespace(stargifts_available=True, paid_messages_available=True))
        self.assertTrue(row['stargifts_available'])
        self.assertIsNone(row['linked_monoforum_id'])
        self.assertIsNone(row['send_paid_messages_stars'])

    def test_inbox_and_paid_message_price(self):
        row = tgx.channel_row(types.SimpleNamespace(id=1, linked_monoforum_id=99,
                              monoforum=False, broadcast_messages_allowed=True, send_paid_messages_stars=25))
        self.assertEqual(row['linked_monoforum_id'], 99)
        self.assertEqual(row['send_paid_messages_stars'], 25)
        self.assertFalse(row['monoforum'])
        self.assertTrue(row['broadcast_messages_allowed'])

    def test_full_price_overrides_only_when_present(self):
        entity = types.SimpleNamespace(id=1, send_paid_messages_stars=25)
        for value, expected in [(None, 25), (0, 0), (50, 50)]:
            with self.subTest(value=value):
                row = tgx.channel_row(entity, types.SimpleNamespace(send_paid_messages_stars=value))
                self.assertEqual(row['send_paid_messages_stars'], expected)


class ChannelInfoCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_exposes_entity_and_full_without_extra_requests(self):
        entity = tgx.Channel(id=1, title='Test', photo=tgx.types.ChatPhotoEmpty(), date=None,
                             linked_monoforum_id=99)
        full = types.SimpleNamespace(stargifts_available=True)
        client = AsyncMock(return_value=types.SimpleNamespace(full_chat=full))
        with patch.object(tgx, 'make_client', AsyncMock(return_value=client)), \
             patch.object(tgx, 'ensure_login', AsyncMock()), \
             patch.object(tgx, 'resolve_peer', AsyncMock(return_value=entity)), \
             patch.object(tgx.render, 'emit') as emit:
            await tgx.cmd_channel_info(types.SimpleNamespace(peer='test', raw=True))
        payload = emit.call_args.args[0]
        self.assertEqual(payload['raw_entity']['linked_monoforum_id'], 99)
        self.assertTrue(payload['raw_full']['stargifts_available'])
        self.assertEqual(client.await_count, 1)
        client.disconnect.assert_awaited_once()

    async def test_user_without_raw_does_not_fetch_channel(self):
        client = AsyncMock()
        entity = tgx.types.User(id=2, first_name='Test')
        with patch.object(tgx, 'make_client', AsyncMock(return_value=client)), \
             patch.object(tgx, 'ensure_login', AsyncMock()), \
             patch.object(tgx, 'resolve_peer', AsyncMock(return_value=entity)), \
             patch.object(tgx.render, 'emit') as emit:
            await tgx.cmd_channel_info(types.SimpleNamespace(peer='test', raw=False))
        payload = emit.call_args.args[0]
        self.assertIsNone(payload['raw_entity'])
        self.assertIsNone(payload['raw_full'])
        self.assertEqual(payload['channel']['kind'], 'user')
        client.assert_not_awaited()
        client.disconnect.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
