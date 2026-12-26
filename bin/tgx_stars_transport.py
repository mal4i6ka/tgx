"""Dedicated merchant Bot API consumer. Never pay an invoice or transfer Stars.

getUpdates owns this bot's queue, including ordinary messages. Do not share the
bot with a webhook or another poller. Unhandled updates go to stars-events as
metadata, not copies of conversations. Only the next poll confirms the offset.
"""
import asyncio
from contextlib import closing, contextmanager
import fcntl
from http.client import HTTPSConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time

import tgx_bots
import tgx_concierge_worker as worker
import tgx_net
import tgx_stars_ledger as ledger


USERNAME = re.compile(r'[A-Za-z][A-Za-z0-9_]{3,31}')


def register(parts):
    inv = parts.add_parser('stars-invoice', help='отправить один счёт XTR покупателю заказа (не списание)')
    inv.add_argument('order_id')
    refund = parts.add_parser('stars-refund', help='полный возврат оплаченного заказа; только с ручным подтверждением в терминале')
    refund.add_argument('order_id')
    watch = parts.add_parser('stars-listen', help='эксклюзивный getUpdates выделенного платёжного бота; не совмещать с другими бот-службами')
    watch.add_argument('--once', action='store_true', help='обработать один пакет без ожидания новых событий')
    audit = parts.add_parser('stars-events', help='метаданные входящих событий, в том числе требующих разбора')
    audit.add_argument('--limit', type=int, default=30)
    for parser in (inv, refund, watch, audit):
        parser.add_argument('--as', dest='bot', required=True, metavar='BOT', help='имя бота из tgx bot token')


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


def _media_form(fields, media):
    boundary = secrets.token_hex(24)
    chunks = []
    for name in ('chat_id','parse_mode','caption','reply_markup','protect_content',media):
        if name not in fields:
            continue
        value = fields[name]
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'.encode())
        if name == media:
            info = (b'; filename="series.jpg"\r\nContent-Type: image/jpeg\r\n\r\n' if media=='photo'
                    else b'; filename="Studio.zip"\r\nContent-Type: application/zip\r\n\r\n')
            chunks.extend([info,value])
        else:
            text = json.dumps(value, ensure_ascii=False) if name in ('reply_markup','protect_content') else str(value)
            chunks.extend([b'\r\n\r\n',text.encode()])
        chunks.append(b'\r\n')
    chunks.append(f'--{boundary}--\r\n'.encode())
    return b''.join(chunks), 'multipart/form-data; boundary='+boundary


class BotAPI:
    def __init__(self, token):
        self._token = token

    def _request(self, method, fields, timeout):
        # No redirects, no URL-bearing exceptions, no transparent POST retries.
        try:
            with closing(HTTPSConnection('api.telegram.org', timeout=timeout, context=tgx_net.context())) as conn:
                media = {'sendPhoto':'photo', 'sendDocument':'document'}.get(method)
                if method in ('sendRichMessage','editMessageText') and getattr(fields, 'uploads', None):
                    payload, mime = fields.multipart()
                elif media and isinstance(fields.get(media), bytes):
                    payload, mime = _media_form(fields,media)
                else:
                    payload, mime = json.dumps(fields).encode(), 'application/json'
                conn.request('POST', '/bot' + self._token + '/' + method, payload, {'Content-Type': mime})
                response = conn.getresponse()
                status = response.status
                body = json.loads(response.read())
        except (OSError, HTTPException, ValueError):
            raise ApiError(method) from None
        if isinstance(body, dict):
            if status == 200 and body.get('ok') is True and 'result' in body:
                return body['result']
            if body.get('ok') is False and type(body.get('error_code')) is int:
                code = body['error_code']
                reason = str(body.get('description', '')).lower()
                expired = method == 'answerPreCheckoutQuery' and code == 400 and any(
                    phrase in reason for phrase in ('query is too old', 'query id is invalid', 'query_id_invalid'))
                delay = (body.get('parameters') or {}).get('retry_after', 0)
                error = ApiError(method, code, expired=expired, retry_after=delay if type(delay) is int else 0,
                                 refused=code in (400, 401, 403, 404, 429) and status < 500)
                if code == 400 and method == 'editMessageText':
                    error.edit_missing = 'message to edit not found' in reason or "message can't be edited" in reason
                    error.unchanged = 'message is not modified' in reason
                raise error
        raise ApiError(method, status if status != 200 else 0)

    async def voice_bytes(self, file_id, limit):
        import io
        from tgx_agent_media import MediaError, _download

        info = await self.call('getFile', {'file_id': file_id})
        path = info.get('file_path') if isinstance(info, dict) else None
        if not isinstance(path, str) or not re.fullmatch(r'(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*', path):
            raise MediaError('Invalid Telegram voice path')
        size = info.get('file_size')
        if not positive(size) or size > limit:
            raise MediaError('Invalid Telegram voice size')
        with io.BytesIO() as target:
            try:
                await asyncio.wait_for(asyncio.to_thread(_download, self._token, path, target, size), 25)
            except (HTTPException, OSError, ValueError):
                raise MediaError('Voice download unavailable') from None
            return target.getvalue()

    async def call(self, method, fields, timeout=6):
        try:
            return await asyncio.wait_for(asyncio.to_thread(self._request, method, fields, timeout), timeout)
        except asyncio.TimeoutError:
            raise ApiError(method) from None


