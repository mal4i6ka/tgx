"""Single-owner Telegram inbox for a dedicated local omp session."""
import asyncio
import json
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
from tgx_agent_messages import Draft, UPDATES, button, menu, send


def register(sub, data):
    p = sub.add_parser('agent', help='личный мост Telegram → omp (отдельный бот)')
    p.add_argument('--as', dest='bot', required=True)
    p.add_argument('--owner', type=int, required=True, help='числовой ID владельца')
    p.add_argument('--cwd', type=Path, default=Path.cwd())
    p.add_argument('--once', action='store_true')
    p.set_defaults(func=run, agent_data=data)
    live=sub.add_parser('live', help='открыть сессию omp с доступом владельца через Telegram')
    live.add_argument('session_id',type=uuid.UUID)
    live.add_argument('--as',dest='bot',required=True)
    live.set_defaults(func=terminal,agent_data=data)


async def terminal(args):
    _,bot,_=credentials(args.bot)
    root=args.agent_data/'agent'/str(bot)
    root.mkdir(parents=True,mode=0o700,exist_ok=True)
    sid=str(args.session_id)
    path=root/'live.sock'
    if path.exists():
        try:
            _,w=await asyncio.open_unix_connection(path)
        except ConnectionRefusedError:
            path.unlink()
        else:
            w.close()
            raise SystemExit('Уже есть активная сессия моста')
    os.environ.update(TGX_LIVE_SOCKET=str(path.resolve()),TGX_LIVE_SESSION=sid)
    (root/'live.id').write_text(sid)
    os.execvp('omp',['omp','--resume',sid,'--extension',str(Path(__file__).with_name('tgx_live.ts'))])


