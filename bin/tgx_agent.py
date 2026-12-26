"""Single-owner Telegram inbox for a dedicated local omp session."""
import asyncio
from contextlib import closing
import os
import re
from pathlib import Path
import secrets
import shutil
import sqlite3
import tempfile
import time
import uuid

from tgx_stars_transport import ApiError, credentials, direct, identify, listener_lock, payer
from tgx_agent_messages import Draft, UPDATES, _reply_prompt, button, menu, send
from tgx_agent_sessions import EXTENSION, atomic, current, describe, install, relay, sessions, supervise
from tgx_agent_ask import Questions
import tgx_agent_albums as albums


ALBUM_SETTLE = 2


def register(sub, data):
    p = sub.add_parser('agent', help='личный мост Telegram → omp (отдельный бот)')
    p.add_argument('--as', dest='bot', required=True)
    p.add_argument('--owner', type=int, required=True, help='числовой ID владельца')
    p.add_argument('--cwd', type=Path, default=Path.cwd())
    p.add_argument('--once', action='store_true')
    p.add_argument('--native-todos', action='store_true', default=os.getenv('TGX_NATIVE_TODOS')=='1',
                   help='создавать списки от имени владельца Premium в чате с этим ботом')
    p.set_defaults(func=run, agent_data=data)
    live=sub.add_parser('live', help='открыть сессию omp с доступом владельца через Telegram')
    live.add_argument('session_id',type=uuid.UUID,nargs='?')
    live.add_argument('--install',action='store_true',help='подключать все интерактивные терминалы omp этого пользователя')
    live.add_argument('--as',dest='bot',required=True)
    live.set_defaults(func=terminal,agent_data=data)


async def terminal(args):
    _,bot,_=credentials(args.bot)
    root=args.agent_data/'agent'/str(bot)
    root.mkdir(parents=True,mode=0o700,exist_ok=True)
    if args.install and not args.session_id:
        install(root)
        return
    if not args.session_id or args.install:
        raise SystemExit('Укажите SESSION_UUID или --install')
    os.environ['TGX_LIVE_ROOT']=str(root.resolve())
    os.execvp('omp',['omp','--resume',str(args.session_id),'--extension',str(EXTENSION)])


def authorized(msg, owner):
    chat = msg.get('chat') or {}
    return (chat.get('type') == 'private' and chat.get('id') == owner and payer(msg) == owner
            and direct(msg) and not msg.get('edit_date') and not msg.get('via_business_bot_id'))


def report(data):
    path = data/'job-concierge'/'jobs.sqlite'
    if not path.exists(): return 'Менеджер заказов не настроен.'
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        sent, replies, orders, paid = db.execute("SELECT count(*),count(reply_mid),count(ordered_at),count(paid_at) FROM pitches WHERE state='sent'").fetchone()
        at = db.execute("SELECT value FROM settings WHERE key='last_ok'").fetchone()
        stamp = time.strftime('%d.%m %H:%M %Z',time.localtime(at[0])) if at else 'нет данных'
    return (f'## 📊 Заказы\n\n| Этап | Количество |\n|:---|---:|\n| Отклики | {sent} |\n'
            f'| Ответы | {replies} |\n| Заказы | {orders} |\n| Оплаты | {paid} |\n\nПоследний обход: {stamp}')


