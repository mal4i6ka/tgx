"""Private Bot API downloads and local Apple Silicon voice transcription."""
import asyncio
from contextlib import closing, suppress
from http.client import HTTPSConnection, HTTPException
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile

import tgx_net


MAX_BYTES = 12 * 1024 * 1024
ALBUM_MAX_ITEMS = 10
ALBUM_MAX_TOTAL = 60 * 1024 * 1024
_PATH = r'(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*'


class MediaError(RuntimeError):
    """Safe to send to the owner; never include URLs or subprocess output."""


def _check_size(size):
    if size is not None and size > MAX_BYTES:
        raise MediaError('Вложение больше 12 МБ. Пришлите файл поменьше.')


def _ext(name, default):
    ext = Path(name or '').suffix
    return ext.lower() if re.fullmatch(r'\.[a-zA-Z0-9]{1,12}', ext) else default


def _select(msg):
    """Return (kind, item, suffix) for the first attachment, or None for text only.

    Sender-provided names are never used for paths, only to pick a safe suffix.
    """
    if msg.get('voice'):
        return 'voice', msg['voice'], '.ogg'
    if msg.get('document'):
        item = msg['document']
        return 'document', item, _ext(item.get('file_name'), '.bin')
    if msg.get('video'):
        item = msg['video']
        return 'video', item, _ext(item.get('file_name'), '.mp4')
    if msg.get('audio'):
        item = msg['audio']
        return 'audio', item, _ext(item.get('file_name'), '.m4a')
    if msg.get('photo'):
        item = max(msg['photo'], key=lambda p: p['width'] * p['height'])
        return 'photo', item, '.jpg'
    return None


async def _getfile(api, file_id):
    try:
        info = await api.call('getFile', {'file_id': file_id})
    except (RuntimeError, OSError, HTTPException, ValueError):
        raise MediaError('Не удалось получить файл из Telegram. Пришлите вложение ещё раз.') from None
    if not re.fullmatch(_PATH, info.get('file_path') or ''):
        raise MediaError('Telegram не вернул допустимый путь к файлу. Пришлите вложение ещё раз.')
    return info


def _download(token, remote, target, expected):
    # Match BotAPI: verified TLS to a fixed host, no redirects or URL-bearing errors.
    with closing(HTTPSConnection('api.telegram.org', timeout=15, context=tgx_net.context())) as conn:
        conn.request('GET', '/file/bot' + token + '/' + remote)
        response = conn.getresponse()
        if response.status != 200:
            raise MediaError('Telegram не отдал файл. Пришлите вложение ещё раз.')
        length = response.getheader('Content-Length')
        if length is not None:
            length = int(length)
            _check_size(length)
        total = 0
        while chunk := response.read(min(65536, MAX_BYTES + 1 - total)):
            total += len(chunk)
            _check_size(total)
            target.write(chunk)
        if not total or any(n is not None and n != total for n in (expected, length)):
            raise MediaError('Получен пустой или неполный файл. Пришлите его ещё раз.')


async def _transcribe(audio, folder):
    # Bot message IDs cannot be used with the owner's MTProto session. Keep
    # the audio on this Mac; uvx and MLX cache the CLI and model on first use.
    cli = shutil.which('mlx_whisper')
    uvx = None if cli else shutil.which('uvx')
    if not (cli or uvx) or not shutil.which('ffmpeg'):
        raise MediaError('Для голосовых нужны ffmpeg и uvx или mlx_whisper в PATH на Mac. '
                         'Установите их (brew install ffmpeg uv) или пришлите текст.')
    command = [cli] if cli else [uvx, '--python', '3.12', '--from', 'mlx-whisper==0.4.3', 'mlx_whisper']
    audio.seek(0)
    with tempfile.TemporaryDirectory(dir=folder) as output:
        process = await asyncio.create_subprocess_exec(
            *command, '-', '--model', 'mlx-community/whisper-small-mlx', '--output-dir', output,
            '--output-name', 'transcript', '--output-format', 'txt', '--verbose', 'False',
            stdin=audio, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True, env={**os.environ, 'HF_HUB_DISABLE_TELEMETRY': '1',
                                         'HF_HUB_DISABLE_IMPLICIT_TOKEN': '1'})
        try:
            await asyncio.wait_for(process.wait(), 180)
        except asyncio.TimeoutError:
            raise MediaError('Расшифровка заняла больше трёх минут. Пришлите запись покороче или текст.') from None
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
        # The CLI can exit successfully without writing anything on inference errors.
        transcript = Path(output) / 'transcript.txt'
        if process.returncode or not transcript.is_file():
            raise MediaError('Не удалось распознать запись. Проверьте ffmpeg и доступность модели '
                             'mlx-community/whisper-small-mlx на Mac или пришлите текст.')
        text = transcript.read_text(encoding='utf-8').strip()
        if not text:
            raise MediaError('Не разобрал речь. Запишите голосовое ещё раз или пришлите текст.')
        return text


