import json,re,time
def button(label, action, style=None):
    item = {'text': label, 'callback_data': 'agent:' + action}
    if style:
        item['style'] = style
    return item
class ApiError(RuntimeError):
    def __init__(self, method, code=0, *, expired=False, retry_after=0, refused=False):
        super().__init__(f'Bot API {method}: ' + (f'error {code}' if code else 'no verified response'))
        self.code = code
        self.temporary = code in (0, 408, 429) or 500 <= code < 600
        self.expired = expired
        self.retry_after = retry_after
        self.refused = refused
        self.edit_missing = False
        self.unchanged = False
NAMES={'inbox':'Личные диалоги','threads':'Ответы на объявления','community':'Сообщества','leads':'Сбор заказов','jobs':'Менеджер','stars':'Платежи','notify':'Уведомления','social':'Threads · ответы'}

def enqueue(db,key,text,url=None):
    db.execute('INSERT OR IGNORE INTO alerts(key,body,url) VALUES(?,?,?)',(key,text,url))

STREAK_THRESHOLD=3

def ensure_streak(db):
    db.execute('CREATE TABLE IF NOT EXISTS health_streak('
               'name TEXT PRIMARY KEY,count INTEGER NOT NULL DEFAULT 0,'
               'down_since INTEGER NOT NULL DEFAULT 0,last_ok INTEGER NOT NULL DEFAULT 0,'
               'alerted INTEGER NOT NULL DEFAULT 0)')

def streak(db,name):
    ensure_streak(db)
    row=db.execute('SELECT count,down_since,last_ok,alerted FROM health_streak WHERE name=?',(name,)).fetchone()
    return row if row else (0,0,0,0)

def health(db,name,at,ok,detail=''):
    # Persist/log every failure, but only flip the alerting state after
    # STREAK_THRESHOLD consecutive errors (one down alert), and one recovery
    # alert when a previously alerted stream succeeds again. The streak lives
    # in the sealed state database, so it survives a restart.
    count,down_since,last_ok,alerted=streak(db,name)
    recovery=newly_down=False
    if ok:
        if alerted: recovery=True
        count,down_since,last_ok,alerted=0,0,at,0
    else:
        count+=1
        if not down_since: down_since=at
        if count>=STREAK_THRESHOLD and not alerted:
            alerted=1; newly_down=True
    db.execute('INSERT OR REPLACE INTO health_streak VALUES(?,?,?,?,?)',(name,count,down_since,last_ok,alerted))
    if recovery:
        enqueue(db,f'{name}:{time.time_ns()}',NAMES[name]+' · работа восстановлена')
    elif newly_down:
        enqueue(db,f'{name}:{time.time_ns()}',NAMES[name]+' · сбой или остановка. '+detail)
    db.execute('INSERT OR REPLACE INTO health VALUES(?,?,?,?)',(name,at,0 if alerted else 1,detail))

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
