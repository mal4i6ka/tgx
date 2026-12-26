"""Poll only authorized inbound private conversations; keep cursor and outbox on disk."""

import asyncio
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from telethon import errors, types

import tgx_concierge_delivery as delivery
import tgx_concierge_policy as policy


PRODUCT = re.compile(r'\b(?:карусел|карточ[кек]|презентаци|рассылк|слайд|баннер|инфографик|в[её]рстк|figma|figjam|шаблон|листовк|newsletter|carousel|slide deck)', re.I)
REQUEST = re.compile(r'\b(?:нуж(?:ен|на|ны|но)|ищ(?:у|ем)|заказ(?:ать|чик)|можете (?:сделать|оформить)|сможете|сколько (?:будет )?стоит|по (?:вашему|твоему) отклику|откликались|ищем подряд|we (?:need|are looking)|can you design)\b', re.I)
HIRING = re.compile(r'\b(?:отклик|заявк|ваканси|подбор|кандидат|собеседован|нанима|application\b|applicant\b|vacancy\b|interview\b|hiring\b|job opening\b)', re.I)


def classify_new(text, campaigns):
    text = text.casefold().replace('ё', 'е')
    if any(p.search(text) for p in (policy.PERSONAL, policy.PROMO, policy.SELLER, policy.STOP)):
        return None
    if HIRING.search(text):
        matches = [c['name'] for c in campaigns if c['name'].strip() and re.search(
            r'(?<!\w)' + re.escape(c['name'].casefold().replace('ё', 'е')) + r'(?!\w)', text)]
        if len(matches) == 1:
            return matches[0]
    if PRODUCT.search(text) and REQUEST.search(text):
        return 'new_job'
    return None


def database(path):
    # sqlite3 otherwise creates a file readable by other users under a typical umask.
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    db = sqlite3.connect(path)
    try:
        db.executescript('''CREATE TABLE IF NOT EXISTS progress(peer INTEGER PRIMARY KEY, done INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS baseline(peer INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS enrolled(peer INTEGER PRIMARY KEY, kind TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS closed(peer INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS decisions(peer INTEGER,mid INTEGER,state TEXT,reason TEXT,at INTEGER NOT NULL, PRIMARY KEY(peer,mid));
            CREATE TABLE IF NOT EXISTS pending_terms(peer INTEGER,mid INTEGER,digest BLOB NOT NULL, PRIMARY KEY(peer,mid));
            CREATE INDEX IF NOT EXISTS decisions_by_time ON decisions(at,state);''')
        delivery.ensure_schema(db)
        from tgx_prospect import ensure_schema
        ensure_schema(db)
        return db
    except BaseException:
        db.close()
        raise


def setting(db, key):
    row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row[0] if row else None


def put_setting(db, key, value):
    db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, int(value)))


class AccountMismatch(PermissionError):
    pass


def check_owner(db, account, *, verified=False):
    owner = setting(db, 'account')
    if type(account) is not int or not 0 < account < 2**63 or (owner is not None and owner != account):
        raise AccountMismatch('concierge database/config account mismatch')
    if owner is None:
        for table in ('settings', 'progress', 'closed', 'decisions', 'enrolled', 'baseline', 'reply_outbox', 'pending_terms', 'pitches'):
            if db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
                raise AccountMismatch('existing concierge database has no verified account binding')
        if verified:
            with db:
                db.execute("INSERT INTO settings VALUES('account',?)", (account,))