async def relay(root,sid,text=None,progress=None):
    try:
        reader,writer=await asyncio.open_unix_connection(root/'live.sock',limit=4*1024*1024)
    except OSError:
        return 'Терминал не подключён. Запустите tgx live или вернитесь в /private.'
    try:
        payload=dict(session=sid,text=text,ping=text is None,tag=secrets.token_hex(8))
        writer.write(json.dumps(payload,ensure_ascii=False).encode()+b'\n')
        await writer.drain()
        async with asyncio.timeout(600):
            if text is None:
                return (await reader.read()).decode()
            async for line in reader:
                event=json.loads(line)
                if 'answer' in event:
                    return event['answer']
                if progress and 'delta' in event:
                    progress(event['delta'])
        return 'Ответ не получен. Проверьте терминал.'
    finally:
        writer.close()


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
        CREATE TABLE IF NOT EXISTS task_input(mid INTEGER PRIMARY KEY, expires INTEGER);''')
    with db:
        db.execute('INSERT OR IGNORE INTO bridge VALUES(?,0,?,?)',(owner,str(uuid.uuid4()),str(uuid.uuid4())))
        if db.execute('SELECT count(*) FROM bridge').fetchone()[0]!=1:raise ValueError('Другой владелец моста')
        db.execute("UPDATE tasks SET status='interrupted' WHERE status='running'")


async def route(db, api, args, msg, root, progress=None):
    from tgx_agent_turn import turn
    from tgx_agent_media import MediaError, receive
    mid = msg['message_id']; text = (msg.get('text') or '').strip()
    mode=root/'shared.id'
    if text=='/connect':
        return '## 🖥 Общая сессия\n\nСообщения будут иметь доступ к инструментам открытого терминала. Подключиться?', [[button('Подключить','shared','primary'),button('Назад','start')]]
    if text=='/reset':
        return '## Новый диалог\n\nСбросить контекст и отменить ожидающие задачи?', [[button('Начать заново','new','danger'),button('Назад','start')]]
    if text=='/shared':
        if not (root/'live.id').exists():return 'Сначала подключите терминал через tgx live.',None
        sid=(root/'live.id').read_text()
        result=await relay(root,sid)
        if result!='online':return result,None
        mode.write_text(sid)
        return 'Подключён терминал omp. Сообщения имеют права этой сессии, включая инструменты. /private — выйти.',None
    if text=='/private':
        mode.unlink(missing_ok=True)
        return 'Отдельный чат без инструментов.',None
    if mode.exists() and msg.get('approval'):
        return 'Переключитесь в отдельный чат перед запуском задачи.',menu(True)
    if mode.exists() and text not in ('/report','/tasks','/help','/start'):
        if text=='/new':return 'Для сброса отдельного чата сначала /private.',None
        with tempfile.TemporaryDirectory(dir=root) as folder:
            if not text:
                text,files=await receive(api,api._token,msg,Path(folder))
                if files:text+='\nВложения для чтения: '+', '.join(map(str,files))
            return await relay(root,mode.read_text(),text,progress),None
    if text in ('/start','/help'):
        status='🖥 Общая сессия с инструментами' if mode.exists() else '💬 Отдельный чат без инструментов'
        return (f'## Личный помощник\n\n**{status}**\n\nНапишите вопрос или пришлите фото, документ или голосовое.'
                '\n\nВ отдельном чате используйте `/task текст` для работы с инструментами. Задача начнётся после подтверждения.'),menu(mode.exists())
    if text=='/report':return report(args.agent_data),None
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


async def callback(api, query, owner, bot):
    source=query.get('message') or {}
    chat=source.get('chat') or {}
    data=query.get('data','')
    valid=(payer(query)==owner and chat.get('type')=='private' and chat.get('id')==owner
           and (source.get('from') or {}).get('id')==bot and direct(source)
           and isinstance(data,str) and re.fullmatch(r'agent:(start|tasks|report|connect|shared|private|reset|new|compose|(?:run|cancel):[a-f0-9]{16})',data))
    try:
        await api.call('answerCallbackQuery',{'callback_query_id':query['id']},timeout=3)
    except ApiError:
        return None
    if not valid:return None
    action=data[6:]
    msg={'message_id':source['message_id']}
    if ':' in action:
        msg['approval']=action
    else:
        msg['text']='/'+action
    return msg


async def respond(db,api,args,msg,root,cursor):
    text=msg.get('text','')
    shared=(root/'shared.id').exists()
    if text=='/compose' and not shared:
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
            if shared or prompt[0]<=time.time():
                await send(api,args.owner,'Запрос на создание задачи устарел. Откройте меню.')
                return
            text=msg['text']='/task '+text
    work=msg.get('approval','').startswith('run:')
    generates=work or (not msg.get('approval') and not text.strip().startswith('/'))
    if generates:
        draft=Draft(api,args.owner,not shared and not work and not args.once)
        reply,keys=await draft.run(route(db,api,args,msg,root,draft.add),cursor)
    else:
        reply,keys=await route(db,api,args,msg,root)
    await send(api,args.owner,reply,keys)


async def poll(db,api,args,root):
    cursor=db.execute('SELECT cursor FROM bridge').fetchone()[0]
    updates=await api.call('getUpdates',{'offset':cursor,'timeout':0 if args.once else 20,'allowed_updates':UPDATES},timeout=28)
    for update in updates:
        uid=update['update_id']
        # Commit consumption first: never execute the same task again after a crash.
        with db:db.execute('UPDATE bridge SET cursor=?',(uid+1,))
        if 'callback_query' in update:
            msg=await callback(api,update['callback_query'],args.owner,args.bot_id)
            if not msg:continue
        else:
            msg=update.get('message') or {}
            if not authorized(msg,args.owner):continue
        try:
            await respond(db,api,args,msg,root,uid+1)
        except ApiError as exc:
            print('agent_delivery_error',type(exc).__name__,flush=True)
            if exc.retry_after:await asyncio.sleep(exc.retry_after)
        except Exception as exc:
            print('agent_error',type(exc).__name__,flush=True)
            await send(api,args.owner,'Не удалось обработать запрос. Проверьте состояние агента на Mac. Задачу автоматически не повторяю.')


async def run(args):
    args.omp=shutil.which('omp');args.cwd=args.cwd.resolve()
    if not args.omp or not args.cwd.is_dir() or args.owner<=0:raise SystemExit('Нужны omp, рабочая папка и ID владельца')
    api,bot,name=credentials(args.bot);await identify(api,bot,name)
    args.bot_id=bot
    if (await api.call('getWebhookInfo',{})).get('url')!='':raise SystemExit('Нужен отдельный бот без webhook')
    os.umask(0o077);root=args.agent_data/'agent'/str(bot);(root/'sessions').mkdir(parents=True,exist_ok=True)
    with listener_lock(bot),closing(sqlite3.connect(root/'bridge.sqlite')) as db:
        setup(db,args.owner);print('agent_ready',name,flush=True)
        while True:
            try:await poll(db,api,args,root)
            except ApiError as exc:
                if not exc.temporary or args.once:raise
                await asyncio.sleep(max(3,exc.retry_after))
            if args.once:return
