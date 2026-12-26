"""Debian: share the monitor's verified client; keep the merchant poller independent."""
import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

from telethon import errors
import tgx_concierge as concierge
import tgx_concierge_worker as worker
from tgx_concierge_policy import MODEL_INTENTS

ROOT = Path('/var/lib/mini-orders')
STATUS = Path('/run/mini-orders-status/status.json')
ENABLED = Path('/etc/mini-orders/enabled')
BOT = 'alugachev_orders_bot'


def now():
    return int(time.time())


def atomic(path, data, mode=0o600):
    tmp = path.with_suffix('.new')
    tmp.write_bytes(data)
    tmp.chmod(mode)
    tmp.replace(path)


def open_db(name):
    return sqlite3.connect((ROOT/name).as_uri()+'?mode=rw', uri=True, timeout=3)


def check():
    cfg = concierge.settings(ROOT/'config.json')
    if not os.path.ismount(ROOT) or not (ROOT/'jobs.sqlite').is_file():
        raise RuntimeError('missing sealed volume')
    with contextlib.closing(open_db('jobs.sqlite')) as db:
        if worker.setting(db,'account') != cfg['account']:
            raise worker.AccountMismatch('unbound ledger')
    return cfg


def classify(text):
    # Only unknown, already policy-filtered questions need the optional Mac app.
    # A decision never authorizes a send: the next cycle checks the dialog anew.
    digest = hashlib.sha256(text.encode()).hexdigest()
    with contextlib.closing(open_db('side.sqlite')) as db, db:
        row = db.execute('SELECT at,answer FROM classify WHERE digest=?',(digest,)).fetchone()
        if row:
            if now()-row[0] >= 150:
                return 'review'
            if row[1] in MODEL_INTENTS:
                return row[1]
        else:
            db.execute('INSERT INTO classify VALUES(?,?,?,NULL)',(digest,now(),text))
    raise RuntimeError('classification pending')


def record(db, key, ok, at):
    row = db.execute('SELECT last_ok,first_error,failures FROM samples WHERE name=?',(key,)).fetchone()
    last, first, fails = row or (0,0,0)
    if ok:
        if fails >= 3:
            alert(db,key,first,'восстановлено · сбой '+str(max(0,at-first))+' с')
        last, first, fails = at, 0, 0
    else:
        first = first or at
        fails += 1
        if fails == 3:
            alert(db,key,first,'три ошибки подряд',failed=True)
    db.execute('INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?)',(key,at,last,first,fails))


def alert(db,key,first,body,failed=False):
    title = {'jobs':'Менеджер','stars':'Stars','orders_notify':'Уведомления заказов'}[key]
    db.execute('INSERT OR IGNORE INTO alerts(key,body) VALUES(?,?)',
               (f'{key}:{first}:{int(failed)}',f'Mac mini · {title} · {body}'))


def snapshot(db):
    health = {}
    for name,at,last,first,fails in db.execute('SELECT * FROM samples'):
        health[name] = dict(at=at,last_ok=last,ok=bool(last and fails<3),
                            down_since=first,failures=fails)
    counts = dict(db.execute("SELECT state,count(*) FROM alerts WHERE state IN ('pending','sending','review') GROUP BY state"))
    return dict(at=now(),health=health,counts=counts)


