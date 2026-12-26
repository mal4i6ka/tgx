"""Private Mini operator entry. Never receive secrets on argv or return message text in status."""
import asyncio
import base64
from contextlib import closing
import hashlib
import json
import os
import sys
import sqlite3
from pathlib import Path

sys.path.append('/usr/local/lib/mini-watch/monitor.pyz')
import orders
from orders import ROOT, STATUS, ENABLED, now, open_db


def receive():
    if ENABLED.exists() or not os.path.ismount(ROOT) or os.getuid()==0:
        raise RuntimeError('unsafe destination')
    files = json.load(sys.stdin.buffer)
    expected = {'config.json','profiles.json','hunt.json','promo.json','jobs.sqlite','side.sqlite','jobs.log','stars.log','since'}
    if set(files) not in (expected,expected|{'hunt.enabled'}):
        raise ValueError('unexpected payload')
    for name, data in files.items():
        orders.atomic(ROOT/name,base64.b64decode(data,validate=True))
    if 'hunt.enabled' not in files:
        (ROOT/'hunt.enabled').unlink(missing_ok=True)
    cfg = orders.check()
    orders.worker.configured(ROOT,cfg)
    for name in ('jobs.sqlite','side.sqlite'):
        with closing(open_db(name)) as db:
            if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:
                raise RuntimeError('database integrity')
    with closing(open_db('jobs.sqlite')) as db:
        if db.execute('SELECT count(*) FROM stars_bot_cursor').fetchone()!=(1,):
            raise RuntimeError('expected one payment cursor')
    print(json.dumps({k:hashlib.sha256((ROOT/k).read_bytes()).hexdigest() for k in files}))


def export():
    if not ENABLED.is_file() or sys.stdout.isatty():
        raise RuntimeError('inactive or unprotected output')
    request = json.load(sys.stdin.buffer)
    result = {'watch':json.loads(Path('/var/lib/mini-watch/status.json').read_bytes()),
              'orders':json.loads(STATUS.read_bytes())}
    if request.get('ledger') is True:
        with closing(open_db('jobs.sqlite')) as db:
            db.execute('BEGIN')
            version = (ROOT/'jobs.sqlite').stat().st_mtime_ns
            if request.get('version')!=version:
                result.update(version=version,ledger=base64.b64encode(db.serialize()).decode())
    print(json.dumps(result,separators=(',',':')))


def tasks():
    if not ENABLED.is_file() or sys.stdout.isatty():
        raise RuntimeError('inactive or unprotected output')
    with closing(open_db('side.sqlite')) as db:
        rows=db.execute('SELECT digest,text FROM classify WHERE at>? AND answer IS NULL ORDER BY at LIMIT 2',(now()-130,)).fetchall()
    print(json.dumps(rows))


def answer():
    data = json.load(sys.stdin.buffer)
    with closing(open_db('side.sqlite')) as db,db:
        for key,category in data.items():
            if category not in orders.MODEL_INTENTS:
                raise ValueError('invalid category')
            db.execute('UPDATE classify SET answer=?,text=NULL WHERE digest=? AND answer IS NULL AND at>?',(category,key,now()-150))


def main():
    os.umask(0o077)
    mode, = sys.argv[1:]
    if mode in ('stars','probe'):
        asyncio.run(orders.merchant(mode=='probe'))
    elif mode=='goal':
        if not ENABLED.is_file() or sys.stdout.isatty():
            raise RuntimeError('inactive or unprotected output')
        from tgx_five import operate
        cfg = orders.check()
        with closing(open_db('jobs.sqlite')) as db:
            print(json.dumps(operate(ROOT,db,cfg['account'],json.load(sys.stdin.buffer))))
    elif mode=='receive':
        receive()
    elif mode=='snapshot':
        export()
    elif mode=='tasks':
        tasks()
    elif mode=='answer':
        answer()
    else:
        raise ValueError('operation')


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        print('orders:',type(exc).__name__,getattr(exc,'code',''),file=sys.stderr)
        sys.exit(1)
