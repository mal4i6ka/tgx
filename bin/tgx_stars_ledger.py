"""Private merchant order ledger. Write operations commit before callers talk to Telegram."""

import argparse
from contextlib import closing
from hashlib import sha256
import re
import secrets
import time


MAX_STARS = 10_000
_ORDER_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
_PUBLIC = ('account', 'bot_id', 'order_id', 'payload', 'peer', 'title', 'stars', 'state', 'created_at', 'paid_at')
_VERIFIED_PITCH = "state='sent' AND sent_mid>0 AND sent_at>0 AND ordered_at>0"


def ensure(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS stars_orders(
            account INTEGER NOT NULL, bot_id INTEGER NOT NULL, order_id TEXT NOT NULL,
            peer INTEGER NOT NULL, evidence TEXT NOT NULL, payload TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL, stars INTEGER NOT NULL, created_at INTEGER NOT NULL,
            pitch_ordered_at INTEGER, state TEXT NOT NULL DEFAULT 'open', query_id TEXT UNIQUE,
            charge TEXT UNIQUE, paid_at INTEGER,
            PRIMARY KEY(account,order_id), UNIQUE(account,peer,evidence));
        CREATE TABLE IF NOT EXISTS stars_events(
            id INTEGER PRIMARY KEY, at INTEGER NOT NULL, kind TEXT NOT NULL, ref TEXT,
            account INTEGER NOT NULL, bot_id INTEGER NOT NULL, payer INTEGER, payload_hash BLOB,
            currency TEXT, amount INTEGER, order_id TEXT, outcome TEXT NOT NULL, reason TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS stars_event_reference ON stars_events(kind,ref);
    ''')


def _positive(v):
    return type(v) is int and 0 < v < 2**63


def _clean(s, maximum):
    return isinstance(s, str) and 0 < len(s) <= maximum and s.isprintable() and s.strip() == s


def _merchant(account, bot_id):
    if not _positive(account) or not _positive(bot_id):
        raise ValueError('Нужны числовые ID аккаунта и бота')


def _order_id(value):
    if not isinstance(value, str) or not _ORDER_ID.fullmatch(value):
        raise ValueError('ID заказа: 1–64 латинских буквы, цифры, точка, дефис или подчёркивание; сначала буква или цифра')


def _one(db, where, args):
    cursor = db.execute('SELECT * FROM stars_orders WHERE ' + where, args)
    row = cursor.fetchone()
    if row is not None:
        return dict(zip((c[0] for c in cursor.description), row))


def _public(db, order):
    result = {key: order[key] for key in _PUBLIC}
    result['refunded_at'] = None
    if order['state'] == 'refunded':
        result['refunded_at'] = db.execute("""SELECT at FROM stars_events WHERE kind='refund' AND ref=?
                                              AND outcome='refunded' ORDER BY id LIMIT 1""", (order['charge'],)).fetchone()[0]
    return result


def _pitch(db, account, peer, evidence):
    return db.execute(f'''SELECT ordered_at, paid_at, payment_ref FROM pitches
                          WHERE account=? AND peer=? AND order_ref=? AND {_VERIFIED_PITCH}''',
                      (account, peer, evidence)).fetchone()


def create(db, account, bot_id, peer, order_id, stars, title, evidence):
    """An explicit order, not an inferred conversation or a fabricated sales outcome."""
    _merchant(account, bot_id)
    _order_id(order_id)
    if not _positive(peer):
        raise ValueError('Нужен числовой ID заказчика')
    if not _positive(stars) or stars > MAX_STARS:
        raise ValueError(f'Цена должна быть целым числом от 1 до {MAX_STARS} XTR')
    if not _clean(title, 32):
        raise ValueError('Название заказа: 1–32 печатных символа без крайних пробелов')
    if not _clean(evidence, 512):
        raise ValueError('Нужна отдельная ссылка на подтверждение заказа (до 512 печатных символов)')
    key = (account, bot_id, order_id)
    with db:
        db.execute('BEGIN IMMEDIATE')
        order = _one(db, 'account=? AND order_id=?', (account, order_id))
        if order:
            if tuple(order[k] for k in ('bot_id', 'peer', 'stars', 'title', 'evidence')) != (bot_id, peer, stars, title, evidence):
                raise ValueError('Заказ уже существует с другими реквизитами')
            return _public(db, order)
        if db.execute('SELECT 1 FROM stars_orders WHERE account=? AND peer=? AND evidence=?', (account, peer, evidence)).fetchone():
            raise ValueError('Это подтверждение уже связано с заказом')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sbp_handoffs'").fetchone():
            if db.execute('SELECT 1 FROM sbp_handoffs WHERE account=? AND (order_id=? OR (peer=? AND evidence=?))',
                          (account, order_id, peer, evidence)).fetchone():
                raise ValueError('Для этого заказа уже выбрана СБП')
        pitch = _pitch(db, account, peer, evidence)
        if pitch and (pitch[1] is not None or pitch[2] is not None):
            raise ValueError('Оплата этого заказа уже зафиксирована')
        db.execute('''INSERT INTO stars_orders(account,bot_id,order_id,peer,evidence,payload,title,stars,created_at,pitch_ordered_at)
                      VALUES(?,?,?,?,?,?,?,?,?,?)''',
                   (*key, peer, evidence, secrets.token_urlsafe(24), title, stars, int(time.time()), pitch[0] if pitch else None))
        return get(db, *key)


def get(db, account, bot_id, order_id):
    _merchant(account, bot_id)
    _order_id(order_id)
    order = _one(db, 'account=? AND bot_id=? AND order_id=?', (account, bot_id, order_id))
    if not order:
        raise ValueError('Заказ этого бота не найден')
    return _public(db, order)


def _metadata(account, bot_id, payer, payload, currency, amount):
    # Retain only reconciliation metadata, never the inbound message or arbitrary free text.
    return (account, bot_id, payer if _positive(payer) else None,
            sha256(payload.encode()).digest() if _clean(payload, 128) else None,
            currency if isinstance(currency, str) and re.fullmatch('[A-Z]{3}', currency) else None,
            amount if _positive(amount) else None)


def _record(db, kind, ref, metadata, order, outcome, reason):
    db.execute('''INSERT INTO stars_events(at,kind,ref,account,bot_id,payer,payload_hash,currency,amount,order_id,outcome,reason)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
               (int(time.time()), kind, ref, *metadata, order['order_id'] if order else None, outcome, reason))
    return outcome


def _process(db, account, bot_id, payer, payload, currency, amount, reference, *, payment):
    _merchant(account, bot_id)
    kind = 'payment' if payment else 'checkout'
    ref = reference if _clean(reference, 512) else None
    meta = _metadata(account, bot_id, payer, payload, currency, amount)
    with db:
        db.execute('BEGIN IMMEDIATE')
        order = (_one(db, 'account=? AND bot_id=? AND payload=?', (account, bot_id, payload))
                 if meta[3] is not None else None)

        def record(outcome, reason):
            return _record(db, kind, ref, meta, order, outcome, reason)

        if ref is None:
            return record('unmatched', 'invalid_reference')
        # Pin even unrecognized charge IDs to their first observation. A later event
        # cannot recycle one for a different order or retroactively earn credit.
        first = db.execute('''SELECT account,bot_id,payer,payload_hash,currency,amount,outcome FROM stars_events
                              WHERE kind=? AND ref=? ORDER BY id LIMIT 1''', (kind, ref)).fetchone()
        if first is not None:
            if tuple(first[:6]) != meta:
                return record('conflict', 'reference_reused')
            if first[6] not in ('approved', 'paid'):
                return record(first[6], 'repeated_rejection')
            if payment:
                return record('replay', 'already_settled')
        if order is None or meta[2] != order['peer'] or meta[4] != 'XTR' or meta[5] != order['stars']:
            return record('unmatched', 'invoice_mismatch')
        pitch = _pitch(db, account, payer, order['evidence'])
        if pitch and (pitch[1] is not None or pitch[2] is not None):
            return record('conflict', 'pitch_already_paid')
        if not payment:
            if order['state'] == 'reserved' and order['query_id'] == ref:
                return record('approved', 'same_query')
            if order['state'] != 'open':
                return record('conflict', 'order_not_open')
            db.execute("UPDATE stars_orders SET state='reserved',query_id=? WHERE payload=?", (ref, payload))
            return record('approved', 'reserved')
        if order['state'] != 'reserved':
            return record('conflict', 'order_not_reserved')
        now = int(time.time())
        # An authenticated refund can arrive before the matching successful_payment.
        # Reconcile the two receipts without crediting a sale that is already refunded.
        early = db.execute("""SELECT 1 FROM stars_events WHERE kind='refund' AND ref=? AND account=? AND bot_id=?
                              AND payer=? AND payload_hash=? AND currency=? AND amount=? AND reason='before_payment' LIMIT 1""",
                           (ref, *meta)).fetchone()
        db.execute('UPDATE stars_orders SET state=?,charge=?,paid_at=? WHERE payload=?',
                   ('refunded' if early else 'paid', ref, now, payload))
        if early:
            record('paid', 'payment_after_refund')
            return _record(db, 'refund', ref, meta, order, 'refunded', 'joined_late_payment')
        credited = False
        if order['pitch_ordered_at'] is not None:
            credited = db.execute(f'''UPDATE pitches SET paid_at=?,payment_ref=? WHERE account=? AND peer=? AND order_ref=?
                                      AND ordered_at=? AND {_VERIFIED_PITCH} AND paid_at IS NULL AND payment_ref IS NULL''',
                                  (now, ref, account, payer, order['evidence'], order['pitch_ordered_at'])).rowcount
        return record('paid', 'settled_with_pitch' if credited else 'settled')


def checkout(db, account, bot_id, payer, payload, currency, amount, query_id):
    """The same query can retry. A second query cannot take an ambiguous reservation."""
    return _process(db, account, bot_id, payer, payload, currency, amount, query_id, payment=False) == 'approved'


def settle(db, account, bot_id, payer, payload, currency, amount, charge):
    """Handle authenticated successful_payment; an already observed full refund wins."""
    return _process(db, account, bot_id, payer, payload, currency, amount, charge, payment=True)


def _invoice_metadata(order):
    return _metadata(order['account'], order['bot_id'], order['peer'], order['payload'], 'XTR', order['stars'])


def reserve_refund(db, account, bot_id, order_id):
    """Only the first caller gets permission to invoke refundStarPayment, even across restarts."""
    _merchant(account, bot_id)
    _order_id(order_id)
    with db:
        db.execute('BEGIN IMMEDIATE')
        order = _one(db, 'account=? AND bot_id=? AND order_id=?', (account, bot_id, order_id))
        if order is None or order['state'] not in ('paid', 'refund_pending', 'refunded'):
            raise ValueError('Для возврата нужен оплаченный заказ этого бота')
        send = order['state'] == 'paid'
        if send:
            db.execute("UPDATE stars_orders SET state='refund_pending' WHERE payload=?", (order['payload'],))
            _record(db, 'refund_request', order['charge'], _invoice_metadata(order), order, 'pending', 'operator_requested')
        return dict(send=send, state='refund_pending' if send else order['state'], peer=order['peer'], charge=order['charge'])


def _finish_refund(db, order, charge, meta, reason):
    if order['state'] == 'refunded':
        return _record(db, 'refund', charge, meta, order, 'replay', 'already_refunded')
    db.execute("UPDATE stars_orders SET state='refunded' WHERE payload=?", (order['payload'],))
    if order['pitch_ordered_at'] is not None and db.execute(
            "SELECT 1 FROM stars_events WHERE kind='payment' AND ref=? AND reason='settled_with_pitch' LIMIT 1", (charge,)).fetchone():
        db.execute('''UPDATE pitches SET paid_at=NULL,payment_ref=NULL WHERE account=? AND peer=? AND order_ref=?
                      AND ordered_at=? AND paid_at=? AND payment_ref=?''',
                   (order['account'], order['peer'], order['evidence'], order['pitch_ordered_at'], order['paid_at'], charge))
    return _record(db, 'refund', charge, meta, order, 'refunded', reason)


def confirm_refund(db, account, bot_id, order_id, charge):
    """Called only on a positive Bot API response to the original reserved full refund."""
    _merchant(account, bot_id)
    _order_id(order_id)
    with db:
        db.execute('BEGIN IMMEDIATE')
        order = _one(db, 'account=? AND bot_id=? AND order_id=?', (account, bot_id, order_id))
        meta = _invoice_metadata(order) if order else (account, bot_id, None, None, None, None)
        ref = charge if _clean(charge, 512) else None
        if ref is None or not order or order['charge'] != ref or order['state'] not in ('refund_pending', 'refunded'):
            return _record(db, 'refund', ref, meta, order, 'conflict', 'no_matching_refund_request')
        return _finish_refund(db, order, ref, meta, 'provider_confirmed')


def refund(db, account, bot_id, payer, payload, currency, amount, charge):
    """Reconcile an authenticated native refunded_payment independently of the operator request."""
    _merchant(account, bot_id)
    ref = charge if _clean(charge, 512) else None
    meta = _metadata(account, bot_id, payer, payload, currency, amount)
    with db:
        db.execute('BEGIN IMMEDIATE')
        order = (_one(db, 'account=? AND bot_id=? AND payload=?', (account, bot_id, payload))
                 if meta[3] is not None else None)
        if ref is None or not order or meta[2] != order['peer'] or meta[4] != 'XTR' or meta[5] != order['stars']:
            return _record(db, 'refund', ref, meta, order, 'unmatched', 'invoice_mismatch')
        if order['charge'] is None:
            return _record(db, 'refund', ref, meta, order, 'unmatched', 'before_payment')
        if order['charge'] != ref:
            return _record(db, 'refund', ref, meta, order, 'conflict', 'charge_mismatch')
        return _finish_refund(db, order, ref, meta, 'telegram_refunded_payment')


def _number(text):
    if not re.fullmatch(r'[0-9]{1,19}', text) or not _positive(int(text)):
        raise argparse.ArgumentTypeError('ожидается положительное целое число')
    return int(text)


def register(parts):
    order = parts.add_parser('stars-order', help='зафиксировать отдельный заказ в XTR без отправки счёта')
    order.add_argument('peer', metavar='PEER', type=_number)
    order.add_argument('order_id', metavar='ORDER_ID')
    order.add_argument('stars', metavar='STARS', type=_number)
    order.add_argument('title', metavar='TITLE')
    order.add_argument('evidence', metavar='EVIDENCE', help='частная ссылка на подтверждение именно этого заказа')
    status = parts.add_parser('stars-status', help='посмотреть статус заказа Stars')
    status.add_argument('order_id', metavar='ORDER_ID')
    for parser in (order, status):
        parser.add_argument('--bot-id', required=True, type=_number, metavar='NUM')


async def command(args, root, cfg, make_client):
    from tgx_concierge_worker import check_owner, database, setting
    account = cfg['account']
    with closing(database(root / 'jobs.sqlite')) as db:
        check_owner(db, account)
        if setting(db, 'account') != account:
            raise ValueError('Для реестра платежей нужна проверенная привязка аккаунта')
        ensure(db)
        if args.operation == 'stars-order':
            result = create(db, account, args.bot_id, args.peer, args.order_id, args.stars, args.title, args.evidence)
        else:
            result = get(db, account, args.bot_id, args.order_id)
    # Private evidence, title, provider references and opaque invoice payload stay out of CLI logs.
    return {k: result[k] for k in ('order_id', 'bot_id', 'peer', 'stars', 'state', 'created_at', 'paid_at', 'refunded_at')}
