"""Opt-in Telegram freelance inbox. Operator facts are private to TGX_HOME."""
import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from telethon import types
import tgx_render as render
from tgx_concierge_policy import KINDS, decide

FACTS = ('location', 'niche', 'workflow', 'portfolio', 'format')


def positive(arg: str) -> int:
    n = int(arg)
    if n < 1:
        raise argparse.ArgumentTypeError('ожидается положительное число')
    return n


def register(sub, handler):
    p = sub.add_parser('concierge', help='автоответы по заказам в личке (только после настройки)')
    p.set_defaults(func=handler)
    parts = p.add_subparsers(dest='operation', required=True)
    import tgx_stars_ledger, tgx_stars_transport, tgx_sbp_handoff
    for module in (tgx_stars_ledger,tgx_stars_transport,tgx_sbp_handoff):
        prior=set(parts.choices)
        module.register(parts)
        for leaf in parts.choices.keys()-prior:
            parts.choices[leaf].set_defaults(payment_handler=module.command)
    merchant=parts.add_parser('stars-service',help='управлять отдельной службой Stars в launchd')
    merchant.add_argument('action',choices=('start','stop','status'))
    merchant.add_argument('--as',dest='payment_bot',required=True)
    init = parts.add_parser('init', help='привязать настройки к текущему аккаунту; отправка выключена')
    cfg = parts.add_parser('configure', help='изменить свои ответы и режим обнаружения; затем перезапустить службу')
    for target in (init, cfg):
        for key in FACTS:
            target.add_argument('--'+key, help='свой ответ: '+key)
        for key in ('discover','model'):
            target.add_argument('--'+key, action=argparse.BooleanOptionalAction, default=None)
        target.add_argument('--interval', type=positive, metavar='SEC')
        target.add_argument('--payment-support',metavar='@USER',help='публичный Telegram-контакт поддержки для /paysupport')
        target.add_argument('--mini-app-url',metavar='HTTPS_URL',help='доверенная страница инструментов; пустая строка выключает встроенные Mini Apps')
    add = parts.add_parser('add', help='разрешить ответы только на будущие сообщения этого пользователя')
    add.add_argument('peer',help='точный @username или положительный user ID')
    add.add_argument('--kind',choices=sorted(KINDS-{'new_job'}))
    for key in ('case','price','format'):
        add.add_argument('--'+key)
    rm=parts.add_parser('remove',help='исключить диалог из автоматических ответов');rm.add_argument('peer_id',type=positive)
    parts.add_parser('profiles',help='настроенные собеседники и площадки')
    parts.add_parser('hunt-on',help='разрешить службе искать заказы и писать по приглашениям из hunt.json')
    parts.add_parser('hunt-off',help='запретить новые отклики, не останавливая обработку входящих')
    parts.add_parser('prospects',help='свежие подходящие объявления из hunt.json; без отправки')
    parts.add_parser('creatives',help='подтверждённые отправки, ответы, заказы и оплаты по кейсу')
    outcome=parts.add_parser('outcome',help='подтвердить заказ или оплату по конкретному доказательству')
    outcome.add_argument('peer_id',type=positive);outcome.add_argument('stage',choices=('order','paid'));outcome.add_argument('evidence')
    run=parts.add_parser('run',help='дежурить в терминале; новые подходящие входящие получают реальные ответы');run.add_argument('--once',action='store_true');run.add_argument('--interval',type=positive)
    preview=parts.add_parser('preview',help='проверить решение по тексту без Telegram и отправки');preview.add_argument('peer_id',type=positive);preview.add_argument('text')
    for key, desc in [('status','состояние процесса и последний успешный обход'),('start','включить отдельное дежурство launchd на macOS'),('stop','выключить службу launchd')]:parts.add_parser(key,help=desc)
    for key,desc in [('review','решения, которые требуют разбора'),('log','последние решения без текста переписки')]:
        pp=parts.add_parser(key,help=desc);pp.add_argument('--limit',type=positive,default=20)


def read(path):
    try:
        value=json.loads(path.read_text())
    except FileNotFoundError:
        raise SystemExit('Нет настроек дежурства: сначала tgx concierge init') from None
    if not isinstance(value,dict):raise ValueError(f'{path.name}: ожидается JSON-объект')
    return value


def settings(path):
    cfg = read(path)
    if type(cfg.get('account')) is not int or cfg['account'] < 1:
        raise ValueError('config.json: нужен положительный account')
    for field in ('model', 'discover'):
        if type(cfg.get(field)) is not bool:
            raise ValueError(f'config.json: {field} должен быть true или false')
    if type(cfg.get('interval',75)) is not int or cfg.get('interval',75)<1:
        raise ValueError('config.json: interval должен быть положительным')
    if not isinstance(cfg.get('defaults'),dict) or not isinstance(cfg.get('campaigns'),list):
        raise ValueError('config.json: нужны defaults (объект) и campaigns (массив)')
    for c in cfg['campaigns']:
        if not isinstance(c,dict) or not isinstance(c.get('name'),str) or not c['name'].strip() or c.get('kind')!='campaign':
            raise ValueError('config.json: у кампании нужны name и kind=campaign')
    return cfg


