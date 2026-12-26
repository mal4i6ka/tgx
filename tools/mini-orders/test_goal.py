import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telethon import types
import goal
import tgx_five as five
from tgx_concierge import save
from tgx_concierge_policy import decide
from tgx_concierge_worker import check_owner,database,profiles
from tgx_prospect_send import reconcile
from tgx_prospect import tick
from test_concierge_prospect_send import OfflineTelegram, ACCOUNT, SOURCE, NOW, OFFER, date


class Reader(OfflineTelegram):
    async def get_input_entity(self,peer):
        if peer == '@'+SOURCE:
            return peer
        return await super().get_input_entity(peer)

    async def iter_messages(self, channel, *, limit):
        for m in self.posts.values():
            yield m


class Five(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = database(self.root/'jobs.sqlite')
        self.addCleanup(self.db.close)
        check_owner(self.db,ACCOUNT,verified=True)
        five.prepare(self.db)
        with self.db:
            self.db.execute("INSERT INTO settings VALUES('five_since',?)",(NOW,))
        self.client = Reader()
        self.enterContext(patch('time.time',side_effect=lambda:self.client.now))
        self.peer = self.client.lead(8)['peer_id']
        self.msg = self.client.posts[28]
        self.msg.message = ('Ищем дизайнера для Instagram. Оформление постов и каруселей, создание сториз. '
                            'Оплата 40 000 ₽. Как откликнуться: приложите 5–7 скриншотов со своими работами. '
                            'Контакт: @fixture_buyer8')
        save(self.root/'hunt.json',dict(sources=[SOURCE],offers=[OFFER]))
        save(self.root/'profiles.json',{})
        for filename in ('hunt.enabled','five.enabled'):
            save(self.root/filename,ACCOUNT)

    def request(self,action='status',**data):
        return five.operate(self.root,self.db,ACCOUNT,dict(action=action,account=ACCOUNT,**data))

    async def scan(self):
        await tick(self.root,ACCOUNT,self.client,self.db,{},lambda *a,**kw:None)
        return self.request()['briefs']

    async def test_budget_requires_individual_review_album_receipt_and_no_retry(self):
        item, = await self.scan()
        self.assertFalse(self.client.calls)
        self.assertEqual((await goal.preflight(self.client,item,ACCOUNT)).user_id,self.peer)
        self.assertNotIn('fixture_buyer8',' '.join(goal.signals(self.request())))
        fields = dict(brief=item,body='Персональное предложение',album=True)
        self.assertEqual(self.request('reserve',**fields)['state'],'reserved')
        with self.assertRaises(ValueError):self.request('reserve',**fields)
        m = types.Message(id=780,peer_id=types.PeerUser(self.peer),out=True,message=fields['body'],date=date(NOW+1))
        self.client.history[self.peer] = [m]
        self.assertEqual((await reconcile(self.client,self.db,ACCOUNT,self.peer))['state'],'review')
        m.media = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=15));m.grouped_id=44
        self.assertEqual((await reconcile(self.client,self.db,ACCOUNT,self.peer))['state'],'review')
        m.media = types.MessageMediaPhoto(photo=types.Photo(15,42,b'file',date(NOW+1),[],2))
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('hunt_refresh',?)",(NOW,))
        self.client.now += 75
        with patch('tgx_prospect_report.refresh',return_value=0):
            await self.scan()
        self.assertEqual(self.db.execute('SELECT state,sent_mid FROM pitches').fetchone(),('sent',780))
        self.assertEqual(self.request()['briefs'],[])
        profile = profiles(self.db,dict(account=ACCOUNT,discover=False),{})[self.peer]
        self.assertEqual(decide(profile,[{'out':False,'text':'Сколько стоит?','media':False}])[0],'review')
        self.assertIn(f'pitch:{self.peer}:780',goal.signals(self.request()))

    async def test_repeat_scan_only_revalidates_channel_not_recipient(self):
        item, = await self.scan()
        self.client.now+=five.INTERVAL+1
        with patch.object(five,'_resolve',side_effect=AssertionError('repeated contact lookup')):
            self.assertEqual(await self.scan(),[item])
        self.client.users['fixture_buyer8'].send_paid_messages_stars=1
        with self.assertRaises(ValueError):
            await goal.preflight(self.client,item,ACCOUNT)
        self.client.channel.title='Synthetic board A+'
        self.client.now+=five.INTERVAL+1
        self.assertEqual(await self.scan(),[])

    async def test_changed_contact_or_source_after_review_and_stale_snapshot(self):
        item, = await self.scan()
        self.client.users['fixture_buyer8'].send_paid_messages_stars=10
        with self.assertRaises(ValueError):await goal.preflight(self.client,item,ACCOUNT)
        self.client.users['fixture_buyer8'].send_paid_messages_stars=None
        self.client.channel.title='Synthetic board A+'
        with self.assertRaises(ValueError):await goal.preflight(self.client,item,ACCOUNT)
        self.client.now+=five.INTERVAL+1
        self.assertEqual(await self.scan(),[])
        with self.assertRaises(ValueError):self.request('reserve',brief=item,body='Hello',album=False)
        self.client.channel.title='Synthetic board'
        self.client.now+=five.INTERVAL+1
        self.assertEqual(len(await self.scan()),1)
        self.client.now+=2*five.INTERVAL+1
        self.assertEqual(self.request()['briefs'],[])

    async def test_fifth_acceptance_stops_both_paths_and_refund_reopens(self):
        item, = await self.scan()
        self.client.lead(9)
        self.db.execute("INSERT INTO pitches VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ACCOUNT,88,SOURCE,19,'ref','slides','a','','','pitch','sent',55,NOW-90000,56,NOW-89999,57,NOW-89998,None,None,None,None))
        self.db.commit()
        for i in range(5):
            for stage in ('order','paid','delivered','accepted'):
                self.request('record',peer=88,contract=str(i),stage=stage,evidence=f'{i}:{stage}')
        self.assertEqual(self.request()['completed'],5)
        self.assertFalse(self.request()['running'])
        with self.assertRaises(ValueError):self.request('reserve',brief=item,body='Hello',album=False)
        self.client.now+=five.INTERVAL+1
        self.assertEqual(await self.scan(),[])
        self.assertFalse(self.client.calls)
        self.request('record',peer=88,contract='4',stage='refunded',evidence='receipt:refund')
        self.assertEqual(self.request()['completed'],4)
        self.assertTrue(self.request()['running'])
