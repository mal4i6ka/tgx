"""Relay selected watch events to the private owner without forwarding chat bodies."""
import asyncio
import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

from tgx_agent_messages import button
from tgx_stars_transport import credentials,identify,ApiError

NAMES={'inbox':'Личные диалоги','threads':'Ответы на объявления','community':'Сообщества','leads':'Сбор заказов','jobs':'Менеджер','stars':'Платежи','notify':'Уведомления','social':'Threads · ответы'}


def status(data):
    path=data/'monitor'/'state.sqlite'
    if not path.exists():return 'Мониторинг не настроен.'
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        mirror = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mini_snapshot'").fetchone()
        snapshot = db.execute('SELECT at,review FROM mini_snapshot WHERE singleton=1').fetchone() if mirror else None
        lines=['## 🔔 Мониторинг','Mac mini · Tailscale · время Mac' if snapshot else 'Последняя проверка · время Mac']
        if snapshot and time.time()-snapshot[0]>180:
            lines.append('Нет свежей связи с Mini. Ниже — последние известные данные.')
        source='mini_health' if snapshot else 'health'
        for key,at,ok,detail in db.execute(f'SELECT name,at,ok,detail FROM {source} ORDER BY name'):
            fresh=time.time()-at < (4200 if key in ('leads','widgets') else 360)
            stamp=time.strftime('%H:%M:%S',time.localtime(at)) if at else '—'
            title = {'widgets':'Виджеты','orders_notify':'Уведомления заказов'}.get(key, NAMES.get(key,key))
            lines.append(f"{'✅' if ok and fresh else '⚠️'} **{title}** · {stamp} {detail}" + ('' if fresh else ' · нет свежей проверки'))
        failed=snapshot[1] if snapshot else db.execute("SELECT count(*) FROM alerts WHERE state IN ('review','sending')").fetchone()[0]
        if failed:lines.insert(1,f'Без подтверждения доставки: {failed} (за всё время)')
        return '\n\n'.join(lines)


def enqueue(db,key,text,url=None):
    db.execute('INSERT OR IGNORE INTO alerts(key,body,url) VALUES(?,?,?)',(key,text,url))


def health(db,name,at,ok,detail=''):
    old=db.execute('SELECT ok FROM health WHERE name=?',(name,)).fetchone()
    if (old and bool(old[0])!=ok) or (not old and not ok):
        enqueue(db,f'{name}:{time.time_ns()}',NAMES[name]+(' · работа восстановлена' if ok else ' · сбой или остановка. '+detail))
    db.execute('INSERT OR REPLACE INTO health VALUES(?,?,?,?)',(name,at,int(ok),detail))


