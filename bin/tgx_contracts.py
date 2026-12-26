"""Durable, operator-verified five-contract tracker kept in the bound jobs.sqlite.

A contract only counts when the operator has explicitly recorded that it was paid,
delivered and accepted, with a non-blank proof reference for each stage. Nothing is
inferred from message text, reply status or any automated signal; the owner records
every stage by hand. Payment proof may optionally point at a real Telegram Stars
order (``stars:<order_id>``): such a contract is excluded automatically once that
order is refunded in the merchant ledger, without any manual correction here.
"""

import time


STAGES = ('order', 'paid', 'delivered', 'accepted', 'refunded')
_STARS = 'stars:'
_MAX_REF = 128
# "Confirmed sent pitch" means the same account actually delivered an application to
# this peer and the send was acknowledged by Telegram (same definition the campaign
# report uses). A contract cannot exist with someone who was never pitched.
_VERIFIED_PITCH = "state='sent' AND sent_mid>0 AND sent_at>0"


def ensure_schema(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS contracts(
        account INTEGER NOT NULL, contract TEXT NOT NULL, peer INTEGER NOT NULL,
        stage TEXT NOT NULL, evidence TEXT NOT NULL, at INTEGER NOT NULL,
        PRIMARY KEY(account, contract, stage), UNIQUE(account, evidence));''')


def _positive(v):
    return type(v) is int and 0 < v < 2**63


def _reference(value, label):
    if not isinstance(value, str) or not (0 < len(value) <= _MAX_REF) or value.strip() != value \
            or not value.isprintable():
        raise ValueError(f'нужна непустая однострочная ссылка ({label})')
    return value


def _table_exists(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                      (name,)).fetchone() is not None


def _stars_order_id(evidence):
    return evidence[len(_STARS):] if evidence.startswith(_STARS) else None


def _stars_paid(db, account, peer, order_id):
    """True only for a real merchant order matching this account and peer that is genuinely paid.

    Mirrors the paid shape of tgx_stars_ledger.stars_orders: state 'paid', a settled
    charge receipt, a paid_at timestamp and a positive Stars amount.
    """
    if not order_id or not _table_exists(db, 'stars_orders'):
        return False
    row = db.execute('''SELECT state, charge, paid_at, stars FROM stars_orders
                        WHERE account=? AND peer=? AND order_id=?''',
                     (account, peer, order_id)).fetchone()
    return (row is not None and row[0] == 'paid' and row[1] is not None
            and row[2] is not None and isinstance(row[3], int) and row[3] > 0)


def record(db, account, peer, contract, stage, evidence):
    """Record one explicit, non-overwriting, idempotent operator proof for a contract stage.

    The account must own this database, the peer must be a real counterparty (never the
    owner) with a confirmed sent pitch, every reference must be unique across contracts,
    acceptance requires a prior delivery and a refund requires a prior payment.
    """
    from tgx_concierge_worker import check_owner

    if stage not in STAGES:
        raise ValueError('этап должен быть order, paid, delivered, accepted или refunded')
    if not _positive(peer):
        raise ValueError('нужен числовой ID получателя')
    contract = _reference(contract, 'контракт')
    evidence = _reference(evidence, 'подтверждение')
    check_owner(db, account)  # Operator only; raises on an account the DB is not bound to.
    if peer == account:
        raise ValueError('нельзя записать контракт с владельцем аккаунта')

    order_id = _stars_order_id(evidence)
    if order_id is not None and stage != 'paid':
        raise ValueError('ссылка stars: допустима только для этапа paid')

    with db:
        if db.execute(f'SELECT 1 FROM pitches WHERE account=? AND peer=? AND {_VERIFIED_PITCH} LIMIT 1',
                      (account, peer)).fetchone() is None:
            raise ValueError('нужен подтверждённый отправленный питч этому получателю')

        if order_id is not None and not _stars_paid(db, account, peer, order_id):
            raise ValueError('нет оплаченного заказа Stars для этого получателя')

        bound = db.execute('SELECT peer FROM contracts WHERE account=? AND contract=? LIMIT 1',
                           (account, contract)).fetchone()
        if bound is not None and bound[0] != peer:
            raise ValueError('контракт уже привязан к другому получателю')

        existing = db.execute('SELECT peer, evidence, at FROM contracts WHERE account=? AND contract=? AND stage=?',
                              (account, contract, stage)).fetchone()
        if existing is not None:
            if existing[0] != peer or existing[1] != evidence:
                raise ValueError('этап уже записан другим подтверждением; перезапись запрещена')
            return _row(account, peer, contract, stage, evidence, existing[2], created=False)

        reused = db.execute('SELECT 1 FROM contracts WHERE account=? AND evidence=? LIMIT 1',
                            (account, evidence)).fetchone()
        if reused is not None:
            raise ValueError('эта ссылка-подтверждение уже использована в другом контракте')

        done = {s for (s,) in db.execute('SELECT stage FROM contracts WHERE account=? AND contract=?',
                                         (account, contract))}
        if stage != 'order' and 'order' not in done:
            raise ValueError('сначала отметьте этап order')
        if stage == 'accepted' and 'delivered' not in done:
            raise ValueError('отметьте доставку до приёмки')
        if stage == 'refunded' and 'paid' not in done:
            raise ValueError('возврат возможен только после оплаты')

        now = int(time.time())
        db.execute('INSERT INTO contracts(account, contract, peer, stage, evidence, at) VALUES(?,?,?,?,?,?)',
                   (account, contract, peer, stage, evidence, now))
        return _row(account, peer, contract, stage, evidence, now, created=True)


def _row(account, peer, contract, stage, evidence, at, *, created):
    return {'account': account, 'peer': peer, 'contract': contract, 'stage': stage,
            'evidence': evidence, 'at': at, 'created': created}


def total(db, account):
    """Count the distinct paid, delivered and accepted contracts that are not refunded.

    A contract whose payment proof is a Stars order is dropped the moment that order
    stops being paid in the merchant ledger, so a later refund excludes it with no edit.
    """
    from tgx_concierge_worker import check_owner

    check_owner(db, account)
    contracts = {}
    for contract, peer, stage, evidence in db.execute(
            'SELECT contract, peer, stage, evidence FROM contracts WHERE account=?', (account,)):
        info = contracts.setdefault(contract, {'peer': peer, 'stages': {}})
        info['stages'][stage] = evidence

    counted = 0
    for info in contracts.values():
        stages = info['stages']
        if not {'paid', 'delivered', 'accepted'} <= stages.keys() or 'refunded' in stages:
            continue
        order_id = _stars_order_id(stages['paid'])
        if order_id is not None and not _stars_paid(db, account, info['peer'], order_id):
            continue
        counted += 1
    return counted