def save(path, obj):
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,delete=False) as f:
        try:
            json.dump(obj,f,ensure_ascii=False,indent=2);f.write('\n');f.flush();os.fsync(f.fileno());f.close();os.replace(f.name,path)
        finally:
            Path(f.name).unlink(missing_ok=True)


@contextmanager
def edit_lock(root):
    import fcntl
    root.mkdir(parents=True,mode=0o700,exist_ok=True)
    with os.fdopen(os.open(root/'config.lock',os.O_RDWR|os.O_CREAT,0o600),'r+') as f:
        fcntl.flock(f,fcntl.LOCK_EX);yield


def options(cfg,args):
    cfg['defaults'].update({k:getattr(args,k) for k in FACTS if getattr(args,k) is not None})
    support=getattr(args,'payment_support',None)
    if support is not None:
        import re
        if not re.fullmatch(r'@[A-Za-z][A-Za-z0-9_]{3,31}',support):
            raise ValueError('payment-support: укажите @username')
        cfg['payment_support']=support
    if getattr(args,'mini_app_url',None) is not None:
        from tgx_stars_tools import catalog
        cfg['mini_app_url']=args.mini_app_url
        catalog(cfg)
    for k in ('discover','model','interval'):
        if getattr(args,k) is not None:cfg[k]=getattr(args,k)
    return cfg


def audit(root,operation,limit=20):
    path=root/'jobs.sqlite'
    if not path.exists():return {} if operation=='status' else []
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        if operation=='status':
            return {'last_ok':dict(db.execute('select key,value from settings')).get('last_ok'),
                    'pending':db.execute("select count(*) from reply_outbox where status in ('pending','accepted')").fetchone()[0],
                    'closed':db.execute('select count(*) from closed').fetchone()[0]}
        where="WHERE d.state='review'" if operation=='review' else ''
        return [dict(r) for r in db.execute(f'''SELECT d.peer,d.mid,d.state,d.reason,d.at,o.verified_mid FROM decisions d
               LEFT JOIN reply_outbox o ON o.peer=d.peer AND o.mid=d.mid {where} ORDER BY d.at DESC,d.mid DESC LIMIT ?''',(limit,))]


