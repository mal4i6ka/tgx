"""Five-contract tracker tests: isolated SQLite, confirmed pitches and the real Stars ledger.

No Telegram connections, sends or synthetic AI signals; every contract stage is an
explicit operator record, and Stars-linked payments go through the merchant ledger API.
"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tgx_concierge_worker import AccountMismatch, check_owner, database
import tgx_contracts as contracts
import tgx_stars_ledger as ledger


ACCOUNT, BOT, PEER, OTHER = 10, 20, 30, 40


class ContractTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / 'jobs.sqlite'
        self.db = database(self.path)
        self.addCleanup(self.db.close)
        check_owner(self.db, ACCOUNT, verified=True)
        contracts.ensure_schema(self.db)
        ledger.ensure(self.db)
        self.pitch(PEER)

    def pitch(self, peer):
        with self.db:
            self.db.execute('''INSERT INTO pitches(account,peer,source,source_mid,brief_hash,kind,creative,case_url,
                price,body,state,random_id,created,sent_mid,sent_at) VALUES(?,?,'jobs',?,?,'slides','case','url',
                'quote','pitch','sent',?,10,?,?)''', (ACCOUNT, peer, peer, f'hash{peer}', peer, peer, peer))

    def rec(self, contract, stage, evidence, peer=PEER):
        return contracts.record(self.db, ACCOUNT, peer, contract, stage, evidence)

    def win(self, contract, peer=PEER, paid=None):
        """Record a full, counting lifecycle (order, payment, delivery, acceptance)."""
        self.rec(contract, 'order', f'{contract}/order', peer)
        self.rec(contract, 'paid', paid if paid is not None else f'{contract}/paid', peer)
        self.rec(contract, 'delivered', f'{contract}/delivered', peer)
        self.rec(contract, 'accepted', f'{contract}/accepted', peer)

    def paid_order(self, order_id, peer=PEER, stars=51):
        order = ledger.create(self.db, ACCOUNT, BOT, peer, order_id, stars, 'Design', f'brief:{order_id}')
        self.assertTrue(ledger.checkout(self.db, ACCOUNT, BOT, peer, order['payload'], 'XTR', stars, f'q-{order_id}'))
        self.assertEqual(ledger.settle(self.db, ACCOUNT, BOT, peer, order['payload'], 'XTR', stars, f'r-{order_id}'), 'paid')
        return order

    # --- schema -----------------------------------------------------------

    def test_schema_is_idempotent_durable_and_without_redundant_index(self):
        contracts.ensure_schema(self.db)  # second call must not fail
        self.win('c1')
        with closing(database(self.path)) as reopened:
            contracts.ensure_schema(reopened)
            self.assertEqual(contracts.total(reopened, ACCOUNT), 1)
        indexes = {name for (name,) in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='contracts' AND sql IS NOT NULL")}
        self.assertEqual(indexes, set())  # (account,contract) is a PK prefix; no extra index

    # --- validation and operator gating -----------------------------------

    def test_rejects_unknown_stage_and_malformed_references(self):
        with self.assertRaises(ValueError):
            self.rec('c1', 'signed', 'c1/order')
        for bad in ('', '   ', ' x', 'line\nbreak', 'x' * 129):
            with self.subTest(bad=repr(bad)), self.assertRaises(ValueError):
                self.rec('c1', 'order', bad)
        with self.assertRaises(ValueError):
            self.rec('  ', 'order', 'c1/order')
        with self.assertRaises(ValueError):
            self.rec('c1', 'order', 'c1/order', peer=0)

    def test_record_is_operator_bound_to_the_owner_account(self):
        with self.assertRaises(AccountMismatch):
            contracts.record(self.db, ACCOUNT + 1, PEER, 'c1', 'order', 'c1/order')
        with self.assertRaises(AccountMismatch):
            contracts.total(self.db, ACCOUNT + 1)

    def test_excludes_the_owner_as_a_counterparty(self):
        with self.assertRaises(ValueError):
            contracts.record(self.db, ACCOUNT, ACCOUNT, 'c1', 'order', 'c1/order')

    def test_requires_a_confirmed_sent_pitch_to_the_peer(self):
        with self.assertRaises(ValueError):
            self.rec('c1', 'order', 'c1/order', peer=OTHER)  # OTHER was never pitched
        with self.db:
            self.db.execute('''INSERT INTO pitches(account,peer,source,source_mid,brief_hash,kind,creative,case_url,
                price,body,state,random_id,created) VALUES(?,?,'jobs',?,?,'slides','case','url','quote','pitch',
                'review',?,10)''', (ACCOUNT, OTHER, OTHER, f'hash{OTHER}', OTHER))
        with self.assertRaises(ValueError):  # present but not a verified/confirmed send
            self.rec('c1', 'order', 'c1/order', peer=OTHER)

    # --- stage ordering ---------------------------------------------------

    def test_order_stage_must_come_first(self):
        for stage in ('paid', 'delivered', 'accepted', 'refunded'):
            with self.subTest(stage=stage), self.assertRaises(ValueError):
                self.rec('c1', stage, f'c1/{stage}')
        self.rec('c1', 'order', 'c1/order')
        self.rec('c1', 'delivered', 'c1/delivered')  # allowed once order exists

    def test_acceptance_requires_delivery_but_payment_may_follow_delivery(self):
        self.rec('c1', 'order', 'c1/order')
        with self.assertRaises(ValueError):
            self.rec('c1', 'accepted', 'c1/accepted')  # no delivery yet
        self.rec('c1', 'delivered', 'c1/delivered')
        self.rec('c1', 'accepted', 'c1/accepted')
        self.rec('c1', 'paid', 'c1/paid')  # payment after delivery/acceptance is fine
        self.assertEqual(contracts.total(self.db, ACCOUNT), 1)

    def test_refund_requires_a_prior_payment(self):
        self.rec('c1', 'order', 'c1/order')
        with self.assertRaises(ValueError):
            self.rec('c1', 'refunded', 'c1/refund')
        self.rec('c1', 'paid', 'c1/paid')
        self.rec('c1', 'refunded', 'c1/refund')

    # --- identity, overwrite and reference uniqueness ---------------------

    def test_contract_identity_is_exact_across_stages(self):
        self.pitch(OTHER)
        self.rec('c1', 'order', 'c1/order', peer=PEER)
        with self.assertRaises(ValueError):
            self.rec('c1', 'paid', 'c1/paid', peer=OTHER)  # same contract, different peer

    def test_repeat_contracts_with_the_same_peer_are_allowed(self):
        self.win('c1')
        self.win('c2')
        self.assertEqual(contracts.total(self.db, ACCOUNT), 2)

    def test_stage_is_never_overwritten_but_identical_record_is_idempotent(self):
        first = self.rec('c1', 'order', 'c1/order')
        self.assertTrue(first['created'])
        again = self.rec('c1', 'order', 'c1/order')
        self.assertFalse(again['created'])
        self.assertEqual(again['at'], first['at'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM contracts').fetchone()[0], 1)
        with self.assertRaises(ValueError):
            self.rec('c1', 'order', 'c1/order-v2')  # no overwrite with a different reference

    def test_references_are_unique_across_contracts(self):
        self.rec('c1', 'order', 'shared-ref')
        self.rec('c2', 'order', 'c2/order')
        with self.assertRaises(ValueError):
            self.rec('c2', 'paid', 'shared-ref')

    # --- Telegram Stars-linked payments -----------------------------------

    def test_stars_payment_counts_then_drops_on_a_later_refund_without_manual_edit(self):
        order = self.paid_order('ord-1')
        self.win('c1', paid='stars:ord-1')
        self.assertEqual(contracts.total(self.db, ACCOUNT), 1)
        self.assertEqual(
            ledger.refund(self.db, ACCOUNT, BOT, PEER, order['payload'], 'XTR', 51, 'r-ord-1'), 'refunded')
        self.assertEqual(contracts.total(self.db, ACCOUNT), 0)  # excluded live, nothing re-recorded here
        self.assertTrue({'paid', 'delivered', 'accepted'}.issubset(
            {s for (s,) in self.db.execute("SELECT stage FROM contracts WHERE contract='c1'")}))

    def test_stars_reference_requires_a_real_paid_order_and_only_for_payment(self):
        self.rec('c1', 'order', 'c1/order')
        with self.assertRaises(ValueError):
            self.rec('c1', 'paid', 'stars:missing')  # no such ledger order
        with self.assertRaises(ValueError):
            self.rec('c1', 'delivered', 'stars:ord-1')  # stars reference only valid for payment
        self.paid_order('ord-2', stars=51)
        with self.assertRaises(ValueError):
            contracts.record(self.db, ACCOUNT, OTHER, 'cx', 'paid', 'stars:ord-2')  # peer mismatch vs ledger

    # --- aggregate total --------------------------------------------------

    def test_total_counts_exactly_five_and_ignores_incomplete_or_refunded(self):
        for i in range(1, 6):
            self.win(f'c{i}')
        self.assertEqual(contracts.total(self.db, ACCOUNT), 5)
        # An ordered-only contract and a manually refunded one must not raise the total.
        self.rec('c6', 'order', 'c6/order')
        self.rec('c6', 'paid', 'c6/paid')
        self.win('c7')
        self.rec('c7', 'refunded', 'c7/refund')
        self.assertEqual(contracts.total(self.db, ACCOUNT), 5)


if __name__ == '__main__':
    unittest.main()
