"""Telegram rendering for the private agent. Only public text enters this layer."""
import asyncio
from contextlib import suppress
import re
import secrets
import time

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
    rows.append([button('🔔 Мониторинг','monitor')])
    if shared:
        return rows + [[switch,button('💬 Отдельный чат','private')]]
    return [[button('🛠 Новая задача', 'compose', 'primary')], *rows, [switch, button('Новый диалог', 'reset')]]


def markdown(text):
    # Do not turn model-supplied image URLs into requests to third-party hosts.
    return re.sub(r'!\[', '[', text)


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
    rows = keys or [[button('☰ Меню', 'start'),button('🖥 Сессии','sessions')]]
    # Bound UTF-16 length even when the entire answer consists of astral symbols.
    parts = list(pieces(text.strip() or 'Нет текста ответа.', 16000))
    for index, part in enumerate(parts):
        markup = {'reply_markup': {'inline_keyboard': rows}} if index == len(parts)-1 else {}
        try:
            rich = rich_payload(markdown=markdown(part))
            await api.call('sendRichMessage', {**base, **markup, 'rich_message': rich})
            continue
        except RichError:
            pass
        except ApiError as exc:
            # Never resend on an ambiguous network failure.
            if not exc.refused or exc.temporary:
                raise
        chunks = list(pieces(part, 2000))
        for i, chunk in enumerate(chunks):
            await api.call('sendMessage', {**base, **(markup if i == len(chunks)-1 else {}),
                'text': chunk, 'link_preview_options': {'is_disabled': True}})


class Draft:
    """Coalesce token bursts; never block omp stdout on a network call."""
    def __init__(self, api, owner, stoppable):
        self.api = api
        self.owner = owner
        self.id = secrets.randbelow(2**31-1)+1
        self.stoppable = stoppable
        self.text = ''
        self.changed = asyncio.Event()
        self.done = asyncio.Event()
        self.writes = 0

    def add(self, delta):
        self.text = (self.text + delta)[-8000:] if delta else ''
        self.changed.set()

    async def typing(self):
        # Clients without draft rendering still need a visible activity signal.
        while not self.done.is_set():
            started = time.monotonic()
            try:
                await self.api.call('sendChatAction', {'chat_id':self.owner,'action':'typing'}, timeout=3)
            except ApiError as exc:
                if exc.retry_after or not exc.temporary:
                    return
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.done.wait(), max(0, started+4-time.monotonic()))

    async def render(self):
        while not self.done.is_set():
            self.changed.clear()
            partial = self.text.strip()
            fields = {'chat_id': self.owner, 'draft_id': self.id, 'can_stop': self.stoppable}
            try:
                if partial:
                    rich = rich_payload(markdown=markdown(partial))
                    await self.api.call('sendRichMessageDraft', {**fields,'rich_message':rich}, timeout=3)
                    self.writes += 1
                else:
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
        finally:
            self.done.set()
            self.changed.set()
            if not job.done(): job.cancel()
            await asyncio.gather(render,typing,job,*([stop] if stop else []),return_exceptions=True)
            if self.writes: print('agent_drafts',self.writes,flush=True)
