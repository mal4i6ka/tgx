"""Вызовы слоёв 234–235, до которых Telethon ещё не дошёл.

УБРАТЬ, КОГДА TELETHON ДОЙДЁТ ДО СЛОЯ 235: тогда модуль отдаёт классы самого
Telethon, а этот файл можно удалить, заменив импорты на `functions.*`/`types.*`.
Каждый класс помнит свой слой: Telethon на 234 возьмёт свои классы слоя 234,
а `reportNotSpam` (235) останется ручным.

Зачем вообще обходить. Слой 234 вышел 22.11.2026, Telethon на PyPI остановился
на 233. Официальные клиенты уже умеют то, что ниже, — и tgx без этого модуля
отличался бы от них не видом, а возможностями:

* `messages.inviteUsersToBot` — позвать людей в бота;
* `aicompose.setChatStyle` — стиль ИИ-правки, закреплённый за чатом;
* `messages.getForumTopics` с фильтрами `closed` и `icon_emoji_id` — сервер
  сам отбирает закрытые/открытые темы и темы с иконкой, а не мы постранично;
* `messages.reportNotSpam` (слой 235, 03.12.2026) — «Это не спам»: снять с
  чата отметку спама, которую поставил сам Telegram. Официальные клиенты
  показывают кнопку над таким чатом; tgx умел только пожаловаться.

Как это устроено. Классы написаны так же, как их генерирует Telethon
(`CONSTRUCTOR_ID`, `SUBCLASS_OF_ID`, `_bytes`, `from_reader`), и
регистрируются в `telethon.tl.alltlobjects.tlobjects`, только если такого
номера там ещё нет — классы самого Telethon не подменяются никогда. Номера
конструкторов сверяются в самопроверке с текстом схемы (CRC32 по правилу
генератора), так что опечатка в номере не пройдёт тихо.

Чего здесь сознательно нет. Соединение остаётся на слое Telethon
(`invokeWithLayer`), и сервер отвечает объектами того слоя: новые служебные
сообщения (`messageActionBotInvite`) и новые поля в ответах до нас не дойдут,
пока не поднять слой всего соединения, — а это решение не этого модуля.
Деньги, подарки и кошелёк (`payments.*Onchain*`, `withdrawStarsRevenueToWallet`)
не обходятся: их решает человек.
"""

from __future__ import annotations

import struct
from typing import Any, Optional

from telethon.tl import functions, types
from telethon.tl.alltlobjects import LAYER as TELETHON_LAYER, tlobjects
from telethon.tl.tlobject import TLObject, TLRequest

TARGET_LAYER = 234
#: True — классы слоя 234 написаны вручную; False — это классы самого Telethon.
HANDWRITTEN = TELETHON_LAYER < TARGET_LAYER
#: То же для слоя 235.
NOT_SPAM_LAYER = 235
HANDWRITTEN_235 = TELETHON_LAYER < NOT_SPAM_LAYER

_VECTOR = b"\x15\xc4\xb5\x1c"
_TRUE = b"\xb5ur\x99"
_FALSE = b"7\x97y\xbc"


def _bool(value: bool) -> bytes:
    return _TRUE if value else _FALSE


class _InviteUsersToBotRequest(TLRequest):
    """messages.inviteUsersToBot#1db7effb bot:InputUser users:Vector<InputUser> = Bool"""

    CONSTRUCTOR_ID = 0x1DB7EFFB
    SUBCLASS_OF_ID = 0xF5B399AC

    def __init__(self, bot: Any, users: list[Any]):
        self.bot = bot
        self.users = users

    async def resolve(self, client, utils):
        self.bot = utils.get_input_user(await client.get_input_entity(self.bot))
        self.users = [utils.get_input_user(await client.get_input_entity(u))
                      for u in self.users]

    def to_dict(self):
        return {"_": "InviteUsersToBotRequest",
                "bot": self.bot.to_dict() if isinstance(self.bot, TLObject) else self.bot,
                "users": [u.to_dict() if isinstance(u, TLObject) else u for u in self.users]}

    def _bytes(self):
        return b"".join((
            struct.pack("<I", self.CONSTRUCTOR_ID),
            self.bot._bytes(),
            _VECTOR, struct.pack("<i", len(self.users)),
            b"".join(u._bytes() for u in self.users),
        ))

    @classmethod
    def from_reader(cls, reader):
        bot = reader.tgread_object()
        reader.read_int()
        users = [reader.tgread_object() for _ in range(reader.read_int())]
        return cls(bot=bot, users=users)