async def receive(api, token: str, msg: dict, folder: Path) -> tuple[str, list[Path]]:
    """Return prompt and private attachments; caller owns folder until the turn ends."""
    text = (msg.get('text') or msg.get('caption') or '').strip()
    selected = _select(msg)
    if selected is None:
        return text, []
    kind, item, suffix = selected

    _check_size(item.get('file_size'))
    info = await _getfile(api, item['file_id'])
    expected = info.get('file_size', item.get('file_size'))
    _check_size(expected)
    remote = info['file_path']

    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink():
            raise MediaError('Укажите для вложений отдельную папку, а не ссылку.')
        keep = False
        with tempfile.NamedTemporaryFile(dir=folder, prefix=kind + '-', suffix=suffix, delete=False) as target:
            path = Path(target.name)
            try:
                await asyncio.wait_for(asyncio.to_thread(_download, token, remote, target, expected), 45)
                if kind == 'voice':
                    transcript = await _transcribe(target, folder)
                    return (text + '\n\n' + transcript if text else transcript), []
                target.flush()
                keep = True
                return text, [path]
            finally:
                if not keep:
                    path.unlink(missing_ok=True)
    except (OSError, HTTPException, ValueError, asyncio.TimeoutError):
        raise MediaError('Не удалось сохранить вложение. Проверьте сеть и свободное место на Mac.') from None

async def receive_album(api, token: str, items: list[dict], folder: Path) -> tuple[str, list[Path]]:
    """Download every attachment of one album. All-or-clear: any failure removes
    all files already written and raises. The caption is returned as data only.
    """
    caption = ''
    selected = []
    for item in items:
        text = (item.get('caption') or item.get('text') or '').strip()
        if text and not caption:
            caption = text
        found = _select(item)
        # Voice is never part of a Telegram album; ignore anything non-media.
        if found and found[0] != 'voice':
            selected.append(found)
    if not selected:
        raise MediaError('В альбоме не оказалось вложений для чтения. Пришлите фото или файлы ещё раз.')
    if len(selected) > ALBUM_MAX_ITEMS:
        raise MediaError(f'В альбоме больше {ALBUM_MAX_ITEMS} вложений. Пришлите меньше за раз.')
    declared = sum(part[1].get('file_size') or 0 for part in selected)
    if declared > ALBUM_MAX_TOTAL:
        raise MediaError('Альбом больше 60 МБ суммарно. Пришлите его частями.')

    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink():
        raise MediaError('Укажите для вложений отдельную папку, а не ссылку.')
    paths: list[Path] = []
    total = 0
    try:
        for kind, item, suffix in selected:
            _check_size(item.get('file_size'))
            info = await _getfile(api, item['file_id'])
            expected = info.get('file_size', item.get('file_size'))
            _check_size(expected)
            with tempfile.NamedTemporaryFile(dir=folder, prefix=kind + '-', suffix=suffix, delete=False) as target:
                path = Path(target.name)
                paths.append(path)
                await asyncio.wait_for(asyncio.to_thread(_download, token, info['file_path'], target, expected), 45)
                target.flush()
            total += path.stat().st_size
            if total > ALBUM_MAX_TOTAL:
                raise MediaError('Альбом больше 60 МБ суммарно. Пришлите его частями.')
        return caption, paths
    except MediaError:
        for path in paths:
            path.unlink(missing_ok=True)
        raise
    except (OSError, HTTPException, ValueError, asyncio.TimeoutError):
        for path in paths:
            path.unlink(missing_ok=True)
        raise MediaError('Не удалось сохранить альбом. Проверьте сеть и свободное место на Mac.') from None
