"""MacBook operator. Only the explicit apply subcommand can send an application."""
import argparse
import asyncio
import fcntl
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'bin'))
from telethon import functions, types
from tgx_concierge import save
from tgx_concierge_worker import connection
from tgx_mini import ERRORS, request
from tgx_prospect_finder import public_broadcast
from tgx_prospect_send import _active_user
from tgx_source_policy import source_status
import tgx_prospect_queue as queue


class Goal:
    def __init__(self,root):
        self.root = root
        self.account = json.loads((root/'config.json').read_bytes())['account']
        if not (root/'mini.remote').is_file():
            raise ValueError('Requires active Mini ledger')

    def call(self,action,**fields):
        return request('goal',dict(action=action,account=self.account,**fields))

    def status(self):
        state = self.call('status')
        if state['account'] != self.account:
            raise ValueError('Mini identity mismatch')
        return state

    def watch(self):
        path = self.root/'five-notified.json'
        with (self.root/'five-watch.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            seen = set(json.loads(path.read_bytes())) if path.exists() else set()
            failures = 0
            while True:
                try:
                    state = self.status()
                    if not state['running']:
                        print('FIVE STOP',state['completed'],flush=True)
                        return
                    if time.time()-(state['last_ok'] or 0)>360 or time.time()-(state['last_scan'] or 0)>2700:
                        raise ValueError('stale')
                except ERRORS:
                    failures += 1
                    if failures == 3:
                        print('FIVE OFFLINE: Mini status unavailable',flush=True)
                else:
                    if failures>=3:
                        print('FIVE ONLINE',flush=True)
                    failures = 0
                    events = signals(state)
                    new = sorted(events-seen)
                    if new:
                        print('FIVE ACTION · проверь через tools/mini-orders/goal.py status:',', '.join(new),flush=True)
                    if new or not path.exists():
                        seen.update(new)
                        save(path,sorted(seen))
                time.sleep(120)

    async def apply(self,args):
        from tgx import make_client
        state = self.status()
        item = next((b for b in state['briefs'] if b['source']==args.source and b['mid']==args.mid),None)
        if not item or item['handle'].lower()!=args.handle.removeprefix('@').lower() or item['digest']!=args.digest or not state['running']:
            raise ValueError('not a current opportunity')
        body = args.caption.read_text().strip()
        photos = args.photo
        if photos and (not 2<=len(photos)<=10 or any(p.suffix.lower() not in ('.jpg','.png') or not p.is_file() or p.stat().st_size>10_000_000 for p in photos)):
            raise ValueError('need 2–10 local portfolio photos')
        async with connection(make_client,self.account) as c:
            target = await preflight(c,item,self.account)
            if args.check:
                return {'state':'preflight','handle':item['handle'],'photos':len(photos)}
            reservation = self.call('reserve',brief=item,body=body,album=bool(photos))
            if reservation['state']!='reserved':
                return reservation
            # An interrupted send is reconciled from history on Mini, never retried here.
            if photos:
                sent = await c.send_file(target,[str(p) for p in photos],caption=body,parse_mode=None)
            else:
                sent = [await c.send_message(target,body,parse_mode=None,link_preview=False)]
            ids = [m.id for m in sent]
            receipt = await c.get_messages(target,ids=ids)
            if (len(receipt)!=(len(photos) or 1) or any(not m or not m.out or m.id!=mid or m.peer_id!=types.PeerUser(item['peer']) for m,mid in zip(receipt,ids))
                    or receipt[0].raw_text!=body or (photos and (not receipt[0].grouped_id or any(not m.photo or m.grouped_id!=receipt[0].grouped_id for m in receipt)))):
                raise RuntimeError('unconfirmed; do not repeat')
            return dict(state='confirmed',handle=item['handle'],ids=ids,date=receipt[0].date.isoformat())


async def preflight(c,item,account):
    source = item['source']
    channel = await c.get_entity('@'+source)
    if not public_broadcast(channel,source) or channel.id!=item['channel'] or await source_status(c,channel)!='eligible':
        raise ValueError('ineligible channel')
    msg = await c.get_messages(channel,ids=item['mid'])
    if not msg or msg.peer_id!=types.PeerChannel(channel.id) or msg.id!=item['mid']:
        raise ValueError('missing post')
    current = queue.review(msg,source,int(time.time()))
    if not current or current['handle']!=item['handle'] or current['digest']!=item['digest']:
        raise ValueError('post changed')
    user = await c.get_entity('@'+item['handle'])
    if not _active_user(user,item['handle'],item['peer']):
        raise ValueError('ineligible contact')
    target = types.InputPeerUser(user.id,user.access_hash)
    rules = await c(functions.users.GetRequirementsToContactRequest([types.InputUser(user.id,user.access_hash)]),flood_sleep_threshold=0)
    if len(rules)!=1 or not isinstance(rules[0],types.RequirementToContactEmpty) or await c.get_messages(target,limit=1):
        raise ValueError('not a free, new dialog')
    return target


def signals(state):
    # No job text, usernames or untrusted URLs in autonomous agent notifications.
    events = {f'brief:{int(b["channel"])}:{int(b["mid"])}' for b in state['briefs']}
    for entry in state['events']:
        kind,peer,mid = entry.split(':')
        if kind in ('review','first','sent','pitch','uncertain'):
            events.add(f'{kind}:{int(peer)}:{int(mid)}')
    if state['completed']:
        events.add('completed:'+str(int(state['completed'])))
    return events


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='action',required=True)
    for action in ('watch','status'):
        commands.add_parser(action)
    send = commands.add_parser('apply')
    send.add_argument('source');send.add_argument('mid',type=int);send.add_argument('caption',type=Path)
    send.add_argument('--handle',required=True)
    send.add_argument('--digest',required=True)
    send.add_argument('--photo',nargs='+',type=Path,default=[])
    send.add_argument('--check',action='store_true')
    record = commands.add_parser('record')
    record.add_argument('peer',type=int);record.add_argument('contract')
    record.add_argument('stage',choices=['order','paid','delivered','accepted','refunded'])
    args = parser.parse_args()
    goal = Goal(ROOT/'data/job-concierge')
    if args.action=='watch':
        return goal.watch()
    if args.action=='apply':
        result = asyncio.run(goal.apply(args))
    elif args.action=='record':
        result = goal.call('record',peer=args.peer,contract=args.contract,stage=args.stage,evidence=sys.stdin.readline().strip())
    else:
        result = goal.status()
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':
    main()
