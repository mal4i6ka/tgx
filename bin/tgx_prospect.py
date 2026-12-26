"""Private, opt-in campaign settings and periodic first-contact scheduling."""
import json
import re
import secrets
import time
from urllib.parse import urlsplit


KINDS = {'carousel', 'slides', 'email'}
DAILY_LIMIT = 2
MIN_GAP = 1800
SCAN_INTERVAL = 3600


def ensure_schema(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS pitches(
        account INTEGER NOT NULL, peer INTEGER NOT NULL, source TEXT NOT NULL, source_mid INTEGER NOT NULL,
        brief_hash TEXT NOT NULL, kind TEXT NOT NULL, creative TEXT NOT NULL, case_url TEXT NOT NULL,
        price TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL, random_id INTEGER NOT NULL,
        created INTEGER NOT NULL, sent_mid INTEGER, sent_at INTEGER, reply_mid INTEGER, reply_at INTEGER,
        ordered_at INTEGER, paid_at INTEGER, order_ref TEXT, payment_ref TEXT,
        PRIMARY KEY(account,peer), UNIQUE(account,source,source_mid), UNIQUE(account,brief_hash));
        CREATE INDEX IF NOT EXISTS pitches_created ON pitches(account,created);''')


def campaign(root):
    cfg = json.loads((root/'hunt.json').read_text())
    sources, offers = cfg['sources'], cfg['offers']
    if not isinstance(sources,list) or not 1 <= len(sources) <= 16 or not all(isinstance(s,str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}',s) for s in sources):
        raise ValueError('hunt.json: нужны публичные имена каналов без @')
    if not isinstance(offers,list) or not 1 <= len(offers) <= 24:
        raise ValueError('hunt.json: нужны варианты offers')
    ids = set()
    for o in offers:
        if not isinstance(o,dict) or not all(isinstance(o.get(k),str) and o[k].strip() == o[k] and 0 < len(o[k]) <= length for k,length in [('id',60),('kind',12),('url',500),('price',300),('intro',300)]):
            raise ValueError('hunt.json: проверьте id/kind/url/price/intro')
        url = urlsplit(o['url'])
        if o['id'] in ids or o['kind'] not in KINDS or url.scheme != 'https' or not url.hostname or url.username or any(c.isspace() for c in o['url']):
            raise ValueError('hunt.json: нужен уникальный id, поддерживаемый тип и HTTPS-ссылка на кейс')
        ids.add(o['id'])
    return sources, offers


def enabled(root, account):
    try: return (root/'hunt.enabled').read_text().strip() == str(account)
    except FileNotFoundError: return False


def choose(db, account, offers, kind):
    eligible = [o for o in offers if o['kind']==kind]
    if not eligible: return None
    by_arm = dict(db.execute('SELECT creative,count(*) FROM pitches WHERE account=? AND kind=? AND sent_mid IS NOT NULL GROUP BY creative',(account,kind)))
    least = min(by_arm.get(o['id'],0) for o in eligible)
    return secrets.choice([o for o in eligible if by_arm.get(o['id'],0)==least])


async def tick(root, account, client, db, manual, emit):
    from tgx_concierge import edit_lock
    from tgx_concierge_worker import setting, put_setting
    from tgx_prospect_report import refresh
    from tgx_prospect_send import apply, reconcile
    from tgx_prospect_finder import find
    now = int(time.time())
    # The operator reserves before uploading an album. A scan during that upload
    # must not postpone receipt verification until the next ten-minute refresh.
    due = now - (setting(db,'hunt_refresh') or 0) >= 600
    pending = db.execute("""SELECT peer FROM pitches WHERE account=? AND
        ((state='reserved' AND created<=?) OR (state='review' AND ? AND created>=?))
        ORDER BY created DESC LIMIT 4""",(account,now-8,due,now-86400)).fetchall()
    for peer, in pending:
        result = await reconcile(client,db,account,peer)
        if result['state']=='sent':
            due = True
        else:
            with db:
                db.execute("UPDATE pitches SET state='review' WHERE account=? AND peer=? AND state='reserved' AND created<?",(account,peer,now-300))
    if due and db.execute('SELECT 1 FROM pitches WHERE account=? LIMIT 1',(account,)).fetchone():
        with db: put_setting(db,'hunt_refresh',now)
        replies = await refresh(client,db,account)
        if replies: emit('prospect_replies', new=replies)
    if not enabled(root,account): return
    from tgx_concierge_worker import closed
    from tgx_five import active, completed, scan, INTERVAL
    pilot = active(root,account)
    if now - (setting(db,'hunt_scan') or 0) < (INTERVAL if pilot else SCAN_INTERVAL): return
    if pilot and completed(db,account): return
    with db: put_setting(db,'hunt_scan',now)
    sources, offers = campaign(root)
    count, last = db.execute('SELECT count(*),max(created) FROM pitches WHERE account=? AND created>?',(account,now-86400)).fetchone()
    capped = count>=DAILY_LIMIT or (last and now-last<MIN_GAP)
    if not pilot and capped: return
    if pilot:
        candidates = await scan(client,db,account,sources,now)
    else:
        candidates = await find(client,sources,max_age_days=7,limit=90)
    if capped: return
    emit('prospect_scan', candidates=len(candidates))
    for c in candidates:
        if c['peer_id'] in manual or closed(db,c['peer_id']): continue
        with edit_lock(root):
            if not enabled(root,account) or pilot != active(root,account): return
            if pilot and completed(db,account): return
            current_sources,current_offers = campaign(root)
            if (sources,offers)!=(current_sources,current_offers): return
            offer = choose(db,account,offers,c['kind'])
            if offer is None: continue
            blocked = {int(key) for key in json.loads((root/'profiles.json').read_text())}
            result = await apply(client,db,account,c,offer,daily_limit=DAILY_LIMIT,min_gap=MIN_GAP,blocked=blocked)
        state = result['state']
        emit('prospect_'+state,source=c['source'],source_mid=c['source_mid'],creative=offer['id'],reason=result.get('reason',''),peer=result.get('peer'),mid=result.get('mid'))
        if state in ('cap','cooldown','sent','review'): return