class _InputAiComposeStyle(TLObject):
    """inputAiComposeStyle#a82101f0 flags:# emojify:flags.2?true proofread:flags.3?true
    tone:flags.0?InputAiComposeTone to_lang:flags.1?string = InputAiComposeStyle"""

    CONSTRUCTOR_ID = 0xA82101F0
    SUBCLASS_OF_ID = 0x47997611

    def __init__(self, emojify: Optional[bool] = None, proofread: Optional[bool] = None,
                 tone: Any = None, to_lang: Optional[str] = None):
        self.emojify = emojify
        self.proofread = proofread
        self.tone = tone
        self.to_lang = to_lang

    def to_dict(self):
        return {"_": "InputAiComposeStyle", "emojify": self.emojify,
                "proofread": self.proofread,
                "tone": self.tone.to_dict() if isinstance(self.tone, TLObject) else self.tone,
                "to_lang": self.to_lang}

    def _bytes(self):
        flags = ((1 if self.tone else 0) | (2 if self.to_lang else 0)
                 | (4 if self.emojify else 0) | (8 if self.proofread else 0))
        return b"".join((
            struct.pack("<I", self.CONSTRUCTOR_ID),
            struct.pack("<I", flags),
            self.tone._bytes() if self.tone else b"",
            self.serialize_bytes(self.to_lang) if self.to_lang else b"",
        ))

    @classmethod
    def from_reader(cls, reader):
        flags = reader.read_int()
        tone = reader.tgread_object() if flags & 1 else None
        to_lang = reader.tgread_string() if flags & 2 else None
        return cls(emojify=bool(flags & 4), proofread=bool(flags & 8),
                   tone=tone, to_lang=to_lang)


class _SetChatStyleRequest(TLRequest):
    """aicompose.setChatStyle#5d9939c0 flags:# peer:InputPeer
    style:flags.0?InputAiComposeStyle = Bool"""

    CONSTRUCTOR_ID = 0x5D9939C0
    SUBCLASS_OF_ID = 0xF5B399AC

    def __init__(self, peer: Any, style: Any = None):
        self.peer = peer
        self.style = style

    async def resolve(self, client, utils):
        self.peer = utils.get_input_peer(await client.get_input_entity(self.peer))

    def to_dict(self):
        return {"_": "SetChatStyleRequest",
                "peer": self.peer.to_dict() if isinstance(self.peer, TLObject) else self.peer,
                "style": self.style.to_dict() if isinstance(self.style, TLObject) else self.style}

    def _bytes(self):
        return b"".join((
            struct.pack("<I", self.CONSTRUCTOR_ID),
            struct.pack("<I", 1 if self.style else 0),
            self.peer._bytes(),
            self.style._bytes() if self.style else b"",
        ))

    @classmethod
    def from_reader(cls, reader):
        flags = reader.read_int()
        peer = reader.tgread_object()
        style = reader.tgread_object() if flags & 1 else None
        return cls(peer=peer, style=style)


class _GetForumTopicsRequest(TLRequest):
    """messages.getForumTopics#c68c219a flags:# peer:InputPeer q:flags.0?string
    icon_emoji_id:flags.1?long closed:flags.2?Bool offset_date:int offset_id:int
    offset_topic:int limit:int = messages.ForumTopics"""

    CONSTRUCTOR_ID = 0xC68C219A
    SUBCLASS_OF_ID = 0x8E1D3E1E

    def __init__(self, peer: Any, offset_date: Any, offset_id: int, offset_topic: int,
                 limit: int, q: Optional[str] = None, icon_emoji_id: Optional[int] = None,
                 closed: Optional[bool] = None):
        self.peer = peer
        self.offset_date = offset_date
        self.offset_id = offset_id
        self.offset_topic = offset_topic
        self.limit = limit
        self.q = q
        self.icon_emoji_id = icon_emoji_id
        self.closed = closed

    async def resolve(self, client, utils):
        self.peer = utils.get_input_peer(await client.get_input_entity(self.peer))

    def to_dict(self):
        return {"_": "GetForumTopicsRequest",
                "peer": self.peer.to_dict() if isinstance(self.peer, TLObject) else self.peer,
                "offset_date": self.offset_date, "offset_id": self.offset_id,
                "offset_topic": self.offset_topic, "limit": self.limit, "q": self.q,
                "icon_emoji_id": self.icon_emoji_id, "closed": self.closed}

    def _bytes(self):
        flags = ((1 if self.q else 0) | (2 if self.icon_emoji_id is not None else 0)
                 | (4 if self.closed is not None else 0))
        return b"".join((
            struct.pack("<I", self.CONSTRUCTOR_ID),
            struct.pack("<I", flags),
            self.peer._bytes(),
            self.serialize_bytes(self.q) if self.q else b"",
            struct.pack("<q", self.icon_emoji_id) if self.icon_emoji_id is not None else b"",
            _bool(self.closed) if self.closed is not None else b"",
            self.serialize_datetime(self.offset_date),
            struct.pack("<i", self.offset_id),
            struct.pack("<i", self.offset_topic),
            struct.pack("<i", self.limit),
        ))

    @classmethod
    def from_reader(cls, reader):
        flags = reader.read_int()
        peer = reader.tgread_object()
        q = reader.tgread_string() if flags & 1 else None
        icon = reader.read_long() if flags & 2 else None
        closed = reader.tgread_bool() if flags & 4 else None
        return cls(peer=peer, q=q, icon_emoji_id=icon, closed=closed,
                   offset_date=reader.tgread_date(), offset_id=reader.read_int(),
                   offset_topic=reader.read_int(), limit=reader.read_int())