async def command(args,data,make_client,entry):
    from tgx_concierge_service import manage
    root=(data/'job-concierge').resolve(); conf=root/'config.json'; peers=root/'profiles.json'; op=args.operation
    try:
        for key in ('interval','limit','peer_id'):
            n=getattr(args,key,None)
            if n is not None and (type(n) is not int or n<1):raise ValueError(f'{key}: нужно положительное целое число')
        if (root/'mini.remote').exists():
            # The local SQLite replica is not an authority for replies or money.
            if op in ('status','log','review','creatives','stars-status','stars-events'):
                from tgx_mini import on_request
                warning=await on_request(data,ledger=True)
                if warning:
                    raise RuntimeError('Нет свежего отчёта: проверьте связь с Mac mini через Tailscale.')
            if op=='status':
                with closing(sqlite3.connect((data/'monitor'/'state.sqlite').as_uri()+'?mode=ro',uri=True)) as db:
                    workers={k:{'at':at,'ok':bool(ok and fresh),'detail':detail} for k,at,ok,detail,fresh in db.execute(
                        "SELECT name,at,ok,detail,at>unixepoch()-360 FROM mini_health WHERE name IN ('jobs','stars','orders_notify')")}
                render.emit({'host':'Mac mini','replica':True,'service':workers,**audit(root,op)})
                return
            if op in ('creatives','stars-status','stars-events'):
                cfg=settings(conf)
                with closing(sqlite3.connect((root/'jobs.sqlite').as_uri()+'?mode=ro',uri=True)) as db:
                    if op=='creatives':
                        from tgx_prospect_report import report
                        result=report(db,cfg['account'])
                    elif op=='stars-status':
                        from tgx_stars_ledger import get
                        order=get(db,cfg['account'],args.bot_id,args.order_id)
                        result={k:order[k] for k in ('order_id','bot_id','peer','stars','state','created_at','paid_at','refunded_at')}
                    else:
                        from tgx_stars_transport import credentials
                        _,bot,_=credentials(args.bot)
                        if not 1<=args.limit<=500:raise ValueError('--limit must be in 1..500')
                        db.row_factory=sqlite3.Row
                        result=[dict(row) for row in db.execute('SELECT update_id,kind,status,chat_id,message_id,at FROM stars_bot_events WHERE bot=? ORDER BY at DESC,update_id DESC LIMIT ?',(bot,args.limit))]
                render.emit(result)
                return
            if op not in ('log','review','profiles','preview','prospects'):
                raise ValueError('Рабочая база на Mac mini. Локальная копия только для чтения. Используйте администрирование на Mini.')
        if op=='stop':result=manage('stop',root,entry)
        elif op=='status':result={'configured':conf.is_file(),'profiles':len(read(peers)) if peers.exists() else 0,**audit(root,op),'service':manage('status',root,entry)}
        elif op in ('log','review'):result=audit(root,op,args.limit)
        elif op=='init':
            if conf.exists():raise ValueError('Дежурство уже настроено; используйте configure')
            c=await make_client(receive_updates=False)
            try:me=await c.get_me()
            finally:await c.disconnect()
            if not me or me.bot:raise ValueError('Нужна авторизованная пользовательская сессия')
            with edit_lock(root):
                if any(x.exists() for x in (conf,peers,root/'jobs.sqlite')):raise ValueError('Каталог не пуст: не заменяю существующую привязку')
                from tgx_concierge_worker import check_owner, database
                with closing(database(root/'jobs.sqlite')) as db:
                    check_owner(db,me.id,verified=True)
                cfg=options({'account':me.id,'discover':False,'model':False,'interval':75,'campaigns':[],'defaults':{}},args);save(peers,{});save(conf,cfg)
            result={'configured':True,'account':me.id,'sending':False}
        else:
            cfg=settings(conf)
            from tgx_prospect import campaign, enabled
            if op=='stars-service':
                if args.action=='start' and not cfg.get('payment_support'):
                    raise ValueError('Сначала настройте configure --payment-support @USER')
                render.emit(manage(args.action,root,entry,payment_bot=args.payment_bot))
                return
            if hasattr(args,'payment_handler'):
                result=await args.payment_handler(args,root,cfg,make_client)
                if result is not None: render.emit(result)
                return
            if op=='configure':
                with edit_lock(root):cfg=options(read(conf),args);save(conf,cfg)
                result={'config':str(conf),'restart_required':True}
            elif op=='add':
                if not (args.peer.startswith('@') or args.peer.isdecimal()):raise ValueError('Укажите точный @username или user ID')
                c=await make_client(receive_updates=False)
                try:
                    me=await c.get_me()
                    if not me or me.id!=cfg['account']:raise ValueError('Telegram-аккаунт не совпадает с настройками')
                    u=await c.get_entity(types.PeerUser(int(args.peer)) if args.peer.isdecimal() else args.peer)
                    if not isinstance(u,types.User) or u.bot or u.deleted or u.is_self or u.id==777000 or u.support or u.scam or u.fake:raise ValueError('Нужен личный диалог с человеком')
                    last=await c.get_messages(u,limit=1)
                finally:await c.disconnect()
                with edit_lock(root):
                    items=read(peers);key=str(u.id);profile=items.setdefault(key,{'floor':last[0].id if last else 0,'kind':'generic'})
                    profile.update({k:getattr(args,k) for k in ('kind','price','case','format') if getattr(args,k) is not None});profile['name']=u.username or '';save(peers,items)
                result={'peer':u.id,'kind':profile['kind'],'floor':profile['floor']}
            elif op=='remove':
                from tgx_concierge_worker import check_owner, database
                with edit_lock(root):
                    items=read(peers)
                    with closing(database(root/'jobs.sqlite')) as db,db:
                        check_owner(db,cfg['account'])
                        db.execute('insert or ignore into closed values(?)',(args.peer_id,))
                    items.pop(str(args.peer_id),None);save(peers,items)
                result={'blocked_peer':args.peer_id}
            elif op in ('hunt-on','hunt-off'):
                with edit_lock(root):
                    flag=root/'hunt.enabled'
                    if op=='hunt-on':
                        campaign(root)
                        save(flag,cfg['account'])
                    else:flag.unlink(missing_ok=True)
                result={'outreach_enabled':enabled(root,cfg['account'])}
            elif op=='prospects':
                from tgx_concierge_worker import connection
                from tgx_prospect_finder import find
                sources,offers=campaign(root)
                async with connection(make_client,cfg['account']) as c:
                    result=[item for item in await find(c,sources,max_age_days=7,limit=90) if item['kind'] in {o['kind'] for o in offers}]
            elif op in ('creatives','outcome'):
                from tgx_concierge_worker import check_owner,database
                from tgx_prospect_report import mark,report
                with closing(database(root/'jobs.sqlite')) as db:
                    check_owner(db,cfg['account'])
                    result=report(db,cfg['account']) if op=='creatives' else mark(db,cfg['account'],args.peer_id,args.stage,args.evidence)
            elif op=='profiles':result=read(peers)
            elif op=='preview':
                profile=read(peers).get(str(args.peer_id))
                if not profile:raise ValueError('Нет настроенного профиля с этим ID')
                state,value=decide({**cfg['defaults'],**profile,'model':cfg['model']},[dict(id=1,text=args.text,out=False,media=False)])
                result={'action':state,'reply' if state=='send' else 'reason':value,'sent':False}
            elif op=='start':result=manage('start',root,entry)
            else:
                from tgx_concierge_worker import run
                await run(root,cfg,make_client,once=args.once,interval=args.interval or cfg.get('interval',75));return
        render.emit(result)
    except (ValueError,KeyError,RuntimeError,sqlite3.Error,OSError) as e:raise SystemExit(str(e)) from None
