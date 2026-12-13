"""Opt-in replies to known editors. No destination or copy comes from the inbound message."""
import json
import re
import time
from telethon import types,errors
from tgx_concierge_delivery import private_customer


def decision(text):
    t=' '.join(text.casefold().replace('ё','е').split()).strip(' .!🙂)')
    if re.search(r'\d|₽|\$|€|\b(?:руб|оплат|платн|цен|стоим|тариф|бюджет|услов|договор|дат|время|завтра|сегодня|срок|обяз|реквизит|гонорар|созвон|понедель|вторник|среду|четверг|пятниц|суббот|воскресен|не\b|нельзя|если\b|но\b)',t):return 'review'
    if re.fullmatch(r'(?:привет[!, ]+)?(?:да[, ]+)?(?:конечно[, ]+)?(?:можно публиковать|публикуйте|можете опубликовать|можно разместить|размещайте|можете разместить|делитесь)(?: бесплатно)?',t):return 'publish'
    if re.search(r'\bмитап',t) and re.search('предлагаю|хотите|приглаша|давайте|буду рад',t):return 'meetup'
    if re.fullmatch(r'(?:пост вышел|опубликовано|готово, опубликовал[аи]?|ссылку добавил[аи]?|пост опубликовал[аи]?)',t):return 'thanks'
    return 'review'


async def scan(root,db,c,account,emit):
    path=root/'promo.json'
    if not path.exists():return
    cfg=json.loads(path.read_text())
    if cfg['account']!=account:return
    db.execute('CREATE TABLE IF NOT EXISTS promo_log(peer INTEGER,mid INTEGER,action TEXT,state TEXT,at INTEGER,destination INTEGER,sent INTEGER,body TEXT,PRIMARY KEY(peer,mid))')
    for item in cfg['contacts']:
        peer=item['peer'];floor=item['floor']
        if db.execute('SELECT 1 FROM closed WHERE peer=?',(peer,)).fetchone():continue
        try:
            u=await c.get_entity(types.PeerUser(peer))
            if not private_customer(u) or u.id!=peer:continue
            messages=await c.get_messages(u,limit=8)
            if not messages:continue
            m=messages[0]
            if m.out or m.id<=floor or time.time()-m.date.timestamp()<15:continue
            if db.execute('SELECT 1 FROM promo_log WHERE peer=? AND mid=?',(peer,m.id)).fetchone():continue
            action=decision(m.raw_text or '') if isinstance(m,types.Message) and not (m.media or m.fwd_from or m.via_bot_id or m.reply_markup) else 'review'
            if len(messages)<2 or not messages[1].out or time.time()-m.date.timestamp()>86400:action='review'
            target=u;reply=m.id;body=None
            if action=='publish':
                if not item.get('topic') or messages[1].id!=item['request'] or not m.reply_to or m.reply_to.reply_to_msg_id!=item['request']:action='review'
                else:
                    group=await c.get_entity(item['group'])
                    if group.id!=item['chat'] or group.left or not group.forum:action='review'
                    elif any([await c.get_messages(group,search=q,limit=1) for q in ('allcrew','mal4i6ka','altery-figma')]):action='duplicate'
                    else:target=group;reply=item['topic'];body=cfg['post']
            if action=='meetup':body='Спасибо за приглашение! Тема интересная. Какой формат вы рассматриваете? Участие и даты пока не подтверждаю.'
            if action=='thanks':body='Спасибо за публикацию!'
            with db:
                db.execute('INSERT INTO promo_log VALUES(?,?,?,?,?,?,NULL,?)',(peer,m.id,action,'reserved' if body else action,int(time.time()),target.id,body))
            if not body:
                emit('promo_review',peer=peer,mid=m.id,reason=action);continue
            latest=await c.get_messages(u,limit=1)
            if not latest or latest[0].id!=m.id or latest[0].raw_text!=m.raw_text:
                emit('promo_review',peer=peer,mid=m.id,reason='changed');continue
            sent=await c.send_message(target,body,reply_to=reply,parse_mode=None,link_preview=False)
            receipt=await c.get_messages(target,ids=sent.id)
            if not receipt or not receipt.out or receipt.raw_text!=body or receipt.peer_id!=sent.peer_id:
                emit('promo_review',peer=peer,mid=m.id,reason='receipt');continue
            with db:db.execute("UPDATE promo_log SET state='verified',sent=? WHERE peer=? AND mid=?",(sent.id,peer,m.id))
            emit('promo_sent',peer=peer,mid=m.id,action=action,sent=sent.id)
        except errors.FloodError:raise
        except (errors.RPCError,ValueError,OSError) as exc:
            emit('promo_review',peer=peer,mid=floor,reason=type(exc).__name__)
