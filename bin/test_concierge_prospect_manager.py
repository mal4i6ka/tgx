import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from tgx_concierge import save
from tgx_concierge_worker import database, profiles, check_owner
from tgx_prospect import campaign, choose, enabled, tick


class Manager(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name); self.db=database(self.root/'jobs.sqlite'); self.addCleanup(self.db.close)
        check_owner(self.db,100,verified=True)
        self.offers=[dict(kind='carousel',id=arm,intro='Пример работы.',price='300 ₽ за карточку.',url=f'https://example.org/{arm}') for arm in ('a','b')]
        save(self.root/'hunt.json',dict(sources=['job_channel'],offers=self.offers)); save(self.root/'profiles.json',{})

    def test_handoff_uses_actual_sent_creative_and_selects_unseen_arm(self):
        with self.db:
            self.db.execute("INSERT INTO pitches(account,peer,source,source_mid,brief_hash,kind,creative,case_url,price,body,state,random_id,created,sent_mid,sent_at) VALUES(100,22,'jobs',32,'abcd','carousel','b','https://example.org/b','300 ₽','pitch','sent',44,1,55,1)")
        self.assertEqual(choose(self.db,100,self.offers,'carousel')['id'],'a')
        prof=profiles(self.db,dict(account=100,defaults={},model=False,discover=False),{})[22]
        self.assertEqual((prof['floor'],prof['case'],prof['price']),(55,'https://example.org/b','300 ₽'))
        self.assertNotIn(22,profiles(self.db,dict(account=101,defaults={},model=False,discover=False),{}))

    async def test_disable_and_account_switch_never_send(self):
        save(self.root/'hunt.enabled',101)
        with patch('tgx_prospect_finder.find',new_callable=AsyncMock) as find:
            await tick(self.root,100,None,self.db,{},lambda *a,**kw: None)
            find.assert_not_awaited()
        self.assertFalse(enabled(self.root,100))

    async def test_revoke_during_discovery(self):
        save(self.root/'hunt.enabled',100)
        async def revoke(*a,**kw):
            (self.root/'hunt.enabled').unlink()
            return [dict(kind='carousel',peer_id=41)]
        with patch('tgx_prospect_finder.find',revoke), patch('tgx_prospect_send.apply',new_callable=AsyncMock) as apply:
            await tick(self.root,100,None,self.db,{},lambda *a,**kw: None)
            apply.assert_not_awaited()

    def test_bad_duplicate_creative_ids_block_activation(self):
        save(self.root/'hunt.json',dict(sources=['job_channel'],offers=[self.offers[0]]*2))
        with self.assertRaises(ValueError): campaign(self.root)
