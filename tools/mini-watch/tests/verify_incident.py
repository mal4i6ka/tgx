"""Isolated tests for mini-watch incident gating + status rendering.

Run on a host where the pyz's bundled deps (telethon) and the system
cryptography are importable:  python3 PYZ test_monitor_incident.py
The pyz path is argv[1].
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import types
import zipfile

PYZ = sys.argv[1]
sys.path.insert(0, PYZ)

import tgx_monitor as tm


def fresh_db():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE health(name TEXT PRIMARY KEY,at INTEGER,ok INTEGER,detail TEXT)')
    db.execute("CREATE TABLE alerts(key TEXT PRIMARY KEY,body TEXT,url TEXT,state TEXT DEFAULT 'pending')")
    return db


def alerts(db):
    return [b for (b,) in db.execute('SELECT body FROM alerts ORDER BY rowid')]


def hrow(db, name):
    return db.execute('SELECT at,ok,detail FROM health WHERE name=?', (name,)).fetchone()


def srow(db, name):
    return db.execute('SELECT count,down_since,last_ok,alerted FROM health_streak WHERE name=?', (name,)).fetchone()


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print('  ok:', msg)


def test_threshold_and_recovery():
    print('test_threshold_and_recovery')
    db = fresh_db()
    tm.health(db, 'notify', 1000, True)
    check(alerts(db) == [], 'first success emits no alert')
    check(srow(db, 'notify') == (0, 0, 1000, 0), 'success records last_ok, zero streak')

    tm.health(db, 'notify', 1100, False, 'сеть')
    check(alerts(db) == [], 'first failure: no alert (degraded)')
    check(hrow(db, 'notify')[1] == 1, 'degraded health row stays ok=1')
    check(srow(db, 'notify') == (1, 1100, 1000, 0), 'streak=1, down_since set, last_ok kept')

    tm.health(db, 'notify', 1200, False, 'сеть')
    check(alerts(db) == [], 'second failure: still no alert')
    check(srow(db, 'notify')[0] == 2, 'streak=2')

    tm.health(db, 'notify', 1300, False, 'сеть')
    check(len(alerts(db)) == 1 and 'сбой' in alerts(db)[0], 'third consecutive failure: one down alert')
    check(hrow(db, 'notify')[1] == 0, 'down health row flips ok=0')
    check(srow(db, 'notify') == (3, 1100, 1000, 1), 'alerted=1, down_since=first error')

    tm.health(db, 'notify', 1400, False, 'сеть')
    check(len(alerts(db)) == 1, 'fourth failure: no duplicate down alert')
    check(srow(db, 'notify')[0] == 4, 'streak keeps counting')

    tm.health(db, 'notify', 1500, True)
    a = alerts(db)
    check(len(a) == 2 and 'восстановлена' in a[1], 'recovery: exactly one recovery alert')
    check(srow(db, 'notify') == (0, 0, 1500, 0), 'recovery resets streak/down_since, new last_ok')
    check(hrow(db, 'notify')[1] == 1, 'recovery health row ok=1')


def test_transient_no_alert():
    print('test_transient_no_alert')
    db = fresh_db()
    tm.health(db, 'inbox', 1, True)
    tm.health(db, 'inbox', 2, False, 'x')
    tm.health(db, 'inbox', 3, True)
    tm.health(db, 'inbox', 4, False, 'x')
    tm.health(db, 'inbox', 5, False, 'x')
    tm.health(db, 'inbox', 6, True)
    check(alerts(db) == [], 'flapping under threshold never alerts')


def test_streak_survives_restart():
    print('test_streak_survives_restart')
    db = fresh_db()
    tm.health(db, 'leads', 1000, True)
    tm.health(db, 'leads', 1100, False, 'x')
    tm.health(db, 'leads', 1200, False, 'x')
    blob = db.serialize()
    db2 = sqlite3.connect(':memory:')
    db2.deserialize(blob)
    check(srow(db2, 'leads')[0] == 2, 'streak restored from serialized state')
    tm.health(db2, 'leads', 1300, False, 'x')
    check(len(alerts(db2)) == 1, 'third error after restart triggers the down alert')
    check(srow(db2, 'leads')[3] == 1, 'alerted after restart-bridged streak')


def load_main():
    src = zipfile.ZipFile(PYZ).read('__main__.py').decode()
    mod = types.ModuleType('mw_main')
    exec(compile(src, '__main__.py', 'exec'), mod.__dict__)
    return mod


def test_helpers(mw):
    print('test_helpers')
    check(mw.DEVICE == 'Mac mini', 'device label is Mac mini')
    check(mw.israel_time(1797535549) == '21:25:49', 'israel_time formats Asia/Jerusalem')
    check(mw.israel_time(0) == '—', 'israel_time handles zero')
    check(mw.human_duration(45) == '45 с', 'duration seconds')
    check(mw.human_duration(125) == '2 мин', 'duration minutes')
    check(mw.human_duration(3700) == '1 ч 01 мин', 'duration hours')
    check(mw.poll_reason(types.SimpleNamespace(code=0)) == 'сеть/нет ответа', 'poll reason network')
    check(mw.poll_reason(types.SimpleNamespace(code=429)) == 'лимит запросов', 'poll reason flood')
    check(mw.poll_reason(types.SimpleNamespace(code=503)) == 'сбой сервера', 'poll reason 5xx')
    check(mw.scan_reason(TimeoutError()) == 'таймаут', 'scan reason timeout')
    check(mw.scan_reason(OSError()) == 'сеть', 'scan reason network')
    check(mw.scope_counts('leads', {'leads': {'sources': 9, 'eligible': 4, 'recent': 51}})
          == 'каналов 4/9 · заказов 51', 'leads scope counts')
    check(mw.scope_counts('inbox', {'inbox': {'checked': 30}}) == 'проверок 30', 'inbox scope counts')
    check(mw.scope_counts('inbox', {'inbox': {'error': 'X'}}) == '', 'error hides counts')


def test_summary(mw):
    print('test_summary')
    db = fresh_db()
    tm.ensure_streak(db)
    now = int(time.time())
    # ok stream
    tm.health(db, 'inbox', now, True)
    # degraded stream (2 errors)
    tm.health(db, 'threads', now - 500, True)
    tm.health(db, 'threads', now - 200, False, 'сеть')
    tm.health(db, 'threads', now - 100, False, 'сеть')
    # down stream (3 errors)
    tm.health(db, 'social', now - 900, True)
    for t in (now - 300, now - 200, now - 100):
        tm.health(db, 'social', t, False, 'таймаут')
    # excluded streams
    db.execute('INSERT OR REPLACE INTO health VALUES(?,?,?,?)', ('jobs', now, 1, ''))
    inst = mw.Monitor.__new__(mw.Monitor)
    inst.db = db
    inst.stats = {'inbox': {'checked': 30}}
    inst.last_save = now
    inst.mode = 'service'
    s = mw.Monitor.summary(inst)
    check(s['device'] == 'Mac mini', 'summary device present')
    check('jobs' not in s['health'] and 'stars' not in s['health'], 'jobs/stars excluded')
    for name in ('inbox', 'threads', 'social'):
        h = s['health'][name]
        check(isinstance(h['last_ok'], int) and isinstance(h['down_since'], int),
              f'{name} last_ok/down_since are ints')
        check({'at', 'ok', 'last_ok', 'down_since'} <= set(h), f'{name} retains contract keys')
    check(s['health']['inbox']['state'] == 'ok', 'inbox ok')
    check(s['health']['threads']['state'] == 'degraded' and s['health']['threads']['streak'] == 2, 'threads degraded')
    check(s['health']['social']['state'] == 'down' and s['health']['social']['ok'] is False, 'social down')
    check(s['health']['social']['down_since'] == now - 300, 'social down_since = first error')
    check(s['health']['inbox']['last_ok'] == now, 'inbox last_ok set')
    # JSON-serializable (status.json write path)
    json.dumps(s)
    check(True, 'summary is JSON serializable')


def test_orders_lines(mw):
    print('test_orders_lines')
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, 'status.json')
        mw.ORDERS_STATUS = __import__('pathlib').Path(path)
        check(mw.orders_lines() == [], 'absent orders file => no lines, no alarm')
        now = int(time.time())
        payload = {'health': {
            'jobs': {'ok': True, 'at': now, 'last_ok': now, 'down_since': now - 120},
            'stars': {'ok': False, 'at': now, 'last_ok': now - 1000, 'down_since': now - 400},
            'orders_notify': {'ok': True, 'at': now - 5000, 'last_ok': now - 5000, 'down_since': 0},
        }}
        open(path, 'w').write(json.dumps(payload))
        lines = mw.orders_lines()
        joined = '\n'.join(lines)
        check(any('Менеджер' in l and 'наблюдение' in l for l in lines), 'jobs 1-2 failures => degraded')
        check(any('Платежи' in l and 'сбой' in l for l in lines), 'stars down rendered')
        check('6 мин' in joined or '7 мин' in joined, 'stars outage duration rendered')
        check(any('Уведомления заказов' in l and 'нет свежих данных' in l for l in lines),
              'stale orders_notify flagged with new label')


def main():
    test_threshold_and_recovery()
    test_transient_no_alert()
    test_streak_survives_restart()
    mw = load_main()
    test_helpers(mw)
    test_summary(mw)
    test_orders_lines(mw)
    print('\nALL TESTS PASSED')


if __name__ == '__main__':
    main()