def setup(db,owner):
    db.executescript('''CREATE TABLE IF NOT EXISTS bridge(owner INTEGER PRIMARY KEY, cursor INTEGER, session TEXT, work TEXT);
        CREATE TABLE IF NOT EXISTS tasks(mid INTEGER PRIMARY KEY, created INTEGER, status TEXT, prompt TEXT, nonce TEXT);
        CREATE TABLE IF NOT EXISTS panel(owner INTEGER PRIMARY KEY, mid INTEGER, revision TEXT, digest TEXT);
        CREATE TABLE IF NOT EXISTS ask_messages(mid INTEGER PRIMARY KEY, ticket TEXT UNIQUE,
            opened INTEGER NOT NULL DEFAULT 0, reminded INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS ask_finals(ticket TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS task_input(mid INTEGER PRIMARY KEY, expires INTEGER);''')
    albums.ensure(db)
    # Keep the original message IDs so old replies remain recognisable.
    columns={r[1] for r in db.execute('PRAGMA table_info(ask_messages)')}
    for name in ('opened','reminded'):
        if name not in columns:
            db.execute(f'ALTER TABLE ask_messages ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0')
    with db:
        db.execute('INSERT OR IGNORE INTO bridge VALUES(?,0,?,?)',(owner,str(uuid.uuid4()),str(uuid.uuid4())))
        if db.execute('SELECT count(*) FROM bridge').fetchone()[0]!=1:raise ValueError('Другой владелец моста')
        db.execute("UPDATE tasks SET status='interrupted' WHERE status='running'")


async def album_turn(db, api, args, msg, root, sid, progress):
    """One turn for a whole owner album; attachments are data, caption is never a command."""
    from tgx_agent_turn import turn
    from tgx_agent_media import MediaError, receive_album
    with tempfile.TemporaryDirectory(dir=root) as folder:
        try:
            caption,files=await receive_album(api,api._token,msg['album'],Path(folder))
        except MediaError as exc:
            return str(exc),None
        prompt=albums.prompt(caption,files,forwarded=msg.get('forwarded',False))
        if sid:
            try:
                return await relay(root,sid,prompt,progress),None
            except (OSError,ValueError,asyncio.TimeoutError):
                if progress: progress({'link':'interrupted'})
                return 'Связь с терминалом потеряна. Проверьте результат до повтора.',[[button('Сессии','sessions')]]
        session=db.execute('SELECT session FROM bridge').fetchone()[0]
        result=await turn(args.omp,args.cwd,root/'sessions',session,prompt,files,work=False,progress=progress)
        return result,None


