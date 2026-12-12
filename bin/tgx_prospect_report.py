"""A reply is observed dialog activity, not acceptance. Only an operator records deals."""

import time

from telethon import errors, types

from tgx_concierge_delivery import private_customer


_PEERS_PER_REFRESH = 8
_MESSAGES_PER_PEER = 32
_VERIFIED = "state='sent' AND sent_mid>0 AND sent_at>0"
_ORDERED = "ordered_at IS NOT NULL AND length(trim(order_ref))>0"
_PAID = "paid_at IS NOT NULL AND length(trim(payment_ref))>0"


def _same_user(value, peer):
    return isinstance(value, types.PeerUser) and value.user_id == peer


def _human_reply(msg, peer):
    # Incoming private messages can omit from_id: the private peer is then the sender.
    return (isinstance(msg, types.Message) and not msg.out and not msg.post
            and (msg.from_id is None or _same_user(msg.from_id, peer))
            and not (msg.fwd_from or msg.via_bot_id or msg.via_business_bot_id or msg.offline)
            and msg.media is None and bool(msg.message) and not msg.message.isspace())


async def refresh(client, db, account):
    """Read one oldest-first page per due dialog. Return newly observed replies, no text."""
    db.execute('''CREATE TABLE IF NOT EXISTS prospect_reply_scan (
        account INTEGER NOT NULL, peer INTEGER NOT NULL, last_mid INTEGER NOT NULL,
        checked INTEGER NOT NULL, PRIMARY KEY(account,peer))''')
    rows = db.execute(f'''SELECT p.peer, p.sent_mid, p.sent_at, max(p.sent_mid, coalesce(s.last_mid,0))
        FROM pitches p LEFT JOIN prospect_reply_scan s USING(account,peer)
        WHERE p.account=? AND {_VERIFIED} AND p.reply_mid IS NULL
        ORDER BY s.checked, p.sent_at, p.peer LIMIT ?''', (account, _PEERS_PER_REFRESH)).fetchall()
    observed = 0
    for peer, sent_mid, sent_at, cursor in rows:
        # Rotate even inaccessible peers; never hold a SQLite transaction across network I/O.
        with db:
            db.execute('''INSERT INTO prospect_reply_scan VALUES(?,?,?,?)
                ON CONFLICT(account,peer) DO UPDATE SET checked=excluded.checked''',
                       (account, peer, cursor, time.time_ns()))
        try:
            user = await client.get_entity(types.PeerUser(peer))
        except (ValueError, errors.UserIdInvalidError, errors.PeerIdInvalidError):
            continue  # Session may lack an access hash for a now-inaccessible user.
        if not private_customer(user) or user.id != peer or user.min or user.access_hash is None:
            continue
        page = await client.get_messages(types.InputPeerUser(peer, user.access_hash),
                                         min_id=cursor, reverse=True, limit=_MESSAGES_PER_PEER)
        last = cursor
        reply = None
        for msg in page:
            if msg.id <= cursor or not _same_user(msg.peer_id, peer):
                continue
            last = max(last, msg.id)
            if _human_reply(msg, peer) and msg.date:
                at = int(msg.date.timestamp())
                if at >= sent_at:
                    reply = (msg.id, at)
                    break
        if last > cursor:
            with db:
                if reply:
                    observed += db.execute(f'''UPDATE pitches SET reply_mid=?, reply_at=?
                        WHERE account=? AND peer=? AND sent_mid=? AND {_VERIFIED} AND reply_mid IS NULL''',
                                           (*reply, account, peer, sent_mid)).rowcount
                db.execute('''UPDATE prospect_reply_scan SET last_mid=max(last_mid,?)
                    WHERE account=? AND peer=?''', (last, account, peer))
    return observed


def mark(db, account, peer, stage, evidence):
    """Manually confirm one outcome; never overwrite or emit a private evidence reference."""
    if stage not in ('order', 'paid'):
        raise ValueError('stage must be order or paid')
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError('a nonblank evidence reference is required')
    date, ref = ('ordered_at', 'order_ref') if stage == 'order' else ('paid_at', 'payment_ref')
    prerequisite = '' if stage == 'order' else f' AND {_ORDERED}'
    with db:
        changed = db.execute(f'''UPDATE pitches SET {date}=?, {ref}=? WHERE account=? AND peer=?
            AND {_VERIFIED} AND {date} IS NULL {prerequisite}''',
                             (int(time.time()), evidence.strip(), account, peer)).rowcount
        if not changed:
            row = db.execute(f'''SELECT {_ORDERED} FROM pitches
                WHERE account=? AND peer=? AND {_VERIFIED}''', (account, peer)).fetchone()
            if row is None:
                raise ValueError('a verified sent pitch is required')
            if stage == 'paid' and not row[0]:
                raise ValueError('confirm an order before marking payment')
    return {'stage': stage, 'changed': bool(changed)}


def report(db, account):
    """Aggregate per dispatched creative and URL. Rates are fractions of verified sends."""
    rows = db.execute(f'''SELECT kind, creative, case_url,
        count(CASE WHEN state='reserved' THEN 1 END),
        count(CASE WHEN state='review' OR (state='sent' AND verified=0) THEN 1 END),
        sum(verified), count(CASE WHEN verified AND reply_mid>sent_mid AND reply_at>=sent_at THEN 1 END),
        count(CASE WHEN verified AND {_ORDERED} THEN 1 END),
        count(CASE WHEN verified AND {_ORDERED} AND {_PAID} THEN 1 END)
        FROM (SELECT *, CASE WHEN {_VERIFIED} THEN 1 ELSE 0 END AS verified FROM pitches WHERE account=?)
        GROUP BY kind, creative, case_url ORDER BY kind, creative, case_url''', (account,))
    return [dict(kind=kind, creative=creative, case_url=url, reserved=reserved, review=review,
                 sent=sent, replied=replied, ordered=ordered, paid=paid,
                 reply_rate=replied / sent if sent else None, order_rate=ordered / sent if sent else None)
            for kind, creative, url, reserved, review, sent, replied, ordered, paid in rows]