def positive(n):
    return type(n) is int and 0 < n < 2**63


def credentials(name):
    username = name.removeprefix('@')
    if not USERNAME.fullmatch(username):
        raise ValueError('--as expects a registered bot username, not a token')
    bot = tgx_bots.Registry().get(username)
    match = re.fullmatch(r'([1-9][0-9]{0,18}):[A-Za-z0-9_-]{30,}', bot.token or '')
    if not match or not positive(int(match[1])) or bot.username.casefold() != username.casefold():
        raise ValueError('Invalid bot registry entry')
    return BotAPI(bot.token), int(match[1]), username


async def identify(api, bot, username):
    me = await api.call('getMe', {})
    if not (isinstance(me, dict) and me.get('is_bot') is True and positive(me.get('id')) and
            me['id'] == bot and isinstance(me.get('username'), str) and me['username'].casefold() == username.casefold()):
        raise ValueError('Authenticated Telegram bot does not match registry')


def ensure(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS stars_invoice_sends(
        account INTEGER, bot INTEGER, order_id TEXT, message_id INTEGER, PRIMARY KEY(account,bot,order_id));
        CREATE TABLE IF NOT EXISTS stars_invoice_links(
            account INTEGER, bot INTEGER, order_id TEXT, url TEXT NOT NULL, PRIMARY KEY(account,bot,order_id));
        CREATE TABLE IF NOT EXISTS stars_bot_cursor(bot INTEGER PRIMARY KEY, next_id INTEGER NOT NULL, at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS stars_bot_events(bot INTEGER, update_id INTEGER, kind TEXT NOT NULL,
        status TEXT NOT NULL, chat_id INTEGER, message_id INTEGER, at INTEGER NOT NULL, PRIMARY KEY(bot,update_id,at));''')


def invoice_receipt(db, account, bot, order_id):
    return db.execute('''SELECT s.message_id,l.url FROM stars_invoice_sends s
        LEFT JOIN stars_invoice_links l USING(account,bot,order_id)
        WHERE s.account=? AND s.bot=? AND s.order_id=?''', (account,bot,order_id)).fetchone()


async def invoice(db, api, account, bot, order_id, *, link=False):
    key = (account, bot, order_id)
    with db:
        db.execute('BEGIN IMMEDIATE')
        order = ledger.get(db, account, bot, order_id)
        peer, stars = order['peer'], order['stars']
        sent = invoice_receipt(db, *key)
        if sent and sent[1] is not None:
            if not link or order['state'] != 'open':
                raise ValueError('This order already has a Mini App invoice')
            return {'status': 'invoice_link', 'order_id': order_id, 'reused': True}
        if sent and sent[0] is None:
            raise RuntimeError('Invoice delivery unknown or in progress; reconcile manually, do not resend')
        if not sent:
            if order['state'] != 'open':
                raise ValueError('Only an open order can be invoiced')
            db.execute('INSERT INTO stars_invoice_sends VALUES (?,?,?,NULL)', key)
    if not sent:
        fields = {'title': order['title'], 'description': 'Оплата заказа: ' + order['title'],
                  'payload': order['payload'], 'provider_token': '', 'currency': 'XTR',
                  'prices': [{'label': order['title'], 'amount': stars}]}
        if not link:
            fields.update(chat_id=peer, start_parameter='order', protect_content=True)
        try:
            msg = await api.call('createInvoiceLink' if link else 'sendInvoice', fields)
        except ApiError as exc:
            # Only an explicit Telegram refusal proves this attempt did not send.
            if exc.refused:
                with db:
                    db.execute('DELETE FROM stars_invoice_sends WHERE account=? AND bot=? AND order_id=? AND message_id IS NULL', key)
                raise
            raise RuntimeError('Invoice delivery unknown; reconcile manually, do not resend') from None
        if link:
            # Keep the shared send reservation. No chat send can race a link or
            # an uncertain Bot API response. Never emit the payment URL to CLI logs.
            if not isinstance(msg, str) or not re.fullmatch(r'https://t\.me/(?:\$|invoice/)[\w=-]{1,512}', msg, re.ASCII):
                raise RuntimeError('Invoice link receipt mismatch; reconcile manually, do not resend')
            with db:
                db.execute('INSERT INTO stars_invoice_links VALUES (?,?,?,?)', (*key, msg))
            return {'status': 'invoice_link', 'order_id': order_id, 'reused': False}
        inv = msg.get('invoice') if isinstance(msg, dict) else None
        if not (isinstance(msg, dict) and positive(msg.get('message_id')) and
                (msg.get('chat') or {}).get('type') == 'private' and msg['chat'].get('id') == peer and
                (msg.get('from') or {}).get('id') == bot and msg['from'].get('is_bot') is True and
                isinstance(inv, dict) and inv.get('currency') == 'XTR' and type(inv.get('total_amount')) is int and inv['total_amount'] == stars):
            raise RuntimeError('Invoice receipt mismatch; reconcile manually, do not resend')
        mid = msg['message_id']
        with db:
            db.execute('UPDATE stars_invoice_sends SET message_id=? WHERE account=? AND bot=? AND order_id=?', (mid,*key))
    else:
        mid = sent[0]
    return {'status':'invoice_sent', 'order_id':order_id, 'bot_id':bot, 'peer':peer, 'message_id':mid,
            'currency':'XTR', 'stars':stars, 'reused':bool(sent)}


def confirm(order_id, peer, stars):
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise ValueError('Refund requires manual confirmation in a terminal (no pipe or --yes)')
    phrase = f'REFUND {order_id} {peer} {stars} XTR'
    print(f'Полный возврат {stars} XTR покупателю {peer} по заказу {order_id}. Для подтверждения введите:\n{phrase}',
          file=sys.stderr, flush=True)
    return sys.stdin.readline().rstrip('\r\n') == phrase


async def refund_order(db, api, account, bot, order_id):
    order = ledger.get(db, account, bot, order_id)
    peer, stars, state = order['peer'], order['stars'], order['state']
    receipt = {'order_id':order_id, 'bot_id':bot, 'peer':peer, 'currency':'XTR', 'stars':stars}
    if state in ('refund_pending', 'refunded'):
        return {**receipt, 'status':state, 'reused':True}
    if state != 'paid':
        raise ValueError('Only a settled Stars payment can be refunded')
    if not confirm(order_id, peer, stars):
        return {**receipt, 'status':'cancelled'}
    claim = ledger.reserve_refund(db, account, bot, order_id)
    if not claim['send']:
        return {**receipt, 'status':claim['state'], 'reused':True}
    try:
        result = await api.call('refundStarPayment', {
            'user_id':claim['peer'], 'telegram_payment_charge_id':claim['charge']})
    except ApiError:
        result = None
    if result is not True:
        worker.event('stars_review', bot_id=bot, kind='refund', status='refund_pending')
        raise RuntimeError('Refund not confirmed; reservation retained for reconciliation, do not resend')
    outcome = ledger.confirm_refund(db, account, bot, order_id, claim['charge'])
    if outcome == 'refunded':
        worker.event('stars_refunded', bot_id=bot)
    elif outcome != 'replay':
        raise RuntimeError('Telegram confirmed refund but ledger conflicts; manual reconciliation required')
    return {**receipt, 'status':'refunded', 'reused':outcome == 'replay'}


@contextmanager
def listener_lock(bot, directory=None):
    # A second config/root on the same user account still shares Telegram's queue.
    directory = directory or Path.home() / '.cache' / 'tgx' / 'stars-listeners'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(directory / f'{bot}.lock', os.O_CREAT | os.O_RDWR, 0o600), 'r+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another listener owns this payment bot') from None
        yield


def direct(obj):
    return not (any(key.startswith('forward_') for key in obj) or any(k in obj for k in (
        'is_automatic_forward', 'sender_chat', 'via_bot', 'business_connection_id', 'sender_business_bot')))


def payer(obj):
    user = obj.get('from') or {}
    return user['id'] if user.get('is_bot') is False and positive(user.get('id')) else None


def payment_fields(payment):
    return (isinstance(payment.get('invoice_payload'), str) and 0 < len(payment['invoice_payload'].encode()) <= 128
            and isinstance(payment.get('currency'), str) and 0 < len(payment['currency']) <= 8
            and positive(payment.get('total_amount')))


def record(db, bot, uid, kind, status, chat=None, mid=None, *, at=None):
    with db:
        db.execute('''INSERT INTO stars_bot_events VALUES(?,?,?,?,?,?,?) ON CONFLICT(bot,update_id,at)
                   DO UPDATE SET status=excluded.status''',
                   (bot, uid, kind, status, chat, mid, int(time.time()) if at is None else at))
    if status in ('conflict','unmatched','invalid_payment','refund_review','expired_or_already_answered',
                  'command_delivery_unknown','unhandled'):
        worker.event('stars_review', bot_id=bot, update_id=uid, kind=kind, status=status)
    elif status in ('paid','refunded'):
        worker.event('stars_' + status, bot_id=bot, update_id=uid)


async def process(db, api, account, bot, username, support, update, tools=(), *, store_view=None, store_voice=None, store_photo=None, checkout=None):
    uid = update['update_id']
    seen = db.execute('''SELECT status,kind,chat_id,message_id,at FROM stars_bot_events
                         WHERE bot=? AND update_id=? AND at>=? ORDER BY at DESC LIMIT 1''',
                      (bot, uid, int(time.time()) - 86400)).fetchone()
    if seen:
        if seen[0] == 'command_delivery_pending':
            record(db, bot, uid, seen[1], 'command_delivery_unknown', seen[2], seen[3], at=seen[4])
        return
    q = update.get('pre_checkout_query')
    if isinstance(q, dict):
        who, qid = payer(q), q.get('id')
        if not isinstance(qid, str) or not 0 < len(qid) <= 256:
            record(db, bot, uid, 'pre_checkout_query', 'invalid_payment'); return
        approved = bool(who and direct(q) and payment_fields(q) and q['currency'] == 'XTR'
                        and ('chat' not in q or q['chat'] == {'type':'private','id':who})
                        and (not checkout or checkout.available(who,q['invoice_payload']))
                        and ledger.checkout(db, account, bot, who, q['invoice_payload'], q['currency'], q['total_amount'], qid))
        fields = {'pre_checkout_query_id':qid, 'ok':approved}
        if not approved:
            fields['error_message'] = 'Заказ не подтверждён. Свяжитесь с поддержкой: ' + support
        try:
            if await api.call('answerPreCheckoutQuery', fields, timeout=4) is not True:
                raise ApiError('answerPreCheckoutQuery')
            status = 'approved' if approved else 'declined'
        except ApiError as exc:
            if not exc.expired: raise
            # May have already been answered before an interrupted receipt. Never
            # release the ledger reservation on the strength of this generic 400.
            status = 'expired_or_already_answered'
        record(db, bot, uid, 'pre_checkout_query', status, who)
        return
    callback = update.get('callback_query')
    if checkout and isinstance(callback,dict):
        who, query = payer(callback), callback.get('id')
        msg = callback.get('message') or {}
        chat = msg.get('chat') or {}
        sender = msg.get('from') or {}
        mid = msg.get('message_id')
        text = 'Откройте кнопку в личном чате с ботом.'
        if (isinstance(query,str) and query and who and direct(callback) and direct(msg)
                and chat.get('type')=='private' and chat.get('id')==who and positive(mid)
                and sender.get('id')==bot and sender.get('is_bot') is True and isinstance(callback.get('data'),str)):
            text = checkout.click(who,mid,callback['data'])
        record(db,bot,uid,'store_button','processed',who,mid)
        if isinstance(query,str) and query:
            try:
                await api.call('answerCallbackQuery',{'callback_query_id':query,'text':text},timeout=3)
            except ApiError:
                pass  # A stale spinner must not replay a checkout.
        return
    msg = update.get('message')
    if not isinstance(msg, dict):
        kind = next((k for k in update if k != 'update_id' and re.fullmatch('[a-z_]{1,48}',k)), 'other')
        record(db, bot, uid, kind, 'unhandled'); return
    chat = msg.get('chat') or {}
    cid = chat.get('id') if type(chat.get('id')) is int and -2**63 < chat['id'] < 2**63 else None
    mid = msg.get('message_id') if positive(msg.get('message_id')) else None
    who = payer(msg)
    private = who is not None and chat.get('type') == 'private' and who == cid and mid and direct(msg)
    payment = next((k for k in ('refunded_payment', 'successful_payment') if k in msg), None)
    if payment:
        p = msg[payment]
        refund = payment == 'refunded_payment'
        sender = msg.get('from') or {}
        own_refund = (refund and direct(msg) and mid and chat.get('type') == 'private' and positive(cid) and
                      sender.get('id') == bot and sender.get('is_bot') is True)
        status = 'refund_review' if refund else 'invalid_payment'
        if ((private or own_refund) and isinstance(p, dict) and payment_fields(p)
                and isinstance(p.get('telegram_payment_charge_id'), str) and 0 < len(p['telegram_payment_charge_id']) <= 512
                and not any(k in p for k in ('is_recurring', 'is_first_recurring', 'subscription_expiration_date'))):
            apply = ledger.refund if refund else ledger.settle
            status = apply(db, account, bot, cid, p['invoice_payload'], p['currency'], p['total_amount'],
                           p['telegram_payment_charge_id'])
        record(db, bot, uid, payment, status, cid, mid); return
    photo = store_photo and private and isinstance(msg.get('photo'), list) and msg['photo']
    if photo or (store_voice and private and isinstance(msg.get('voice'), dict)):
        kind = 'photo' if photo else 'voice'
        at = int(time.time())
        record(db, bot, uid, kind, 'command_delivery_pending', cid, mid, at=at)
        try:
            rejection = await store_photo(who, photo) if photo else await store_voice(who, msg['voice'])
            status = 'accepted'
            if rejection:
                await api.call('sendMessage', {'chat_id': who, 'text': rejection}, timeout=3)
                status = 'declined'
        except (ApiError, ValueError):
            status = 'command_delivery_unknown'
        record(db, bot, uid, kind, status, cid, mid, at=at)
        return
    text = msg.get('text')
    from tgx_stars_portal import button_command, view
    from tgx_stars_tools import CATALOG, INVOICE, launch, picker, selected
    result_view=None
    kind='message'
    if store_view and private and isinstance(text, str):
        result_view = store_view(db, who, text)
        if result_view:
            kind = 'store'
    if tools and private and not result_view:
        if 'users_shared' in msg:
            result_view=selected(db,account,bot,who,tools,msg['users_shared'],username)
            if result_view:kind='buyer_selected'
        app_data=msg.get('web_app_data')
        if not result_view and who==account and any(t.name==INVOICE for t in tools) and (
                app_data is None or isinstance(app_data,dict) and app_data.get('button_text')==INVOICE):
            from tgx_stars_drafts import handle
            result_view=await handle(db,api,account,bot,msg)
            if result_view: kind='invoice_tool'
        if not result_view and isinstance(text,str):
            result_view=launch(db,account,bot,who,text,tools)
            if result_view: kind='tools'
    if private and isinstance(text,str) and not result_view:
        text=button_command(text)
        if text.startswith('/'):
            cmd, _, target = text.split(maxsplit=1)[0].lower().partition('@')
            buttons=[]
            words = text.split(maxsplit=1)
            reply = view(db,account,bot,who,cmd,words[1].strip() if len(words)>1 else '',support,buttons) if not target or target == username.lower() else None
            if reply is not None:
                if tools:
                    invoice_tool=next((t for t in tools if t.name==INVOICE),None)
                    buttons.append(([picker(),invoice_tool.button()] if who==account and invoice_tool else [])+[CATALOG])
                kind=cmd[1:];result_view=reply,buttons
    if result_view is not None:
        reply,buttons=result_view
        markup = buttons if kind == 'store' and store_view else {
            'keyboard': [[v if isinstance(v,dict) else {'text':v} for v in row] for row in buttons],
            'resize_keyboard': True, 'is_persistent': True}
        at=int(time.time())
        record(db,bot,uid,kind,'command_delivery_pending',cid,mid,at=at)
        try:
            result=await api.call('sendMessage',{'chat_id':who,'text':reply,'parse_mode':'HTML',
                'link_preview_options':{'is_disabled':True},'reply_markup':markup},timeout=3)
            delivered=isinstance(result,dict) and positive(result.get('message_id')) and (result.get('chat') or {}).get('id')==who
        except ApiError: delivered=False
        record(db,bot,uid,kind,'replied' if delivered else 'command_delivery_unknown',cid,mid,at=at)
        return
    record(db, bot, uid, 'message', 'unhandled', cid, mid)


async def poll(db, api, account, bot, username, support, once, tools=(), *, store_view=None, store_voice=None, store_photo=None, checkout=None):
    row = db.execute('SELECT next_id, at FROM stars_bot_cursor WHERE bot=?',(bot,)).fetchone()
    # Telegram drops queued updates after 24h; after a week IDs may restart lower.
    offset = row[0] if row and time.time() - row[1] < 86400 else 0
    seconds = 0 if once else 20
    updates = await api.call('getUpdates', {'offset':offset,'timeout':seconds,'allowed_updates':[]}, timeout=seconds+6)
    if not isinstance(updates, list): raise ApiError('getUpdates')
    if not updates: return 0
    ids = [u.get('update_id') if isinstance(u, dict) else None for u in updates]
    if not all(type(i) is int and offset <= i < 2**63-1 for i in ids) or any(a >= b for a,b in zip(ids,ids[1:])):
        raise RuntimeError('Invalid Bot API update sequence; offset not advanced')
    # Do not queue checkout answers behind a slow support reply in the same batch.
    # Keep relative payment order, but submit those short-deadline calls first.
    updates.sort(key=lambda u: not ('pre_checkout_query' in u or
                 any(k in (u.get('message') or {}) for k in ('successful_payment','refunded_payment'))))
    results = await asyncio.gather(*(process(db, api, account, bot, username, support, u, tools,
                                             store_view=store_view, store_voice=store_voice, store_photo=store_photo, checkout=checkout)
                                     for u in updates), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException): raise result
    with db:
        db.execute('INSERT OR REPLACE INTO stars_bot_cursor VALUES(?,?,?)', (bot, ids[-1]+1, int(time.time())))
    return len(ids)


async def recovering(action, once):
    delay = 1
    while True:
        try:
            return await action()
        except ApiError as exc:
            if once or not exc.temporary: raise
            pause = max(delay, exc.retry_after)
            worker.event('stars_network_retry', seconds=pause)
        except sqlite3.OperationalError as exc:
            # A simultaneous writer can temporarily own jobs.sqlite. Nothing
            # advances the remote offset until the whole batch is durable.
            if once or getattr(exc, 'sqlite_errorcode', 0) & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            pause = 0.2
        await asyncio.sleep(pause)
        delay = min(delay * 2, 4)


async def command(args, root, cfg, make_client):
    account = cfg['account']
    with closing(worker.database(root/'jobs.sqlite')) as db:
        worker.check_owner(db, account)
        if worker.setting(db, 'account') != account:
            raise ValueError('Payment transport requires an initialized, bound concierge database')
        ensure(db)
        ledger.ensure(db)
        api, bot, username = credentials(args.bot)
        listen = args.operation == 'stars-listen'
        if listen:
            support = cfg.get('payment_support')
            if not (isinstance(support, str) and support.startswith('@') and USERNAME.fullmatch(support[1:])):
                raise ValueError('Configure --payment-support @USERNAME before starting a payment bot')
        await recovering(lambda: identify(api, bot, username), not listen or args.once)
        if args.operation == 'stars-invoice':
            return await invoice(db, api, account, bot, args.order_id)
        if args.operation == 'stars-refund':
            return await refund_order(db, api, account, bot, args.order_id)
        if args.operation == 'stars-events':
            if not 1 <= args.limit <= 500: raise ValueError('--limit must be in 1..500')
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('''SELECT update_id,kind,status,chat_id,message_id,at FROM stars_bot_events
                                 WHERE bot=? ORDER BY at DESC,update_id DESC LIMIT ?''',(bot,args.limit))]
        if not listen: raise ValueError('Unknown Stars transport operation')
        from tgx_stars_tools import catalog
        tools=catalog(cfg)
        with listener_lock(bot):
            hook = await recovering(lambda: api.call('getWebhookInfo', {}), args.once)
            if not isinstance(hook, dict) or hook.get('url') != '':
                raise RuntimeError('Existing or unverifiable webhook; refusing to consume bot updates')
            db.execute('PRAGMA busy_timeout=400')
            worker.event('stars_ready', bot_id=bot, bot=username)
            while True:
                count = await recovering(lambda: poll(db, api, account, bot, username, support, args.once,tools), args.once)
                if args.once: return {'bot_id':bot,'updates':count}
