"""Private-chat Mini App launcher. URLs come from operator configuration, never messages."""
from dataclasses import dataclass
from html import escape
import re
from urllib.parse import urlsplit

CATALOG='🧰 Инструменты'
BUYERS='👥 Выбрать заказчика'
INVOICE='➕ Новый заказ'
PICK_ID=71001

def picker():
    return {'text':'👤 Выбрать по имени','request_users':{'request_id':PICK_ID,'user_is_bot':False,
            'max_quantity':1,'request_name':True,'request_username':True}}

def selected(db,account,bot,who,tools,shared,username):
    tool=next((t for t in tools if t.name==INVOICE),None)
    if who!=account or not tool or not isinstance(shared,dict) or shared.get('request_id')!=PICK_ID:return None
    users=shared.get('users')
    if not isinstance(users,list) or len(users)!=1 or not isinstance(users[0],dict):return None
    user=users[0];peer=user.get('user_id')
    if type(peer) is not int or not 0<peer<2**52:return None
    name=' '.join(user[k] for k in ('first_name','last_name') if isinstance(user.get(k),str) and user[k])
    handle=user.get('username')
    label=escape(name or 'Пользователь Telegram')
    if isinstance(handle,str) and re.fullmatch(r'[a-zA-Z0-9_]{1,32}',handle):label+=' @'+handle
    if peer!=account and not db.execute("SELECT 1 FROM stars_bot_events WHERE bot=? AND chat_id=? AND kind='start' AND status='replied' LIMIT 1",(bot,peer)).fetchone():
        return f'{label} ещё не открыл чат для счетов. Попросите нажать «Старт» у @{escape(username)}, затем выберите заказчика ещё раз.',[[picker()],[CATALOG]]
    return f'Заказчик: <b>{label}</b>\nНажмите «Новый заказ». Получатель уже выбран.',[[tool.button(peer)],[picker(),CATALOG]]

@dataclass(frozen=True)
class Tool:
    name: str
    url: str
    owner_only: bool

    def button(self,peer=None):
        url=self.url + (f'#peer={peer}' if peer is not None and self.name==INVOICE else '')
        return {'text':self.name,'web_app':{'url':url}}


def https(value):
    if not isinstance(value,str) or len(value)>1800 or not value.isascii() or any(c.isspace() or not c.isprintable() for c in value) or '\\' in value:
        raise ValueError('Mini App: нужен HTTPS URL')
    url=urlsplit(value)
    if url.scheme!='https' or not url.hostname or url.username is not None or url.password is not None or url.fragment:
        raise ValueError('Mini App: нужен HTTPS URL без учётных данных и фрагмента')
    return value


def catalog(cfg):
    base=cfg.get('mini_app_url'); tools=[]
    if base:
        https(base)
        if urlsplit(base).query:raise ValueError('mini_app_url: укажите базовый URL без параметров')
        tools.extend((Tool(INVOICE,base+'?tool=invoice',True),Tool('🧮 Конвертер',base+'?tool=convert',False)))
    for extra in cfg.get('mini_tools',[]):
        name=extra['name']; audience=extra['audience']
        if not isinstance(name,str) or not name.isprintable() or not 1<=len(name)<=48 or audience not in ('owner','all') or name in {x.name for x in tools}:
            raise ValueError('mini_tools: проверьте название и audience')
        tools.append(Tool(name,https(extra['url']),audience=='owner'))
    return tuple(tools)


def launch(db,account,bot,who,text,tools):
    """Return (HTML, keyboard) or None. Only called for original private messages."""
    owner=who==account; available=[t for t in tools if not t.owner_only or owner]
    if text in (CATALOG,'/tools'):
        rows=[[t.button()] for t in available]
        if owner and any(t.name==INVOICE for t in tools):rows.insert(1,[picker()])
        return '🧰 <b>Инструменты</b>\nВыберите, что открыть внутри Telegram.',rows+[['🏠 В кабинет']]
    if not owner or not any(t.name==INVOICE for t in tools):return None
    match=re.fullmatch(r'Клиент · ([1-9][0-9]{0,15})',text)
    if match:
        peer=int(match[1]); present=db.execute("SELECT 1 FROM stars_bot_events WHERE bot=? AND chat_id=? AND kind='start' AND status='replied'",(bot,peer)).fetchone()
        if not present:return 'Заказчик не найден.',[[BUYERS]]
        t=next(t for t in tools if t.name==INVOICE)
        return f'Покупатель <code>{peer}</code>\nОткройте форму. Перед отправкой сверьте получателя и сумму.',[[t.button(peer)],[BUYERS,CATALOG]]
    more=re.fullmatch(r'Ещё заказчики · ([1-9][0-9]{0,15})',text)
    if text!=BUYERS and not more:return None
    rows=db.execute("SELECT DISTINCT chat_id FROM stars_bot_events WHERE bot=? AND kind='start' AND status='replied' AND chat_id>? AND chat_id!=? ORDER BY chat_id LIMIT 9",(bot,int(more[1]) if more else 0,account)).fetchall()
    keys=[[f'Клиент · {peer}'] for peer, in rows[:8]]
    if len(rows)>8:keys.append([f'Ещё заказчики · {rows[7][0]}'])
    return ('<b>Заказчики</b>\nВыберите Telegram ID покупателя.' if rows else 'Здесь появятся покупатели, нажавшие «Старт» у бота.'),keys+[[CATALOG]]
