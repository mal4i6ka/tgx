"""One solicited application to a fresh private dialog; never resend a reservation.

The caller owns the tgx session and supplies a candidate from find() on its
approved sources, its approved offer, current profile exclusions and a bound
worker DB outside a transaction. A reservation is durable before dispatch.
"""

import re
import secrets
import time
from urllib.parse import urlsplit

from telethon import errors, functions, types

from tgx_concierge_delivery import private_customer
from tgx_prospect_finder import parse_post, public_broadcast
from tgx_source_policy import source_status


_KINDS = {'carousel', 'slides', 'email'}
_FIELDS = ('source', 'source_mid', 'posted_at', 'brief_hash', 'handle', 'kind', 'summary')
_USERNAME = re.compile(r'[a-zA-Z][a-zA-Z0-9_]{2,31}\Z')
_RECEIPT_WINDOW = 300  # Do not credit a human copying this text hours or days later.


def _result(state, peer=None, **fields):
    return {'state': state, **({'peer': peer} if peer is not None else {}), **fields}


def _body(candidate, offer):
    kind = candidate['kind']
    summary = candidate['summary']
    if kind not in _KINDS or offer['kind'] != kind or not summary:
        return None
    # parse_post generates the summary from scoped quantities and fixed labels.
    if not all(offer[key].strip() for key in ('id', 'intro', 'price')):
        return None
    url = offer['url']
    parts = urlsplit(url)
    if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
            or any(c.isspace() or not c.isprintable() for c in url)):
        return None
    text = (f'Здравствуйте! Откликаюсь на ваше объявление ({summary}).\n\n'
            f'{offer["intro"]}\nПример: {url}\nСтоимость: {offer["price"]}')
    return text if len(text) <= 900 else None


def _protected(db, peer):
    # Also protect removed enrollments and historical conversations whose
    # Telegram messages have since been deleted. The DB is bound to one account.
    return db.execute('''SELECT 1 FROM baseline WHERE peer=?1
        UNION ALL SELECT 1 FROM enrolled WHERE peer=?1
        UNION ALL SELECT 1 FROM closed WHERE peer=?1
        UNION ALL SELECT 1 FROM progress WHERE peer=?1
        UNION ALL SELECT 1 FROM decisions WHERE peer=?1
        UNION ALL SELECT 1 FROM pending_terms WHERE peer=?1
        UNION ALL SELECT 1 FROM reply_outbox WHERE peer=?1 LIMIT 1''', (peer,)).fetchone() is not None


def _guard(db, account, peer, c, blocked, now, limit, gap):
    owner = db.execute("SELECT value FROM settings WHERE key='account'").fetchone()
    if owner != (account,):
        return _result('skipped', reason='account_mismatch')
    if db.execute('''SELECT 1 FROM pitches WHERE account=? AND
            (peer=? OR (source=? AND source_mid=?) OR brief_hash=?) LIMIT 1''',
            (account, peer, c['source'], c['source_mid'], c['brief_hash'])).fetchone():
        return _result('duplicate', peer)
    if peer == account or peer in blocked or _protected(db, peer):
        return _result('skipped', peer, reason='protected_peer')
    recent, last = db.execute('''SELECT count(CASE WHEN at>? THEN 1 END), max(at) FROM
        (SELECT max(created,coalesce(sent_at,created)) AS at FROM pitches WHERE account=?)''',
        (now - 86400, account)).fetchone()
    if recent >= limit:
        return _result('cap', peer)
    if last is not None and now - last < gap:
        return _result('cooldown', peer)
    return None


def _active_user(entity, handle, peer):
    return (private_customer(entity) and entity.id == peer and entity.access_hash is not None
            and not any((entity.min, entity.contact, entity.mutual_contact, entity.close_friend,
                         entity.restricted, entity.send_paid_messages_stars, entity.contact_require_premium))
            and ((entity.username or '').lower() == handle.lower() or any(
                alias.active and alias.username.lower() == handle.lower() for alias in entity.usernames or [])))


def _ack_id(response, rid):
    if isinstance(response, types.UpdateShortSentMessage):
        return response.id
    for update in getattr(response, 'updates', ()):
        if isinstance(update, types.UpdateMessageID) and update.random_id == rid:
            return update.id
    return None


async def _verify(client, db, account, target, body, created, mid=None, *, album=False):
    peer = target.user_id
    if mid is None:
        messages = await client.get_messages(target, limit=40)
    else:
        messages = [await client.get_messages(target, ids=mid)]
    matches = []
    for m in messages:
        if (not isinstance(m, types.Message) or not (m.id > 0 and m.out and m.date)
                or (mid is not None and m.id != mid) or not isinstance(m.peer_id, types.PeerUser)
                or m.peer_id.user_id != peer or m.message != body or m.reply_to
                or (not (m.grouped_id and m.photo) if album else bool(m.media))
                or m.fwd_from or m.via_bot_id or m.edit_date or m.from_scheduled or m.post
                or (m.from_id is not None and not (isinstance(m.from_id, types.PeerUser)
                                                   and m.from_id.user_id == account))):
            continue
        at = int(m.date.timestamp())
        if created <= at <= created + _RECEIPT_WINDOW:
            matches.append((m.id, at))
    if len(matches) != 1:
        return _result('review', peer)
    mid, at = matches[0]
    with db:
        db.execute("""UPDATE pitches SET state='sent',sent_mid=?,sent_at=?
            WHERE account=? AND peer=? AND state IN ('reserved','review')""", (mid, at, account, peer))
    return _result('sent', peer, mid=mid)


