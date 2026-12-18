"""Private, non-interactive omp turns for the Telegram bridge."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import signal


# Use omp's own credential store, not the listener's Telegram credentials,
# inherited approval overrides, or the environment of a parent omp session.
_ENV = ('HOME', 'PATH', 'USER', 'LOGNAME', 'LANG', 'LC_ALL', 'TMPDIR',
        'OMP_PROFILE', 'PI_CODING_AGENT_DIR', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME')


def _answer(event: dict) -> str:
    messages = event.get('messages')
    if not event.get('isTerminal') or not messages:
        return ''
    start = next((i+1 for i in reversed(range(len(messages))) if messages[i].get('role')=='user'),0)
    replies = [m for m in messages[start:] if m.get('role')=='assistant']
    if not replies or replies[-1].get('stopReason') != 'stop':
        return ''
    parts = []
    for message in replies:
        if message.get('stopReason')=='stop':
            text = _public_text(message,'final_answer')
            if text and (not parts or parts[-1]!=text):
                parts.append(text)
    return '\n\n'.join(parts)


def _public_text(last, expected):
    parts = []
    for block in last['content']:
        if block.get('type') != 'text':
            continue
        # Codex labels commentary and final text inside the text signature.
        phase = block.get('phase')
        signature = block.get('textSignature') or ''
        if signature.startswith('{'):
            try:
                phase = json.loads(signature).get('phase', phase)
            except json.JSONDecodeError:
                continue
        if phase in (None, expected):
            parts.append(block['text'])
    return ''.join(parts).strip()


async def _result(proc: asyncio.subprocess.Process, progress=None) -> str:
    answer = ''
    async for line in proc.stdout:
        if b'"agent_end"' not in line and not (progress and (b'"text_delta"' in line or b'"message_start"' in line or b'"message_end"' in line)):
            continue
        event = json.loads(line)
        if event.get('type') == 'agent_end':
            answer = _answer(event)
        elif progress and event.get('type') == 'message_end':
            msg = event.get('message') or {}
            if msg.get('role')=='assistant' and msg.get('stopReason')=='toolUse':
                report = _public_text(msg, 'commentary')
                if report:
                    progress({'report':report})
            elif msg.get('role')=='toolResult' and msg.get('toolName')=='todo' and not msg.get('isError'):
                phases = (msg.get('details') or {}).get('phases')
                if isinstance(phases,list):
                    progress(phases)
        elif progress and event.get('type') == 'message_update':
            delta = event.get('assistantMessageEvent') or {}
            if delta.get('type') == 'text_delta':
                progress(delta['delta'])
        elif progress and event.get('type') == 'message_start' and event.get('message', {}).get('role') == 'assistant':
            progress('')
    if await proc.wait() or not answer:
        raise RuntimeError('omp did not return a final answer')
    return answer


async def turn(omp: str, cwd: Path, session_dir: Path, session_id: str,
               prompt: str, files: list[Path], *, work: bool = False, progress=None) -> str:
    """Run one turn. Only the caller's confirmed task path may set work=True."""
    session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    seconds = 600 if work else 120
    options = (['--approval-mode', 'write'] if work else
               ['--no-tools', '--no-skills', '--no-rules', '--no-context-files'])
    proc = await asyncio.create_subprocess_exec(
        omp, '-p', '--mode', 'json', '--no-title', '--offline', '--max-time', str(seconds),
        '--session-dir', str(session_dir.resolve()), '--session-id', session_id,
        *options, *(f'@{path.resolve()}' for path in files),
        cwd=cwd, env={key: os.environ[key] for key in _ENV if key in os.environ},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True, umask=0o077,
        limit=32 * 1024 * 1024,  # A terminal JSON line can include a base64 attachment.
    )
    try:
        # Never put message text in argv; prefix it so even a leading /command
        # stays plain input to the model, not an omp command or prompt template.
        proc.stdin.write(b'Telegram message:\n' + prompt.encode())
        proc.stdin.close()
        return await asyncio.wait_for(_result(proc, progress), seconds + 5)
    finally:
        if proc.returncode is None or not proc.stdout.at_eof():
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            # Drain remaining pipe data so asyncio can reap even a verbose child.
            await asyncio.wait_for(proc.communicate(), 5)