def event(db,name,line,now):
    if line.startswith('collection_ready '):
        _,n,count=line.split();health(db,name,now,True,f'{n} каналов · {count} записей');return
    if line.startswith(('collection_error','collection_wait')):health(db,name,now,False,'Сбор прерван');return
    try:e=json.loads(line)
    except ValueError:return
    k=e.get('event','')
    if k=='scan':
        detail=f"{e['checked']}/{e['total']}"
        if name=='social':
            detail='проверено '+detail
            if 'replies' in e:detail+=f" · ответов в API: {e['replies']}"
            if e.get('error'):detail+=' · '+e['error']
        health(db,name,e['at'] if name=='social' else now,e['checked']==e['total'],detail)
    elif k=='offer_watch_ready':health(db,name,now,True,f"веток: {e['threads']}")
    elif k=='community_checked':health(db,name,now,True,'Сербия: '+('принят' if e['admitted'] else 'ожидание'))
    elif k in ('message','new_dialog'):
        peer,mid=int(e['peer_id']),int(e['message_id'])
        username=e.get('username') or ''
        named=bool(re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{2,31}',username))
        label='@'+username if named else str(peer)
        url=f'https://t.me/{username}' if named else f'tg://openmessage?user_id={peer}&message_id={mid}'
        enqueue(db,f'dm:{peer}:{mid}',('Новый диалог' if k=='new_dialog' else 'Ответ в личке')+f' · {label} · №{mid}',url)
    elif k in ('offer_reply','plugin_reply','serbia_joined'):
        url=e.get('url','https://t.me/designers_serbia');enqueue(db,url,'Заявка в Сербию одобрена' if k=='serbia_joined' else 'Ответ под публикацией',url)
    elif k in ('promo_sent','promo_review'):
        peer=int(e['peer'])
        text=('Промо · отправлено: '+e['action'] if k=='promo_sent' else 'Промо · требуется ваше решение. Для поручения используйте /task в отдельном чате.')
        enqueue(db,f"promo:{peer}:{e['mid']}:{k}",text+f" Диалог {peer}, №{e['mid']}",f'tg://openmessage?user_id={peer}&message_id={e["mid"]}')
    elif k in ('prospect_sent','prospect_review'):
        url=f"https://t.me/{e['source']}/{e['source_mid']}";enqueue(db,k+url,'Отклик отправлен' if k=='prospect_sent' else 'Проверьте отклик',url)
    elif k=='stars_review':enqueue(db,'review:'+str(e.get('update_id',e['at'])),'Платёжный бот · нужна проверка')
    elif k in ('error','offer_watch_error','offer_watch_wait','community_error','community_wait','scan_error','flood_wait'):
        health(db,name,now,False,'Ошибка обхода')


def eligible_leads(leads, since, now):
    if not leads.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_status'").fetchone():
        return
    yield from leads.execute("""SELECT source,mid,category,digest FROM leads JOIN source_status USING(source)
                               WHERE status='eligible' AND checked BETWEEN ? AND ? AND posted>=?""",
                             (now-4200, now, max(since, now-14*86400)))


def scan(root,db,cfg):
    approved=set()
    now=int(time.time());jobs=root.parent/'job-concierge'
    for name,label in cfg['labels'].items():
        path={'jobs':jobs/'events.log','stars':jobs/cfg['stars']/'events.log'}.get(name,root/(name+'.log'))
        if path.exists():
            row=db.execute('SELECT offset FROM offsets WHERE name=?',(name,)).fetchone()
            with path.open('rb') as f:
                start=row[0] if row else (path.stat().st_size if name in ('jobs','stars') else 0)
                f.seek(start if start<=path.stat().st_size else 0)
                while True:
                    pos=f.tell();line=f.readline()
                    if not line.endswith(b'\n'):break
                    event(db,name,line.decode(errors='replace'),now)
                db.execute('INSERT OR REPLACE INTO offsets VALUES(?,?)',(name,pos))
        if name=='jobs':
            with closing(sqlite3.connect((jobs/'jobs.sqlite').as_uri()+'?mode=ro',uri=True)) as orders:
                last=orders.execute("SELECT value FROM settings WHERE key='last_ok'").fetchone()[0]
                prior=db.execute('SELECT at,ok FROM health WHERE name=?',(name,)).fetchone()
                if now-last<360 and (not prior or prior[1] or last>prior[0]):
                    health(db,name,last,True)
                for i,oid,n,outcome in orders.execute("SELECT id,order_id,amount,outcome FROM stars_events WHERE account=? AND at>=? AND outcome IN ('paid','refunded')",(cfg['owner'],cfg['since'])):
                    enqueue(db,'payment:'+str(i),('Оплачен' if outcome=='paid' else 'Возврат')+f' · {oid} · {n} ⭐')
        if name=='leads':
            with closing(sqlite3.connect((jobs/'design-leads.sqlite').as_uri()+'?mode=ro',uri=True)) as leads:
                for source,mid,cat,digest in eligible_leads(leads,cfg['since'],now):
                    url=f'https://t.me/{source}/{mid}'
                    approved.add(('lead:'+digest,url))
                    enqueue(db,'lead:'+digest,'На проверку · '+cat,url)
        proc=subprocess.run(['launchctl','print',f'gui/{os.getuid()}/{label}'],capture_output=True,timeout=4)
        row=db.execute('SELECT at FROM health WHERE name=?',(name,)).fetchone()
        if b'state = running' not in proc.stdout:health(db,name,now,False,'Служба остановлена')
        elif name=='stars':health(db,name,now,True,'процесс запущен')
        elif now-(row[0] if row else cfg['since'])>(4200 if name=='leads' else 360):health(db,name,row[0] if row else 0,False,'Нет свежего обхода')
    health(db,'notify',now,True)
    return approved


async def deliver(api,owner,body,url):
    rows=[[button('Мониторинг','monitor')]]
    if url:
        direct=url.startswith('tg://openmessage?') or re.fullmatch(r'https://t\.me/\w+',url)
        rows.insert(0,[{'text':'Открыть диалог' if direct else 'Открыть','url':url}])
    fields={'chat_id':owner,'text':'🔔 '+body,'protect_content':True,'reply_markup':{'inline_keyboard':rows}}
    try:
        return await api.call('sendMessage',fields)
    except ApiError as exc:
        if not (url and exc.refused and exc.code==400):
            raise
        # A rejected contact link must not suppress the notification itself.
        return await api.call('sendMessage',{**fields,'reply_markup':{'inline_keyboard':rows[1:]}})


async def main(root):
    cfg=json.loads((root/'config.json').read_text());api,bot,name=credentials(cfg['bot']);await identify(api,bot,name)
    db=sqlite3.connect(root/'state.sqlite');db.executescript('''CREATE TABLE IF NOT EXISTS health(name TEXT PRIMARY KEY,at INTEGER,ok INTEGER,detail TEXT);
        CREATE TABLE IF NOT EXISTS offsets(name TEXT PRIMARY KEY,offset INTEGER);
        CREATE TABLE IF NOT EXISTS alerts(key TEXT PRIMARY KEY,body TEXT,url TEXT,state TEXT DEFAULT 'pending');''')
    while True:
        with db:approved=scan(root,db,cfg)
        batch=[]
        for key,body,url in db.execute("SELECT key,body,url FROM alerts WHERE state='pending' ORDER BY rowid"):
            if key.startswith('lead:') and (key,url) not in approved:
                continue
            batch.append((key,body,url))
            if len(batch)==6:break
        for key,body,url in batch:
            with db:db.execute("UPDATE alerts SET state='sending' WHERE key=?",(key,))
            try:
                msg=await deliver(api,cfg['owner'],body,url)
                state=str(msg['message_id'])
            except ApiError as exc:
                state='pending' if exc.retry_after else 'review'
                if exc.retry_after:await asyncio.sleep(exc.retry_after)
            with db:db.execute('UPDATE alerts SET state=? WHERE key=?',(state,key))
            await asyncio.sleep(1)
        await asyncio.sleep(12)

if __name__=='__main__':asyncio.run(main(Path(__file__).resolve().parents[1]/'data'/'monitor'))
