"""Owner-operated SBP handoff, never a payment receipt or an automatic reply."""
import getpass
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import warnings
from contextlib import closing
from decimal import Decimal

from telethon import functions, types

from tgx_concierge_delivery import private_customer
from tgx_prospect_send import _ack_id
import tgx_concierge_worker as worker


def register(parts):
    parts.add_parser('sbp-setup', help='privately configure verified SBP receiving details')
    p = parts.add_parser('sbp-send', help='reply once to a confirmed private SBP order request')
    for key in ('order-id', 'peer-id', 'rub', 'request-mid'):
        p.add_argument('--' + key, required=True, type=_id if key in ('peer-id', 'request-mid') else str)
    p.add_argument('--bot-id', help='optional merchant bot ID for local attribution only')
    p.add_argument('--order-mid', type=_id, help='original inbound order in a manually enrolled private dialog without a pitch')

def _secret(prompt):
    if not sys.stdin.isatty():
        raise ValueError('An interactive private terminal is required')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except (EOFError, OSError, getpass.GetPassWarning):
            raise ValueError('Private terminal input unavailable') from None


def _valid(phone, bank):
    return (isinstance(phone, str) and re.fullmatch(r'\+[1-9][0-9]{7,14}', phone)
            and isinstance(bank, str) and 1 <= len(bank) <= 120 and bank == bank.strip()
            and bank.isprintable() and any(c.isalpha() for c in bank))


def _setup(root, account):
    phone = _secret('Verified SBP receiving phone (international +digits; not Telegram account data): ')
    again = _secret('Repeat verified SBP phone: ')
    bank = _secret('Exact receiving bank as shown in SBP: ')
    bank_again = _secret('Repeat exact receiving bank: ')
    if not _valid(phone, bank) or phone != again or bank != bank_again:
        raise ValueError('Invalid or mismatched SBP details')
    if _secret('After verifying BOTH details in your bank, type VERIFIED: ') != 'VERIFIED':
        raise ValueError('Bank verification not confirmed')
    with tempfile.NamedTemporaryFile(mode='w', dir=root, delete=False, encoding='utf-8') as f:
        try:
            json.dump({'account': account, 'phone': phone, 'bank': bank}, f)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, root / 'sbp-private.json')
        finally:
            if os.path.exists(f.name):
                os.unlink(f.name)
    return {'configured': True}


