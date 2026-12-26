"""Лента каналов: «Подписки» и «Для вас».

Две вкладки, и устроены они по-разному. «Подписки» (`feed.getFeed`) — посты ваших
каналов одной лентой, по времени и с отметкой, до какого места прочитано. «Для
вас» (`feed.getForYou`) — подборка сервера: прочитанного у неё нет, зато на неё
можно влиять — интересами, оценками и списком скрытых каналов.

Методы появились в слоях 235–237, Telethon до них не дошёл, поэтому вызовы берём
из `tgx_tl_compat`. Сервер отвечает на них и соединению старого слоя.

Чего здесь нет: отчёта о просмотрах и времени чтения (`messages.reportFeedEvents`)
— это телеметрия, и tgx её не шлёт; рекламы в ленте; перевода постов — для него
есть `tgx ai`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Optional

import tgx_net
import tgx_tl_compat

#: «Подписки» целиком; другие номера — ленты отдельных папок.
ADDED = 0
PAGE = 50


class FeedError(RuntimeError):
    """Не вышло."""


HINTS = {
    "ACCESS_DENIED": "лента каналов этому аккаунту пока недоступна",
    "PREMIUM_ACCOUNT_REQUIRED": "лента каналов доступна только с Telegram Premium",
    "HIDDEN_CHANNELS_LIMIT": "скрытых каналов уже предельное число — верните какой-нибудь",
    "CHANNEL_INVALID": "это не канал",
    "MSG_ID_INVALID": "такого поста нет",
}


def _kind(obj: Any) -> str:
    """Имя типа — одинаковое у ручного класса и у класса Telethon."""
    return type(obj).__name__.lstrip("_")


def _when(value: Any) -> Optional[str]:
    if isinstance(value, int):
        value = datetime.fromtimestamp(value, timezone.utc)
    return value.isoformat() if value else None


def _order(date: Any, peer: Any, msg_id: int) -> tuple[float, int, int]:
    """Порядок ленты: внутри одной секунды сервер считает новее меньший канал."""
    stamp = date.timestamp() if isinstance(date, datetime) else float(date or 0)
    return stamp, -int(getattr(peer, "channel_id", 0) or 0), msg_id


class Feed:
    def __init__(self, client: Any, describe: Callable[[Any], str] | None = None) -> None:
        self.client = client
        self.describe = describe or (lambda msg: getattr(msg, "message", "") or "")

    async def _call(self, request: Any) -> Any:
        try:
            return await self.client(request)
        except Exception as exc:
            raise tgx_net.explain(exc, HINTS, FeedError) from exc

    async def _ask(self, request: Any) -> None:
        if not await self._call(request):
            raise FeedError("сервер отказал без объяснений")

    @staticmethod
    def _chats(result: Any) -> dict[int, Any]:
        return {chat.id: chat for chat in getattr(result, "chats", None) or []}

    @staticmethod
    def _address(chat: Any, channel_id: int) -> str:
        names = [getattr(chat, "username", None)] + [
            u.username for u in getattr(chat, "usernames", None) or [] if u.active]
        name = next(filter(None, names), None)
        return f"@{name}" if name else f"-100{channel_id}"

    def _row(self, messages: list[Any], chats: dict[int, Any]) -> dict[str, Any]:
        """Пост строкой. Альбом приходит несколькими сообщениями, а пост один."""
        head = next((m for m in messages if getattr(m, "message", "")), messages[0])
        channel_id = getattr(head.peer_id, "channel_id", 0)
        chat = chats.get(channel_id)
        text = self.describe(head)
        if len(messages) > 1:
            text = f"[альбом: {len(messages)}] {text}".strip()
        return {"канал": getattr(chat, "title", None) or str(channel_id),
                "адрес": self._address(chat, channel_id), "id": head.id,
                "date": _when(head.date), "text": text,
                "views": getattr(head, "views", None)}

    async def added(self, *, limit: int = 30) -> list[dict[str, Any]]:
        """«Подписки»: посты своих каналов, новые сверху."""
        rows: list[dict[str, Any]] = []
        albums: dict[int, int] = {}
        grouped: list[list[Any]] = []
        chats: dict[int, Any] = {}
        read: Any = None
        offset: Any = None
        # Альбом может разорваться границей страницы, поэтому сначала собираем
        # посты, а в строки превращаем в конце. Лишний пост — признак, что
        # последний из нужных уже целый.
        while len(grouped) <= limit:
            page = await self._call(tgx_tl_compat.feed.GetFeedRequest(
                filter_id=ADDED, offset_position=offset, add_offset=0,
                limit=min(PAGE, max(limit - len(grouped) + 1, 10)), hash=0))
            messages = [m for m in getattr(page, "messages", None) or []
                        if getattr(m, "peer_id", None)]
            if not messages:
                break
            if offset is None:
                read = getattr(page, "read_max_position", None)
            chats.update(self._chats(page))
            for msg in messages:
                album = getattr(msg, "grouped_id", None)
                if album and album in albums:
                    grouped[albums[album]].append(msg)
                    continue
                if album:
                    albums[album] = len(grouped)
                grouped.append([msg])
            following = getattr(page, "min_position", None)
            if following is None or (offset is not None and bytes(following) == bytes(offset)):
                break
            offset = following

        mark = _order(read.date, read.peer, read.id) if read else None
        for messages in grouped[:limit]:
            row = self._row(messages, chats)
            newest = max(_order(m.date, m.peer_id, m.id) for m in messages)
            row["новое"] = mark is None or newest > mark
            rows.append(row)
        return rows

    async def for_you(self, *, limit: int = 20, query: str = "",
                      refresh: bool = False) -> dict[str, Any]:
        """«Для вас»: подборка сервера. `refresh` просит собрать её заново."""
        result = await self._call(tgx_tl_compat.feed.GetForYouRequest(
            limit=limit, query=query or None, refresh=refresh or None))
        chats = self._chats(result)
        rows, ask = [], False
        for item in result.items:
            kind = _kind(item)
            if kind == "FeedItemInterestCategories":   # карточка «выберите интересы»
                ask = True
                continue
            messages = [item.message] if kind == "FeedItemMessage" else list(item.messages)
            messages = [m for m in messages if getattr(m, "peer_id", None)]
            if messages:
                rows.append(self._row(messages, chats))
        return {"посты": rows, "спрашивает интересы": ask}

    async def mark_read(self, channel: Any, message_id: int) -> dict[str, Any]:
        """Прочитать «Подписки» до этого поста включительно.

        Отметка у ленты одна на все каналы: прочитанным станет всё, что старше.
        """
        from telethon.tl import types
        from telethon.utils import get_peer

        msg = await self.client.get_messages(channel, ids=message_id)
        if msg is None or not getattr(msg, "date", None):
            raise FeedError("такого поста нет")
        peer = get_peer(channel)
        if not isinstance(peer, types.PeerChannel):
            raise FeedError("это не канал")
        await self._call(tgx_tl_compat.feed.ReadFeedRequest(
            filter_id=ADDED, max_position=tgx_tl_compat.feed.FeedPosition(
                date=msg.date, peer=peer, id=message_id)))
        return {"лента": "прочитана до этого поста", "до": _when(msg.date)}

    async def rate(self, channel: Any, message_id: int, *, like: bool) -> dict[str, Any]:
        """Больше или меньше такого в «Для вас»."""
        request = (tgx_tl_compat.feed.LikePostRequest if like
                   else tgx_tl_compat.feed.DislikePostRequest)
        await self._ask(request(peer=channel, msg_id=message_id))
        return {"пост": message_id, "в ленте будет": "больше такого" if like else "меньше такого"}

    async def interests(self) -> list[dict[str, Any]]:
        result = await self._call(tgx_tl_compat.feed.GetInterestCategoriesRequest(hash=0))
        chosen = set(getattr(result, "selected", None) or [])
        return [{"id": c.id, "интерес": f"{c.emoji or ''} {c.title}".strip(),
                 "выбран": c.id in chosen} for c in getattr(result, "categories", None) or []]

    async def set_interests(self, ids: list[int]) -> list[dict[str, Any]]:
        """Заменить выбор целиком: так его хранит сервер."""
        known = {row["id"] for row in await self.interests()}
        strange = [i for i in ids if i not in known]
        if strange:
            raise FeedError(f"таких интересов нет: {', '.join(map(str, strange))} — "
                            "номера показывает `tgx feed interests`")
        await self._ask(tgx_tl_compat.feed.SetInterestCategoriesRequest(category_ids=ids))
        return await self.interests()

    async def hidden(self, *, limit: int = 100, query: str = "") -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        offset = ""
        while len(rows) < limit:
            page = await self._call(tgx_tl_compat.feed.GetHiddenChannelsRequest(
                query=query or None, offset=offset, limit=min(PAGE, limit - len(rows))))
            chats = self._chats(page)
            for item in page.items:
                channel_id = getattr(item.peer, "channel_id", 0)
                chat = chats.get(channel_id)
                rows.append({"канал": getattr(chat, "title", None) or str(channel_id),
                             "адрес": self._address(chat, channel_id),
                             "скрыт": _when(item.hidden_at)})
            if not page.items or not page.next_offset or page.next_offset == offset:
                break
            offset = page.next_offset
        return rows[:limit]

    async def hide(self, channel: Any, *, hidden: bool = True) -> dict[str, Any]:
        """Не предлагать канал в «Для вас». Подписка при этом не меняется."""
        await self._ask(tgx_tl_compat.feed.SetChannelHiddenRequest(
            channel=channel, hidden=hidden))
        return {"канал": getattr(channel, "title", None) or str(channel),
                "в «Для вас»": "скрыт" if hidden else "снова показывается"}

    @staticmethod
    def _settings(settings: Any) -> dict[str, Any]:
        return {"архив в «Подписках»": "нет" if settings.exclude_archive else "да",
                "папки в «Подписках»": list(settings.filter_ids or []) or "все каналы",
                "перевод «Для вас»": settings.for_you_translate_to_lang or "выключен",
                "не переводить с": list(settings.for_you_do_not_translate_langs or []) or "—"}

    async def settings(self) -> dict[str, Any]:
        return self._settings(await self._call(tgx_tl_compat.feed.GetSettingsRequest()))

    async def configure(self, *, archive: Optional[bool] = None,
                        folders: Optional[list[int]] = None,
                        translate_to: Optional[str] = None) -> dict[str, Any]:
        """Поменять источники «Подписок» и перевод «Для вас».

        Источники сервер принимает не отдельным методом, а внутри запроса самой
        ленты; `folders=[]` возвращает все каналы, `translate_to=""` снимает перевод.
        """
        if archive is None and folders is None and translate_to is None:
            raise FeedError("не сказано, что поменять")
        if archive is not None or folders is not None:
            # Признак архива уходит всегда, поэтому не названный берём текущим.
            exclude = (not archive if archive is not None else
                       (await self._call(tgx_tl_compat.feed.GetSettingsRequest())).exclude_archive)
            await self._call(tgx_tl_compat.feed.GetFeedRequest(
                filter_id=ADDED, add_offset=0, limit=1, hash=0,
                settings=tgx_tl_compat.feed.FeedSourcesSettings(
                    exclude_archive=exclude or None, filter_ids=folders)))
        if translate_to is not None:
            await self._call(tgx_tl_compat.feed.SetForYouSettingsRequest(
                translate_to_lang=translate_to or None))
        return await self.settings()