def event(name, **data):
    print(json.dumps({'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                      'event': name, **data}, ensure_ascii=False), flush=True)


def finish(db, peer, mid, state, reason='', *, declined=False):
    with db:
        db.execute('INSERT OR REPLACE INTO decisions VALUES(?,?,?,?,?)',
                   (peer, mid, state, reason, int(time.time())))
        if declined or (state == 'ignore' and reason == 'closed or declined conversation'):
            db.execute('INSERT OR IGNORE INTO closed VALUES(?)', (peer,))
        advance(db, peer, mid)
        db.execute('DELETE FROM pending_terms WHERE peer=? AND mid=?', (peer, mid))
    if state in ('sent', 'review'):
        event(state, peer=peer, mid=mid, reason=reason)


def advance(db, peer, mid):
    db.execute('INSERT INTO progress VALUES(?,?) ON CONFLICT(peer) DO UPDATE SET done=max(done,excluded.done)',
               (peer, mid))


def capped(db, peer, now, *, retry_mid=None):
    # Outstanding intents reserve slots too: an unavailable receipt is not proof
    # that the other end did not receive the message.
    total, personal = db.execute('''SELECT count(*), count(CASE WHEN peer=? THEN 1 END) FROM (
        SELECT peer FROM decisions WHERE state='sent' AND at>=?
        UNION ALL SELECT peer FROM reply_outbox WHERE
            (status IN ('pending','accepted') AND (? IS NULL OR (attempts>0 AND (peer,mid)<>(?,?))))
            OR (status='review' AND first_attempt>=?))''',
                                 (peer, now - 86400, retry_mid, peer, retry_mid, now - 86400)).fetchone()
    return total >= 30 or personal >= 6


@asynccontextmanager
async def connection(make_client, account):
    try:
        client = await make_client(receive_updates=False)
    except SystemExit as exc:  # tgx's session contention/credential diagnostic
        raise RuntimeError('could not open tgx session') from exc
    try:
        client.flood_sleep_threshold = 0
        me = await client.get_me()
        if not me or me.bot or me.id != account:
            raise AccountMismatch('Telegram session/config account mismatch')
        yield client
    finally:
        await client.disconnect()


def configured(root, settings):
    result = {}
    for key, profile in json.loads((root / 'profiles.json').read_text(encoding='utf-8')).items():
        peer = int(key)
        # A missing cursor is never permission to reply to old messages. Zero is
        # an explicit floor, e.g. a genuinely empty dialog at enrollment time.
        if (str(peer) != key or not 0 < peer < 2**63 or type(profile.get('floor')) is not int
                or not 0 <= profile['floor'] < 2**31):
            raise ValueError('invalid concierge peer or missing enrollment floor')
        result[peer] = {**settings['defaults'], **profile, 'model': settings['model']}
    return result


def profiles(db, settings, known):
    for peer,mid,kind,url,price in db.execute("SELECT peer,sent_mid,kind,case_url,price FROM pitches WHERE account=? AND state='sent' AND sent_mid>0",(settings.get('account'),)):
        if kind == 'reviewed':
            # Bespoke applications have no pre-approved rate or canned replies.
            known[peer] = {'kind':kind,'floor':mid,'model':False}
        else:
            known.setdefault(peer,{**settings['defaults'],'kind':kind,'case':url,'price':price,'floor':mid,'model':settings['model']})
    if settings['discover'] is True:
        campaigns = {c['name']: c for c in settings['campaigns']}
        for peer, kind in db.execute('SELECT peer,kind FROM enrolled'):
            if peer in known:
                continue
            campaign = campaigns.get(kind)
            if kind == 'new_job':
                fields = {'kind': 'new_job'}
            elif campaign is not None:
                fields = campaign
            else:
                continue  # Removing a campaign revokes its auto-enrolled peers.
            known[peer] = {**settings['defaults'], **fields, 'floor': 0, 'model': settings['model']}
    return known


def direct(message):
    return (isinstance(message, types.Message) and not message.fwd_from and not message.via_bot_id
            and (not message.media or isinstance(message.media, types.MessageMediaWebPage)))


async def discover(db, client, known, campaigns):
    now = int(time.time())
    since = setting(db, 'discover')
    with db:
        for folder in (0, 1):
            async for dialog in client.iter_dialogs(folder=folder):
                if since is not None and dialog.date and dialog.date.timestamp() < since - 180:
                    if dialog.pinned:
                        continue
                    break
                if not delivery.private_customer(dialog.entity):
                    continue
                peer = dialog.id
                if since is None or dialog.entity.contact or dialog.entity.mutual_contact:
                    db.execute('INSERT OR IGNORE INTO baseline VALUES(?)', (peer,))
                    continue
                if peer in known or db.execute('SELECT 1 FROM baseline WHERE peer=?', (peer,)).fetchone():
                    continue
                if db.execute("SELECT 1 FROM pitches WHERE peer=? AND kind='reviewed'",(peer,)).fetchone():
                    continue  # Do not auto-enroll before the custom pitch receipt is reconciled.
                msg = dialog.message
                if not direct(msg) or msg.out:
                    continue
                kind = classify_new(msg.raw_text or '', campaigns)
                if kind and db.execute('INSERT OR IGNORE INTO enrolled VALUES(?,?)', (peer, kind)).rowcount:
                    advance(db, peer, msg.id - 1)
        put_setting(db, 'discover', now)


def cursor(db, peer, profile):
    row = db.execute('SELECT done FROM progress WHERE peer=?', (peer,)).fetchone()
    return max(profile['floor'], row[0] if row else 0)


def closed(db, peer):
    return db.execute('SELECT 1 FROM closed WHERE peer=?', (peer,)).fetchone() is not None


async def read_inbox(db, client, peer, profile, manual):
    floor = cursor(db, peer, profile)
    user = await client.get_entity(types.PeerUser(peer))
    if (not delivery.private_customer(user) or user.id != peer or user.min or user.access_hash is None
            or (not manual and (user.contact or user.mutual_contact))):
        return None
    target = types.InputPeerUser(peer, user.access_hash)
    latest = await client.get_messages(target, limit=1)
    if not latest or latest[0].id <= floor:
        return None
    msg = latest[0]
    if not isinstance(msg.peer_id, types.PeerUser) or msg.peer_id.user_id != peer:
        raise ValueError('unexpected dialog in history')
    if not isinstance(msg, types.Message):
        finish(db, peer, msg.id, 'review', 'non-direct')
        return None
    if msg.out:
        finish(db, peer, msg.id, 'ignore', 'outgoing-latest')
        return None
    if time.time() - msg.date.timestamp() < 8:
        return None
    if not direct(msg):
        finish(db, peer, msg.id, 'review', 'non-direct')
        return None
    recent = await client.get_messages(target, limit=12)
    if not recent or recent[0].id != msg.id:
        return None
    if any(not isinstance(m.peer_id, types.PeerUser) or m.peer_id.user_id != peer for m in recent):
        raise ValueError('unexpected dialog in history')
    history = [{'id': m.id, 'out': bool(m.out), 'text': (m.raw_text or '')[:2401],
                'media': not direct(m), 'seen': m.id <= floor}
               for m in reversed(recent) if isinstance(m, types.Message)]
    return peer, msg.id, profile, history


async def collect(db, client, known, manual):
    items = []
    for peer, profile in known.items():
        if closed(db, peer) or db.execute("SELECT 1 FROM reply_outbox WHERE peer=? AND status IN ('pending','accepted')", (peer,)).fetchone():
            continue
        try:
            item = await read_inbox(db, client, peer, profile, peer in manual)
        except ValueError:
            event('unresolved_peer', peer=peer)
            continue
        except errors.RPCError as exc:
            if exc.code not in (400, 403, 404, 406):
                raise
            event('unresolved_peer', peer=peer, error=type(exc).__name__)
            continue
        if item:
            items.append(item)
    return items


def recover_decisions(db):
    # The outbox and inbox deliberately commit separately. If the process died
    # between commits, recover verified deliveries (including declines and caps).
    rows = db.execute('''SELECT o.peer,o.mid,o.text,o.status,o.reason FROM reply_outbox o
        LEFT JOIN decisions d ON d.peer=o.peer AND d.mid=o.mid WHERE d.mid IS NULL
        AND o.status NOT IN ('pending','accepted')''').fetchall()
    for peer, mid, text, state, reason in rows:
        finish(db, peer, mid, state, reason or '', declined=state == 'sent' and text == policy.DECLINE)


async def dispatch(db, client, peer, mid, answer, profile, allowed, *, manual, retry=False):
    key = (peer, mid)
    digest = hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).digest()
    if retry:
        # Legacy intents have no fingerprint; their durable text and random ID
        # are still authoritative. For new intents never retry superseded terms.
        stored = db.execute('SELECT digest FROM pending_terms WHERE peer=? AND mid=?', key).fetchone()
    else:
        with db:
            db.execute('INSERT OR REPLACE INTO pending_terms VALUES(?,?,?)', (*key, digest))
        stored = None

    def refusal():
        if not allowed():
            return 'no longer authorized'
        if stored is not None and stored[0] != digest:
            return 'profile terms changed'
        if capped(db, peer, int(time.time()), retry_mid=mid):
            return 'rate-cap'
        return None

    try:
        state = await delivery.deliver(client, db, peer, mid, answer, refusal=refusal, manual=manual)
    except errors.FloodError:
        raise
    except (delivery.DeliveryPending, errors.RPCError, OSError, EOFError) as exc:
        event('send_retry', peer=peer, mid=mid, error=type(exc).__name__)
        return
    row = db.execute('SELECT reason FROM reply_outbox WHERE peer=? AND mid=?', key).fetchone()
    finish(db, peer, mid, state, (row[0] if row else 'invalid reply') or '',
           declined=state == 'sent' and answer == policy.DECLINE)


async def cycle(root, settings, make_client, db, *, session=None, classify=None):
    """A monitor may lend its verified session without opening a second connection."""
    session = session or connection
    account = settings['account']
    def authorized(peer, mid, expected):
        if closed(db, peer):
            return False
        profile = profiles(db, settings, configured(root, settings)).get(peer)
        return profile == expected and profile is not None and mid > cursor(db, peer, profile)

    async with session(make_client, account) as client:
        check_owner(db, account, verified=True)
        manual = configured(root, settings)
        # An explicit enrollment must not turn back into implicit discovery when
        # removed, even when the peer first came in through discovery.
        with db:
            db.executemany('INSERT OR IGNORE INTO baseline VALUES(?)', ((p,) for p in manual))
            db.executemany('DELETE FROM enrolled WHERE peer=?', ((p,) for p in manual))
            if settings['discover'] is not True:
                db.execute("DELETE FROM settings WHERE key='discover'")
        if settings['discover'] is True:
            await discover(db, client, profiles(db, settings, manual.copy()), settings['campaigns'])
        known = profiles(db, settings, manual.copy())
        recover_decisions(db)
        for peer, mid, text in delivery.pending(db):
            profile = known.get(peer)
            if not authorized(peer, mid, profile):
                with db:
                    db.execute("UPDATE reply_outbox SET status='review',reason='no longer authorized' WHERE peer=? AND mid=?", (peer, mid))
                finish(db, peer, mid, 'review', 'no longer authorized')
                continue
            await dispatch(db, client, peer, mid, text, profile, lambda: authorized(peer, mid, profile),
                           manual=peer in manual, retry=True)
        items = await collect(db, client, known, manual)
        from tgx_promo import scan as scan_promo
        await scan_promo(root,db,client,account,event)

    # Do not hold the shared tgx session lock while running local inference.
    for peer, mid, profile, history in items:
        try:
            if classify is None:
                action, value = await asyncio.to_thread(policy.decide, profile, history)
            else:
                action, value = await asyncio.to_thread(policy.decide, profile, history, classify=classify)
        except (ValueError, OSError, RuntimeError, KeyError) as exc:
            event('policy_retry', peer=peer, mid=mid, error=type(exc).__name__)
            continue
        if not authorized(peer, mid, profile):
            continue
        if action == 'send':
            if capped(db, peer, int(time.time())):
                finish(db, peer, mid, 'review', 'rate-cap')
                continue
            async with session(make_client, account) as client:
                await dispatch(db, client, peer, mid, value, profile, lambda: authorized(peer, mid, profile),
                               manual=peer in manual)
        elif action in ('ignore', 'review'):
            finish(db, peer, mid, action, value[:120])
        else:
            raise RuntimeError('invalid concierge policy action')
    from tgx_prospect import enabled, tick
    if enabled(root,account) or db.execute('SELECT 1 FROM pitches WHERE account=? LIMIT 1',(account,)).fetchone():
        async with session(make_client,account) as client:
            await tick(root,account,client,db,manual,event)
    with db:
        put_setting(db, 'last_ok', time.time())
    return len(known)


async def run(root: Path, settings: dict, make_client, *, once: bool, interval: int = 75):
    with os.fdopen(os.open(root / 'agent.lock', os.O_RDWR | os.O_CREAT, 0o600), 'r+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('another concierge worker is running') from exc
        with closing(database(root / 'jobs.sqlite')) as db:
            check_owner(db, settings['account'])
            event('started')
            ready = False
            while True:
                delay = interval
                try:
                    until = setting(db, 'flood_until') or 0
                    if until > time.time():
                        delay = until - int(time.time()) + 1
                    else:
                        count = await asyncio.wait_for(cycle(root, settings, make_client, db), 150)
                        if not ready:
                            event('ready', profiles=count, interval=interval)
                            ready = True
                except errors.FloodError as exc:
                    delay = max(interval, getattr(exc, 'seconds', 0) + 2)
                    # get_me may itself hit FloodWait before ownership is verified.
                    if setting(db, 'account') is not None:
                        with db:
                            put_setting(db, 'flood_until', time.time() + delay)
                    event('flood_wait', seconds=delay)
                except AccountMismatch:
                    raise
                except Exception as exc:
                    db.rollback()
                    event('scan_error', error=type(exc).__name__)
                    if once:
                        raise
                if once:
                    return
                await asyncio.sleep(delay)