def _details(root, account):
    try:
        fd = os.open(root / 'sbp-private.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding='utf-8') as f:
            s = os.fstat(fd)
            if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
                raise ValueError
            d = json.load(f)
            if d['account'] != account or not _valid(d['phone'], d['bank']):
                raise ValueError
            return d['phone'], d['bank']
    except (KeyError, OSError, TypeError, ValueError):
        raise ValueError('Private owner-bound SBP setup required') from None


def _amount(text):
    if not re.fullmatch(r'(?:0|[1-9][0-9]{0,9})(?:\.[0-9]{1,2})?', text) or Decimal(text) == 0:
        raise ValueError('Specify a separate positive RUB amount (at most two decimal places)')
    return format(Decimal(text), '.2f')


def _id(text):
    if not re.fullmatch(r'[1-9][0-9]{0,18}', str(text)) or int(text) >= 2**63:
        raise ValueError('Invalid numeric ID')
    return int(text)


async def _target(client, peer, mid, order_mid):
    user = await client.get_entity(types.PeerUser(peer))
    if not private_customer(user) or user.id != peer or user.access_hash is None:
        raise ValueError('Not an eligible private customer')
    target = types.InputPeerUser(peer, user.access_hash)
    req = await client(functions.users.GetRequirementsToContactRequest([types.InputUser(peer, user.access_hash)]), flood_sleep_threshold=0)
    if len(req) != 1 or not isinstance(req[0], types.RequirementToContactEmpty):
        raise ValueError('Free private messaging required')
    for message_id in dict.fromkeys((mid, order_mid or mid)):
        msg = await client.get_messages(target, ids=message_id)
        if (not worker.direct(msg) or msg.id != message_id or msg.out or not isinstance(msg.peer_id, types.PeerUser)
                or msg.peer_id.user_id != peer or msg.sender_id not in (None, peer) or not msg.message):
            raise ValueError('Original inbound private request required')
    latest = await client.get_messages(target, limit=1)
    if not latest or latest[0].id != mid:
        raise ValueError('The dialog has advanced; review the current SBP request')
    return target


def _order(db, account, peer, order_id, mid, order_mid):
    row = db.execute("""SELECT order_ref FROM pitches WHERE account=? AND peer=? AND state='sent'
        AND sent_at>0 AND sent_mid>0 AND sent_mid<? AND ordered_at>0 AND length(trim(order_ref))>0
        AND paid_at IS NULL AND payment_ref IS NULL""", (account, peer, mid)).fetchone()
    if order_mid is not None:
        if db.execute('SELECT 1 FROM pitches WHERE account=? AND peer=?', (account, peer)).fetchone():
            raise ValueError('Use the confirmed pitch order for this customer')
        row = (f'telegram:{peer}:{order_mid}',)
    if not row or worker.closed(db, peer):
        raise ValueError('An unpaid confirmed order with this private customer is required')
    for table in ('stars_orders', 'sbp_handoffs'):
        if db.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?', ('table', table)).fetchone():
            if db.execute(f'SELECT 1 FROM {table} WHERE account=? AND (order_id=? OR (peer=? AND evidence=?))',
                          (account, order_id, peer, row[0])).fetchone():
                raise ValueError('Payment route already reserved; review manually, do not resend')
    return row[0]


def _reserve(db, account, bot, peer, order_id, mid, rub, order_mid):
    with db:
        db.execute('BEGIN IMMEDIATE')
        evidence = _order(db, account, peer, order_id, mid, order_mid)
        db.execute('''CREATE TABLE IF NOT EXISTS sbp_handoffs(account INTEGER NOT NULL, bot_id INTEGER,
            order_id TEXT NOT NULL, peer INTEGER NOT NULL, evidence TEXT NOT NULL, request_mid INTEGER NOT NULL,
            rub TEXT NOT NULL, sent_mid INTEGER, PRIMARY KEY(account,order_id), UNIQUE(account,peer,evidence),
            UNIQUE(account,peer,request_mid))''')
        db.execute('INSERT INTO sbp_handoffs VALUES(?,?,?,?,?,?,?,NULL)', (account, bot, order_id, peer, evidence, mid, rub))


async def command(args, root, cfg, make_client):
    account = cfg['account']
    with closing(worker.database(root / 'jobs.sqlite')) as db:
        worker.check_owner(db, account)
        if worker.setting(db, 'account') != account:
            raise ValueError('Initialized owner-bound concierge database required')
        if args.operation == 'sbp-setup':
            return _setup(root, account)
        if args.operation != 'sbp-send':
            raise ValueError('Unknown SBP operation')
        peer, mid = _id(args.peer_id), _id(args.request_mid)
        bot = _id(args.bot_id) if args.bot_id is not None else None
        order_id, rub = args.order_id, _amount(args.rub)
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', order_id) or mid >= 2**31 or account == peer:
            raise ValueError('Invalid order or receiver')
        order_mid = args.order_mid
        if order_mid is not None and (not 0 < order_mid <= mid or peer not in worker.configured(root, cfg)):
            raise ValueError('A manually enrolled customer and original inbound order are required')
        _order(db, account, peer, order_id, mid, order_mid)
        phone, bank = _details(root, account)
        confirm = f'{order_id} {peer} {mid} {rub}' + (f' {order_mid}' if order_mid is not None else '')
        if _secret('After reviewing the customer order and explicit SBP request, enter '
                   'ORDER_ID PEER_ID REQUEST_MID RUB (two decimals) and, if specified, ORDER_MID: ') != confirm:
            raise ValueError('Order, partner, request or RUB confirmation mismatch')
        reserved = False
        try:
            async with worker.connection(make_client, account) as client:
                target = await _target(client, peer, mid, order_mid)
                if order_mid is not None and peer not in worker.configured(root, cfg):
                    raise ValueError('Enrollment removed')
                _reserve(db, account, bot, peer, order_id, mid, rub, order_mid)
                reserved = True
                rid = secrets.randbelow(2**63 - 1) + 1
                result = await client(functions.messages.SendMessageRequest(
                    peer=target, reply_to=types.InputReplyToMessage(mid), no_webpage=True, noforwards=True,
                    random_id=rid, message=f'Оплата по СБП: {rub} RUB.\nБанк получателя: {bank}\nТелефон: {phone}'),
                    flood_sleep_threshold=0)
                sent_mid = _ack_id(result, rid)
                if sent_mid:
                    with db:
                        db.execute('UPDATE sbp_handoffs SET sent_mid=? WHERE account=? AND order_id=?', (sent_mid, account, order_id))
                    return {'state': 'accepted', 'receipt_review': 'manual'}
        except (Exception, SystemExit):
            if not reserved:
                raise ValueError('Private handoff unavailable; check order, recipient and free messaging') from None
        return {'state': 'delivery_unknown', 'receipt_review': 'manual', 'resend': False}
