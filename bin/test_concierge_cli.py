import argparse
import contextlib
import io
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from datetime import datetime, timezone

from telethon import types
import tgx_concierge as concierge
import tgx_watch


class Commands(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / 'data'
        self.client = AsyncMock()
        self.client.get_me.return_value = types.User(101)
        self.client.get_entity.return_value = types.User(202)
        self.client.get_messages.return_value = [NS(id=17)]
        self.connect = AsyncMock(return_value=self.client)
        self.parser = argparse.ArgumentParser()
        concierge.register(self.parser.add_subparsers(), None)

    async def command(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await concierge.command(self.parser.parse_args(['concierge',*argv]),self.data,self.connect,Path(__file__))
        return json.loads(out.getvalue())

    async def test_enrollment_preview_and_private_files(self):
        self.assertFalse((await self.command('init','--location','Только удалённо.'))['sending'])
        added=await self.command('add','@client','--kind','slides','--price','Цена по брифу.')
        self.assertEqual(added['floor'],17)
        self.client.get_messages.return_value=[NS(id=25)]
        self.assertEqual((await self.command('add','202','--format','PDF.'))['floor'],17)
        result=await self.command('preview','202','Работаете по Москве?')
        self.assertEqual(result,{'action':'send','reply':'Только удалённо.','sent':False})
        await self.command('remove','202')
        self.assertEqual(await self.command('profiles'),{})
        with sqlite3.connect(self.data/'job-concierge'/'jobs.sqlite') as db:
            self.assertEqual(db.execute('SELECT peer FROM closed').fetchall(),[(202,)])
        self.assertEqual((self.data/'job-concierge'/'profiles.json').stat().st_mode & 0o077,0)

    async def test_mismatched_session_cannot_enroll(self):
        await self.command('init');self.client.get_me.return_value=types.User(909)
        with self.assertRaises(SystemExit):await self.command('add','@wrong')
        self.assertFalse(await self.command('profiles'))

    async def test_new_dialogs_isolated_archived_and_deduplicated(self):
        now=datetime.now(timezone.utc);rows={0:[(types.User(1),10)],1:[]}
        async def dialogs(*,folder):
            for user,mid in rows[folder]:
                yield NS(entity=user,pinned=False,date=now,message=NS(id=mid,action=None,out=False,raw_text='private'))
        with contextlib.closing(sqlite3.connect(':memory:')) as db:
            tgx_watch.new_dialog_schema(db);client=NS(iter_dialogs=dialogs);out=io.StringIO()
            with contextlib.redirect_stdout(out):
                await tgx_watch.scan_new(client,db,7,False)
                rows[1]=[(types.User(2),12),(types.User(3,bot=True),13)]
                await tgx_watch.scan_new(client,db,7,False);await tgx_watch.scan_new(client,db,7,False)
                await tgx_watch.scan_new(client,db,8,False)
            self.assertEqual([json.loads(line) for line in out.getvalue().splitlines()], [{'event':'new_dialog','peer_id':2,'message_id':12}])
