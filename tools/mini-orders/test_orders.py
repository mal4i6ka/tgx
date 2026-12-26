import asyncio
import contextlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import tgx_mini as mirror
import orders
import tgx_monitor
import tgx_concierge_worker as worker


class Transfer(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(orders,'ROOT',self.root))
        self.db=self.enterContext(contextlib.closing(sqlite3.connect(self.root/'side.sqlite')))
        self.db.executescript('''CREATE TABLE samples(name TEXT PRIMARY KEY,at,last_ok,first_error,failures);
            CREATE TABLE alerts(key TEXT PRIMARY KEY,body,url,state DEFAULT 'pending');
            CREATE TABLE classify(digest TEXT PRIMARY KEY,at,text,answer);''')

    def test_outage_across_restart_and_recovery(self):
        with self.db:
            for at,ok in ((100,True),(101,False),(102,True),(105,False),(109,False)):
                orders.record(self.db,'stars',ok,at)
        self.assertEqual(list(self.db.execute('SELECT body FROM alerts')),[])
        partial=orders.snapshot(self.db)['health']['stars']
        self.assertTrue(partial['ok'])
        self.assertIn('наблюдение',mirror.detail('stars',partial,{},110))
        with contextlib.closing(orders.open_db('side.sqlite')) as db:
            for at in (112,118):
                orders.record(db,'stars',False,at)
            incident=orders.snapshot(db)['health']['stars']
            self.assertEqual((incident['ok'],incident['last_ok'],incident['down_since']),(False,102,105))
            self.assertIn('сбой 13 с',mirror.detail('stars',incident,{},118))
            orders.record(db,'stars',True,120)
            orders.record(db,'stars',True,125)
            self.assertEqual([s for s, in db.execute('SELECT body FROM alerts')],['Mac mini · Stars · три ошибки подряд','Mac mini · Stars · восстановлено · сбой 15 с'])

    def test_offline_classifier_never_becomes_permission(self):
        with patch.object(orders,'now',return_value=100):
            with self.assertRaises(RuntimeError):orders.classify('test')
        with self.db:self.db.execute("UPDATE classify SET answer='send'")
        with patch.object(orders,'now',return_value=130):
            with self.assertRaises(RuntimeError):orders.classify('test')
        with self.db:self.db.execute("UPDATE classify SET answer='portfolio'")
        with patch.object(orders,'now',return_value=140):self.assertEqual(orders.classify('test'),'portfolio')
        with patch.object(orders,'now',return_value=251):self.assertEqual(orders.classify('test'),'review')

    def test_tailscale_snapshot_freshness_and_review_count(self):
        folder=self.root/'monitor';folder.mkdir()
        with contextlib.closing(sqlite3.connect(folder/'state.sqlite')) as db:
            db.executescript('CREATE TABLE health(name PRIMARY KEY,at,ok,detail);')
        at=orders.now();sample=dict(at=at,last_ok=at,ok=True)
        watch={'at':at,'health':dict.fromkeys(['inbox','notify','widgets'],sample),'counts':{'review':2}}
        jobs={'at':at,'health':dict.fromkeys(['jobs','stars','orders_notify'],sample),'counts':{'review':1}}
        snapshot=dict(watch=watch,orders=jobs)
        mirror.update(self.root,snapshot,at)
        report=tgx_monitor.status(self.root)
        self.assertIn('Без подтверждения доставки: 3',report)
        self.assertIn('Mac mini',report)
        self.assertIn('Уведомления заказов',report)
        with self.assertRaises(ValueError):mirror.update(self.root,snapshot,at+301)
        with patch.object(tgx_monitor.time,'time',return_value=at+301):self.assertIn('Нет свежей связи',tgx_monitor.status(self.root))

    def test_executor_never_fetches_a_report(self):
        with patch.object(mirror,'request',return_value=[]) as remote:
            mirror.execute_model_tasks()
            remote.assert_called_once_with('tasks',{})
        with patch.object(mirror,'request',return_value=[['wrong digest','question']]), patch('tgx_concierge_policy._classify') as classifier:
            with self.assertRaises(ValueError):mirror.execute_model_tasks()
            classifier.assert_not_called()

    def test_only_verified_task_and_closed_category_return_to_mini(self):
        from hashlib import sha256
        question='В каком часовом поясе вы работаете?'
        key=sha256(question.encode()).hexdigest()
        with patch.object(mirror,'request',side_effect=[[[key,question]],None]) as remote, patch('tgx_concierge_policy._classify',return_value='location') as classify:
            mirror.execute_model_tasks()
            classify.assert_called_once_with(question)
            self.assertEqual(remote.call_args_list[-1].args,('answer',{key:'location'}))

    def test_monitor_does_not_fetch_ledger_and_offline_status_is_explicit(self):
        root=self.root/'job-concierge'
        root.mkdir()
        (root/'mini.remote').touch()
        with patch.object(mirror,'request',side_effect=TimeoutError) as remote:
            message=asyncio.run(mirror.on_request(self.root,ledger=False))
            self.assertIn('сохранённый отчёт',message)
            remote.assert_called_once_with('snapshot',{'version':0,'ledger':False})

    def test_no_local_restart_after_cutover(self):
        import argparse
        import tgx_concierge as cli
        folder=self.root/'job-concierge'
        folder.mkdir()
        (folder/'mini.remote').touch()
        parser=argparse.ArgumentParser()
        cli.register(parser.add_subparsers(),None)
        for cmd in (['run'],['start'],['stars-listen','--as','fixture_bot'],['stars-service','start','--as','fixture_bot']):
            with self.assertRaisesRegex(SystemExit,'только для чтения'):
                asyncio.run(cli.command(parser.parse_args(['concierge',*cmd]),self.root,None,None))

    def test_borrow_existing_client_without_second_login(self):
        class Client:
            def is_connected(self):return True
        obj=object.__new__(orders.Manager)
        obj.owner=17;obj.client=Client()
        (self.root/'profiles.json').write_text('{}')
        async def cycle():
            with contextlib.closing(worker.database(self.root/'jobs.sqlite')) as db:
                self.assertEqual(await worker.cycle(self.root,dict(account=17,discover=False,defaults={},model=False),None,db,session=obj.session),0)
                self.assertEqual(worker.setting(db,'account'),17)
                with self.assertRaises(ConnectionError):
                    async with obj.session(None,18):self.fail('foreign session')
        asyncio.run(cycle())
