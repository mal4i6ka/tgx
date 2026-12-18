import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from tgx_agent_turn import turn


class AgentTurn(unittest.IsolatedAsyncioTestCase):
    async def run_events(self, events, status=0, progress=None):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            program = root / 'event source'
            lines = '\n'.join(json.dumps(event) for event in events)
            program.write_text(f'''#!{sys.executable}
import os, sys
if 'BOT_TOKEN' in os.environ or any('private-prompt' in arg for arg in sys.argv):
    sys.exit(2)
if not sys.stdin.read().endswith('/private-prompt --auto-approve'):
    sys.exit(3)
print('private diagnostic', file=sys.stderr)
print({lines!r})
sys.exit({status})
''')
            program.chmod(0o700)
            with patch.dict(os.environ, BOT_TOKEN='listener-only'):
                return await turn(str(program), root, root / 'sessions', str(uuid.uuid4()),
                                  '/private-prompt --auto-approve', [], progress=progress)

    async def test_only_final_text_reaches_chat(self):
        final = {'role': 'assistant', 'stopReason': 'stop', 'content': [
            {'type': 'thinking', 'thinking': 'private reasoning'},
            {'type': 'text', 'text': 'progress', 'textSignature': '{"phase":"commentary"}'},
            {'type': 'text', 'text': 'Готово', 'textSignature': '{"phase":"final_answer"}'},
        ]}
        previews = []
        self.assertEqual(await self.run_events([
            {'type':'message_update','assistantMessageEvent':{'type':'thinking_delta','delta':'private'}},
            {'type':'message_update','assistantMessageEvent':{'type':'text_delta','delta':'Гото'}},
            {'type': 'tool_execution_end', 'result': 'private log'},
            {'type': 'agent_end', 'isTerminal': True, 'messages': [
                {'role': 'toolResult', 'content': [{'type': 'text', 'text': 'private log'}]}, final]},
        ],progress=previews.append), 'Готово')
        self.assertEqual(previews,['Гото'])

    async def test_checklist_and_supplement_do_not_replace_report(self):
        def answer(text):
            return dict(role='assistant',stopReason='stop',content=[dict(type='text',text=text)])
        phases=[dict(tasks=[dict(content='Review',status='completed')])]
        result=dict(role='toolResult',toolName='todo',details=dict(phases=phases),content=[])
        events=[dict(type='message_end',message=result),
                dict(type='agent_end',isTerminal=True,messages=[
                    answer('another turn'),dict(role='user'),result,answer('Report'),
                    dict(role='developer'),answer('Correction'),dict(role='developer')])]
        previews=[]
        self.assertEqual(await self.run_events(events,progress=previews.append),'Report\n\nCorrection')
        self.assertEqual(previews,[phases])

    async def test_repeated_advisor_final_does_not_duplicate_report(self):
        report=dict(role='assistant',stopReason='stop',content=[dict(type='text',text='Answer received')])
        events=[dict(type='agent_end',isTerminal=True,messages=[
            dict(role='user'),report,dict(role='developer'),report])]
        self.assertEqual(await self.run_events(events),'Answer received')

    async def test_only_completed_public_step_is_saved(self):
        step=dict(role='assistant',stopReason='toolUse',content=[
            dict(type='thinking',thinking='private'),
            dict(type='text',text='Step',textSignature='{"phase":"commentary"}'),
            dict(type='toolCall',arguments={'private':'private'})])
        final=dict(role='assistant',stopReason='stop',content=[dict(type='text',text='Final')])
        previews=[]
        events=[dict(type='message_end',message=m) for m in
                [step,dict(step,stopReason='error'),dict(role='toolResult',content=[]),final]]
        events.append(dict(type='agent_end',isTerminal=True,messages=[step,final]))
        self.assertEqual(await self.run_events(events,progress=previews.append),'Final')
        self.assertEqual(previews,[{'report':'Step'}])

    async def test_incomplete_or_failed_turn_never_sends_partial_answer(self):
        for terminal, reason, status in [(False, 'stop', 0), (True, 'error', 0), (True, 'stop', 1)]:
            with self.subTest(terminal=terminal, reason=reason, status=status):
                with self.assertRaisesRegex(RuntimeError, '^omp did not return a final answer$'):
                    await self.run_events([{'type': 'agent_end', 'isTerminal': terminal, 'messages': [
                        {'role': 'assistant', 'stopReason': reason,
                         'content': [{'type': 'text', 'text': 'private partial'}]}]}], status)
