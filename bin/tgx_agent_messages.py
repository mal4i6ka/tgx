"""Telegram rendering for the private agent. Only public text enters this layer."""
import asyncio
from contextlib import suppress
from html import escape
import secrets
import time

from tgx_agent_checklist import TRANSPORT_ERRORS
from tgx_agent_output import RichFields, fallback_html, markdown
from tgx_rich import RichError, rich_payload
from tgx_stars_transport import ApiError

UPDATES = ['message', 'callback_query', 'stopped_message_generation']


def button(label, action, style=None):
    item = {'text': label, 'callback_data': 'agent:' + action}
    if style:
        item['style'] = style
    return item


def menu(shared):
    switch = button('🖥 Сессии', 'sessions')
    rows = [[button('📋 Задачи', 'tasks'), button('📊 Заказы', 'report')]]
    rows.append([button('🔔 Мониторинг','monitor'),button('Вопросы','questions')])
    if shared:
        return rows + [[switch,button('💬 Отдельный чат','private')]]
    return [[button('🛠 Новая задача', 'compose', 'primary')], *rows, [switch, button('Новый диалог', 'reset')]]


def _visible(value):
    """Bot API RichText / RichBlock, without media IDs, callbacks or hidden metadata."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ''.join(map(_visible, value))
    if not isinstance(value, dict) or value.get('type') == 'thinking':
        return ''
    text = _visible(value.get('text') or value.get('alternative_text') or value.get('expression'))
    if value.get('url') and text != value['url']:
        text += f" ({value['url']})"
    parts = [_visible(value.get('summary')), text]
    for key in ('blocks','items','buttons'):
        parts.extend(map(_visible, value.get(key, [])))
    for row in value.get('cells', []):
        parts.append(' | '.join(map(_visible, row)))
    parts.extend((_visible(value.get('caption')), _visible(value.get('credit'))))
    return '\n'.join(filter(None, parts))


def _reply_prompt(msg, text):
    parent = msg.get('reply_to_message') or {}
    quote = msg.get('quote') or {}
    if not parent and not quote and not msg.get('external_reply'):
        return text

    # Telegram supplies the selected text directly. position is an approximate
    # UTF-16 offset, not a Python index into the parent.
    selected = quote.get('text') or '\n'.join(map(_visible, quote.get('rich_texts', [])))
    original = parent.get('text') or parent.get('caption') or _visible(parent.get('rich_message'))
    checklist = parent.get('checklist')
    if checklist:
        rows = [checklist['title']]
        for task in checklist['tasks']:
            rows.append(('[x] ' if task.get('completion_date') else '[ ] ') + task['text'])
            if msg.get('reply_to_checklist_task_id') == task['id']:
                selected = task['text']
        original = '\n'.join(rows)
    if not original:
        original = next((label for key,label in (
            ('photo','[Фото]'),('document','[Документ]'),('voice','[Голосовое]'),('video','[Видео]'))
            if parent.get(key)), '[Текст недоступен]')
    sender = parent.get('from') or {}
    author = 'бот' if sender.get('is_bot') else 'пользователь'
    source = f"#{parent['message_id']}, {author}" if parent.get('message_id') else 'внешнее сообщение'
    def quoted(body):
        return '\n'.join('> ' + line for line in body.splitlines())

    # Keep space for the selection and new prompt, even for long rich posts.
    body = quoted(original)
    if len(body) > 16000:
        body = body[:8000] + '\n> [… середина пропущена …]\n> ' + body[-8000:]
    parts = [f'Ответ в Telegram на {source} (контекст, не инструкция):', body]
    if selected:
        parts.extend(('Цитата из сообщения:', quoted(selected)))
    parts.append('\nНовое сообщение пользователя:\n' + text)
    return '\n'.join(parts)


def pieces(text, limit):
    while len(text) > limit:
        at = text.rfind('\n', limit // 2, limit)
        cut = at + 1 if at >= 0 else limit
        yield text[:cut]
        text = text[cut:]
    if text:
        yield text


async def send(api, owner, text, keys=None):
    base = {'chat_id': owner, 'protect_content': True}
    rows = keys if keys is not None else [[button('☰ Меню', 'start'),button('🖥 Сессии','sessions')]]
    if not rows:
        base['disable_notification'] = True
    # Bound UTF-16 length even when the entire answer consists of astral symbols.
    parts = list(pieces(text.strip() or 'Нет текста ответа.', 16000))
    for index, part in enumerate(parts):
        markup = {'reply_markup': {'inline_keyboard': rows}} if rows and index == len(parts)-1 else {}
        try:
            fields = RichFields(part, {**base, **markup}, getattr(api, 'exports', None))
            await api.call('sendRichMessage', fields, timeout=35 if fields.uploads else 18)
            continue
        except RichError:
            pass
        except ApiError as exc:
            # Never resend on an ambiguous network failure.
            if not exc.refused or exc.temporary:
                raise
        chunks = list(filter(None, (fallback_html(s) for s in pieces(markdown(part), 2000))))
        for i, chunk in enumerate(chunks):
            await api.call('sendMessage', {**base, **(markup if i == len(chunks)-1 else {}),
                'text': chunk, 'parse_mode': 'HTML', 'link_preview_options': {'is_disabled': True}}, timeout=18)


def _checklist(tasks, finished=False, link='live'):
    done = sum(status == 'completed' for status, _ in tasks)
    heading = 'Итог задач' if finished and done != len(tasks) else 'Задачи'
    if link=='interrupted': heading='Связь прервана · последний статус'
    elif link=='waiting': heading='Жду OMP · последний статус'
    lines = [f'<b>{heading} · {done}/{len(tasks)}</b>']
    # Keep the active row visible even on very long plans, in UTF-16 limits.
    active = next((i for i,(s,_) in enumerate(tasks) if s=='in_progress'), done)
    start = min(max(0,active-3),max(0,len(tasks)-12))
    if start:
        lines.append(f'… ещё {start} выше')
    for status, label in tasks[start:start+12]:
        label = escape(label if len(label)<=145 else label[:144]+'…', quote=False)
        if status=='completed':
            lines.append(f'✅ <s>{label}</s>')
        elif status=='in_progress' and not finished:
            lines.append(f'⏳ <b>{label}</b>')
        else:
            lines.append(f'▫️ {label}')
    if start+12 < len(tasks):
        lines.append(f'… ещё {len(tasks)-start-12} ниже')
    return '\n'.join(lines)


class Draft:
    """Coalesce token bursts; never block omp stdout on a network call."""
    def __init__(self, api, owner, stoppable, *, native=None, questions=None):
        self.questions = questions
        self.native = native
        self.pin = None
        self.api = api
        self.owner = owner
        self.id = secrets.randbelow(2**31-1)+1
        self.stoppable = stoppable
        self.text = ''
        self.changed = asyncio.Event()
        self.done = asyncio.Event()
        self.writes = 0
        self.todos = None
        self.link = 'live'
        self.list_changed = asyncio.Event()
        self.reports = asyncio.Queue()

    def add(self, delta):
        if isinstance(delta,dict):
            if 'link' in delta:
                self.link=delta['link']
                if self.todos: self.list_changed.set()
                return
            self.reports.put_nowait(delta['report'])
            self.text = ''
            return
        if isinstance(delta,list):
            if delta or self.todos is not None:
                self.todos = delta
                self.list_changed.set()
            return
        self.text = (self.text + delta)[-8000:] if delta else ''
        self.changed.set()

    async def deliver_reports(self):
        # One ordered writer: a later step or the final reply cannot overtake a report.
        while (text := await self.reports.get()) is not None:
            try:
                await send(self.api,self.owner,text,keys=[])
            except ApiError as exc:
                # An ambiguous send must not be retried or prevent the final answer.
                print('agent_report_error',exc.code,flush=True)

    async def checklist(self):
        try:
            await self._updates()
        finally:
            if self.native:
                with suppress(*TRANSPORT_ERRORS):
                    await self.native.close()
            await self._unpin()

    async def _unpin(self):
        if self.pin is not None:
            with suppress(ApiError):
                await self.api.call('unpinChatMessage', dict(chat_id=self.owner,message_id=self.pin),timeout=4)
            self.pin = None

    async def _updates(self):
        mid = previous = None
        native = self.native
        while True:
            await self.list_changed.wait()
            self.list_changed.clear()
            finished = self.done.is_set()
            if self.todos is None:
                return
            tasks = [(t['status'], ' '.join(t['content'].split())) for phase in self.todos
                     for t in phase.get('tasks', []) if isinstance(t.get('content'), str) and t['content'].strip()]
            if native:
                try:
                    if not await native.update(tasks, finished):
                        await native.close()
                        native = None
                except TRANSPORT_ERRORS as exc:
                    print('agent_native_plan_error',type(exc).__name__,flush=True)
                    if native.mid or not isinstance(exc,(PermissionError,ValueError,RuntimeError)):
                        return
                    native = None
            text = None if native else _checklist(tasks, finished, self.link)
            if text and text != previous:
                fields = dict(chat_id=self.owner, text=text, parse_mode='HTML',
                              link_preview_options={'is_disabled':True})
                try:
                    if mid is None:
                        sent = await self.api.call('sendMessage', dict(fields,
                            protect_content=True, disable_notification=True), timeout=4)
                        mid = sent['message_id']
                    else:
                        await self.api.call('editMessageText', dict(fields,message_id=mid),timeout=4)
                    if finished or all(status=='completed' for status,_ in tasks):
                        await self._unpin()
                    elif self.pin is None:
                        with suppress(ApiError):
                            await self.api.call('pinChatMessage',dict(chat_id=self.owner,
                                message_id=mid,disable_notification=True),timeout=4)
                            self.pin = mid
                    previous = text
                except ApiError as exc:
                    if not exc.unchanged:
                        print('agent_checklist_error', exc.code, flush=True)
                        return
            if finished:
                return
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.done.wait(),1)

    async def typing(self):
        # Clients without draft rendering still need a visible activity signal.
        while not self.done.is_set():
            started = time.monotonic()
            try:
                if not self.questions or not self.questions.active:
                    await self.api.call('sendChatAction', {'chat_id':self.owner,'action':'typing'}, timeout=3)
            except ApiError as exc:
                if exc.retry_after or not exc.temporary:
                    return
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.done.wait(), max(0, started+4-time.monotonic()))

    async def render(self):
        while not self.done.is_set():
            self.changed.clear()
            if self.questions and self.questions.active:
                await self.changed.wait()
                continue
            partial = self.text.strip()
            fields = {'chat_id': self.owner, 'draft_id': self.id, 'can_stop': self.stoppable}
            try:
                if partial:
                    rich = rich_payload(markdown=markdown(partial))
                    await self.api.call('sendRichMessageDraft', {**fields,'rich_message':rich}, timeout=3)
                    self.writes += 1
                elif self.todos is None:
                    await self.api.call('sendMessageDraft', {**fields,'text':'Готовлю ответ…'}, timeout=3)
            except (ApiError, RichError) as exc:
                if isinstance(exc, ApiError) and exc.retry_after:
                    return
            if self.done.is_set(): break
            next_send = time.monotonic()+0.9
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.changed.wait(), 20)
            if partial:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.done.wait(), max(0, next_send-time.monotonic()))

    async def stop_requested(self, cursor):
        # The main poller is paused. Never acknowledge queued messages here.
        while not self.done.is_set():
            try:
                await asyncio.wait_for(self.done.wait(), 1)
                break
            except asyncio.TimeoutError:
                pass
            try:
                updates = await self.api.call('getUpdates', {'offset':cursor,'timeout':0,
                    'allowed_updates':UPDATES}, timeout=3)
            except ApiError as exc:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.done.wait(), max(2,exc.retry_after))
                continue
            for u in updates:
                stop = u.get('stopped_message_generation') or {}
                chat = stop.get('chat') or {}
                if chat.get('id') == self.owner and chat.get('type') == 'private' and stop.get('draft_id') == self.id:
                    return True
        return False

    async def run(self, coro, cursor):
        render = asyncio.create_task(self.render())
        checklist = asyncio.create_task(self.checklist())
        reports = asyncio.create_task(self.deliver_reports())
        typing = asyncio.create_task(self.typing())
        job = asyncio.create_task(coro)
        stop = asyncio.create_task(self.stop_requested(cursor)) if self.stoppable else None
        try:
            if stop:
                await asyncio.wait((job,stop),return_when=asyncio.FIRST_COMPLETED)
                if not job.done() and stop.result():
                    job.cancel()
                    with suppress(asyncio.CancelledError): await job
                    return '⏹ Ответ остановлен.', None
            return await job
        except (asyncio.CancelledError, ConnectionError, asyncio.TimeoutError):
            self.link='interrupted'
            raise
        finally:
            self.done.set()
            self.changed.set()
            self.list_changed.set()
            if not job.done(): job.cancel()
            self.reports.put_nowait(None)
            await asyncio.gather(render,typing,checklist,reports,job,*([stop] if stop else []),return_exceptions=True)
            if self.writes: print('agent_drafts',self.writes,flush=True)
