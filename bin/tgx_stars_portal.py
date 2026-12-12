"""Read-only Telegram views. Caller supplies the authenticated private sender ID."""
import re
from datetime import datetime, timezone

STATES = {'open':'ожидает оплаты', 'reserved':'платёж проверяется', 'paid':'оплачен', 'refund_pending':'возврат проверяется', 'refunded':'возвращён полностью'}


from html import escape

NAV = {'🧾 Заказы':'/orders','📊 Сводка':'/summary','💬 Поддержка':'/paysupport','🏠 В кабинет':'/start'}

def button_command(text):
    if text.startswith('№ '): return '/order ' + text[2:]
    if text.startswith('Дальше → '): return '/orders ' + text[9:]
    return NAV.get(text,text)

def view(db, account, bot, who, cmd, arg, support, buttons=None):
    owner = who == account
    if buttons is not None:
        buttons.extend([['🧾 Заказы','📊 Сводка'] if owner else ['🧾 Заказы'], ['💬 Поддержка','🏠 В кабинет']])
    if cmd == '/paysupport': return '💬 <b>Помощь с оплатой</b>\n\nНапишите ' + escape(support) + ' и укажите номер заказа. Данные карты не нужны.'
    if cmd == '/start':
        heading = '🗂 <b>Кабинет владельца</b>\n\n/orders — все заказы\n/summary — сводка по оплатам' if owner else '🧾 <b>Кабинет заказчика</b>\n\n/orders — мои заказы и статусы оплаты'
        return heading + '\n/order НОМЕР — карточка заказа\n\n💬 /paysupport — помощь: ' + escape(support)
    scope = 'account=? AND bot_id=?'; args = [account,bot]
    if not owner: scope += ' AND peer=?'; args.append(who)
    if cmd == '/summary' and owner:
        rows = db.execute(f'SELECT state,count(*),sum(stars) FROM stars_orders WHERE {scope} GROUP BY state',args)
        return '📊 <b>Сводка заказов в Stars</b>\n\n' + ('\n'.join(f'{label.capitalize()}: {count} · {total} ⭐' for state,count,total in rows for label in [STATES[state]]) or 'Заказов пока нет.')
    if cmd not in ('/orders','/order'): return None
    if cmd == '/order':
        r=db.execute(f'SELECT order_id,title,stars,state,peer,created_at,paid_at FROM stars_orders WHERE {scope} AND order_id=?',(*args,arg)).fetchone()
        if not r: return '🔎 <b>Заказ не найден</b>\n\nПроверьте номер в /orders.'
        key,title,stars,state,peer,created,paid = r
        date=lambda stamp:datetime.fromtimestamp(stamp,timezone.utc).strftime('%d.%m.%Y %H:%M UTC')
        return f'🧾 <b>{escape(title)}</b>\nЗаказ <code>{escape(key)}</code>\n\n<b>{stars} ⭐</b> · {STATES[state]}\nСоздан: {date(created)}' + (f'\nОплата: {date(paid)}' if paid else '') + (f'\nПокупатель: <code>{peer}</code>' if owner else '')
    if arg:
        if not re.fullmatch(r'[1-9][0-9]{0,17}',arg): return 'Откройте список: /orders'
        scope+=' AND rowid<?'; args.append(int(arg))
    rows=db.execute(f'SELECT rowid,order_id,title,stars,state FROM stars_orders WHERE {scope} ORDER BY rowid DESC LIMIT 9',args).fetchall()
    lines=['🗂 <b>Все заказы</b>' if owner else '🧾 <b>Мои заказы</b>']
    if buttons is not None:
        choices=['№ '+row[1] for row in rows[:8]]
        prefix=[choices[i:i+2] for i in range(0,len(choices),2)]
        if len(rows)>8: prefix.append([f'Дальше → {rows[7][0]}'])
        buttons[:0]=prefix
    for _,key,title,stars,state in rows[:8]:lines.append(f'<b>{escape(title)}</b> · {stars} ⭐\n{STATES[state].capitalize()} · /order {escape(key)}')
    if len(rows)>8:lines.append(f'Дальше: /orders {rows[7][0]}')
    if not rows:lines.append('Пока нет заказов.' if not arg else 'Больше заказов нет.')
    return '\n\n'.join(lines)