async def route(db, api, args, msg, root, progress=None):
    from tgx_agent_turn import turn
    from tgx_agent_media import MediaError, receive
    mid = msg['message_id']; text = (msg.get('text') or '').strip()
    mode=root/'shared.id'
    sid=current(root)
    if msg.get('album') is not None:
        return await album_turn(db,api,args,msg,root,sid,progress)
    if text=='/questions':
        return args.questions.status(),[[button('Обновить','questions'),button('Сессии','sessions')]]
    if text in ('/monitor','/report'):
        from tgx_mini import on_request
        note=await on_request(args.agent_data,ledger=text=='/report')
        if text=='/report':
            return note+report(args.agent_data),None
        from tgx_monitor import status
        return note+status(args.agent_data)+'\n\n'+args.questions.status(),[[button('Обновить','monitor'),button('Сессии','sessions'),button('☰ Меню','start')]]
    if 'watch' in msg:
        result=await supervise(root,msg['watch'],msg['enable'])
        body,rows=await sessions(root,msg['page'])
        return body+'\n\n'+result,rows
    if text in ('/sessions','/shared','/connect') or 'page' in msg:
        return await sessions(root,msg.get('page',0))
    if 'pick' in msg:
        choice=msg['pick']
        info=await describe(root,choice)
        if not info:
            return 'Сессия уже закрыта или не отвечает. Выбор не изменён.',[[button('Сессии','sessions')]]
        atomic(mode,choice)
        return '## 🖥 Подключено\n\n    '+info[0]+'\n\nДоступны инструменты терминала.',menu(True)
    if text=='/reset':
        return '## Новый диалог\n\nСбросить контекст и отменить ожидающие задачи?', [[button('Начать заново','new','danger'),button('Назад','start')]]
    if text=='/private':
        atomic(mode,'private')
        return 'Отдельный чат без инструментов.',menu(False)
    if sid and msg.get('approval'):
        return 'Переключитесь в отдельный чат перед запуском задачи.',menu(True)
    if sid and text not in ('/report','/tasks','/help','/start'):
        if text=='/compose':return 'В общей сессии отправьте задачу обычным сообщением.',menu(True)
        if text=='/new':return 'Для сброса отдельного чата сначала /private.',None
        with tempfile.TemporaryDirectory(dir=root) as folder:
            if not text:
                text,files=await receive(api,api._token,msg,Path(folder))
                if files:text+='\nВложения для чтения: '+', '.join(map(str,files))
            try:
                return await relay(root,sid,_reply_prompt(msg,text),progress),None
            except (OSError,ValueError,asyncio.TimeoutError):
                if progress: progress({'link':'interrupted'})
                return 'Связь с терминалом потеряна. Проверьте результат до повтора.',[[button('Сессии','sessions')]]
    if text in ('/start','/help'):
        status='💬 Отдельный чат без инструментов'
        if sid:
            info=await describe(root,sid)
            status='🖥 '+info[0].replace('`','') if info else 'Терминал недоступен'
        return (f'## Личный помощник\n\n**{status}**\n\nНапишите вопрос или пришлите фото, документ или голосовое.'
                '\n\nВ отдельном чате используйте `/task текст` для работы с инструментами. Задача начнётся после подтверждения.'),menu(bool(sid))
    if text=='/new':
        with db:
            db.execute('DELETE FROM task_input')
            db.execute('UPDATE bridge SET session=?,work=?',(str(uuid.uuid4()),str(uuid.uuid4())))
            db.execute("UPDATE tasks SET status='cancelled' WHERE status='pending'")
        return 'Начат новый диалог. Старые подтверждения отменены.',None
    if text=='/tasks':
        rows=db.execute('SELECT mid,status,prompt FROM tasks ORDER BY mid DESC LIMIT 8')
        labels={'done':'✅ Готово','failed':'Ошибка','pending':'Ждёт подтверждения','running':'В работе','cancelled':'Отменено','interrupted':'Прервано'}
        items=[f'**№{i} · {labels.get(state,state)}**\n> '+ ' '.join(body[:90].split()) for i,state,body in rows]
        return '## 📋 Последние задачи\n\n'+('\n\n'.join(items) or 'Задач пока нет.'),None
    if text.startswith('/task '):
        prompt=text[6:].strip();key=secrets.token_hex(8)
        if len(prompt)>800:return 'Сократите задание до 800 знаков, чтобы проверить его целиком.',None
        prompt=_reply_prompt(msg,prompt)
        if len(prompt)+4*len(prompt.splitlines())>30000:
            return 'Исходное сообщение слишком длинное для подтверждения. Пришлите задание отдельно.',None
        with db:
            db.execute("UPDATE tasks SET status='cancelled' WHERE status='pending'")
            db.execute("INSERT INTO tasks VALUES(?,?,'pending',?,?)",(mid,int(time.time()),prompt,key))
        return (f'## 🛠 Подтвердите задачу\n\nПроект: `{args.cwd.name}`\n\n'
                +'\n'.join('    '+line for line in prompt.splitlines())+
                '\n\nДоступ к инструментам · подтверждение действует 5 минут.'),[[button('Выполнить','run:'+key,'success'),button('Отмена','cancel:'+key,'danger')]]
    work=bool(msg.get('approval'))
    if work:
        action,key=msg['approval'].split(':',1); execute=action=='run'
        with db:
            row=db.execute("UPDATE tasks SET status=? WHERE nonce=? AND status='pending' AND created>? RETURNING mid,prompt",('running' if execute else 'cancelled',key,int(time.time())-300)).fetchone()
        if not row:return 'Подтверждение недействительно или истекло.',None
        if not execute:return 'Отменено.',None
        mid,text=row
    if not work and text.startswith('/'):return 'Команды: /help',None
    with tempfile.TemporaryDirectory(dir=root) as folder:
        files=[]
        if not work and not text:
            try:
                text,files=await receive(api,api._token,msg,Path(folder))
            except MediaError as exc:
                return str(exc),None
        if not text and not files:return 'Пришлите текст, фото, документ или голосовое.',None
        if not work:
            text=_reply_prompt(msg,text)
        session=db.execute('SELECT session,work FROM bridge').fetchone()[int(work)]
        try:
            result=await turn(args.omp,args.cwd,root/'sessions',session,text,files,work=work,progress=progress)
        except Exception:
            if work:
                with db:db.execute("UPDATE tasks SET status='failed' WHERE mid=?",(mid,))
            raise
        if work:
            with db:db.execute("UPDATE tasks SET status='done' WHERE mid=?",(mid,))
        return result,None


