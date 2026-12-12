"""Indicative quotes only. No Telegram account, recipient or payment credentials."""
import argparse
import asyncio
import json
import ssl
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from urllib.error import URLError
from urllib.request import urlopen

import certifi
import tgx_render as render

FIAT = ('USD', 'EUR', 'RUB', 'ILS', 'GBP')
COINS = {'USDT':'tether', 'GRAM':'the-open-network', 'BTC':'bitcoin', 'ETH':'ethereum'}
CODES = (*FIAT, *COINS, 'XTR')
TERMS = 'https://telegram.org/tos/bot-developers#6-2-5-rewards'


def number(value):
    try:
        d = Decimal(str(value))
        if d.is_finite() and Decimal('1e-18') <= d <= Decimal('1e18'): return d
    except InvalidOperation: pass
    raise ValueError('Нужна положительная конечная сумма между 1e-18 и 1e18')


def estimate(amount, src, dst, pack, fetch):
    n = number(amount)
    if src == 'XTR' and n != n.to_integral_value(): raise ValueError('Число Stars должно быть целым')
    currencies = {src, dst}
    if pack and 'XTR' not in currencies: raise ValueError('Пакет применяется только к Stars')
    basis = None
    rates = {'USD':Decimal(1)}
    if 'XTR' in currencies:
        if pack:
            count, cost, currency = pack
            count = number(count); currency = currency.upper()
            if count != count.to_integral_value() or currency not in FIAT: raise ValueError('Пакет: целые Stars, стоимость и фиатная валюта')
            unit = number(cost)/count; currencies.add(currency); basis = f'Цена покупки: {cost} {currency} за {count} XTR (введено вручную)'
        else:
            currency = 'USD'; unit = Decimal('0.013'); basis = 'Оценка вознаграждения разработчика, не цена покупки: 0.013 USD/XTR; '+TERMS
    ids = {COINS[c] for c in currencies if c in COINS}
    fiat = (currencies & set(FIAT)) - {'USD'}
    if fiat: ids.add('tether')
    stamps = {}
    if ids and src != dst:
        url = ('https://api.coingecko.com/api/v3/simple/price?ids='+','.join(sorted(ids))+'&vs_currencies='+','.join(sorted(c.lower() for c in fiat|{'USD'}))+'&include_last_updated_at=true')
        data = fetch(url)
        for coin in ids:
            stamp = data[coin]['last_updated_at']
            if not -60 <= time.time()-stamp <= 3600: raise ValueError('Устаревшая котировка CoinGecko: '+coin)
            stamps[coin] = datetime.fromtimestamp(stamp,timezone.utc).isoformat(timespec='seconds')
        for c in currencies & COINS.keys(): rates[c] = number(data[COINS[c]]['usd'])
        for c in fiat: rates[c] = number(data['tether']['usd'])/number(data['tether'][c.lower()])
    if src == dst: result = n
    else:
        if basis: rates['XTR'] = unit*rates[currency]
        result = n*rates[src]/rates[dst]
    precision = 2 if dst in FIAT else 0 if dst=='XTR' else 8
    return {'from':src,'amount':str(n),'to':dst,'estimate':format(result.to_integral_value(rounding=ROUND_CEILING) if dst=='XTR' else result,f'.{precision}f'),'stars_basis':basis,'coingecko_as_of_utc':stamps,'indicative_only':True}


def _fetch(url):
    with urlopen(url,timeout=8,context=ssl.create_default_context(cafile=certifi.where())) as response:
        return json.load(response,parse_float=Decimal)


async def command(args):
    try: render.emit(await asyncio.to_thread(estimate,args.amount,args.source,args.target,args.star_pack,_fetch))
    except (ValueError, KeyError, URLError, TimeoutError) as exc: raise SystemExit(f'Не удалось получить оценку: {exc}') from None


def register(sub):
    p = sub.add_parser('quote',help='пересчитать сумму без платежа; XTR по умолчанию по оценке вознаграждения')
    p.add_argument('amount'); p.add_argument('source',type=str.upper,choices=CODES); p.add_argument('target',type=str.upper,choices=CODES)
    p.add_argument('--star-pack',nargs=3,metavar=('STARS','PRICE','FIAT'),help='считать по фактической цене покупки пакета, а не вознаграждения')
    p.set_defaults(func=command)
