"""Private questions from the active and explicitly supervised terminals."""
import asyncio
from contextlib import suppress
from html.parser import HTMLParser
import math
import re
import secrets
import time

from tgx_agent_messages import send
from tgx_agent_sessions import KEY, current, relay, supervised, watching
from tgx_stars_transport import ApiError, direct, payer


class Form(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = {}
        self.answers = {}
        self.lines = []
        self.label = self.choice = self.select = self.textarea = None
        self.deck = ('Да', 'Нет')
        self.feed(html)
        self.close()
        if not self.fields or len(self.fields) > 12:
            raise ValueError('unsupported form')

    def field(self, attrs, kind):
        name = attrs.get('name')
        if not name or name in ('__proto__','constructor','prototype') or kind not in (
                'radio','checkbox','select','multi','text','number','url','date','email','card'):
            raise ValueError('unsupported control')
        if name not in self.fields:
            self.fields[name] = dict(kind=kind, options=[], required=False)
            self.lines.append(('field', name))
        field = self.fields[name]
        if field['kind'] != kind:
            raise ValueError('mixed controls')
        field['required'] |= 'required' in attrs
        return name

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ('script','style','svg','img','video','audio','iframe') or 'disabled' in a:
            raise ValueError('requires terminal')
        if tag == 'booldeck':
            self.deck = (a.get('yes') or 'Да', a.get('no') or 'Нет')
        elif tag == 'card':
            self.label = []
            self.choice = (self.field(a,'card'), None, False)
        elif tag == 'label':
            self.label = []
        elif tag == 'select':
            if self.label:
                self.lines.append(' '.join(self.label))
            self.label = None
            self.select = self.field(a,'multi' if 'multiple' in a else 'select')
        elif tag == 'option':
            self.label = []
            self.choice = (self.select, a.get('value'), 'selected' in a)
        elif tag in ('input','textarea'):
            kind = a.get('type','text')
            if kind in ('radio','checkbox'):
                self.choice = (self.field(a,kind),a.get('value','on'),'checked' in a)
                if self.label is None:
                    self.handle_endtag('label')
            else:
                if self.label:
                    self.lines.append(' '.join(self.label))
                self.label = None
                name = self.field(a,kind)
                self.answers[name] = a.get('value','')
                if tag == 'textarea':
                    self.textarea = name

    def handle_data(self, data):
        if self.textarea:
            self.answers[self.textarea] += data
        elif data.strip():
            (self.lines if self.label is None else self.label).append(data.strip())

    def handle_endtag(self, tag):
        if tag == 'select':
            self.select = None
        elif tag == 'textarea':
            self.textarea = None
        elif tag in ('label','option','card'):
            label = ' '.join(self.label or [])
            if self.choice:
                name, value, checked = self.choice
                if name not in self.fields:
                    raise ValueError('missing field')
                field = self.fields[name]
                if tag == 'card':
                    field['options'] = list(zip(self.deck,(True,False)))
                    self.lines.insert(-1,label)
                else:
                    value = label if value is None else value
                    field['options'].append((label or value, value))
                    if checked or (field['kind']=='select' and len(field['options'])==1):
                        if field['kind'] in ('checkbox','multi'):
                            self.answers.setdefault(name,[]).append(value)
                        else:
                            self.answers[name] = value
            elif label:
                self.lines.append(label)
            self.label = self.choice = None

    def submit(self):
        data = {}
        for name,field in self.fields.items():
            val = self.answers.get(name)
            if field['required'] and (val is None or val==[] or not str(val).strip()):
                raise ValueError('Заполните поле: '+name)
            if field['kind'] in ('checkbox','multi'):
                val = val or []
                if len(field['options'])==1:
                    val = val[0] if val else None
            if field['kind']=='number' and str(val).strip():
                try:
                    val = float(val)
                    if not math.isfinite(val): raise ValueError()
                    if val.is_integer(): val = int(val)
                except ValueError:
                    raise ValueError('Введите число: '+name) from None
            if val is not None:
                data[name] = val
        return data


class Question:
    def __init__(self, key, item):
        self.key, self.id, self.mid = key, item['id'], None
        self.label = ''
        self.background = False
        self.opened = int(time.time())
        self.reminded = False
        self.focus = None
        self.revision = secrets.token_hex(5)
        self.actions = []
        self.closed = None
        self.pending_edit = False
        try:
            self.form = Form(item['html'])
        except (ValueError, AssertionError):
            self.form = None

    def render(self):
        header = 'Под присмотром' if self.background else 'Вопрос от omp'
        rows, lines, self.actions = [], [header+(' · '+self.label if self.label else ''), ''], []
        def button(label, action, style=None):
            self.actions.append(action)
            b = dict(text=label[:60],callback_data=f'ask:{self.id}:{self.revision}:{len(self.actions)-1}')
            if style: b['style']=style
            return b
        if self.form:
            for line in self.form.lines:
                if isinstance(line,str):
                    lines.append(line)
                    continue
                name = line[1]
                field = self.form.fields[name]
                value = self.form.answers.get(name)
                multi = field['kind'] in ('checkbox','multi')
                for label,option in field['options']:
                    checked = option in (value or []) if multi else option==value
                    prefix = '✓ ' if checked else ''
                    number = len(self.actions)+1
                    lines.append(f'{prefix}{number}. {label}')
                    rows.append([button(f'{prefix}{number}. {label}',(name,option))])
                if field['kind'] not in ('select','multi','card'):
                    custom = 'Свой вариант' if field['options'] else 'Ввести ответ'
                    rows.append([button(custom if len(self.form.fields)==1 else f'{custom}: {name}',(name,None))])
                    values = (value or []) if multi else [value]
                    for v in values:
                        if v and not any(v==opt for _,opt in field['options']):
                            lines.append(f'{name}: {v}')
            if self.focus:
                lines.append('\nНапишите ответ на это сообщение: '+self.focus)
            elif self.background:
                lines.append('\nВыберите вариант или ответьте именно на это сообщение. Затем нажмите «Отправить».')
            else:
                lines.append('\nВыберите вариант или ответьте текстом. Затем нажмите «Отправить».')
            if len(rows)>90 or len('\n'.join(lines).encode('utf-16-le'))>7600:
                self.form = None
                return self.render()
        else:
            lines.append('Вопрос требует просмотра в терминале. Откройте эту сессию omp на Mac.')
        if self.closed:
            lines[-1] = '\n'+self.closed
            rows=[]
        elif self.form:
            rows.append([button('Отправить','send','success'),button('Отменить','cancel','danger')])
        return dict(text='\n'.join(lines),reply_markup={'inline_keyboard':rows},link_preview_options={'is_disabled':True})

    def choose(self, name, value, *, typed=False):
        field = self.form.fields[name]
        if value is None:
            self.focus = name
            return
        self.focus = None
        if field['kind'] in ('checkbox','multi'):
            selected = self.form.answers.setdefault(name,[])
            if typed:
                selected[:] = [v for v in selected if any(v==o for _,o in field['options'])]
            if value in selected: selected.remove(value)
            else: selected.append(value)
        else:
            self.form.answers[name] = value


class Questions:
    def __init__(self, db, api, args, root):
        self.db, self.api, self.args, self.root = db, api, args, root
        self.open = {}
        self.unavailable = set()
        self.lock = asyncio.Lock()

    @property
    def active(self):
        # A background form never pauses typing/streaming for the main chat.
        return self.open.get(current(self.root)) if self.open else None

    def status(self):
        selected = current(self.root)
        if not selected:
            return 'Вопросы omp: наблюдение приостановлено.'
        keys = supervised(self.root) | {selected}
        pending = [q for k,q in self.open.items() if k in keys]
        lines = [f'Вопросы omp: {len(pending)} · сессий: {len(keys)}']
        for q in pending:
            minutes = max(0,int(time.time())-q.opened)//60
            state = 'нет подтверждения доставки' if not q.mid else f'ждёт {minutes} мин'
            lines.append(f'    {q.label or q.key[-6:]} · {state}')
        if self.unavailable & keys:
            lines.append(f'Нет связи: {len(self.unavailable & keys)}. Проверьте /sessions.')
        return '\n'.join(lines)

    async def edit(self, q):
        q.pending_edit = True
        try:
            await self.api.call('editMessageText',dict(chat_id=self.args.owner,message_id=q.mid,**q.render()))
        except ApiError as exc:
            if not exc.unchanged: raise
        q.pending_edit = False

    async def close(self, key, status):
        q = self.open.pop(key,None)
        if q and q.mid:
            q.closed = status
            with suppress(ApiError): await self.edit(q)

    async def refresh(self):
        key = current(self.root)
        targets = supervised(self.root) | {key} if key else set()
        self.unavailable.intersection_update(targets)
        async with self.lock:
            for old in self.open.keys()-targets:
                await self.close(old,'Наблюдение за вопросом отключено.')
        await asyncio.gather(*(self.check(k) for k in targets))

    async def check(self,key):
        previous = self.open.get(key)
        try:
            state = await asyncio.wait_for(relay(self.root,key,ask=True),2)
        except (OSError,ValueError,asyncio.TimeoutError):
            self.unavailable.add(key)
            if not (self.root/(key+'.sock')).exists():
                async with self.lock:
                    await self.close(key,'Сессия отключена.')
                (self.root/('watch-'+key)).unlink(missing_ok=True)
            return
        if not isinstance(state,dict) or not self.valid_state(state):
            self.unavailable.add(key)
            return
        self.unavailable.discard(key)
        try:
            async with self.lock:
                if not watching(self.root,key) or self.open.get(key) is not previous:
                    return
                await self.sync(key,state)
        except ApiError as exc:
            print('agent_ask_error',exc.code,flush=True)
            q = self.open.get(key)
            if exc.retry_after:
                if q and not q.mid: self.open.pop(key,None)
                await asyncio.sleep(exc.retry_after)
            elif q and q.mid and not exc.temporary:
                q.pending_edit = False

    @staticmethod
    def valid_state(state):
        for name,identifier,body in (('question','id','html'),('final','ticket','answer')):
            item=state.get(name)
            if item is not None and not (isinstance(item,dict) and isinstance(item.get(identifier),str)
                    and KEY.fullmatch(item[identifier]) and isinstance(item.get(body),str)):
                return False
        return all(isinstance(state.get(field,''),str) for field in ('project','session'))

    async def sync(self,key,state):
        item = state.get('question')
        final = state.get('final')
        background = current(self.root)!=key
        project = ' '.join(state.get('project','').split())[:40]
        label = project+' · '+state.get('session',key)[-6:] if project else key[-6:]
        if not background and (final or (item and key not in self.open)):
            # Only the selected terminal had unscoped tickets before supervision.
            for ticket in (item and item['id'],final and final['ticket']):
                if ticket and self.db.execute('SELECT 1 FROM ask_messages WHERE ticket=?',(ticket,)).fetchone():
                    with self.db:
                        self.db.execute('UPDATE ask_messages SET ticket=?,opened=? WHERE ticket=?',
                                        (key+':'+ticket,int(time.time()),ticket))
                        self.db.execute('UPDATE ask_finals SET ticket=? WHERE ticket=?',(key+':'+ticket,ticket))
        if final:
            ticket=final['ticket']
            scoped=key+':'+ticket
            # Reserve before sending: lost acknowledgements must not replay a final.
            with self.db:
                claimed=self.db.execute(
                    'INSERT OR IGNORE INTO ask_finals SELECT ticket FROM ask_messages WHERE ticket=?',
                    (scoped,)).rowcount
            if claimed:
                prefix = f'    {label}\n\n' if background else ''
                try:
                    await send(self.api,self.args.owner,prefix+final['answer'])
                except ApiError as exc:
                    print('agent_final_error',exc.code,flush=True)
            with suppress(OSError,ValueError,asyncio.TimeoutError):
                await asyncio.wait_for(relay(self.root,key,ask={'ack':ticket}),2)
        q=self.open.get(key)
        if q and (not item or q.id!=item['id']):
            await self.close(key,'Вопрос закрыт в терминале.')
            q=None
        if not item or not watching(self.root,key):
            return
        if not q:
            q=self.open[key]=Question(key,item)
            q.label,q.background=label,background
            scoped=key+':'+q.id
            old=self.db.execute('SELECT mid,opened,reminded FROM ask_messages WHERE ticket=?',(scoped,)).fetchone()
            if old:
                q.mid,q.opened,q.reminded=old
                await self.edit(q)
            else:
                result=await self.api.call('sendMessage',dict(chat_id=self.args.owner,protect_content=True,**q.render()))
                q.mid=result['message_id']
                with self.db:
                    self.db.execute('INSERT INTO ask_messages(mid,ticket,opened) VALUES(?,?,?)',(q.mid,scoped,q.opened))
        elif q.mid and (q.pending_edit or q.background!=background):
            q.background=background
            await self.edit(q)
        if q.mid and not q.reminded and time.time()-q.opened>=300 and watching(self.root,key):
            q.reminded=True
            with self.db:
                self.db.execute('UPDATE ask_messages SET reminded=1 WHERE mid=?',(q.mid,))
            await self.api.call('sendMessage',dict(chat_id=self.args.owner,protect_content=True,
                text=f'{label} · Вопрос ждёт ответа больше 5 минут. Откройте исходное сообщение.',
                reply_parameters={'message_id':q.mid}))

    async def watch(self):
        while True:
            await self.refresh()
            await asyncio.sleep(1)

    async def handle(self, update):
        query = update.get('callback_query')
        msg = update.get('message') or {}
        if query:
            if not (query.get('data') or '').startswith('ask:'): return False
            source = query.get('message') or {}
            chat = source.get('chat') or {}
            if not (payer(query)==self.args.owner and chat.get('id')==self.args.owner and chat.get('type')=='private'
                    and (source.get('from') or {}).get('id')==self.args.bot_id and direct(source)):
                return True
        parent = (msg.get('reply_to_message') or {}).get('message_id')
        selected=current(self.root)
        if not query and not self.active and selected and not (msg.get('text') or '').startswith('/'):
            if parent:
                await self.refresh()
            else:
                await self.check(selected)
        async with self.lock:
            mid = source.get('message_id') if query else parent
            q = next((v for v in self.open.values() if v.mid==mid),None) if mid else self.active
            if query:
                match = re.fullmatch(r'ask:([0-9a-f]{16}):([0-9a-f]{10}):(\d{1,3})',query['data'])
                valid = (q and q.form and not q.pending_edit and q.mid and q.mid==source.get('message_id') and match and match[1]==q.id
                         and match[2]==q.revision and watching(self.root,q.key) and int(match[3])<len(q.actions))
                ack = dict(callback_query_id=query['id'])
                if not valid: ack['text']='Этот вопрос уже закрыт.'
                with suppress(ApiError): await self.api.call('answerCallbackQuery',ack,timeout=3)
                if not valid: return True
                action = q.actions[int(match[3])]
                if isinstance(action,tuple):
                    q.revision = secrets.token_hex(5)
                    q.choose(*action)
                    await self.edit(q)
                    return True
                try:
                    payload = dict(id=q.id,cancel=True) if action=='cancel' else dict(id=q.id,data=q.form.submit())
                except ValueError as exc:
                    return await self.notice(str(exc))
                try:
                    result = await asyncio.wait_for(relay(self.root,q.key,ask=payload),3)
                except (OSError,ValueError,asyncio.TimeoutError):
                    await self.close(q.key,'Нет подтверждения от терминала. Проверьте сессию на Mac.')
                    return True
                status = 'Вопрос отменён.' if action=='cancel' else 'Ответ принят в omp.'
                await self.close(q.key,status if result.get('accepted') else 'Вопрос уже закрыт.')
                return True
            if parent and (not q or q.mid!=parent) and self.db.execute('SELECT 1 FROM ask_messages WHERE mid=?',(parent,)).fetchone():
                return await self.notice('Этот вопрос уже закрыт.')
            if not q or (not parent and (msg.get('text') or '').startswith('/')): return False
            if not parent and len(self.open)>1:
                return await self.notice('Открыто несколько вопросов. Ответьте на сообщение нужной сессии.')
            if not q.mid or not q.form or not watching(self.root,q.key):
                return await self.notice('Ответьте на открытый вопрос в терминале.')
            text = (msg.get('text') or '').strip()
            if not text or (parent and parent!=q.mid) or msg['message_id']<=q.mid:
                return await self.notice('Сначала ответьте на вопрос omp кнопками или текстом под ним.')
            name = q.focus or (next(iter(q.form.fields)) if len(q.form.fields)==1 else None)
            if not name or q.form.fields[name]['kind'] in ('card','select','multi'):
                return await self.notice('Выберите нужный пункт кнопкой под вопросом.')
            if len(text)>1000:
                return await self.notice('Сократите ответ до 1000 знаков или заполните форму в терминале.')
            q.revision = secrets.token_hex(5)
            q.choose(name,text,typed=True)
            await self.edit(q)
            return True

    async def notice(self,text):
        await self.api.call('sendMessage',dict(chat_id=self.args.owner,text=text,protect_content=True))
        return True
