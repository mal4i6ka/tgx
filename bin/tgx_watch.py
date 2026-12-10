"""Resumable, read-only polling of explicitly selected Telegram dialogs."""
import asyncio
import json
import os
import sqlite3
from contextlib import closing

from telethon import errors, utils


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
                if text:
                    fields['text'] = msg.raw_text or ''
                emit('message', **fields)


async def watch(args, data, connect, resolve, peer_error):
    if args.interval < 1:
        raise SystemExit('--interval должен быть положительным')
    data.mkdir(parents=True, exist_ok=True)
    path = data / 'watch.sqlite3'
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    peers = list(dict.fromkeys(args.peers))
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS cursors (account INTEGER, peer INTEGER, last INTEGER NOT NULL, PRIMARY KEY(account,peer))')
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
            emit('scan', checked=checked, total=len(peers))
            if args.once:
                if checked != len(peers):
                    raise SystemExit(1)
                return
            await asyncio.sleep(delay)
