import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import watch_paid_threads as watch

POST = '18202979866386933'
OWNER = 'mal4i6ka'
REPLY = {'id': '18188888888888888', 'username': 'buyer.demo',
         'permalink': 'https://www.threads.com/@buyer.demo/post/ABCDE', 'text': 'I need 5 slides'}


def batch(*items):
    return '\n'.join(json.dumps([POST, item]) for item in (*items, None))


class PaidThreadsWatcher(unittest.TestCase):
    def test_only_new_replies_are_reported_across_restarts(self):
        with tempfile.TemporaryDirectory() as home:
            state = Path(home) / 'seen.json'
            with patch.object(watch, 'scan', return_value=watch.parse_reply_batch(batch(REPLY), POST, OWNER)), \
                 patch('builtins.print') as output:
                self.assertEqual(watch.check('remote', OWNER, POST, state), 1)
                self.assertEqual(watch.check('remote', OWNER, POST, state), 1)
            self.assertEqual(sum(c.args[0].startswith('THREADS_REPLY') for c in output.call_args_list), 1)
            self.assertEqual(watch.load(state, POST), {REPLY['id']})

    def test_incomplete_or_wrong_parent_never_marks_reply_seen(self):
        with self.assertRaises(ValueError):
            watch.parse_reply_batch(json.dumps([POST, REPLY]), POST, OWNER)
        with self.assertRaises(ValueError):
            watch.parse_reply_batch(batch({'id': REPLY['id'], 'username': 'other',
                                          'permalink': REPLY['permalink']}), POST, OWNER)
        with self.assertRaises(ValueError):
            watch.parse_reply_batch(json.dumps(['12345678901234567', None]), POST, OWNER)
        with self.assertRaises(RuntimeError):
            watch.parse_reply_batch(json.dumps([POST, {'error': 'HTTP 429'}]), POST, OWNER)

    def test_cursor_cannot_be_reused_for_other_post(self):
        with tempfile.TemporaryDirectory() as home:
            state = Path(home) / 'seen.json'
            watch.save(state, POST, set())
            with self.assertRaises(ValueError):
                watch.load(state, '12345678901234567')


if __name__ == '__main__':
    unittest.main()
