"""One-way cutover: snapshot only after launchd jobs stop. Secrets travel by stdin."""
import base64
from contextlib import closing,ExitStack
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import re
import select
import zipfile

DATA=Path(__file__).resolve().parents[2]/'data'
sys.path.insert(0,str(DATA.parent/'bin'))
from tgx_mini import HOME, SSH, request

HERE=Path(__file__).resolve().parent
BIN=DATA.parent/'bin'
JOBS=DATA/'job-concierge'
WATCH=DATA/'monitor'
CONFIG=json.loads((WATCH/'config.json').read_bytes())
BOT='alugachev_orders_bot'
DOMAIN='gui/'+str(os.getuid())
LEGACY=[CONFIG['labels'][k] for k in ('jobs','stars')]+['org.tgx.mini.jobs']
MODULES=('concierge','concierge_delivery','concierge_policy','concierge_worker','concierge_service',
         'stars_transport','stars_ledger','stars_drafts','stars_tools','stars_portal','quote','render',
         'net','bots','promo','prospect','prospect_send','prospect_report','prospect_finder',
         'source_policy','agent_media','sbp_handoff','five','contracts','prospect_queue')


def bundle():
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w',compression=zipfile.ZIP_DEFLATED) as target:
        for file in [BIN/('tgx_'+name+'.py') for name in MODULES]+[HERE/'__main__.py',HERE/'orders.py']:
            target.writestr(file.name,file.read_bytes())
    return buf.getvalue()


