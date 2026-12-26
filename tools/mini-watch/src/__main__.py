"""One Debian reader per new authorization. Only the service path can send."""
import asyncio
import contextlib
import hashlib
from http.client import HTTPSConnection
import io
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from telethon import errors,types
import handoff
import relay
import scanners
import tgx_watch
from tgx_monitor import ApiError,event,health,enqueue,ensure_streak,NAMES
from tgx_prospect_finder import public_broadcast
from tgx_source_policy import source_status
from secure import ROOT,OwnerBot,exclusive,connection,seal,unseal

INTERVAL={'inbox':120,'threads':75,'community':120,'leads':3600,'social':30,'widgets':3600}
TG=('inbox','threads','community','leads')

# This host is a Mac mini running Debian; status surfaces name it accordingly.
DEVICE='Mac mini'
ISRAEL=ZoneInfo('Asia/Jerusalem')
ORDERS_STATUS=Path('/run/mini-orders-status/status.json')
ORDERS_STALE=900
ORDERS_NAMES={'jobs':'Менеджер','stars':'Платежи','orders_notify':'Уведомления заказов'}
LABELS={**NAMES,'widgets':'Виджеты',**ORDERS_NAMES}


def israel_time(epoch):
    if not epoch: return '—'
    return datetime.fromtimestamp(int(epoch),ISRAEL).strftime('%H:%M:%S')


def human_duration(seconds):
    seconds=int(max(0,seconds))
    if seconds<60: return f'{seconds} с'
    m,s=divmod(seconds,60)
    if m<60: return f'{m} мин'
    h,m=divmod(m,60)
    if h<24: return f'{h} ч {m:02d} мин'
    d,h=divmod(h,24)
    return f'{d} дн {h} ч'


def scope_counts(name,checks):
    c=checks.get(name)
    if not isinstance(c,dict) or 'error' in c: return ''
    if name=='leads':
        return f"каналов {c.get('eligible','?')}/{c.get('sources','?')} · заказов {c.get('recent','?')}"
    if name=='social':
        return f"объектов {c.get('checked','?')}/{c.get('total','?')} · ответов {c.get('replies','?')}"
    if 'checked' in c: return f"проверок {c['checked']}"
    return ''


def poll_reason(exc):
    code=getattr(exc,'code',0)
    if code==0: return 'сеть/нет ответа'
    if code==408: return 'таймаут'
    if code==429: return 'лимит запросов'
    if 500<=code<600: return 'сбой сервера'
    return f'код {code}'


def scan_reason(exc):
    if isinstance(exc,TimeoutError): return 'таймаут'
    if isinstance(exc,errors.FloodError): return 'флуд-лимит'
    if isinstance(exc,OSError): return 'сеть'
    return type(exc).__name__


def orders_lines():
    # Read-only mirror of the separate orders status file. Absent file means the
    # orders stream is not installed yet: show nothing, never raise an alarm.
    if not ORDERS_STATUS.is_file():
        return []
    try:
        data=json.loads(ORDERS_STATUS.read_text())
    except (OSError,ValueError):
        return ['Заказы · статус файла недоступен']
    now=time.time();hc=data.get('health',{}) if isinstance(data,dict) else {};out=[]
    for key in ('jobs','stars','orders_notify'):
        x=hc.get(key)
        if not isinstance(x,dict): continue
        at=int(x.get('at') or 0);ok=bool(x.get('ok'))
        down_since=int(x.get('down_since') or 0);last_ok=int(x.get('last_ok') or 0)
        stale=(not at) or now-at>ORDERS_STALE
        if not ok:
            mark='сбой'+(' · '+human_duration(now-down_since) if down_since else '')
        elif down_since:
            mark='сбои · наблюдение · '+human_duration(now-down_since)
        elif stale:
            mark='нет свежих данных'
        else:
            mark='OK'
        out.append(f"{ORDERS_NAMES.get(key,key)} · {mark} · посл. успех {israel_time(last_ok)}")
    return out