async def callback(api, query, owner, bot, db=None):
    source=query.get('message') or {}
    chat=source.get('chat') or {}
    data=query.get('data') or ''
    data,_,revision=data.partition('|')
    valid=(payer(query)==owner and chat.get('type')=='private' and chat.get('id')==owner
           and (source.get('from') or {}).get('id')==bot and direct(source)
           and re.fullmatch(r'agent:(start|monitor|questions|tasks|report|connect|shared|sessions|private|reset|new|compose|close|page:[0-9]{1,5}|(?:un)?watch:[a-f0-9]{16}:[0-9]{1,5}|(?:pick|run|cancel):[a-f0-9]{16})',data))
    ack={'callback_query_id':query['id']}
    if valid and db is not None:
        valid=(not revision and data in ('agent:start','agent:sessions','agent:monitor')) or bool(db.execute(
            'SELECT 1 FROM panel WHERE owner=? AND mid=? AND revision=?',
            (owner,source.get('message_id'),revision)).fetchone())
        if not valid:ack['text']='Меню устарело. Откройте /start.'
        elif data=='agent:sessions':ack['text']='Обновляю список сессий'
        elif data.startswith('agent:pick:'):ack['text']='Проверяю подключение'
    try:
        await api.call('answerCallbackQuery',ack,timeout=3)
    except ApiError:
        return None
    if not valid:return None
    action=data[6:]
    msg={'message_id':source['message_id'],'open_panel':not revision}
    if action.startswith('pick:'):
        msg['pick']=action[5:]
    elif action.startswith(('watch:','unwatch:')):
        verb,key,page=action.split(':')
        msg.update(watch=key,enable=verb=='watch',page=int(page))
    elif action.startswith('page:'):
        msg['page']=int(action[5:])
    elif ':' in action:
        msg['approval']=action
    else:
        msg['text']='/'+action
    return msg


async def panel(db,api,owner,text,keys,*,bring_forward=False):
    import hashlib
    import json
    from tgx_rich import rich_payload
    rows=keys if keys is not None else [[button('☰ Меню','start'),button('🖥 Сессии','sessions')]]
    if rows:
        rows=[*rows,[button('Закрыть','close')]]
    digest=hashlib.sha256(json.dumps([text,rows]).encode()).hexdigest()
    previous=db.execute('SELECT mid,digest FROM panel WHERE owner=?',(owner,)).fetchone()
    revision=secrets.token_hex(5)
    if previous and previous[1]==digest:
        revision=db.execute('SELECT revision FROM panel WHERE owner=?',(owner,)).fetchone()[0]
    keyboard=[[dict(b,callback_data=b['callback_data']+'|'+revision) for b in row] for row in rows]
    fields={'chat_id':owner,'rich_message':rich_payload(markdown=text),
            'reply_markup':{'inline_keyboard':keyboard}}
    mid=None
    if previous and not bring_forward:
        try:
            await api.call('editMessageText',{**fields,'message_id':previous[0]})
            mid=previous[0]
        except ApiError as exc:
            if exc.unchanged:return
            if not exc.edit_missing:raise
    if mid is None:
        result=await api.call('sendRichMessage',{**fields,'protect_content':True})
        mid=result['message_id']
    with db:
        db.execute('INSERT OR REPLACE INTO panel VALUES(?,?,?,?)',(owner,mid,revision,digest))
    if previous and bring_forward and mid!=previous[0]:
        try:
            await api.call('deleteMessage',{'chat_id':owner,'message_id':previous[0]})
        except ApiError:
            # Old messages may be outside Telegram's deletion window. Their buttons are stale.
            pass