async def _same_account(client, account):
    me = await client.get_me(input_peer=True)  # Cached by the authenticated worker connection.
    return isinstance(me, types.InputPeerUser) and me.user_id == account


async def apply(client, db, account, candidate, offer, *, daily_limit: int, min_gap: int, blocked: set[int]) -> dict:
    """Recheck the actual ad, intended human, free access, history and capacity before sending."""
    if db.in_transaction:
        raise ValueError('application requires an independently committable reservation')
    if type(daily_limit) is not int or daily_limit < 0 or type(min_gap) is not int or min_gap < 0:
        raise ValueError('invalid application limits')
    peer = candidate.get('peer_id')
    if (not all(type(v) is int and 0 < v < 2**63 for v in (account, peer, candidate.get('source_id')))
            or not all(_USERNAME.fullmatch(candidate[k]) for k in ('source', 'handle'))
            or type(candidate['source_mid']) is not int or not 0 < candidate['source_mid'] < 2**31):
        return _result('skipped', reason='invalid_candidate')
    guard = _guard(db, account, peer, candidate, blocked, int(time.time()), daily_limit, min_gap)
    if guard:
        return guard
    body = _body(candidate, offer)
    if body is None:
        return _result('skipped', peer, reason='offer_or_summary')
    if not await _same_account(client, account):
        return _result('skipped', reason='account_mismatch')

    try:
        channel = await client.get_entity('@' + candidate['source'])
        if not public_broadcast(channel, candidate['source']) or channel.id != candidate['source_id']:
            return _result('skipped', peer, reason='source_changed')
        status = await source_status(client, channel)
        if status != 'eligible':
            return _result('skipped', peer, reason='source_' + status)
        user = await client.get_entity('@' + candidate['handle'])
        if not _active_user(user, candidate['handle'], peer):
            return _result('skipped', peer, reason='recipient_changed_or_ineligible')
        target = types.InputPeerUser(peer, user.access_hash)
        requirements = await client(functions.users.GetRequirementsToContactRequest(
            [types.InputUser(peer, user.access_hash)]), flood_sleep_threshold=0)
        if len(requirements) != 1 or not isinstance(requirements[0], types.RequirementToContactEmpty):
            return _result('skipped', peer, reason='contact_requirement')
        msg = await client.get_messages(channel, ids=candidate['source_mid'])
        if (not isinstance(msg, types.Message) or not isinstance(msg.peer_id, types.PeerChannel)
                or msg.peer_id.channel_id != channel.id or msg.id != candidate['source_mid']):
            return _result('skipped', peer, reason='post_missing')
        current = parse_post(msg, candidate['source'])
        if current is None or any(current[key] != candidate[key] for key in _FIELDS):
            return _result('skipped', peer, reason='post_changed')
        if await client.get_messages(target, limit=1):
            return _result('skipped', peer, reason='prior_history')
    except errors.FloodError:
        raise  # The worker persists the account-wide backoff.
    except (ValueError, errors.BadRequestError, errors.ForbiddenError) as exc:
        return _result('skipped', peer, reason=type(exc).__name__)

    rid = secrets.randbelow(2**63 - 1) + 1
    with db:
        db.execute('BEGIN IMMEDIATE')
        created = int(time.time())
        guard = _guard(db, account, peer, candidate, blocked, created, daily_limit, min_gap)
        if guard:
            return guard
        db.execute('''INSERT INTO pitches(account,peer,source,source_mid,brief_hash,kind,creative,
            case_url,price,body,state,random_id,created) VALUES(?,?,?,?,?,?,?,?,?,?,'reserved',?,?)''',
            (account, peer, candidate['source'], candidate['source_mid'], candidate['brief_hash'],
             candidate['kind'], offer['id'], offer['url'], offer['price'], body, rid, created))

    # Even cancellation, process death or a refused RPC must not unlock a resend.
    # No Stars authorization, link preview, attachment, buttons or parse mode.
    try:
        response = await client(functions.messages.SendMessageRequest(
            peer=target, message=body, no_webpage=True, random_id=rid), flood_sleep_threshold=0)
        result = await _verify(client, db, account, target, body, created, _ack_id(response, rid))
        if result['state'] == 'sent':
            return result
    except errors.FloodError:
        raise
    except (errors.RPCError, OSError, EOFError, ValueError):
        pass  # Ambiguous. Only reconcile() may promote it; apply() never retries.
    with db:
        db.execute("UPDATE pitches SET state='review' WHERE account=? AND peer=? AND state='reserved'", (account, peer))
    return _result('review', peer)


async def reconcile(client, db, account, peer) -> dict:
    """Read Telegram history by pinned peer ID. Only a verified receipt changes local state."""
    if db.in_transaction:
        raise ValueError('reconciliation requires an independent transaction')
    row = db.execute('SELECT state,body,created,sent_mid,kind,creative FROM pitches WHERE account=? AND peer=?',
                     (account, peer)).fetchone()
    if row is None:
        return _result('skipped', peer, reason='no_reservation')
    state, body, created, mid, kind, creative = row
    if state not in ('reserved', 'review'):
        return _result(state, peer, mid=mid)
    if not await _same_account(client, account):
        return _result('skipped', reason='account_mismatch')
    try:
        target = await client.get_input_entity(types.PeerUser(peer))
        if isinstance(target, types.InputPeerUser) and target.user_id == peer:
            return await _verify(client, db, account, target, body, created,
                                 album=kind=='reviewed' and creative=='operator-album')
    except errors.FloodError:
        raise
    except (ValueError, errors.RPCError, OSError, EOFError):
        pass
    return _result('review', peer)
