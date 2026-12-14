"""One selected terminal's live ask. No model calls, no saved form data."""
import asyncio
from contextlib import suppress
from html.parser import HTMLParser
import math
import re
import secrets

from tgx_agent_sessions import KEY, current, relay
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
        rows, lines, self.actions = [], ['Вопрос от omp', ''], []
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
            else:
                lines.append('\nВыберите вариант или ответьте текстом. Затем нажмите «Отправить».')
            if len(rows)>90 or len('\n'.join(lines).encode('utf-16-le'))>7600:
                self.form = None
                return self.render()
        else:
            lines.append('Вопрос требует просмотра в терминале. Откройте выбранную сессию omp на Mac.')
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
        self.active = None
        self.lock = asyncio.Lock()

    async def edit(self, q):
        q.pending_edit = True
        try:
            await self.api.call('editMessageText',dict(chat_id=self.args.owner,message_id=q.mid,**q.render()))
        except ApiError as exc:
            if not exc.unchanged: raise
        q.pending_edit = False

    async def close(self, status):
        q,self.active = self.active,None
        if q and q.mid:
            q.closed = status
            with suppress(ApiError): await self.edit(q)

    async def refresh(self):
        key = current(self.root)
        item = None
        if key:
            try:
                state = await asyncio.wait_for(relay(self.root,key,ask=True),2)
                item = state.get('question')
            except asyncio.TimeoutError:
                return
            except (OSError,ValueError):
                pass
        if self.active and (self.active.key!=key or not item or self.active.id!=item['id']):
            await self.close('Вопрос закрыт в терминале или сессия отключена.')
        if self.active and self.active.pending_edit:
            await self.edit(self.active)
        if item and not self.active and KEY.fullmatch(item['id']) and current(self.root)==key:
            q = self.active = Question(key,item)
            old = self.db.execute('SELECT mid FROM ask_messages WHERE ticket=?',(q.id,)).fetchone()
            if old:
                q.mid = old[0]
                await self.edit(q)
                return
            result = await self.api.call('sendMessage',dict(chat_id=self.args.owner,protect_content=True,**q.render()))
            q.mid = result['message_id']
            with self.db:self.db.execute('INSERT INTO ask_messages VALUES(?,?)',(q.mid,q.id))

    async def watch(self):
        while True:
            try:
                async with self.lock: await self.refresh()
            except ApiError as exc:
                print('agent_ask_error',exc.code,flush=True)
                if exc.retry_after:
                    if self.active and not self.active.mid: self.active = None
                    await asyncio.sleep(exc.retry_after)
                elif self.active and self.active.mid and not exc.temporary:
                    self.active.pending_edit = False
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
        async with self.lock:
            q = self.active
            if query:
                match = re.fullmatch(r'ask:([0-9a-f]{16}):([0-9a-f]{10}):(\d{1,3})',query['data'])
                valid = (q and q.form and not q.pending_edit and q.mid and q.mid==source.get('message_id') and match and match[1]==q.id
                         and match[2]==q.revision and current(self.root)==q.key and int(match[3])<len(q.actions))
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
                    await self.close('Нет подтверждения от терминала. Проверьте сессию на Mac.')
                    return True
                status = 'Вопрос отменён.' if action=='cancel' else 'Ответ принят в omp.'
                await self.close(status if result.get('accepted') else 'Вопрос уже закрыт.')
                return True
            if not q and current(self.root) and not (msg.get('text') or '').startswith('/'):
                await self.refresh()
                q = self.active
            parent = (msg.get('reply_to_message') or {}).get('message_id')
            if parent and (not q or q.mid!=parent) and self.db.execute('SELECT 1 FROM ask_messages WHERE mid=?',(parent,)).fetchone():
                return await self.notice('Этот вопрос уже закрыт.')
            if not q or (not parent and (msg.get('text') or '').startswith('/')): return False
            if not q.mid or not q.form or current(self.root)!=q.key:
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
