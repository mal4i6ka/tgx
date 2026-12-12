from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
import sqlite3
import tempfile
import tgx_agent as a


class Bridge(IsolatedAsyncioTestCase):
    def test_private(self):
        msg={'chat':{'id':33,'type':'private'},'from':{'id':33,'is_bot':False}}
        self.assertTrue(a.authorized(msg,33))
        self.assertFalse(a.authorized(msg,34))
        for field in ({'forward_origin':{}},{'chat':{'id':33,'type':'group'}},{'via_bot':{'id':1}}):
            self.assertFalse(a.authorized({**msg,**field},33))

    async def test_approval_once(self):
        with tempfile.TemporaryDirectory() as tmp,patch('tgx_agent_turn.turn',return_value='ok') as turn:
            root=Path(tmp);db=sqlite3.connect(root/'db');self.addCleanup(db.close);a.setup(db,33)
            async def send(i,text):
                fields={'text':text} if isinstance(text,str) else {'approval':text['callback_data'][6:]}
                return await a.route(db,None,SimpleNamespace(omp='omp',cwd=root),{'message_id':i,**fields},root)
            _,keys=await send(1,'/task demo');turn.assert_not_called()
            await send(2,keys[0][0]);await send(3,keys[0][0]);turn.assert_awaited_once()
            _,keys=await send(4,'/task another');await send(5,'/new');await send(6,keys[0][0]);turn.assert_awaited_once()
            with self.assertRaises(ValueError):a.setup(db,34)
