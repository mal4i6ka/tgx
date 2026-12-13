"""Resumable, read-only polling of selected dialogs and opt-in new private chats."""
import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing

from telethon import errors, types, utils


def emit(event, **fields):
    print(json.dumps({'event': event, **fields}, ensure_ascii=False), flush=True)


async def scan_peer(client, db, account, entity, text):
    peer = utils.get_peer_id(entity)
    key = (account, peer)
    row = db.execute('SELECT last FROM cursors WHERE account=? AND peer=?', key).fetchone()
    if row is None:
        latest = await client.get_messages(entity, limit=1)
        with db:
            db.execute('INSERT OR IGNORE INTO cursors VALUES (?,?,?)', (*key, latest[0].id if latest else 0))
        return
    # Ascending order + min_id: a large backlog resumes after the last emitted
    # message rather than skipping to the newest page. Bound work per dialog.
    async for msg in client.iter_messages(entity, min_id=row[0], reverse=True, limit=100):
        with db:
            moved = db.execute('UPDATE cursors SET last=? WHERE account=? AND peer=? AND last<?',
                               (msg.id, *key, msg.id)).rowcount
            if moved and not msg.out:
                fields = {'peer_id': peer, 'message_id': msg.id}
                sender = getattr(msg, 'sender', None) or entity
                if isinstance(sender, types.User) and sender.id == peer and sender.username:
                    fields['username'] = sender.username
                if text:
                    fields['text'] = msg.raw_text or ''
                emit('message', **fields)


def new_dialog_schema(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS dm_seen(account INTEGER,peer INTEGER,PRIMARY KEY(account,peer));
                        CREATE TABLE IF NOT EXISTS dm_cursor(account INTEGER PRIMARY KEY,since INTEGER NOT NULL);''')


async def scan_new(client, db, account, text):
    started = int(time.time())
    row = db.execute('SELECT since FROM dm_cursor WHERE account=?', (account,)).fetchone()
    baseline = []
    for folder in (0, 1):
        async for dialog in client.iter_dialogs(folder=folder):
            if row and dialog.date and dialog.date.timestamp() < row[0]:
                if dialog.pinned:
                    continue
                break
            u = dialog.entity
            if not isinstance(u, types.User) or u.bot or u.is_self or u.deleted or u.support or u.id == 777000:
                continue
            if row is None:
                baseline.append((account, u.id))
                continue
            if db.execute('SELECT 1 FROM dm_seen WHERE account=? AND peer=?', (account, u.id)).fetchone():
                continue
            msg = dialog.message
            if not msg or msg.out or msg.action:
                msg = None
                async for candidate in client.iter_messages(u):
                    if candidate.date.timestamp() < row[0]:
                        break
                    if not candidate.out and not candidate.action:
                        msg = candidate
                        break
            if msg:
                with db:
                    if db.execute('INSERT OR IGNORE INTO dm_seen VALUES(?,?)', (account,u.id)).rowcount:
                        emit('new_dialog', peer_id=u.id, message_id=msg.id,
                             **({'username':u.username} if u.username else {}),
                             **({'text':msg.raw_text or ''} if text else {}))
    with db:
        db.executemany('INSERT OR IGNORE INTO dm_seen VALUES(?,?)', baseline)
        db.execute('INSERT OR REPLACE INTO dm_cursor VALUES(?,?)',(account,started-180))


async def watch(args, data, connect, resolve, peer_error):
    if args.interval < 1:
        raise SystemExit('--interval должен быть положительным')
    include_new = getattr(args, 'new_dialogs', False)
    if not args.peers and not include_new:
        raise SystemExit('Нужен PEER или --new-dialogs')
    data.mkdir(parents=True, exist_ok=True)
    path = data / 'watch.sqlite3'
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    peers = list(dict.fromkeys(args.peers))
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS cursors (account INTEGER, peer INTEGER, last INTEGER NOT NULL, PRIMARY KEY(account,peer))')
        if include_new:
            new_dialog_schema(db)
        total = len(peers) + int(include_new)
        while True:
            delay = args.interval
            checked = 0
            try:
                client = await asyncio.wait_for(connect(), 45)
                try:
                    client.flood_sleep_threshold = 0
                    me = await asyncio.wait_for(client.get_me(), 30)
                    if not me:
                        raise SystemExit('Сначала выполните tgx auth для этого TGX_HOME')
                    for name in peers:
                        try:
                            entity = await asyncio.wait_for(resolve(client, name), 30)
                            await asyncio.wait_for(scan_peer(client, db, me.id, entity, args.text), 45)
                            checked += 1
                        except (errors.FloodWaitError, errors.UnauthorizedError):
                            raise
                        except (errors.RPCError, OSError, asyncio.TimeoutError, peer_error) as exc:
                            emit('error', peer=name, reason=type(exc).__name__)
                    if include_new:
                        await asyncio.wait_for(scan_new(client,db,me.id,args.text),90)
                        checked += 1
                finally:
                    await client.disconnect()
            except errors.FloodWaitError as exc:
                delay = max(delay, exc.seconds + 1)
                emit('error', reason='FloodWait', retry_seconds=delay)
            except (OSError, asyncio.TimeoutError) as exc:
                emit('error', reason=type(exc).__name__)
            except SystemExit as exc:
                # make_client reports a busy session or failed handshake to the CLI.
                if not str(exc).startswith(('Telegram-сессия занята', 'Telegram не завершил MTProto', 'файл сессии занят')):
                    raise
                emit('error', reason=str(exc))
            emit('scan', checked=checked, total=total)
            if args.once:
                if checked != total:
                    raise SystemExit(1)
                return
            await asyncio.sleep(delay)
