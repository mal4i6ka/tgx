"""Read Mini reports on demand. The OMP executor accepts only bounded model tasks."""
import asyncio
import contextlib
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import base64

HOME = Path.home()
SSH = ['/usr/bin/ssh','-F',str(HOME/'.ssh/studio-mini/tailnet.conf'),'-T','-oBatchMode=yes',
       '-oConnectTimeout=6','-oStrictHostKeyChecking=yes','-oProxyJump=none','-oProxyCommand=none',
       '-oForwardAgent=no','-oClearAllForwardings=yes','studio-mini']
REMOTE = 'sudo -n -u miniwatch /usr/bin/python3 -IB /usr/local/lib/mini-orders/orders.pyz '


def request(action,data):
    if action not in ('snapshot','tasks','answer','receive','goal'):
        raise ValueError('invalid endpoint')
    response=subprocess.run(SSH+[REMOTE+action],input=json.dumps(data).encode(),stdout=subprocess.PIPE,
                            check=True,timeout=25 if action=='receive' else 10,stderr=subprocess.DEVNULL)
    return json.loads(response.stdout) if response.stdout else None


def detail(name,row,stats,at):
    last = int(row.get('last_ok',row['at'] if row['ok'] else 0))
    failure = int(row.get('down_since') or 0) if not row['ok'] else 0
    streak = int(row.get('failures',row.get('streak',0)))
    parts=['Mac mini','успех '+(time.strftime('%H:%M:%S',time.localtime(last)) if last else '—')]
    if failure:
        parts.append(f'сбой {max(0,at-failure)} с')
    elif streak:
        parts.append(f'ошибок подряд: {streak} · наблюдение')
    if name=='social' and 'checked' in stats:
        parts.append(f"Graph {int(stats['checked'])}/{int(stats['total'])}")
    elif name=='leads' and 'sources' in stats:
        parts.append(f"допущено {int(stats['eligible'])}/{int(stats['sources'])}")
    elif 'checked' in stats:
        parts.append('проверено: '+str(int(stats['checked'])))
    return ' · '.join(parts)


def update(data,snapshot,at):
    watch,orders=snapshot['watch'],snapshot['orders']
    if abs(at-watch['at'])>300 or abs(at-orders['at'])>300:
        raise ValueError('outdated snapshot')
    rows=[]
    for doc in (watch,orders):
        for name,row in doc['health'].items():
            if name not in ('jobs','stars','orders_notify','widgets','leads','notify','social','community','threads','inbox'):
                continue
            rows.append((name,int(row['at']),int(bool(row['ok'])),detail(name,row,doc.get('checks',{}).get(name,{}),at)))
    if not {'jobs','stars','orders_notify','inbox','notify'} <= {r[0] for r in rows}:
        raise ValueError('incomplete Mini snapshot')
    pending=sum(int(doc.get('counts',{}).get(k,0)) for doc in (watch,orders) for k in ('review','sending'))
    root=data/'job-concierge'
    if 'ledger' in snapshot:
        # A crash before recording version simply fetches the same snapshot again.
        with tempfile.NamedTemporaryFile(dir=root,delete=False) as temp:
            temp.write(base64.b64decode(snapshot['ledger'],validate=True))
        candidate=Path(temp.name)
        try:
            with contextlib.closing(sqlite3.connect(candidate.as_uri()+'?mode=ro',uri=True)) as db:
                owner=json.loads((root/'config.json').read_bytes())['account']
                if db.execute('PRAGMA quick_check').fetchall()!=[('ok',)] or db.execute("SELECT value FROM settings WHERE key='account'").fetchone()!=(owner,):
                    raise ValueError('replica identity')
            candidate.chmod(0o400)
            candidate.replace(root/'jobs.sqlite')
        finally:
            candidate.unlink(missing_ok=True)
        (root/'mini.version').write_text(str(int(snapshot['version'])))
    path=data/'monitor/state.sqlite'
    with contextlib.closing(sqlite3.connect(path.as_uri()+'?mode=rw',uri=True)) as db,db:
        db.execute('CREATE TABLE IF NOT EXISTS mini_snapshot(singleton INTEGER PRIMARY KEY,at INTEGER,review INTEGER)')
        db.execute('INSERT OR REPLACE INTO mini_snapshot VALUES(1,?,?)',(min(watch['at'],orders['at']),pending))
        db.execute('CREATE TABLE IF NOT EXISTS mini_health(name TEXT PRIMARY KEY,at INTEGER,ok INTEGER,detail TEXT)')
        db.execute('DELETE FROM mini_health')
        db.executemany('INSERT INTO mini_health VALUES(?,?,?,?)',rows)
        # Earlier OMP releases have a fixed list of eight keys.
        db.executemany('INSERT OR REPLACE INTO health VALUES(?,?,?,?)',
                       (row for row in rows if row[0] not in ('widgets','orders_notify')))


def refresh(data, *, ledger):
    """Only an operator request may refresh the local read-only replica."""
    root=data/'job-concierge'
    with (root/'mini.remote').open('rb') as fence:
        fcntl.flock(fence,fcntl.LOCK_EX)
        version=root/'mini.version'
        value=int(version.read_text()) if version.exists() and (root/'jobs.sqlite').exists() else 0
        snapshot=request('snapshot',{'version':value,'ledger':ledger})
        update(data,snapshot,int(time.time()))


ERRORS=(OSError,ValueError,RuntimeError,sqlite3.Error,subprocess.SubprocessError)


async def on_request(data, *, ledger):
    if not (data/'job-concierge'/'mini.remote').is_file():
        return ''
    try:
        await asyncio.to_thread(refresh,data,ledger=ledger)
        return ''
    except ERRORS:
        return 'Связь с Mac mini недоступна. Ниже сохранённый отчёт, не текущий статус.\n\n'


def execute_model_tasks():
    tasks=request('tasks',{})
    if not tasks:
        return
    from tgx_concierge_policy import _classify
    if not isinstance(tasks,list) or len(tasks)>2:
        raise ValueError('invalid batch')
    answers={}
    for digest,text in tasks:
        if not isinstance(text,str) or len(text)>1200 or hashlib.sha256(text.encode()).hexdigest()!=digest:
            raise ValueError('invalid classification request')
        answers[digest]=_classify(text)
    request('answer',answers)


async def model_worker():
    # Separate from report reads. Never open or replicate the order ledger here.
    while True:
        try:
            await asyncio.to_thread(execute_model_tasks)
        except ERRORS:
            # Mini owns the deadline. No fallback to a cloud model or free-form reply.
            pass
        await asyncio.sleep(45)
