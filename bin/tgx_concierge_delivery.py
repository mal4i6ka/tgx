"""Private, plain-text Telegram replies. One worker owns the Telethon session.

Use a SQLite connection outside an open transaction: intent and acceptance must
commit independently of the caller's inbox cursor. A successful send RPC is not
proof of delivery; only a retrieved same-dialog, same-parent reply is proof.
"""

import secrets
import time

from telethon import errors, functions, types


_HISTORY = 40
_MAX_SENDS = 3
_MAX_ERRORS = 5
_RETRY_WINDOW = 5 * 60  # Never depend on indefinite server-side random_id retention.


class DeliveryPending(RuntimeError):
    """Do not advance the inbox cursor; retry this same outbox key later."""


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS reply_outbox (
        peer INTEGER NOT NULL, mid INTEGER NOT NULL, text TEXT NOT NULL,
        random_id INTEGER NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
            ('pending','accepted','sent','superseded','review')),
        attempts INTEGER NOT NULL DEFAULT 0, first_attempt INTEGER,
        failures INTEGER NOT NULL DEFAULT 0, reason TEXT, verified_mid INTEGER,
        PRIMARY KEY (peer,mid)
    )""")
    db.commit()


def pending(db):
    return db.execute("""SELECT peer,mid,text FROM reply_outbox
        WHERE status IN ('pending','accepted') ORDER BY peer,mid""").fetchall()


def _finish(db, key, status, reason, verified_mid=None):
    with db:
        db.execute("""UPDATE reply_outbox SET status=?,reason=?,verified_mid=?
            WHERE peer=? AND mid=? AND status IN ('pending','accepted')""",
                   (status, reason, verified_mid, *key))
    return status


def private_customer(entity):
    # Telegram's service-notifications user is neither a bot nor a customer.
    return (isinstance(entity, types.User) and entity.id != 777000
            and not any((entity.bot, entity.is_self, entity.deleted, entity.support,
                         entity.scam, entity.fake)))


def _same_peer(value, peer):
    return isinstance(value, types.PeerUser) and value.user_id == peer


def _inspect(messages, peer, mid, text, attempted):
    if not messages:
        raise DeliveryPending('dialog history missing')
    if any(not _same_peer(getattr(m, 'peer_id', None), peer) for m in messages):
        return 'review', 'unexpected dialog in history', None
    if attempted:
        for m in messages:
            reply = getattr(m, 'reply_to', None)
            if (isinstance(m, types.Message) and m.id > mid and m.out
                    and m.message == text and m.media is None
                    and getattr(reply, 'reply_to_msg_id', None) == mid
                    and (reply.reply_to_peer_id is None or _same_peer(reply.reply_to_peer_id, peer))):
                return 'sent', 'verified by history', m.id
    last = messages[0]  # Telethon get_messages(limit=N) returns newest first.
    if last.id > mid:
        if attempted:
            return 'review', 'dialog advanced; earlier send unverified', None
        return 'superseded', 'newer dialog activity', None
    if last.id < mid:
        raise DeliveryPending('target absent from dialog history')
    if (not isinstance(last, types.Message) or last.out
            or (last.from_id is not None and not _same_peer(last.from_id, peer))):
        return 'review', 'target not an incoming private message', None
    if (last.fwd_from or last.via_bot_id or last.edit_date
            or (last.media and not isinstance(last.media, types.MessageMediaWebPage))):
        return 'review', 'non-direct or edited target', None
    if last.paid_message_stars or last.paid_suggested_post_stars or last.paid_suggested_post_ton:
        return 'review', 'paid message', None
    return None


async def deliver(client, db, peer: int, mid: int, text: str, *, refusal=None, manual=True) -> str:
    if (type(peer) is not int or not 0 < peer < 2**63 or type(mid) is not int
            or not 0 < mid < 2**31 or not isinstance(text, str) or not text.strip()
            or len(text.encode('utf-16-le')) > 8192):
        return 'review'
    key = (peer, mid)
    with db:
        db.execute("""INSERT INTO reply_outbox(peer,mid,text,random_id) VALUES (?,?,?,?)
            ON CONFLICT(peer,mid) DO NOTHING""", (*key, text, secrets.randbelow(2**63 - 1) + 1))
    text, rid, status, attempts, first, failures = db.execute("""SELECT text,random_id,status,
        attempts,first_attempt,failures FROM reply_outbox WHERE peer=? AND mid=?""", key).fetchone()
    if status not in ('pending', 'accepted'):
        return status

    def finish(status, reason, verified_mid=None):
        return _finish(db, key, status, reason, verified_mid)

    async def inspect(limit):
        messages = await client.get_messages(target, limit=limit)
        result = _inspect(messages, peer, mid, text, attempts)
        return finish(*result) if result else None

    try:
        try:
            user = await client.get_entity(types.PeerUser(peer))
        except ValueError:
            return finish('review', 'private recipient not resolvable')
        if (not private_customer(user) or user.id != peer or user.min or user.access_hash is None
                or (not manual and (user.contact or user.mutual_contact))):
            return finish('review', 'not a private human recipient')
        target = types.InputPeerUser(peer, user.access_hash)
        result = await inspect(_HISTORY if attempts else 1)
        if result:
            return result
        if status == 'accepted':
            raise DeliveryPending('send acknowledged but not yet retrievable')
        now = int(time.time())
        if attempts and (attempts >= _MAX_SENDS or not 0 <= now - first < _RETRY_WINDOW):
            return finish('review', 'uncertain send outside safe retry budget')
        if db.execute("""SELECT 1 FROM reply_outbox WHERE peer=? AND mid<>? AND attempts>0
                AND status IN ('pending','accepted','review') LIMIT 1""", key).fetchone():
            return finish('review', 'another send in this dialog is unresolved')
        if user.send_paid_messages_stars:
            return finish('review', 'recipient has a Stars price')
        requirements = await client(functions.users.GetRequirementsToContactRequest(
            [types.InputUser(peer, user.access_hash)]), flood_sleep_threshold=0)
        if len(requirements) != 1 or not isinstance(requirements[0], types.RequirementToContactEmpty):
            return finish('review', 'recipient requires payment or special access')
        # Re-read *after* the contact RPC, immediately before dispatch. Telegram
        # provides no compare-and-send primitive for the last-message ID.
        result = await inspect(_HISTORY if attempts else 1)
        if result:
            return result
        reason = refusal() if refusal is not None else None
        if reason:
            return finish('review', reason)
        now = int(time.time())
        if attempts and not 0 <= now - first < _RETRY_WINDOW:
            return finish('review', 'retry window expired during preflight')
        with db:
            updated = db.execute("""UPDATE reply_outbox SET attempts=attempts+1,
                first_attempt=COALESCE(first_attempt,?) WHERE peer=? AND mid=?
                AND status='pending' AND attempts=?""", (now, *key, attempts)).rowcount
        if not updated:
            raise DeliveryPending('outbox changed during preflight')
        attempts += 1
        try:
            await client(functions.messages.SendMessageRequest(
                peer=target, message=text, reply_to=types.InputReplyToMessage(mid),
                random_id=rid, no_webpage=True), flood_sleep_threshold=0)
        except errors.FloodError:
            # This RPC was explicitly refused, not ambiguous. Retain any
            # uncertainty/first_attempt belonging to a previous transport error.
            with db:
                db.execute("""UPDATE reply_outbox SET attempts=attempts-1,
                    first_attempt=CASE WHEN attempts=1 THEN NULL ELSE first_attempt END
                    WHERE peer=? AND mid=? AND status='pending' AND attempts=?""", (*key, attempts))
            raise
        except errors.RandomIdDuplicateError:
            pass  # Never allocate a new ID. From here on only reconcile history.
        with db:
            db.execute("UPDATE reply_outbox SET status='accepted' WHERE peer=? AND mid=? AND status='pending'", key)
        result = await inspect(_HISTORY)
        if result:
            return result
        raise DeliveryPending('reply not yet retrievable')
    except errors.FloodError:
        raise
    except (errors.RPCError, OSError, EOFError, DeliveryPending) as exc:
        reason = type(exc).__name__
        if isinstance(exc, errors.RPCError) and exc.code in (400, 402, 403, 404, 406):
            return finish('review', f'Telegram refusal: {reason}')
        with db:
            db.execute('UPDATE reply_outbox SET failures=failures+1,reason=? WHERE peer=? AND mid=?', (reason, *key))
        if failures + 1 >= _MAX_ERRORS:
            return finish('review', f'unverified after repeated errors: {reason}')
        raise