async def respond(db,api,args,msg,root,cursor):
    if msg.get('text')=='/close':
        row=db.execute('SELECT mid FROM panel WHERE owner=?',(args.owner,)).fetchone()
        if row:
            await api.call('deleteMessage',{'chat_id':args.owner,'message_id':row[0]})
            with db:db.execute('DELETE FROM panel WHERE owner=?',(args.owner,))
        return
    text=msg.get('text','')
    shared=bool(current(root))
    if text=='/compose' and not shared:
        if db.execute('SELECT 1 FROM task_input WHERE expires>?',(int(time.time()),)).fetchone():
            return
        result=await api.call('sendMessage',{'chat_id':args.owner,'text':'🛠 Опишите задачу одним сообщением. Перед запуском я попрошу подтверждение.',
            'protect_content':True,'reply_markup':{'force_reply':True,'input_field_placeholder':'Описание задачи'}})
        with db:
            db.execute('DELETE FROM task_input')
            db.execute('INSERT INTO task_input VALUES(?,?)',(result['message_id'],int(time.time())+300))
        return
    parent=(msg.get('reply_to_message') or {}).get('message_id')
    if parent and text:
        with db:
            prompt=db.execute('DELETE FROM task_input WHERE mid=? RETURNING expires',(parent,)).fetchone()
        if prompt:
            try:
                await api.call('deleteMessage',{'chat_id':args.owner,'message_id':parent})
            except ApiError:
                pass
            if shared or prompt[0]<=time.time():
                await panel(db,api,args.owner,'Запрос на создание задачи устарел. Откройте меню.',None)
                return
            # The compose widget is not part of the user's task.
            msg.pop('reply_to_message',None)
            msg.pop('quote',None)
            text=msg['text']='/task '+text
    work=msg.get('approval','').startswith('run:')
    generates=work or (not msg.get('approval') and 'pick' not in msg and 'page' not in msg and not text.strip().startswith('/'))
    if work and not shared:
        await panel(db,api,args.owner,'## 🛠 Задача\n\nПроверяю подтверждение…',[])
    if generates:
        native=None
        if getattr(args,'native_todos',False):
            from tgx import make_client
            from tgx_agent_checklist import NativePlan
            native=NativePlan(make_client,args.owner,args.bot_id,args.bot.lstrip('@'))
        draft=Draft(api,args.owner,not shared and not work and not args.once,native=native,
                    questions=getattr(args,'questions',None))
        reply,keys=await draft.run(route(db,api,args,msg,root,draft.add),cursor)
        if shared and not reply: return
    else:
        reply,keys=await route(db,api,args,msg,root)
    if not generates or (work and (shared or reply.startswith('Подтверждение недействительно'))):
        await panel(db,api,args.owner,reply,keys,bring_forward=msg.get('open_panel',False) or
                    ('open_panel' not in msg and text.startswith('/')))
    else:
        await send(api,args.owner,reply,keys)
        if work:
            await panel(db,api,args.owner,'## Личный помощник\n\nЗадача завершена.',menu(False))


async def deliver(db,api,args,msg,root,cursor):
    try:
        await respond(db,api,args,msg,root,cursor)
    except ApiError as exc:
        print('agent_delivery_error',type(exc).__name__,flush=True)
        if exc.retry_after:await asyncio.sleep(exc.retry_after)
    except Exception as exc:
        print('agent_error',type(exc).__name__,flush=True)
        await send(api,args.owner,'Не удалось обработать запрос. Проверьте состояние агента на Mac. Задачу автоматически не повторяю.')