def credential():
    sys.path.insert(0,str(BIN))
    from tgx_bots import Registry
    merchant=Registry().get(BOT)
    if merchant.username!=BOT:
        raise ValueError('merchant')
    key=int(merchant.token.split(':')[0])
    with closing(sqlite3.connect((JOBS/'jobs.sqlite').as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('SELECT bot FROM stars_bot_cursor').fetchall()!=[(key,)]:
            raise ValueError('cursor identity')
    doc=json.dumps(dict(bot=key,username=BOT,token=merchant.token)).encode()
    subprocess.run(SSH+['sudo -n systemd-creds encrypt -H --name=merchant - /etc/mini-orders/merchant.cred'],input=doc,check=True,timeout=20)


def sidecar(db,logs):
    with closing(sqlite3.connect(':memory:')) as side:
        side.executescript('''CREATE TABLE offsets(name TEXT PRIMARY KEY,offset INTEGER);
            CREATE TABLE alerts(key TEXT PRIMARY KEY,body TEXT,url TEXT,state TEXT DEFAULT 'pending');
            CREATE TABLE health(name TEXT PRIMARY KEY,at INTEGER,ok INTEGER,detail TEXT);
            CREATE TABLE samples(name TEXT PRIMARY KEY,at INTEGER,last_ok INTEGER,first_error INTEGER,failures INTEGER);
            CREATE TABLE classify(digest TEXT PRIMARY KEY,at INTEGER,text TEXT,answer TEXT);''')
        for key in ('jobs','stars'):
            pos,=db.execute('SELECT offset FROM offsets WHERE name=?',(key,)).fetchone()
            raw=logs[key+'.log']
            if not 0<=pos<=len(raw) or (pos and raw[pos-1]!=10):
                raise ValueError('event cursor')
            side.execute('INSERT INTO offsets VALUES(?,?)',(key,pos))
        prefixes=('jobs:','stars:','promo:','review:','payment:','prospect_sent','prospect_review')
        for row in db.execute('SELECT key,body,url,state FROM alerts'):
            if row[0].startswith(prefixes):
                if row[3]=='sending':
                    raise ValueError('outgoing alert in flight')
                side.execute('INSERT INTO alerts VALUES(?,?,?,?)',row)
        # Existing review decisions were already made on the original host.
        side.execute('CREATE TABLE transfer(cutoff INTEGER)')
        side.execute('INSERT INTO transfer VALUES(?)',(int(time.time()),))
        side.commit()
        return side.serialize()


def capture():
    files={name:(JOBS/name).read_bytes() for name in ('config.json','profiles.json','hunt.json','promo.json')}
    if (JOBS/'hunt.enabled').is_file():
        files['hunt.enabled']=(JOBS/'hunt.enabled').read_bytes()
    if json.loads(files['config.json'])['account']!=CONFIG['owner']:
        raise ValueError('different owners')
    files['jobs.log']=(JOBS/'events.log').read_bytes()
    files['stars.log']=(JOBS/CONFIG['stars']/'events.log').read_bytes()
    files['since']=str(CONFIG['since']).encode()
    with closing(sqlite3.connect((JOBS/'jobs.sqlite').as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute("SELECT 1 FROM stars_bot_events WHERE status='command_delivery_pending' LIMIT 1").fetchone():
            raise RuntimeError('pending merchant action')
        if db.execute("SELECT 1 FROM reply_outbox WHERE status IN ('pending','accepted') LIMIT 1").fetchone():
            raise RuntimeError('outgoing reply in flight')
        files['jobs.sqlite']=db.serialize()
    with closing(sqlite3.connect((WATCH/'state.sqlite').as_uri()+'?mode=ro',uri=True)) as db:
        files['side.sqlite']=sidecar(db,files)
    return files


def transfer():
    files=capture()
    expected={k:hashlib.sha256(v).hexdigest() for k,v in files.items()}
    got=request('receive',{k:base64.b64encode(v).decode() for k,v in files.items()})
    if got!=expected:
        raise RuntimeError('transfer mismatch')
    print('Verified',len(files),'private files including ledger, cursors and alerts')


def stopped():
    for name in LEGACY:
        p=subprocess.run(['/bin/launchctl','print',DOMAIN+'/'+name],capture_output=True)
        if not p.returncode or b'Could not find service' not in p.stderr:
            raise RuntimeError('local service not fenced')


def retire():
    # Disable relaunch before bootout and observe process exit, not just the plist.
    for name in LEGACY:
        if not re.fullmatch(r'org\.tgx\.(mini\.jobs|concierge\.[a-f0-9]{64}(\.stars\.alugachev_orders_bot)?)',name):
            raise ValueError('unrecognized service')
        target=DOMAIN+'/'+name
        status=subprocess.check_output(['/bin/launchctl','print',target],text=True)
        if str(HOME/'Library/LaunchAgents'/(name+'.plist')) not in status:
            raise RuntimeError('unexpected launch path')
        match=re.search(r'^\s*pid = (\d+)',status,re.M)
        if not match:
            raise RuntimeError('not running')
        with closing(select.kqueue()) as queue:
            queue.control([select.kevent(int(match[1]),filter=select.KQ_FILTER_PROC,flags=select.KQ_EV_ADD|select.KQ_EV_ONESHOT,fflags=select.KQ_NOTE_EXIT)],0,0)
            subprocess.run(['/bin/launchctl','disable',target],check=True)
            subprocess.run(['/bin/launchctl','bootout',target],check=True)
            if not queue.control(None,1,20):
                raise TimeoutError('launch agent still running')
    stopped()


def final():
    stopped()
    with ExitStack() as stack:
        with closing(sqlite3.connect((JOBS/'jobs.sqlite').as_uri()+'?mode=ro',uri=True)) as db:
            bot,=db.execute('SELECT bot FROM stars_bot_cursor').fetchone()
        for path in (JOBS/'agent.lock',JOBS/'config.lock',HOME/'.cache/tgx/stars-listeners'/f'{bot}.lock',
                     HOME/'Library/Application Support/mini-watch-jobs/writer.lock'):
            fcntl.flock(stack.enter_context(path.open('rb')),fcntl.LOCK_EX|fcntl.LOCK_NB)
        (JOBS/'mini.remote').touch(mode=0o600)
        transfer()
        stopped()


if __name__=='__main__':
    os.umask(0o077)
    action,=sys.argv[1:]
    if action=='build':
        if sys.stdout.isatty():raise RuntimeError('pipe only')
        sys.stdout.buffer.write(bundle())
    else:
        {'credential':credential,'prestage':transfer,'retire':retire,'final':final}[action]()