class Manager:
    def __init__(self,account,client):
        self.cfg = check()
        if account != self.cfg['account']:
            raise worker.AccountMismatch('wrong monitor owner')
        self.owner, self.client = account, client
        self.lock = (ROOT/'agent.lock').open('ab')
        fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        self.db = worker.database(ROOT/'jobs.sqlite')
        from tgx_five import active, prepare
        if active(ROOT,account):
            prepare(self.db)
            with self.db:
                if not worker.setting(self.db,'five_since'):
                    worker.put_setting(self.db,'five_since',now())
        self.side = open_db('side.sqlite')
        self.next_job = self.next_alert = self.next_status = 0
        self.started = now()
        self.since = int((ROOT/'since').read_text())
        self.cutoff, = self.side.execute('SELECT cutoff FROM transfer').fetchone()
        import relay
        relay.reconcile(self.side)

    @contextlib.asynccontextmanager
    async def session(self,unused,account):
        if account != self.owner or not self.client.is_connected():
            raise ConnectionError('missing monitor connection')
        yield self.client

    async def scan(self):
        cfg = concierge.settings(ROOT/'config.json')
        if cfg['account'] != self.owner:
            raise worker.AccountMismatch('configuration changed')
        with (ROOT/'jobs.log').open('a') as stream, contextlib.redirect_stdout(stream):
            await asyncio.wait_for(worker.cycle(ROOT,cfg,None,self.db,session=self.session,classify=classify),150)
        self.next_job = now()+cfg.get('interval',75)

    def collect(self):
        from tgx_monitor import event,enqueue
        with self.side:
            for key in ('jobs','stars'):
                offset, = self.side.execute('SELECT offset FROM offsets WHERE name=?',(key,)).fetchone()
                with (ROOT/(key+'.log')).open('rb') as stream:
                    stream.seek(offset)
                    while True:
                        pos = stream.tell()
                        line = stream.readline(65537)
                        if not line.endswith(b'\n'):
                            break
                        event(self.side,key,line.decode(errors='replace'),now())
                self.side.execute('UPDATE offsets SET offset=? WHERE name=?',(pos,key))
            for ident,order,n,state in self.db.execute("SELECT id,order_id,amount,outcome FROM stars_events WHERE account=? AND at>=? AND outcome IN ('paid','refunded')",(self.owner,self.since)):
                enqueue(self.side,'payment:'+str(ident),('Оплачен' if state=='paid' else 'Возврат')+f' · {order} · {n} ⭐')
            for peer,mid in self.db.execute("SELECT peer,mid FROM decisions WHERE state='review' AND at>=?",(self.cutoff,)):
                enqueue(self.side,f'order-review:{peer}:{mid}',f'Менеджер · требуется решение · №{mid}',f'tg://openmessage?user_id={peer}&message_id={mid}')
            self.side.execute('DELETE FROM classify WHERE at<?',(now()-3600,))
            row = self.side.execute("SELECT at FROM samples WHERE name='stars'").fetchone()
            if now()-(row[0] if row else self.started)>100:
                record(self.side,'stars',False,now())

    async def step(self,api,flood_until):
        import relay
        if not ENABLED.is_file():
            return 0
        until = max(flood_until,worker.setting(self.db,'flood_until') or 0)
        if now()>=max(self.next_job,until):
            try:
                await self.scan()
            except (errors.RPCError, OSError, RuntimeError, ValueError, sqlite3.Error, KeyError) as exc:
                self.db.rollback()
                self.next_job = now()+75
                if isinstance(exc,errors.FloodError):
                    until = now()+exc.seconds+5
                    with self.db:
                        worker.put_setting(self.db,'flood_until',until)
                print('orders: cycle',type(exc).__name__,file=sys.stderr)
                with self.side:
                    record(self.side,'jobs',False,now())
            else:
                with self.side:
                    record(self.side,'jobs',True,now())
        if now()>=self.next_alert:
            self.next_alert = now()+10
            try:
                self.collect()
                before = self.side.execute("SELECT count(*) FROM alerts WHERE state='review'").fetchone()
                retry = await relay.dispatch(self.side,api,self.owner,set(),limit=1)
                uncertain = self.side.execute("SELECT count(*) FROM alerts WHERE state='review'").fetchone()!=before
                self.next_alert = max(self.next_alert,now()+retry)
            except (OSError,ValueError,sqlite3.Error,RuntimeError) as exc:
                print('orders: notification',type(exc).__name__,file=sys.stderr)
                with self.side:
                    record(self.side,'orders_notify',False,now())
            else:
                with self.side:
                    record(self.side,'orders_notify',not (retry or uncertain),now())
        if now()>=self.next_status:
            atomic(STATUS,json.dumps(snapshot(self.side)).encode(),0o644)
            self.next_status = now()+10
        return until if until>flood_until else 0


async def merchant(probe):
    import tgx_stars_transport as stars
    import tgx_stars_ledger as ledger
    from tgx_stars_tools import catalog
    cfg = check()
    entry = json.loads((Path(os.environ['CREDENTIALS_DIRECTORY'])/'merchant').read_bytes())
    if entry['username']!=BOT or not entry['token'].startswith(str(entry['bot'])+':'):
        raise ValueError('merchant identity')
    api, bot = stars.BotAPI(entry['token']),entry['bot']
    support = cfg['payment_support']
    if not support.startswith('@') or not stars.USERNAME.fullmatch(support[1:]):
        raise ValueError('support')
    tools = catalog(cfg)
    await stars.identify(api,bot,BOT)
    if (await api.call('getWebhookInfo',{})).get('url')!='':
        raise RuntimeError('unexpected webhook')
    with contextlib.closing(open_db('jobs.sqlite')) as db:
        if db.execute('SELECT bot FROM stars_bot_cursor').fetchall()!=[(bot,)]:
            raise ValueError('wrong merchant ledger')
    if probe:
        return
    if not ENABLED.is_file():
        raise PermissionError('not activated')
    with stars.listener_lock(bot,ROOT), contextlib.closing(worker.database(ROOT/'jobs.sqlite')) as db, contextlib.closing(open_db('side.sqlite')) as side:
        stars.ensure(db)
        ledger.ensure(db)
        db.execute('PRAGMA busy_timeout=400')
        async def poll():
            try:
                await stars.poll(db,api,cfg['account'],bot,BOT,support,False,tools)
            except stars.ApiError as exc:
                print('orders: poll',exc.code,file=sys.stderr)
                with side:
                    record(side,'stars',False,now())
                raise
            with side:
                record(side,'stars',True,now())
        with (ROOT/'stars.log').open('a') as stream, contextlib.redirect_stdout(stream):
            while ENABLED.is_file():
                await stars.recovering(poll,False)
