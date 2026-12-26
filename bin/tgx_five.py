"""Private, opt-in contract goal. Discovery never authorizes a reviewed pitch."""
import json
import secrets
import time

from telethon import errors, functions, types
import tgx_contracts as contracts
import tgx_prospect_queue as queue
from tgx_concierge import edit_lock
from tgx_concierge_worker import setting, put_setting
from tgx_prospect import campaign, enabled, DAILY_LIMIT, MIN_GAP
from tgx_prospect_finder import find, _resolve
from tgx_prospect_send import _active_user, _guard, _protected

INTERVAL = 1200
TARGET = 5


def active(root, account):
    try:
        return (root/'five.enabled').read_text().strip() == str(account)
    except FileNotFoundError:
        return False


def prepare(db):
    queue.ensure_schema(db)
    contracts.ensure_schema(db)
    db.execute('''CREATE TABLE IF NOT EXISTS reviewed_brief(
        account INTEGER, digest TEXT, peer INTEGER, channel INTEGER,
        PRIMARY KEY(account,digest))''')


def completed(db, account):
    return contracts.total(db,account) >= TARGET


def _briefs(db, account, now):
    last = setting(db,'five_scan') or 0
    if not 0 <= now-last <= 2*INTERVAL:
        return []
    rows = db.execute('''SELECT q.source,q.mid,q.handle,q.kind,q.digest,b.peer,b.channel
        FROM prospect_queue q JOIN reviewed_brief b USING(account,digest)
        WHERE q.account=? AND q.posted BETWEEN ? AND ? AND NOT EXISTS(
        SELECT 1 FROM pitches p WHERE p.account=q.account AND
        (p.peer=b.peer OR p.brief_hash=q.digest OR (p.source=q.source AND p.source_mid=q.mid)))
        ORDER BY q.posted DESC''',(account,now-72*3600,now))
    return [dict(source=s,mid=m,handle=h,kind=k,digest=d,peer=p,channel=c)
            for s,m,h,k,d,p,c in rows if not _protected(db,p)]


async def scan(client, db, account, sources, now):
    # Build an independent snapshot. Never hold the money ledger open across Telegram calls.
    pending = {}
    def review(msg,source):
        item = queue.review(msg,source,now)
        if not item:
            return
        digest = item['digest']
        old = pending.get(digest)
        if digest in pending and (not old or old['handle']!=item['handle']):
            pending[digest] = None  # Conflicting contacts for the same brief.
        elif not old or item['posted']>old['posted']:
            pending[digest] = dict(item,account=account,channel=msg.peer_id.channel_id)
    candidates = await find(client,sources,max_age_days=3,limit=90,review=review)
    seen = {c['peer_id'] for c in candidates}
    known = {name.lower() for name in sources}
    # A cached match is for notification only. The operator must still resolve the
    # person and check the fresh post, Stars requirement and history before sending.
    previous = {(digest,handle,channel):peer for digest,handle,channel,peer in db.execute(
        '''SELECT q.digest,q.handle,b.channel,b.peer FROM prospect_queue q
           JOIN reviewed_brief b USING(account,digest) WHERE q.account=?''',(account,))}
    pitched = {digest for digest, in db.execute('SELECT brief_hash FROM pitches WHERE account=?',(account,))}
    picked = []
    rows = sorted(filter(None,pending.values()),key=lambda r:-r['posted'])
    for row in rows[:20]:
        handle = row['handle']
        if handle.lower() in known or row['source'].lower() not in known or row['digest'] in pitched:
            continue
        cached = previous.get((row['digest'],handle,row['channel']))
        if cached is not None:
            if cached not in seen and not _protected(db,cached):
                seen.add(cached)
                picked.append(dict(row,peer=cached))
            continue
        user = await _resolve(client,handle)
        if not isinstance(user,types.User) or not _active_user(user,handle,user.id) or user.id in seen or _protected(db,user.id):
            continue
        seen.add(user.id)
        if db.execute('SELECT 1 FROM pitches WHERE account=? AND peer=?',(account,user.id)).fetchone():
            continue
        try:
            rules = await client(functions.users.GetRequirementsToContactRequest(
                [types.InputUser(user.id,user.access_hash)]),flood_sleep_threshold=0)
            if len(rules)!=1 or not isinstance(rules[0],types.RequirementToContactEmpty):
                continue
            if await client.get_messages(types.InputPeerUser(user.id,user.access_hash),limit=1):
                continue
        except (errors.BadRequestError,errors.ForbiddenError,ValueError):
            continue
        picked.append(dict(row,peer=user.id))
    with db:
        db.execute('DELETE FROM reviewed_brief WHERE account=?',(account,))
        db.execute('DELETE FROM prospect_queue WHERE account=?',(account,))
        db.executemany('''INSERT INTO prospect_queue(account,source,mid,posted,handle,kind,digest)
                          VALUES(:account,:source,:mid,:posted,:handle,:kind,:digest)''',picked)
        db.executemany('INSERT INTO reviewed_brief VALUES(:account,:digest,:peer,:channel)',picked)
        put_setting(db,'five_scan',now)
    return candidates


