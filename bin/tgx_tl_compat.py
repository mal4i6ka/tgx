"""Вызовы слоёв 234–239, до которых Telethon ещё не дошёл.

УБРАТЬ, КОГДА TELETHON ДОЙДЁТ ДО СЛОЯ 239: тогда модуль отдаёт классы самого
Telethon, а этот файл можно удалить, заменив импорты на `functions.*`/`types.*`.
Каждый класс помнит свой слой: Telethon на 234 возьмёт свои классы слоя 234,
а `reportNotSpam` (235), лента `feed.*` (237) и `agent.*` (239) останутся
ручными.

Зачем вообще обходить. Слой 234 вышел 22.11.2026, Telethon на PyPI остановился
на 233. Официальные клиенты уже умеют то, что ниже, — и tgx без этого модуля
отличался бы от них не видом, а возможностями:

* `messages.inviteUsersToBot` — позвать людей в бота;
* `aicompose.setChatStyle` — стиль ИИ-правки, закреплённый за чатом;
* `messages.getForumTopics` с фильтрами `closed` и `icon_emoji_id` — сервер
  сам отбирает закрытые/открытые темы и темы с иконкой, а не мы постранично;
* `messages.reportNotSpam` (слой 235, 03.12.2026) — «Это не спам»: снять с
  чата отметку спама, которую поставил сам Telegram. Официальные клиенты
  показывают кнопку над таким чатом; tgx умел только пожаловаться;
* `feed.*` (слой 237, 07.12.2026) — лента каналов «Подписки» и «Для вас»;
* `agent.*` (слой 239, 25.12.2026) — свой ИИ-провайдер для чат-бота Telegram:
  ключ, модель и усилие.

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

import re
import struct
import zlib
from types import SimpleNamespace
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


# --- лента каналов, слой 237 -------------------------------------------------
#
# Типов и методов два десятка, поэтому классы собираются из строк схемы, а не
# пишутся по одному: формат у них общий, и ошибиться в нём можно лишь однажды.
# Строки — дословно из api.tl Telegram Desktop.

FEED_LAYER = 237
HANDWRITTEN_FEED = TELETHON_LAYER < FEED_LAYER

FEED_TL = """
updateReadFeed#74585fb1 flags:# filter_id:int max_position:FeedPosition unread_count:flags.0?int unread_muted_count:flags.0?int = Update
updateForYouSettings#b61725ae settings:FeedSettings = Update
feedPosition#5059dc73 date:int peer:Peer id:int = FeedPosition
feedSourcesSettings#13e71cbc flags:# exclude_archive:flags.0?true filter_ids:flags.1?Vector<int> = FeedSourcesSettings
feedSettings#721251fe flags:# exclude_archive:flags.0?true open_added:flags.1?true expanded_view:flags.4?true filter_ids:Vector<int> for_you_translate_to_lang:flags.2?string for_you_do_not_translate_langs:flags.3?Vector<string> = FeedSettings
feedItemMessage#7e73b3a5 message:Message = FeedItem
feedItemMessageGroup#652f4c71 messages:Vector<Message> = FeedItem
feedItemInterestCategories#6be7187b = FeedItem
feed.feedMessagesNotModified#c7a196e2 settings:FeedSettings = feed.FeedMessages
feed.feedMessages#b5704d14 flags:# settings:FeedSettings max_position:flags.0?FeedPosition min_position:flags.1?FeedPosition read_max_position:flags.2?FeedPosition messages:Vector<Message> chats:Vector<Chat> users:Vector<User> = feed.FeedMessages
feed.forYouFeed#bea16ebd flags:# items:Vector<FeedItem> chats:Vector<Chat> users:Vector<User> recommendation_id:flags.0?long = feed.ForYouFeed
feed.interestCategory#6c4666e3 flags:# id:int title:string emoji:flags.0?string emoji_document_id:flags.1?long = feed.InterestCategory
feed.interestCategoriesNotModified#79cf2195 = feed.InterestCategories
feed.interestCategories#ecb62fa0 categories:Vector<feed.InterestCategory> selected:Vector<int> = feed.InterestCategories
feed.hiddenChannel#b1e5b0c4 peer:Peer hidden_at:int = feed.HiddenChannel
feed.hiddenChannels#a5c48fa count:int items:Vector<feed.HiddenChannel> chats:Vector<Chat> users:Vector<User> next_offset:string = feed.HiddenChannels
---functions---
feed.getFeed#9be28f71 flags:# offset_to_max_read:flags.3?true filter_id:int settings:flags.4?FeedSourcesSettings offset_position:flags.0?FeedPosition add_offset:int limit:int max_position:flags.1?FeedPosition min_position:flags.2?FeedPosition hash:long = feed.FeedMessages
feed.readFeed#b436c1ff filter_id:int max_position:FeedPosition = Updates
feed.getForYou#33b8e5eb flags:# refresh:flags.1?true query:flags.0?string limit:int = feed.ForYouFeed
feed.getInterestCategories#ba7a1dba hash:long = feed.InterestCategories
feed.setInterestCategories#9f2958dc category_ids:Vector<int> = Bool
feed.likePost#1b4b627e peer:InputPeer msg_id:int = Bool
feed.dislikePost#4d70175c peer:InputPeer msg_id:int = Bool
feed.getSettings#c840bdc7 = FeedSettings
feed.setForYouSettings#de270467 flags:# translate_to_lang:flags.0?string do_not_translate_langs:flags.1?Vector<string> = FeedSettings
feed.getHiddenChannels#ed7bf82b flags:# query:flags.0?string offset:string limit:int = feed.HiddenChannels
feed.setChannelHidden#1e9646f1 channel:InputChannel hidden:Bool = Bool
"""


def _write(kind: str, name: str, value: Any) -> bytes:
    if kind.startswith("Vector<"):
        return (_VECTOR + struct.pack("<i", len(value))
                + b"".join(_write(kind[7:-1], "", item) for item in value))
    if kind == "int":
        return TLObject.serialize_datetime(value) if name == "date" else struct.pack("<i", value)
    if kind == "long":
        return struct.pack("<q", value)
    if kind == "string":
        return TLObject.serialize_bytes(value)
    if kind == "Bool":
        return _bool(value)
    return value._bytes()


def _read(kind: str, name: str, reader: Any) -> Any:
    if kind.startswith("Vector<"):
        reader.read_int()
        return [_read(kind[7:-1], "", reader) for _ in range(reader.read_int())]
    if kind == "int":
        return reader.tgread_date() if name == "date" else reader.read_int()
    if kind == "long":
        return reader.read_long()
    if kind == "string":
        return reader.tgread_string()
    if kind == "Bool":
        return reader.tgread_bool()
    return reader.tgread_object()


def _plain(value: Any) -> Any:
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value.to_dict() if isinstance(value, TLObject) else value


def _from_schema(line: str, base: type) -> type:
    """Класс по строке схемы — с тем же видом снаружи, что у сгенерированных."""
    left, result = line.split(" = ")
    head, *params = left.split()
    full, number = head.split("#")
    # (имя, бит флага или None, тип); сами flags:# — не поле, а их сумма
    fields = []
    for param in params:
        name, kind = param.split(":")
        if kind == "#":
            continue
        match = re.fullmatch(r"flags\.(\d+)\?(.+)", kind)
        fields.append((name, int(match[1]), match[2]) if match else (name, None, kind))
    has_flags = "flags:#" in params
    short = full.rsplit(".", 1)[-1]
    public = short[0].upper() + short[1:] + ("Request" if base is TLRequest else "")

    def __init__(self, **values):
        unknown = set(values) - {name for name, _, _ in fields}
        missing = {name for name, bit, _ in fields if bit is None} - set(values)
        if unknown or missing:
            raise TypeError(f"{public}: лишнее {sorted(unknown)}, не хватает {sorted(missing)}")
        for name, _, _ in fields:
            setattr(self, name, values.get(name))

    def present(self, name, kind):
        value = getattr(self, name)
        return bool(value) if kind == "true" else value is not None

    def _bytes(self):
        out = [struct.pack("<I", self.CONSTRUCTOR_ID)]
        if has_flags:
            out.append(struct.pack("<I", sum(
                {1 << bit for name, bit, kind in fields
                 if bit is not None and present(self, name, kind)})))
        for name, bit, kind in fields:
            if kind != "true" and (bit is None or present(self, name, kind)):
                out.append(_write(kind, name, getattr(self, name)))
        return b"".join(out)

    def from_reader(cls, reader):
        flags = reader.read_int(signed=False) if has_flags else 0
        values = {}
        for name, bit, kind in fields:
            if kind == "true":
                values[name] = bool(flags & (1 << bit))
            elif bit is None or flags & (1 << bit):
                values[name] = _read(kind, name, reader)
        return cls(**values)

    def to_dict(self):
        return {"_": public, **{name: _plain(getattr(self, name)) for name, _, _ in fields}}

    async def resolve(self, client, utils):
        for name, _, kind in fields:
            convert = {"InputPeer": utils.get_input_peer,
                       "InputChannel": utils.get_input_channel}.get(kind)
            if convert:
                setattr(self, name, convert(await client.get_input_entity(getattr(self, name))))

    body = {"CONSTRUCTOR_ID": int(number, 16), "SUBCLASS_OF_ID": zlib.crc32(result.encode()),
            "__doc__": line, "__init__": __init__, "_bytes": _bytes, "to_dict": to_dict,
            "from_reader": classmethod(from_reader)}
    if base is TLRequest:
        body["resolve"] = resolve
    return type("_" + public, (base,), body)


def _section(schema: str, name: str, handwritten: bool) -> tuple[dict[str, type], Any]:
    """Раздел схемы → (ручные классы, действующие классы).

    Ключ — имя, как его назвал бы Telethon. Действующие — ручные, пока Telethon
    ниже нужного слоя, а дальше его собственные.
    """
    classes: dict[str, type] = {}
    for part, base in zip(schema.split("---functions---"), (TLObject, TLRequest)):
        for line in filter(None, map(str.strip, part.splitlines())):
            cls = _from_schema(line, base)
            classes[cls.__name__[1:]] = cls
            SCHEMA[cls] = re.sub(r"#[0-9a-f]+ ", " ", line, count=1)
    if handwritten:
        for cls in classes.values():
            tlobjects.setdefault(cls.CONSTRUCTOR_ID, cls)
        return classes, SimpleNamespace(**classes)
    methods, objects = getattr(functions, name), getattr(types, name)
    return classes, SimpleNamespace(**{
        key: getattr(methods, key) if key.endswith("Request")
        else getattr(types, key, None) or getattr(objects, key) for key in classes})


#: Собранные вручную классы ленты по имени, как их назвал бы Telethon.
FEED_CLASSES, feed = _section(FEED_TL, "feed", HANDWRITTEN_FEED)


# --- свой ИИ для чат-бота Telegram, слой 239 ---------------------------------

AGENT_LAYER = 239
HANDWRITTEN_AGENT = TELETHON_LAYER < AGENT_LAYER

AGENT_TL = """
agentProvider#47327c87 flags:# models_searchable:flags.0?true id:string title:string vendor:string key_url:string icon_emoji_id:flags.1?long = agent.Provider
agent.providersNotModified#43f756ad = agent.Providers
agent.providers#872297f2 hash:long providers:Vector<agent.Provider> = agent.Providers
agent.providerKey#784d7e10 provider:string key_last4:string date_connected:int = agent.ProviderKey
agent.settings#41ff3dd7 flags:# effort_supported:flags.4?true keys:Vector<agent.ProviderKey> active_provider:flags.0?string model:flags.1?string model_name:flags.2?string effort:flags.3?string = agent.Settings
agentModel#d5d43c2a flags:# effort_supported:flags.2?true id:string name:string description:flags.0?string icon_emoji_id:flags.1?long = agent.Model
agent.models#32d50b38 flags:# models:Vector<agent.Model> next_offset:flags.0?string = agent.Models
---functions---
agent.getProviders#ce0e7413 hash:long = agent.Providers
agent.getSettings#fb0f9757 = agent.Settings
agent.connect#ff2471ec provider:string key:string = agent.Settings
agent.disconnect#9abcf719 provider:string = agent.Settings
agent.setActiveProvider#bcb25188 provider:string = agent.Settings
agent.setModel#217e5447 model:string = agent.Settings
agent.setEffort#78f1d2c7 effort:string = agent.Settings
agent.getModels#e8d52912 flags:# provider:string query:flags.0?string offset:flags.1?string limit:int = agent.Models
"""

AGENT_CLASSES, agent = _section(AGENT_TL, "agent", HANDWRITTEN_AGENT)
