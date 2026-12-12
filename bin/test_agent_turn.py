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

    async def test_incomplete_or_failed_turn_never_sends_partial_answer(self):
        for terminal, reason, status in [(False, 'stop', 0), (True, 'error', 0), (True, 'stop', 1)]:
            with self.subTest(terminal=terminal, reason=reason, status=status):
                with self.assertRaisesRegex(RuntimeError, '^omp did not return a final answer$'):
                    await self.run_events([{'type': 'agent_end', 'isTerminal': terminal, 'messages': [
                        {'role': 'assistant', 'stopReason': reason,
                         'content': [{'type': 'text', 'text': 'private partial'}]}]}], status)
