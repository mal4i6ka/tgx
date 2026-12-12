import sqlite3
import unittest
from tgx_stars_ledger import ensure
from tgx_stars_portal import view


class Portal(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close);ensure(self.db)
        for i,(acct,bot,peer) in enumerate([(1,2,3)]*10+[(1,2,4),(1,8,3),(9,2,3)]):
            self.db.execute('INSERT INTO stars_orders(account,bot_id,peer,order_id,title,evidence,payload,stars,created_at) VALUES(?,?,?,?,?,?,?,?,?)',(acct,bot,peer,f'n{i}',f'title-{i}.',f'e{i}',f'p{i}',10,100))

    def v(self,who,cmd,arg=''):return view(self.db,1,2,who,cmd,arg,'@support')

    def test_owner_and_customer_visibility(self):
        self.assertIn('владельца',self.v(1,'/start'));self.assertIn('заказчика',self.v(3,'/start'))
        self.assertIn('11 · 110',self.v(1,'/summary'));self.assertIsNone(self.v(3,'/summary'))
        self.assertIn('title-10.',self.v(1,'/order','n10'))
        for key in ('n10','n11','n12','missing'):
            self.assertEqual(self.v(3,'/order',key),self.v(3,'/order','missing'))
        self.assertNotIn('Покупатель',self.v(3,'/order','n0'))
        self.assertIn('нет заказов',self.v(99,'/orders'))

    def test_page_boundaries_preserve_scope(self):
        first=self.v(3,'/orders');self.assertIn('title-9.',first);self.assertNotIn('title-1.',first)
        second=self.v(3,'/orders',first.rsplit(' ',1)[1]);self.assertIn('title-1.',second);self.assertNotIn('title-2.',second)
        self.assertNotIn('title-10.',self.v(3,'/orders','999'))