def graph(mode):
    if mode not in ('probe','read'): raise ValueError('forbidden operation')
    # MINI_THREADS_SSH=user@host comes from the service unit: the address is private.
    cmd=['/usr/bin/ssh','-F','/dev/null','-T','-oBatchMode=yes','-oIdentitiesOnly=yes','-oIdentityAgent=none',
        '-oStrictHostKeyChecking=yes','-oHostKeyAlias=mini-threads-vps',
        '-oUserKnownHostsFile=/usr/local/lib/mini-watch/threads.known_hosts','-oGlobalKnownHostsFile=/dev/null',
        '-oConnectTimeout=7','-i',os.environ['CREDENTIALS_DIRECTORY']+'/watch.ssh',os.environ['MINI_THREADS_SSH'],mode]
    p=subprocess.run(cmd,stdin=subprocess.DEVNULL,capture_output=True,timeout=105,check=True)
    if mode=='probe':return json.loads(p.stdout)
    return [json.loads(line) for line in p.stdout.splitlines()]


def widgets():
    def fetch(path):
        with contextlib.closing(HTTPSConnection('api.github.com',timeout=10)) as conn:
            conn.request('GET','/repos/tdlib/telegram-bot-api/issues/947'+path,headers={'User-Agent':'private-widget-monitor'})
            response=conn.getresponse()
            if response.status!=200: raise OSError('issue endpoint')
            return json.loads(response.read(4*1024*1024))
    issue=fetch('');comments=[]
    for page in range(1,issue['comments']//100+2):
        rows=fetch('/comments?per_page=100&page='+str(page));comments.extend(rows)
        if len(rows)<100:break
    return issue,comments


async def collect(client,db,sources):
    now=int(time.time());cut=now-14*86400
    db.execute("update source_status set status='unverified'")
    allowed=0
    for s in sources:
        try:channel=await client.get_entity('@'+s)
        except (ValueError,errors.UsernameInvalidError,errors.UsernameNotOccupiedError):channel=None
        status=await source_status(client,channel) if public_broadcast(channel,s) else 'unverified'
        db.execute('insert or replace into source_status values(?,?,?)',(s,status,int(time.time())))
        if status!='eligible':continue
        allowed+=1
        old=db.execute('select mid from cursor where source=?',(s,)).fetchone();high=old[0] if old else 0
        async for m in client.iter_messages(channel,min_id=high):
            if m.date.timestamp()<cut:break
            high=max(high,m.id);t=m.raw_text or '';cats=scanners.classify(t)
            if not cats:continue
            clean=' '.join(re.findall(r'\w+',t.split('Источник сообщения')[0].casefold()))
            db.execute('insert or ignore into leads values(?,?,?,?,?,?)',(s,m.id,int(m.date.timestamp()),', '.join(cats),hashlib.sha256(clean.encode()).hexdigest(),t))
        db.execute('insert or replace into cursor values(?,?)',(s,high))
    count,=db.execute("select count(*) from leads join source_status using(source) where status='eligible' and posted>=?",(cut,)).fetchone()
    event(db,'leads',f'collection_ready {allowed} {count}',now)
    return {'sources':len(sources),'eligible':allowed,'recent':count}


class Monitor:
    def __init__(self,mode):
        self.mode=mode
        self.db=sqlite3.connect(':memory:');self.db.execute('pragma temp_store=memory')
        self.auth=json.loads(unseal('auth.enc')); self.account=self.auth['owner']
        self.bot=json.loads(unseal('bot.enc'))
        if self.bot['owner']!=self.account: raise ValueError('owner boundary')
        self.api=OwnerBot(self.bot['token'],self.account)
        self.client=None;self.peers={};self.stats={}
        self.stop=asyncio.Event()
        if mode in ('shadow','stage'):
            doc=json.load(sys.stdin.buffer)
            if doc['config']['account']!=self.account:raise ValueError('account mismatch')
            handoff.populate(self.db,doc['rows'])
            with self.db:
                self.db.execute('create table runtime(k text primary key,v text)')
                self.set('config',doc['config']);self.set('bot_offset',self.bot['next_update'])
                self.db.execute("update fence set lane='mini',generation=1")
                for stream,line in doc['tail']:
                    if stream not in INTERVAL: raise ValueError('unexpected local stream')
                    event(self.db,stream,line,int(time.time()))
                for k,offset in doc['end'].items(): self.db.execute('update offsets set offset=? where name=?',(offset,k))
        else:
            self.db.deserialize(unseal('state.enc'))
            if self.db.execute('select * from fence').fetchall()!=[('mini',1,1)]:raise PermissionError('inactive generation')
        self.cfg=self.get('config')
        if self.cfg['account']!=self.account: raise PermissionError('account changed')
        for table in ('cursors','dm_cursor','dm_seen','threads','replies'):
            if self.db.execute(f'select 1 from {table} where account<>? limit 1',(self.account,)).fetchone():raise ValueError('foreign account')
        if self.db.execute('select count(*) from cursors').fetchone()[0]!=len(self.cfg['peers']):raise ValueError('peer boundary')
        scanners.community_config=self.cfg['community'];scanners.THREADS=self.cfg['threads']
        scanners.make_client=None;scanners.connection=self.connected
        ensure_streak(self.db)
        self.last_save=0

    def set(self,k,v): self.db.execute('insert or replace into runtime values(?,?)',(k,json.dumps(v)))
    def get(self,k,default=None):
        row=self.db.execute('select v from runtime where k=?',(k,)).fetchone()
        return json.loads(row[0]) if row else default

    def persist(self):
        if self.mode not in ('service','stage','finalize') or self.db.in_transaction: raise ValueError('not publishable')
        seal('state.enc',self.db.serialize())
        self.last_save=int(time.time())

    @contextlib.asynccontextmanager
    async def connected(self,unused,account):
        if self.account!=account or self.client is None:raise PermissionError('wrong client')
        yield self.client

    async def connect(self):
        client=connection(self.auth); self.client=client
        await asyncio.wait_for(client.connect(),30)
        me=await client.get_me()
        if not me or me.id!=self.account or me.bot:raise PermissionError('wrong account')
        # StringSession stores no entity access hashes. Resolve through this
        # independent login, never by exporting an old session or contact cache.
        remaining=set(self.cfg['peers'])
        for folder in (0,1):
            async for dialog in client.iter_dialogs(folder=folder):
                user=dialog.entity
                if isinstance(user,types.User) and user.id in remaining:
                    self.peers[user.id]=dialog.input_entity; remaining.remove(user.id)
        for pid in remaining:
            try:self.peers[pid]=await client.get_input_entity(types.PeerUser(pid))
            except ValueError:continue
        self.stats['resolved_peers']=len(self.peers)
        if len(self.peers)!=len(self.cfg['peers']):raise LookupError('not all peers resolved')

    async def scan(self,name):
        db=self.db;now=int(time.time())
        with db:
            db.execute('begin immediate')
            tx=handoff.Joined(db)
            emit=lambda k,**kw:relay.incoming(tx,name,k,**kw)
            if name=='inbox':
                tgx_watch.emit=emit
                for peer in self.peers.values():
                    await tgx_watch.scan_peer(self.client,tx,self.account,peer,False)
                await tgx_watch.scan_new(self.client,tx,self.account,False)
                total=len(self.peers)+1;emit('scan',checked=total,total=total)
                return {'checked':total}
            if name=='threads':
                scanners.emit=emit
                await scanners.offers(tx,self.account)
                emit('offer_watch_ready',threads=len(scanners.THREADS))
                return {'checked':len(scanners.THREADS)}
            if name=='community':
                scanners.emit=emit
                await scanners.community(self.client,tx)
                return {'checked':1}
            if name=='leads':
                return await collect(self.client,tx,self.cfg['sources'])
            if name=='widgets':
                issue,comments=await asyncio.to_thread(widgets)
                with contextlib.redirect_stdout(io.StringIO()):scanners.update(tx,issue,comments)
                return {'checked':1}
            if name=='social':
                if self.mode=='shadow':
                    result=await asyncio.to_thread(graph,'probe')
                    if result['objects']!=len(self.cfg['posts']) or result['graph_calls']!=0:raise ValueError('scope mismatch')
                    return result
                data=await asyncio.to_thread(graph,'read')
                checked,replies=relay.accept_threads(tx,self.cfg['posts'],data,now)
                return {'checked':checked,'replies':replies,'total':len(self.cfg['posts'])}
            raise ValueError('unknown task')

    def summary(self):
        db=self.db
        streaks={name:(c,ds,lo,al) for name,c,ds,lo,al in
                 db.execute('select name,count,down_since,last_ok,alerted from health_streak')}
        health_rows={}
        for name,at,ok,detail in db.execute('select name,at,ok,detail from health'):
            if name in ('jobs','stars'): continue
            c,ds,lo,al=streaks.get(name,(0,0,at if ok else 0,0))
            state='down' if al else 'degraded' if c else 'ok'
            health_rows[name]={'ok':bool(ok),'at':at,'last_ok':lo or (at if ok else 0),
                               'down_since':ds or 0,'streak':c,'state':state,'detail':detail}
        return dict(device=DEVICE,checks=self.stats,health=health_rows,at=int(time.time()),last_saved=self.last_save,
                    counts=dict(db.execute("select case when state glob '[0-9]*' then 'receipt' else state end,count(*) from alerts group by 1")))

    def progress(self):
        data=self.summary()
        if self.mode=='service':
            part=ROOT/'status.next';part.write_text(json.dumps(data));part.replace(ROOT/'status.json')
        else:print(json.dumps(data),flush=True)

    async def bot_updates(self):
        updates=await self.api.call('getUpdates',dict(offset=self.get('bot_offset'),limit=25,timeout=0,allowed_updates=['message','callback_query']))
        for item in updates:
            callback=item.get('callback_query',{});msg=callback.get('message') or item.get('message',{})
            sender=(callback or msg).get('from',{}).get('id')
            if sender==self.account and msg.get('chat',{}).get('id')==self.account:
                if callback.get('data')=='agent:monitor' or msg.get('text') in ('/monitor','/status'):
                    summ=self.summary();now=time.time()
                    lines=['Мониторинг · '+summ['device']]
                    for name,x in summ['health'].items():
                        fresh=now-x['at']<(4200 if INTERVAL.get(name,0)>=3600 else 360)
                        if x['state']=='down':
                            mark='сбой'+(' · '+human_duration(now-x['down_since']) if x['down_since'] else '')
                        elif x['state']=='degraded':
                            mark=f"сбои {x['streak']}× · наблюдение"
                        elif not fresh:
                            mark='нет свежей проверки'
                        else:
                            mark='OK'
                        extra=scope_counts(name,summ['checks'])
                        if x['state']!='ok' and x['detail']: extra=(extra+' · ' if extra else '')+x['detail']
                        lines.append(f"{LABELS.get(name,name)} · {mark} · посл. успех {israel_time(x['last_ok'])}"+(' · '+extra if extra else ''))
                    lines+=orders_lines()
                    lines.append('Threads: ответы Graph на выбранные объекты. Не весь раздел Activity.')
                    if callback:
                        try:await self.api.call('answerCallbackQuery',{'callback_query_id':callback['id']})
                        except ApiError as exc:
                            # An expired callback must not drop the owner's status request.
                            print('monitor: callback ApiError',exc.code,file=sys.stderr)
                    enqueue(self.db,'status:'+str(item['update_id']),'\n'.join(lines))
            self.set('bot_offset',item['update_id']+1)
        if updates:self.db.commit();self.persist()

    async def serve(self):
        db=self.db
        if relay.reconcile(db):self.persist()
        # Optional orders stream, reusing this single Telethon connection. Gated
        # off until the owner installs it; a missing hook never blocks the core.
        manager=None
        if self.mode=='service' and Path('/etc/mini-orders/enabled').is_file():
            try:
                sys.path.append('/usr/local/lib/mini-orders/orders.pyz')
                import orders
                manager=orders.Manager(self.account,self.client)
            except Exception as exc:
                print('monitor: orders hook unavailable',type(exc).__name__,file=sys.stderr)
                manager=None
        next_run={name:0 for name in INTERVAL}
        bot_next=0
        while not self.stop.is_set():
            now=int(time.time())
            if manager is not None:
                try:
                    until=await manager.step(self.api,self.get('flood_until',0))
                except Exception as exc:
                    # Orders is additive: a step failure must never stop core scans.
                    print('monitor: orders step error',type(exc).__name__,file=sys.stderr);until=0
                if until and until>self.get('flood_until',0):
                    self.set('flood_until',until);self.db.commit();self.persist()
            for name,interval in INTERVAL.items():
                if self.stop.is_set():break
                if now<next_run[name] or (name in TG and now<self.get('flood_until',0)):continue
                try:
                    result=await asyncio.wait_for(self.scan(name),130)
                    self.stats[name]=result
                    retry=interval if result.get('checked')==result.get('total',result.get('checked')) else 120
                except (errors.RPCError,ValueError,OSError,subprocess.SubprocessError,TimeoutError,KeyError) as exc:
                    retry=min(interval,120)
                    reason=scan_reason(exc)
                    self.stats[name]={'error':type(exc).__name__}
                    print(f'monitor: {name} scan error {type(exc).__name__} ({reason})',file=sys.stderr)
                    with db:
                        if isinstance(exc,errors.FloodError):self.set('flood_until',int(time.time())+exc.seconds+5)
                        if name=='leads':db.execute("update source_status set status='unverified'")
                        if name!='widgets':health(db,name,now,False,'Ошибка обхода · '+reason)
                next_run[name]=int(time.time())+retry
                self.persist();self.progress()
            if self.stop.is_set():break
            now=int(time.time())
            if now>=bot_next:
                try:
                    await self.bot_updates()
                    with db:
                        health(db,'notify',now,True)
                        approved=relay.approve_leads(db,self.cfg['since'],now)
                    retry=await relay.dispatch(db,self.api,self.account,approved,limit=1,persist=self.persist)
                    bot_next=now+max(3,retry)
                except ApiError as exc:
                    reason=poll_reason(exc)
                    bot_next=now+max(15,exc.retry_after)
                    print('monitor: poll ApiError',exc.code,reason,'backoff',bot_next-now,file=sys.stderr)
                    with db:health(db,'notify',now,False,'Нет связи с ботом · '+reason)
                    self.persist()
                if now-self.last_save>30:self.persist()
                self.progress()
            try:await asyncio.wait_for(self.stop.wait(),2)
            except TimeoutError:pass
        self.persist()

    async def run(self):
        if self.mode=='stage':
            if (ROOT/'state.enc').exists():raise FileExistsError('previous state')
            self.persist();self.progress();return
        if self.mode=='inspect':self.progress();return
        if self.mode=='graph':
            self.stats['social']=await self.scan('social');self.progress();return
        if self.mode=='export':
            if sys.stdout.isatty():raise PermissionError('pipe only')
            sys.stdout.buffer.write(self.db.serialize());return
        if self.mode not in ('shadow','service'):raise ValueError('mode')
        if self.mode=='service':
            if not Path('/etc/mini-watch/enabled').is_file():raise PermissionError('not active')
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM,self.stop.set)
        try:
            await self.api.verify()
            chat=await self.api.call('getChat',{'chat_id':self.account})
            if chat.get('id')!=self.account or chat['type']!='private':raise PermissionError('owner chat mismatch')
            self.stats['bot']='identity and owner chat verified'
            await asyncio.wait_for(self.connect(),100)
            if self.mode=='shadow':
                for name in INTERVAL:
                    self.stats[name]=await asyncio.wait_for(self.scan(name),130)
                self.stats['send_calls']=0
                self.progress()
            else:await self.serve()
        except Exception as exc:
            self.stats['failure']=type(exc).__name__
            if isinstance(exc,errors.FloodError):self.stats['retry_seconds']=exc.seconds
            self.progress();raise
        finally:
            if self.client is not None: await self.client.disconnect()


if __name__=='__main__':
    logging.disable(logging.CRITICAL)
    try:
        with exclusive(): asyncio.run(Monitor(sys.argv[1]).run())
    except Exception as exc:
        print('monitor:',type(exc).__name__,file=sys.stderr);sys.exit(1)
