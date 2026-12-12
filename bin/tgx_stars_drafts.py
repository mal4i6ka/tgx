"""Private merchant quotes: the Web App proposes terms; only a separate owner message can send an invoice."""
import asyncio
import hashlib
import json
import re
import secrets
import time
from datetime import datetime, timezone
from html import escape
from http.client import HTTPException
from uuid import UUID

import tgx_quote as quote
import tgx_stars_ledger as ledger
import tgx_stars_transport as transport

_TTL = 600
_APPROVE = '✅ Выставить счёт · '
_CANCEL = '✕ Отменить · '
_FIELDS = {'v', 'nonce', 'peer', 'title', 'evidence', 'amount', 'src', 'dst'}


def ensure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS stars_drafts(
        account INTEGER NOT NULL, bot INTEGER NOT NULL, nonce TEXT NOT NULL,
        token TEXT NOT NULL UNIQUE, order_id TEXT NOT NULL, request TEXT NOT NULL, quote TEXT NOT NULL,
        created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
        PRIMARY KEY(account,bot,nonce))''')


def _home(text):
    return text, [['🏠 В кабинет']]


def _objects(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Форма содержит повторяющиеся поля.')
    return obj


def _plain(text, maximum):
    return isinstance(text, str) and 0 < len(text) <= maximum and text.isprintable() and text.strip() == text


def _parse(data):
    if not isinstance(data, str) or len(data) > 4096:
        raise ValueError('Неверный формат формы.')
    try:
        if len(data.encode()) > 4096:
            raise ValueError
        terms = json.loads(data, object_pairs_hook=_objects)
    except (ValueError, RecursionError):
        raise ValueError('Неверный формат формы.') from None
    if not (isinstance(terms, dict) and terms.keys() == _FIELDS and type(terms['v']) is int and terms['v'] == 1
            and all(isinstance(terms[k], str) for k in _FIELDS - {'v'})):
        raise ValueError('Неверные поля или версия формы.')
    try:
        nonce = UUID(terms['nonce'])
        if nonce.version != 4 or str(nonce) != terms['nonce']:
            raise ValueError
    except ValueError:
        raise ValueError('Откройте форму заново: неверный идентификатор.') from None
    peer = terms['peer']
    if not re.fullmatch(r'[1-9][0-9]{0,15}', peer) or int(peer) >= 2**52:
        raise ValueError('Нужен числовой ID заказчика из личного чата.')
    if not _plain(terms['title'], 32) or not _plain(terms['evidence'], 128):
        raise ValueError('Проверьте название (1–32 знака) и подтверждение заказа (1–128 знаков).')
    if terms['src'] not in quote.CODES or terms['dst'] != 'XTR':
        raise ValueError('Для счёта выберите исходную валюту и перевод в Stars.')
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', terms['amount']):
        raise ValueError('Введите положительную сумму без знака и экспоненты.')
    amount = quote.number(terms['amount'])
    if terms['src'] == 'XTR' and amount != amount.to_integral_value():
        raise ValueError('Сумма в Stars должна быть целой.')
    return terms


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def _draft(db, account, bot, key, *, by_nonce=False):
    col = 'nonce' if by_nonce else 'token'
    cur = db.execute(f'''SELECT token,order_id,request,quote,expires_at,state FROM stars_drafts
                         WHERE account=? AND bot=? AND {col}=?''', (account, bot, key))
    row = cur.fetchone()
    return dict(zip((c[0] for c in cur.description), row)) if row else None


def _order_id(account, peer, evidence):
    # Match the ledger's (account,peer,evidence) uniqueness exactly, including case.
    digest = hashlib.sha256(_json([account, peer, evidence]).encode()).hexdigest()
    return 'web-' + digest[:32]


def _token():
    # Never derive an approval key from browser-supplied data, including its nonce.
    return secrets.token_hex(12)


def _now():
    return int(time.time())


def _view(d):
    state = d['state']
    order = '<code>' + escape(d['order_id']) + '</code>'
    if state != 'pending':
        text = {'cancelled': 'Черновик отменён.', 'sent': 'Счёт отправлен.',
                'reused': 'Счёт уже был отправлен ранее; повторно не отправляли.',
                'blocked': 'Этот черновик закрыт; счёт по нему не отправлен.',
                'sending': 'Отправка уже начата. Проверьте заказ; не отправляйте повторно.',
                'unknown': 'Доставка не подтверждена. Проверьте заказ вручную; не отправляйте повторно.'}[state]
        return _home(text + '\nЗаказ ' + order)
    if _now() >= d['expires_at']:
        return _home('Котировка истекла. Откройте форму заново для нового расчёта.\nЗаказ ' + order)
    terms, price = json.loads(d['request']), json.loads(d['quote'])
    expiry = datetime.fromtimestamp(d['expires_at'], timezone.utc).strftime('%d.%m %H:%M:%S UTC')
    text = (f'🧾 <b>Проверка счёта</b>\nНазвание: <code>{escape(terms["title"])}</code>\nЗаказ {order}'
            f'\nЗаказчик: <code>{escape(terms["peer"])}</code>'
            f'\nПодтверждение заказа: <code>{escape(terms["evidence"])}</code>'
            f'\n\n{escape(terms["amount"])} {escape(terms["src"])} → <b>{escape(price["estimate"])} ⭐</b>')
    if terms['src'] != 'XTR':
        text += '\n' + escape(price['stars_basis'])
        for coin, stamp in sorted(price['coingecko_as_of_utc'].items()):
            text += f'\nCoinGecko · {escape(coin)}: {escape(stamp)}'
    text += f'\n\nЦена действует до {expiry}. Только подтверждение ниже отправит счёт; это не списание.'
    return text, [[_APPROVE + d['token']], [_CANCEL + d['token']]]


def _same_preview(draft, request):
    if draft['request'] != request:
        return _home('Эта форма уже передана с другими реквизитами. Откройте новую форму.')
    return _view(draft)


async def _submit(db, account, bot, app):
    try:
        terms = _parse(app.get('data') if isinstance(app, dict) else None)
    except ValueError as exc:
        return _home(escape(str(exc)))
    ensure(db)
    nonce = terms['nonce']
    request = _json(terms)
    existing = _draft(db, account, bot, nonce, by_nonce=True)
    if existing:
        return _same_preview(existing, request)
    peer = int(terms['peer'])
    if peer != account and not db.execute("""SELECT 1 FROM stars_bot_events WHERE bot=? AND chat_id=?
                                           AND kind='start' AND status='replied' LIMIT 1""", (bot, peer)).fetchone():
        return _home('Заказчик ещё не запускал этого бота. Попросите его нажать «Старт» в личном чате.')
    try:
        price = await asyncio.to_thread(quote.estimate, terms['amount'], terms['src'], 'XTR', None, quote._fetch)
        stars = int(price['estimate'])  # tgx_quote rounds XTR up, never the browser.
    except (ValueError, OSError, HTTPException, KeyError, TypeError, ArithmeticError):
        return _home('Не удалось получить актуальную котировку. Счёт не создан; попробуйте позже.')
    if not 1 <= stars <= ledger.MAX_STARS:
        return _home(f'Цена счёта должна быть от 1 до {ledger.MAX_STARS} ⭐. Измените исходную сумму.')
    now = _now()
    with db:
        db.execute('''INSERT INTO stars_drafts(account,bot,nonce,token,order_id,request,quote,created_at,expires_at)
                      VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(account,bot,nonce) DO NOTHING''',
                   (account, bot, nonce, _token(), _order_id(account, peer, terms['evidence']), request,
                    _json(price), now, now + _TTL))
    return _same_preview(_draft(db, account, bot, nonce, by_nonce=True), request)


async def _decide(db, api, account, bot, token, approve):
    if not re.fullmatch('[0-9a-f]{24}', token):
        return _home('Кнопка подтверждения недействительна.')
    ensure(db)
    with db:
        db.execute('BEGIN IMMEDIATE')
        d = _draft(db, account, bot, token)
        if not d:
            return _home('Кнопка подтверждения недействительна.')
        if d['state'] != 'pending' or _now() >= d['expires_at']:
            return _view(d)
        key = (account, bot, token)
        state = 'sending' if approve else 'cancelled'
        db.execute('UPDATE stars_drafts SET state=? WHERE account=? AND bot=? AND token=?', (state, *key))
    if not approve:
        return _view({**d, 'state': state})

    terms = json.loads(d['request'])
    peer = int(terms['peer'])
    try:
        ledger.create(db, account, bot, peer, d['order_id'], int(json.loads(d['quote'])['estimate']),
                      terms['title'], terms['evidence'])
        # On exact order replay ledger.create returns its immutable row immediately. A
        # human may have recorded a separate payment since a previous Telegram refusal.
        pitch = ledger._pitch(db, account, peer, terms['evidence'])
        if pitch and (pitch[1] is not None or pitch[2] is not None):
            raise ValueError('Оплата этого заказа уже зафиксирована')
        receipt = await transport.invoice(db, api, account, bot, d['order_id'])
    except ValueError as exc:
        state, reason = 'blocked', escape(str(exc))
    except transport.ApiError as exc:
        # Only a verified refusal releases transport's send reservation. Retrying requires a
        # *new* owner gesture; never re-arm the old key, refresh the quote, or extend its TTL.
        if not exc.refused:
            raise
        new_token = _token()
        with db:
            db.execute("UPDATE stars_drafts SET state='pending',token=? WHERE account=? AND bot=? AND token=?",
                       (new_token, *key))
        preview, buttons = _view({**d, 'token': new_token})
        return 'Telegram отклонил отправку счёта. Счёт не доставлен.\n\n' + preview, buttons
    except RuntimeError:
        state, reason = 'unknown', None
    else:
        state, reason = ('reused' if receipt['reused'] else 'sent'), None
    with db:
        db.execute('UPDATE stars_drafts SET state=? WHERE account=? AND bot=? AND token=?', (state, *key))
    text, buttons = _view({**d, 'state': state})
    return (text + '\n' + reason if reason else text), buttons


async def handle(db, api, account, bot, msg):
    """Called with the Bot API update's original `message`, never edited_message or callback data."""
    if not (isinstance(msg, dict) and transport.positive(account) and transport.positive(bot)
            and isinstance(msg.get('from'), dict) and transport.payer(msg) == account
            and isinstance(msg.get('chat'), dict) and msg['chat'].get('type') == 'private'
            and transport.positive(msg['chat'].get('id')) and msg['chat']['id'] == account
            and transport.positive(msg.get('message_id')) and transport.direct(msg)
            and not any(k in msg for k in ('edit_date', 'successful_payment', 'refunded_payment', 'invoice'))):
        return None
    text = msg.get('text')
    if 'web_app_data' in msg:
        return await _submit(db, account, bot, msg['web_app_data']) if text is None else _home('Неверный формат формы.')
    if isinstance(text, str):
        for prefix, approve in ((_APPROVE, True), (_CANCEL, False)):
            if text.startswith(prefix):
                return await _decide(db, api, account, bot, text[len(prefix):], approve)
    return None
