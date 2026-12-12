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


class MediaError(RuntimeError):
    """Safe to send to the owner; never include URLs or subprocess output."""


def _check_size(size):
    if size is not None and size > MAX_BYTES:
        raise MediaError('Вложение больше 12 МБ. Пришлите файл поменьше.')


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
    if msg.get('voice'):
        kind, item, suffix = 'voice', msg['voice'], '.ogg'
    elif msg.get('document'):
        kind, item = 'document', msg['document']
        # Never use sender-provided names, even for temporary files.
        ext = Path(item.get('file_name') or '').suffix
        suffix = ext.lower() if re.fullmatch(r'\.[a-zA-Z0-9]{1,12}', ext) else '.bin'
    elif msg.get('photo'):
        item = max(msg['photo'], key=lambda p: p['width'] * p['height'])
        kind, suffix = 'photo', '.jpg'
    else:
        return text, []

    _check_size(item.get('file_size'))
    try:
        info = await api.call('getFile', {'file_id': item['file_id']})
    except (RuntimeError, OSError, HTTPException, ValueError):
        raise MediaError('Не удалось получить файл из Telegram. Пришлите вложение ещё раз.') from None
    expected = info.get('file_size', item.get('file_size'))
    _check_size(expected)
    remote = info.get('file_path') or ''
    if not re.fullmatch(r'(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*', remote):
        raise MediaError('Telegram не вернул допустимый путь к файлу. Пришлите вложение ещё раз.')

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