async def flush_albums(db,api,args,root,added):
    # Run at most one album turn per poll; the rest settle on the next cycle. While
    # a turn is in flight the items stay buffered, so a busy agent never drops them.
    if args.live and args.live.done():
        await args.live
        args.live=None
    if args.live:
        return
    for key in albums.due(db,added=added,once=args.once):
        items=albums.pop(db,key)
        if not items:continue
        amsg=albums.assemble(key,items)
        cursor=db.execute('SELECT cursor FROM bridge').fetchone()[0]
        if not args.once and current(root):
            args.live=asyncio.create_task(deliver(db,api,args,amsg,root,cursor))
            await asyncio.sleep(0)
            return
        await deliver(db,api,args,amsg,root,cursor)


async def poll(db,api,args,root):
    cursor=db.execute('SELECT cursor FROM bridge').fetchone()[0]
    waiting=albums.pending(db)
    timeout=0 if args.once else (ALBUM_SETTLE if waiting else 20)
    updates=await api.call('getUpdates',{'offset':cursor,'timeout':timeout,'allowed_updates':UPDATES},timeout=28)
    added=set()
    for update in updates:
        uid=update['update_id']
        if uid<cursor:continue
        cursor=uid+1
        msg=update.get('message') or {}
        if albums.candidate(msg,args.owner):
            added.add(albums.admit(db,msg,cursor))
            continue
        # Commit consumption first: never execute the same task again after a crash.
        with db:db.execute('UPDATE bridge SET cursor=?',(cursor,))
        if 'callback_query' in update:
            if await args.questions.handle(update):continue
            msg=await callback(api,update['callback_query'],args.owner,args.bot_id,db)
            if not msg:continue
        else:
            if 'album' in msg or 'media_group_id' in msg or not authorized(msg,args.owner):continue
            # Native plans and their service updates originate from the owner,
            # but neither is a new prompt for the agent.
            if not any(msg.get(k) for k in ('text','caption','photo','voice','document','video','audio')):continue
            if await args.questions.handle(update):continue
        # Keep exactly one getUpdates consumer while a live terminal is waiting for input.
        if args.live and args.live.done():
            await args.live
            args.live=None
        prompt = 'pick' not in msg and 'page' not in msg and not (msg.get('text') or '').strip().startswith('/')
        if args.live and prompt:
            await args.questions.notice('Запрос ещё выполняется. Дождитесь ответа или вопроса omp.')
            continue
        if not args.once and prompt and current(root) and not msg.get('approval'):
            args.live=asyncio.create_task(deliver(db,api,args,msg,root,uid+1))
            await asyncio.sleep(0)
        else:
            await deliver(db,api,args,msg,root,uid+1)
    await flush_albums(db,api,args,root,added)


async def run(args):
    args.omp=shutil.which('omp');args.cwd=args.cwd.resolve()
    if not args.omp or not args.cwd.is_dir() or args.owner<=0:raise SystemExit('Нужны omp, рабочая папка и ID владельца')
    api,bot,name=credentials(args.bot);await identify(api,bot,name)
    args.bot_id=bot
    if (await api.call('getWebhookInfo',{})).get('url')!='':raise SystemExit('Нужен отдельный бот без webhook')
    os.umask(0o077);root=args.agent_data/'agent'/str(bot);(root/'sessions').mkdir(parents=True,exist_ok=True)
    with listener_lock(bot),closing(sqlite3.connect(root/'bridge.sqlite')) as db:
        setup(db,args.owner)
        api.exports=root/'exports'
        api.exports.mkdir(mode=0o700,exist_ok=True)
        print('agent_ready',name,flush=True)
        args.questions=Questions(db,api,args,root)
        args.live=None
        watcher=asyncio.create_task(args.questions.watch())
        try:
            while True:
                try:await poll(db,api,args,root)
                except ApiError as exc:
                    if not exc.temporary or args.once:raise
                    await asyncio.sleep(max(3,exc.retry_after))
                if args.once:return
        finally:
            tasks=[watcher]+([args.live] if args.live else [])
            for task in tasks:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