def snapshot(root,db,account,now):
    count = contracts.total(db,account)
    running = active(root,account) and enabled(root,account) and count < TARGET
    since = setting(db,'five_since') or now
    events = [f'{kind}:{peer}:{mid}' for kind,peer,mid in db.execute('''
        SELECT d.state,d.peer,d.mid FROM decisions d JOIN pitches p USING(peer)
        WHERE p.account=? AND p.state='sent' AND d.at>=? AND d.mid>p.sent_mid
        AND d.state IN ('sent','review')
        UNION SELECT 'first',peer,reply_mid FROM pitches WHERE account=? AND reply_at>=?
        UNION SELECT 'pitch',peer,sent_mid FROM pitches WHERE account=? AND sent_at>=?
        UNION SELECT 'uncertain',peer,source_mid FROM pitches WHERE account=? AND state='review' AND created>=?
        ''',(account,since,account,since,account,since,account,since))]
    return dict(account=account,running=running,completed=count,target=TARGET,
                last_scan=setting(db,'five_scan'),last_ok=setting(db,'last_ok'),
                briefs=_briefs(db,account,now) if running else [],events=events)


def operate(root,db,account,req):
    if req['account'] != account or setting(db,'account') != account:
        raise ValueError('operator account mismatch')
    now = int(time.time())
    if req['action']=='status':
        return snapshot(root,db,account,now)
    with edit_lock(root):
        if req['action']=='record':
            contracts.record(db,account,req['peer'],req['contract'],req['stage'],req['evidence'])
            return dict(completed=contracts.total(db,account))
        if req['action']!='reserve' or not enabled(root,account) or not active(root,account):
            raise ValueError('review disabled')
        item,body = req['brief'],req['body']
        if not isinstance(body,str) or not 1<=len(body.encode('utf-16-le'))//2<=950 or body!=body.strip():
            raise ValueError('invalid caption')
        sources,_ = campaign(root)
        if item['source'] not in {s.lower() for s in sources}:
            raise ValueError('source no longer approved')
        blocked = {int(k) for k in json.loads((root/'profiles.json').read_bytes())}
        peer = item['peer']
        with db:
            db.execute('BEGIN IMMEDIATE')
            if (completed(db,account) or item not in _briefs(db,account,now)
                    or now < (setting(db,'flood_until') or 0)):
                raise ValueError('expired or stopped')
            guard = _guard(db,account,peer,dict(source=item['source'],source_mid=item['mid'],brief_hash=item['digest']),blocked,now,DAILY_LIMIT,MIN_GAP)
            if guard:
                return guard
            # No rate or commitment inferred from a job listing. Follow-ups need review.
            db.execute('''INSERT INTO pitches(account,peer,source,source_mid,brief_hash,kind,creative,
                case_url,price,body,state,random_id,created) VALUES(?,?,?,?,?,'reviewed',?,'','',?,'reserved',?,?)''',
                (account,peer,item['source'],item['mid'],item['digest'],
                 'operator-album' if req['album'] else 'operator-text',body,secrets.randbits(62)+1,now))
        return {'state':'reserved'}
