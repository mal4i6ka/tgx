import sqlite3
import unittest

from tgx_stars_tools import BUYERS, CATALOG, INVOICE, catalog, launch
from tgx_stars_transport import ensure


class ChatTools(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close);ensure(self.db)
        self.tools=catalog({'mini_app_url':'https://example.org/tools/', 'mini_tools':[{'name':'План','url':'https://example.org/plan','audience':'owner'}]})

    def open(self,who,text):return launch(self.db,1,2,who,text,self.tools)

    def test_roles_and_separate_destinations(self):
        menus=lambda who:{v['text']:v['web_app']['url'] for row in self.open(who,CATALOG)[1] for v in row if isinstance(v,dict) and 'web_app' in v}
        self.assertEqual(menus(4),{'🧮 Конвертер':'https://example.org/tools/?tool=convert'})
        self.assertEqual(menus(1)[INVOICE],'https://example.org/tools/?tool=invoice')
        self.assertIn('План',menus(1));self.assertIsNone(self.open(4,BUYERS))

    def test_private_chat_pick_filters_other_bots_and_paginates(self):
        with self.db:
            self.db.executemany('insert into stars_bot_events values(?,?,?,?,?,?,?)',[(2,i,'start','replied',i,i,100) for i in range(20,30)]+[(8,55,'start','replied',55,8,100)])
        rows=self.open(1,BUYERS)[1];self.assertIn(['Клиент · 20'],rows);self.assertNotIn(['Клиент · 29'],rows)
        self.assertIn(['Клиент · 29'],self.open(1,rows[-2][0])[1]);self.assertNotIn('web_app',repr(self.open(1,'Клиент · 55')))
        self.assertEqual(self.open(1,'Клиент · 20')[1][0][0]['web_app']['url'],'https://example.org/tools/?tool=invoice#peer=20')
        self.assertIsNone(self.open(4,'Клиент · 20'))

    def test_native_picker_private_and_bound_to_started_user(self):
        from tgx_stars_tools import PICK_ID,selected
        shared={'request_id':PICK_ID,'users':[{'user_id':20,'first_name':'Аня <А>','username':'anya'}]}
        call=lambda who:selected(self.db,1,2,who,self.tools,shared,'demo_bot')
        self.assertIsNone(call(20));self.assertIn('Старт',call(1)[0])
        self.db.execute("insert into stars_bot_events values(2,1,'start','replied',20,1,100)")
        text,buttons=call(1);self.assertIn('Аня &lt;А&gt; @anya',text);self.assertTrue(buttons[0][0]['web_app']['url'].endswith('#peer=20'))
        shared['request_id']=0;self.assertIsNone(call(1))

    def test_insecure_urls_rejected(self):
        for url in ('http://example.org','https://example.org/#mode','https://user:pass@example.org','https://example.org/?mode=evil'):
            with self.assertRaises(ValueError):catalog({'mini_app_url':url})