class _ReportNotSpamRequest(TLRequest):
    """messages.reportNotSpam#cbc097bb peer:InputPeer = Bool"""

    CONSTRUCTOR_ID = 0xCBC097BB
    SUBCLASS_OF_ID = 0xF5B399AC

    def __init__(self, peer: Any):
        self.peer = peer

    async def resolve(self, client, utils):
        self.peer = utils.get_input_peer(await client.get_input_entity(self.peer))

    def to_dict(self):
        return {"_": "ReportNotSpamRequest",
                "peer": self.peer.to_dict() if isinstance(self.peer, TLObject) else self.peer}

    def _bytes(self):
        return b"".join((struct.pack("<I", self.CONSTRUCTOR_ID), self.peer._bytes()))

    @classmethod
    def from_reader(cls, reader):
        return cls(peer=reader.tgread_object())


if HANDWRITTEN_235:
    ReportNotSpamRequest: Any = _ReportNotSpamRequest
    tlobjects.setdefault(_ReportNotSpamRequest.CONSTRUCTOR_ID, _ReportNotSpamRequest)
else:  # Telethon дошёл до слоя 235
    ReportNotSpamRequest = functions.messages.ReportNotSpamRequest

if HANDWRITTEN:
    InviteUsersToBotRequest: Any = _InviteUsersToBotRequest
    SetChatStyleRequest: Any = _SetChatStyleRequest
    InputAiComposeStyle: Any = _InputAiComposeStyle
    GetForumTopicsRequest: Any = _GetForumTopicsRequest
    for _cls in (_InviteUsersToBotRequest, _SetChatStyleRequest,
                 _InputAiComposeStyle, _GetForumTopicsRequest):
        tlobjects.setdefault(_cls.CONSTRUCTOR_ID, _cls)
else:  # Telethon дошёл до слоя 234 — берём его классы, свои не трогаем
    InviteUsersToBotRequest = functions.messages.InviteUsersToBotRequest
    SetChatStyleRequest = functions.aicompose.SetChatStyleRequest
    InputAiComposeStyle = types.InputAiComposeStyle
    GetForumTopicsRequest = functions.messages.GetForumTopicsRequest

#: Текст схемы для сверки номеров в самопроверке.
SCHEMA = {
    _InviteUsersToBotRequest: "messages.inviteUsersToBot bot:InputUser "
                              "users:Vector<InputUser> = Bool",
    _SetChatStyleRequest: "aicompose.setChatStyle flags:# peer:InputPeer "
                          "style:flags.0?InputAiComposeStyle = Bool",
    _InputAiComposeStyle: "inputAiComposeStyle flags:# emojify:flags.2?true "
                          "proofread:flags.3?true tone:flags.0?InputAiComposeTone "
                          "to_lang:flags.1?string = InputAiComposeStyle",
    _GetForumTopicsRequest: "messages.getForumTopics flags:# peer:InputPeer q:flags.0?string "
                            "icon_emoji_id:flags.1?long closed:flags.2?Bool offset_date:int "
                            "offset_id:int offset_topic:int limit:int = messages.ForumTopics",
    _ReportNotSpamRequest: "messages.reportNotSpam peer:InputPeer = Bool",
}
