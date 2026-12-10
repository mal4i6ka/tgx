"""Serialize CLI connections sharing one Telegram authorization, not just SQLite writes."""
import asyncio
import fcntl
import os
import time

from telethon import TelegramClient


class SessionClient(TelegramClient):
    def __init__(self, *args, lock_path, lock_timeout=30, connect_timeout=12, **kwargs):
        super().__init__(*args, **kwargs)
        self._tgx_lock_path = lock_path
        self._tgx_lock_timeout = lock_timeout
        self._tgx_connect_timeout = connect_timeout
        self._tgx_lock = None

    async def connect(self):
        if self._tgx_lock is not None:
            return await asyncio.wait_for(super().connect(), self._tgx_connect_timeout)
        fd = os.open(self._tgx_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + self._tgx_lock_timeout
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise SystemExit('Telegram-сессия занята другой командой tgx. Дождитесь её завершения; для постоянного клиента используйте отдельную авторизованную сессию.')
                    await asyncio.sleep(0.1)
            self._tgx_lock = fd
            try:
                return await asyncio.wait_for(super().connect(), self._tgx_connect_timeout)
            except asyncio.TimeoutError as exc:
                raise SystemExit(
                    f"Telegram не завершил MTProto-подключение за {self._tgx_connect_timeout} с. "
                    "Команда не запускалась; проверьте сеть или доступность Telegram."
                ) from exc
        except BaseException:
            # A failed/cancelled connect must stop transport tasks before another process enters.
            try:
                await super().disconnect()
            finally:
                self._tgx_lock = None
                os.close(fd)
            raise

    async def disconnect(self):
        try:
            await super().disconnect()
        finally:
            if self._tgx_lock is not None:
                os.close(self._tgx_lock)
                self._tgx_lock = None
