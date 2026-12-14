"""Private socket discovery; never resume another process's session file."""
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

from tgx_agent_messages import button


KEY = re.compile('[a-f0-9]{16}')
EXTENSION = Path(__file__).with_name('tgx_live.ts')


def atomic(path, value):
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as f:
        try:
            f.write(value)
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def install(root):
    directory = Path(os.environ.get('PI_CODING_AGENT_DIR', Path.home()/'.omp'/'agent'))/'extensions'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    script = directory/'tgx-live.ts'
    if script.exists() and not script.read_text().startswith('// tgx managed Telegram relay'):
        raise SystemExit('Уже есть другое расширение tgx-live.ts')
    atomic(directory/'.tgx-live.json', json.dumps({'root':str(root.resolve())}))
    atomic(script, EXTENSION.read_text())
    print('Расширение установлено:', script)


def current(root):
    try:
        key = (root/'shared.id').read_text().strip()
    except FileNotFoundError:
        return None
    return None if key == 'private' else key


async def relay(root, key, text=None, progress=None, *, ask=None):
    if not KEY.fullmatch(key): raise ConnectionError('invalid session')
    reader, writer = await asyncio.open_unix_connection(root/(key+'.sock'),limit=4*1024*1024)
    try:
        payload=dict(session=key,text=text,ping=text is None,tag=secrets.token_hex(8))
        if ask is not None: payload['ask']=ask
        writer.write(json.dumps(payload,ensure_ascii=False).encode()+b'\n')
        await writer.drain()
        if text is None:
            return json.loads(await reader.read())
        while line := await asyncio.wait_for(reader.readline(),600):
            event=json.loads(line)
            if 'answer' in event: return event['answer']
            if progress and 'delta' in event: progress(event['delta'])
            if progress and 'todos' in event: progress(event['todos'])
            if progress and event.get('report'): progress({'report':event['report']})
        raise ConnectionError('terminal disconnected')
    finally:
        writer.close()


async def describe(root,key):
    try:
        info=await asyncio.wait_for(relay(root,key),2)
        project=' '.join(info['project'].split())[:32]
        title=' '.join(info.get('title','').split())[:32]
        label=f"{project} · {info['session'][-6:]}"
        if title: label+=' · '+title
        return label,info['busy']
    except (OSError,ValueError,KeyError,TypeError,asyncio.TimeoutError):
        return None


async def sessions(root,page=0):
    keys=sorted(p.stem for p in root.glob('*.sock') if KEY.fullmatch(p.stem) and p.is_socket())
    labels=await asyncio.gather(*(describe(root,k) for k in keys))
    active=[(key,label) for key,label in zip(keys,labels) if label]
    chosen=current(root)
    rows=[]
    page=min(page,max(0,(len(active)-1)//8))
    for key,(name,busy) in active[page*8:page*8+8]:
        marker=('✓ ' if chosen==key else '')+('⏳ ' if busy else '')
        rows.append([button(marker+name,'pick:'+key,'primary' if key==chosen else None)])
    nav=[]
    if page:nav.append(button('← Назад',f'page:{page-1}'))
    if (page+1)*8<len(active):nav.append(button('Далее →',f'page:{page+1}'))
    if nav:rows.append(nav)
    rows.extend([[button('Обновить','sessions'),button('Отдельный чат','private')]])
    text=('Выберите терминал. Сообщения получат доступ к его инструментам. ✓ — выбран, ⏳ — занят.'
          if active else 'Нет открытых терминалов. Запустите omp на Mac и обновите список.')
    return '## 🖥 Сессии omp\n\n'+text,rows
