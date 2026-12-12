"""Merchant ledger tests: independent SQLite connections and synthetic provider receipts only."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from tgx_concierge_worker import check_owner, database
from tgx_prospect_report import mark, report
import tgx_stars_ledger as ledger


ACCOUNT, BOT, PEER = 10, 20, 30


class LedgerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / 'jobs.sqlite'
        self.db = database(self.path)
        self.addCleanup(self.db.close)
        check_owner(self.db, ACCOUNT, verified=True)
        ledger.ensure(self.db)

    def create(self, order='order-1', **kwargs):
        args = dict(account=ACCOUNT, bot_id=BOT, peer=PEER, order_id=order, stars=51, title='Design', evidence=f'brief:{order}')
        return ledger.create(self.db, **(args | kwargs))

    def args_for(self, order, **kwargs):
        args = dict(account=order['account'], bot_id=order['bot_id'], payer=order['peer'],
                    payload=order['payload'], currency='XTR', amount=order['stars'])
        return args | kwargs

    def checkout(self, order, q='query-1', **changes):
        return ledger.checkout(self.db, **self.args_for(order, **changes), query_id=q)

    def settle(self, order, charge='receipt-1', **changes):
        return ledger.settle(self.db, **self.args_for(order, **changes), charge=charge)

    def refund(self, order, charge='receipt-1', **changes):
        return ledger.refund(self.db, **self.args_for(order, **changes), charge=charge)

    def pitch(self, evidence='brief:order-1'):
        with self.db:
            self.db.execute('''INSERT INTO pitches(account,peer,source,source_mid,brief_hash,kind,creative,case_url,price,
                body,state,random_id,created,sent_mid,sent_at) VALUES(?,?,'jobs',1,'hash','slides','case','url','quote',
                'pitch','sent',100,10,20,30)''', (ACCOUNT, PEER))
        if evidence is not None:
            mark(self.db, ACCOUNT, PEER, 'order', evidence)

    def current(self, order='order-1'):
        return ledger.get(self.db, ACCOUNT, BOT, order)

    def race(self, operation):
        barrier = Barrier(2, timeout=3)

        def run(i):
            with closing(sqlite3.connect(self.path, timeout=3)) as db:
                barrier.wait()
                return operation(db, i)

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, range(2)))

    def test_order_creation_is_immutable_across_reopens_and_namespaces(self):
        one = self.create()
        with closing(database(self.path)) as db:
            self.assertEqual(ledger.create(db, ACCOUNT, BOT, PEER, 'order-1', 51, 'Design', 'brief:order-1'), one)
        for changes in ({'peer': PEER+1}, {'bot_id': BOT+1}, {'stars': 55}, {'title': 'Alternate'}, {'evidence': 'other'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.create(**changes)
        with self.assertRaises(ValueError):
            ledger.get(self.db, ACCOUNT, BOT+1, 'order-1')
        with self.assertRaises(ValueError):
            self.create('alias', evidence='brief:order-1')
        self.assertNotEqual(self.create('order-2')['payload'], one['payload'])

    def test_rejects_malformed_operator_terms_before_creation(self):
        for changes in ({'title': 'a' * 33}, {'title': ' X'}, {'title': 'A\u202eB'}, {'title': 'A\nB'},
                        {'evidence': '  '}, {'peer': -30}, {'peer': 2**63}, {'stars': True}, {'stars': 0},
                        {'stars': ledger.MAX_STARS + 1}, {'order_id': 'not a reference'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.create(**changes)

    def test_checkout_requires_exact_terms_and_only_one_concurrent_query(self):
        order = self.create()
        for i, changes in enumerate(({'payer': PEER+1}, {'currency': 'RUB'}, {'amount': 52}, {'amount': 51.0},
                                     {'account': ACCOUNT+1}, {'bot_id': BOT+1}, {'payload': order['payload']+'!'})):
            with self.subTest(changes=changes):
                self.assertFalse(self.checkout(order, f'bad-{i}', **changes))
        results = self.race(lambda db, i: ledger.checkout(db, **self.args_for(order), query_id=f'racing-{i}'))
        self.assertCountEqual(results, [True, False])
        winning_query = f'racing-{results.index(True)}'
        self.assertTrue(self.checkout(order, winning_query))
        two = self.create('order-2')
        self.assertFalse(self.checkout(two, winning_query))
        self.assertEqual(self.current('order-2')['state'], 'open')
        self.assertEqual(self.settle(order), 'paid')
        self.assertFalse(self.checkout(order, winning_query))
        self.assertEqual(self.db.execute('SELECT count(*) FROM pitches').fetchone()[0], 0)

    def test_unmatched_conflicting_and_exact_replays_are_audited_without_recredit(self):
        one, two = self.create(), self.create('order-2')
        self.assertEqual(self.settle(one, 'unexpected', payload='unknown'), 'unmatched')
        self.assertEqual(self.settle(one, 'unapproved'), 'conflict')
        self.checkout(one)
        self.checkout(two, 'query-2')
        self.assertEqual(self.settle(one, 'unexpected'), 'conflict')
        self.assertEqual(self.settle(one, 'unapproved'), 'conflict')
        self.assertEqual(self.settle(one, 'wrong-payer', payer=PEER+1), 'unmatched')
        self.assertEqual(self.settle(one, 'wrong-total', amount=52), 'unmatched')
        self.assertEqual(self.settle(one), 'paid')
        self.assertEqual(self.settle(one), 'replay')
        self.assertEqual(self.settle(two), 'conflict')
        self.assertEqual(self.current('order-2')['state'], 'reserved')
        self.assertEqual(self.settle(one, 'extra-receipt'), 'conflict')
        self.assertEqual(self.settle(two, 'receipt-2'), 'paid')
        self.assertEqual(self.db.execute("SELECT order_id,outcome FROM stars_events WHERE kind='payment' AND ref='receipt-1' ORDER BY id").fetchall(),
                         [('order-1', 'paid'), ('order-1', 'replay'), ('order-2', 'conflict')])

    def test_different_order_or_later_pitch_confirmation_is_not_credited(self):
        self.pitch(None)
        old = self.create()
        mark(self.db, ACCOUNT, PEER, 'order', 'brief:order-1')
        for i, order in enumerate((old, self.create('new'))):
            self.assertTrue(self.checkout(order, f'q-{i}'))
            self.assertEqual(self.settle(order, f'charge-{i}'), 'paid')
        funnel = report(self.db, ACCOUNT)[0]
        self.assertEqual((funnel['ordered'], funnel['paid']), (1, 0))

    def test_pitch_update_and_charge_commit_together_or_neither(self):
        self.pitch()
        order = self.create()
        self.checkout(order)
        self.db.execute("CREATE TRIGGER fail_credit BEFORE UPDATE OF paid_at ON pitches BEGIN SELECT raise(ABORT,'interrupted'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.settle(order)
        self.assertEqual(self.current()['state'], 'reserved')
        self.db.execute('DROP TRIGGER fail_credit')
        self.assertEqual(self.settle(order), 'paid')
        self.assertEqual(self.db.execute('SELECT payment_ref FROM pitches').fetchone()[0], 'receipt-1')
        self.assertEqual(report(self.db, ACCOUNT)[0]['paid'], 1)

    def test_sbp_reservation_excludes_aliases_but_not_distinct_work(self):
        from tgx_sbp_handoff import _reserve
        self.pitch()
        _reserve(self.db, ACCOUNT, BOT, PEER, 'old-order', 50, '34.00', None)
        for identifier, evidence in [('old-order', 'different'), ('alias', 'brief:order-1')]:
            with self.assertRaises(ValueError):
                self.create(identifier, evidence=evidence)
        self.assertEqual(self.create('new-job')['state'], 'open')

    def test_refund_is_reserved_once_and_reverses_only_linked_funnel_credit(self):
        self.pitch()
        order = self.create()
        self.checkout(order)
        self.settle(order)
        paid = self.current()['paid_at']
        key = (ACCOUNT, BOT, 'order-1')
        with self.assertRaises(ValueError):
            ledger.reserve_refund(self.db, ACCOUNT+1, BOT, 'order-1')
        self.assertEqual(ledger.confirm_refund(self.db, *key, 'receipt-1'), 'conflict')
        attempts = self.race(lambda db, i: ledger.reserve_refund(db, *key))
        self.assertCountEqual([r['send'] for r in attempts], [True, False])
        for attempt in attempts:
            self.assertEqual((attempt['peer'], attempt['charge']), (PEER, 'receipt-1'))
        self.assertEqual(self.current()['state'], 'refund_pending')
        self.assertEqual(report(self.db, ACCOUNT)[0]['paid'], 1)
        self.assertEqual(ledger.confirm_refund(self.db, *key, 'wrong'), 'conflict')
        self.assertEqual(ledger.confirm_refund(self.db, *key, 'receipt-1'), 'refunded')
        self.assertEqual(self.refund(order), 'replay')
        self.assertFalse(ledger.reserve_refund(self.db, *key)['send'])
        self.assertEqual(self.settle(order), 'replay')
        status = self.current()
        self.assertEqual((status['state'], status['paid_at']), ('refunded', paid))
        self.assertIsNotNone(status['refunded_at'])
        funnel = report(self.db, ACCOUNT)[0]
        self.assertEqual((funnel['ordered'], funnel['paid']), (1, 0))
        self.assertEqual(self.db.execute('SELECT order_ref, payment_ref FROM pitches').fetchone(), ('brief:order-1', None))

    def test_external_full_refund_checks_every_field_and_preserves_other_receipts(self):
        self.pitch()
        one, two = self.create(), self.create('order-2')
        self.checkout(one)
        self.checkout(two, 'query-2')
        self.settle(one)
        self.settle(two, 'receipt-2')
        for changes in ({'currency': 'RUB'}, {'amount': 1}, {'payer': PEER+1}, {'payer': None},
                        {'account': ACCOUNT+1}, {'bot_id': BOT+1}, {'payload': 'unrecognized'}):
            self.assertEqual(self.refund(one, **changes), 'unmatched')
        self.assertEqual(self.refund(two), 'conflict')
        self.assertEqual(self.current()['state'], 'paid')
        with self.db:
            self.db.execute("UPDATE pitches SET payment_ref='separate-manual-receipt' WHERE peer=?", (PEER,))
        self.assertEqual(self.refund(one), 'refunded')
        self.assertEqual(self.refund(one), 'replay')
        self.assertEqual(self.current('order-2')['state'], 'paid')
        self.assertEqual(report(self.db, ACCOUNT)[0]['paid'], 1)
        self.assertEqual(self.db.execute('SELECT payment_ref FROM pitches').fetchone()[0], 'separate-manual-receipt')

    def test_early_refund_reconciles_only_to_same_charge_and_terms(self):
        self.pitch()
        one = self.create()
        self.checkout(one)
        self.assertEqual(self.refund(one), 'unmatched')
        self.assertEqual(self.current()['state'], 'reserved')
        self.assertEqual(self.settle(one), 'refunded')
        self.assertEqual(self.current()['state'], 'refunded')
        self.assertEqual(self.settle(one), 'replay')
        self.assertEqual(report(self.db, ACCOUNT)[0]['paid'], 0)
        two = self.create('order-2')
        self.checkout(two, 'query-2')
        self.refund(two, 'receipt-2', amount=1)
        self.assertEqual(self.settle(two, 'receipt-2'), 'paid')

    def test_cli_creates_offline_and_omits_private_invoice_data(self):
        parser = argparse.ArgumentParser()
        ledger.register(parser.add_subparsers(dest='operation', required=True))
        create = parser.parse_args(['stars-order', str(PEER), 'job', '5', 'Private title', 'private evidence', '--bot-id', str(BOT)])
        status = parser.parse_args(['stars-status', 'job', '--bot-id', str(BOT)])
        result = asyncio.run(ledger.command(create, self.root, {'account': ACCOUNT}, None))
        self.assertEqual(result['state'], 'open')
        self.assertEqual(asyncio.run(ledger.command(status, self.root, {'account': ACCOUNT}, None)), result)
        for private in ('title', 'payload', 'evidence', 'charge'):
            self.assertNotIn(private, result)
        with self.assertRaises(PermissionError):
            asyncio.run(ledger.command(status, self.root, {'account': ACCOUNT+1}, None))


if __name__ == '__main__':
    unittest.main()
