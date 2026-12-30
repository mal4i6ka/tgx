#!/usr/bin/env python3
"""Headless self-test for the tgx TUI: drives the demo backend and saves screenshots.

    .venv/bin/python bin/tgx_smoke.py [out_dir]

Exits non-zero on the first failed expectation, so it works as a CI gate.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from textual.widgets import Checkbox, Input, Select, TextArea  # noqa: E402

from tgx_tui import (READ_DWELL, ChatList, DemoBackend, MessageList, PaletteScreen,  # noqa: E402
                     StoriesScreen,
                     TgxApp, plain_task_factory)

OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/tgx-shots")


async def wait_until(condition, pilot=None, timeout: float = 6.0, step: float = 0.05) -> bool:
    """Ждать условия, а не времени.

    Фиксированный `sleep` в тестах интерфейса — источник плавающих падений: под
    нагрузкой загрузка не успевает, а демо-бэкенд успевает подсыпать сообщение.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if condition():
            return True
        await asyncio.sleep(step)
        if pilot is not None:
            await pilot.pause()
    return condition()
checks: list[tuple[str, bool]] = []


def check(label: str, ok: bool) -> None:
    checks.append((label, bool(ok)))
    print(f"{'✓' if ok else '✗'} {label}")


def fresh(path: Path) -> Path:
    """Путь без следов прошлого прогона; возвращает его же, чтобы звать по месту.

    Папка для скриншотов живёт между запусками (по умолчанию `/tmp/tgx-shots`),
    поэтому всё, что прогон в неё положил, следующему достаётся готовым. И тогда
    проверки, которые ловят именно **первое** обращение — скачивание превью,
    права на только что созданном файле, — замолкают: кэш уже тёплый, файл уже
    есть. Зелёными они при этом остаются, что хуже падения.

    Убираем только то, что самопроверка создала сама, и по имени: папку ей
    задают аргументом командной строки, и чистить её целиком нельзя — там может
    оказаться чужое.
    """
    import shutil

    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():                     # симлинк на папку сюда не дойдёт
        shutil.rmtree(path)
    return path


def scratch_regression() -> None:
    """`fresh` обязана убирать и файл, и папку с содержимым: на ней держится
    независимость прогона от предыдущего, а не сработавшая молча уборка
    выглядит точно так же, как успех."""
    leftover = OUT / "fresh-probe.txt"
    leftover.write_text("наследие прошлого прогона")
    check("fresh убирает файл", not fresh(leftover).exists())

    nested = OUT / "fresh-probe-dir"
    (nested / "глубже").mkdir(parents=True, exist_ok=True)
    (nested / "глубже" / "кэш.jpg").write_bytes(b"\xff\xd8")
    check("fresh убирает папку с содержимым", not fresh(nested).exists())

    missing = OUT / "fresh-probe-missing"
    check("fresh не спотыкается о то, чего нет", fresh(missing) == missing)


def formatting_regression() -> None:
    """Entity offsets are counted in UTF-16 units — one emoji before a bold run is
    enough to shift everything if the conversion is wrong."""
    import tgx_format

    text, entities = tgx_format.parse("обычный 🎉 **после эмодзи**")
    bold = next(e for e in entities if type(e).__name__ == "MessageEntityBold")
    start, end = tgx_format.py_offsets(text, bold.offset, bold.length)
    check("bold survives an emoji before it", text[start:end] == "после эмодзи")

    text, entities = tgx_format.parse("**жир** ||секрет|| --подч-- `код`\n> цитата\n> вторая")
    kinds = {type(e).__name__[len("MessageEntity"):] for e in entities}
    check("markdown covers bold/spoiler/underline/code/quote",
          {"Bold", "Spoiler", "Underline", "Code", "Blockquote"} <= kinds)
    quote = next(e for e in entities if type(e).__name__ == "MessageEntityBlockquote")
    start, end = tgx_format.py_offsets(text, quote.offset, quote.length)
    check("consecutive quoted lines merge into one blockquote", text[start:end] == "цитата\nвторая")

    text, entities = tgx_format.parse('<b>ж</b> <tg-spoiler>секрет 🎉</tg-spoiler>', "html")
    spoiler = next((e for e in entities if type(e).__name__ == "MessageEntitySpoiler"), None)
    check("html spoilers are parsed", spoiler is not None)
    if spoiler is not None:
        start, end = tgx_format.py_offsets(text, spoiler.offset, spoiler.length)
        check("html spoiler covers the right characters", text[start:end] == "секрет 🎉")

    check("plain mode leaves the markup alone", tgx_format.parse("**нетронуто**", "none") == ("**нетронуто**", []))

    hidden = tgx_format.render(*tgx_format.parse("||тайна||"))
    check("spoilers are masked until revealed", "тайна" not in str(hidden) and "░" in str(hidden))
    shown = tgx_format.render(*tgx_format.parse("||тайна||"), reveal_spoilers=True)
    check("and readable once revealed", "тайна" in str(shown))

    roundtrip = tgx_format.unparse(*tgx_format.parse("**жир** ||сек||"))
    check("markup survives a round trip", roundtrip == "**жир** ||сек||")


def mcp_connector_regression() -> None:
    """The agent connector must stay read-only until the user opts in, must honour
    the peer allowlist, and must never hand Telethon objects to a model."""
    from mcp.server.mcpserver.exceptions import ToolError

    import tgx_mcp
    from tgx_tui import Chat

    saved_mode, saved_peers = tgx_mcp.READ_ONLY, set(tgx_mcp.ALLOWED_PEERS)
    try:
        tgx_mcp.READ_ONLY = True
        blocked = False
        try:
            tgx_mcp._check_writes()
        except tgx_mcp.TgxError:
            blocked = True
        check("connector refuses writes by default", blocked)
        check("its errors reach the model, not a generic crash", issubclass(tgx_mcp.TgxError, ToolError))

        tgx_mcp.READ_ONLY = False
        tgx_mcp._check_writes()          # opted in: must not raise
        check("writes work once the user enables them", True)

        tgx_mcp.ALLOWED_PEERS = {"allowed"}
        denied = False
        try:
            tgx_mcp._check_peer(Chat(id=1, name="Другой", username="other"))
        except tgx_mcp.TgxError:
            denied = True
        check("peer allowlist keeps agents out of other chats", denied)
        tgx_mcp._check_peer(Chat(id=2, name="ok", username="allowed"))

        exported = tgx_mcp.chat_json(Chat(id=3, name="x", entity=object(), input_entity=object()))
        check("no Telethon objects leak into tool output",
              "entity" not in exported and "input_entity" not in exported)
        check("limits are clamped", tgx_mcp._limit(10_000) == tgx_mcp.MAX_LIMIT and tgx_mcp._limit(0) == 30)
    finally:
        tgx_mcp.READ_ONLY, tgx_mcp.ALLOWED_PEERS = saved_mode, saved_peers


class _FakeButton:
    def __init__(self, text: str) -> None:
        self.text = text


class _FakeMessage:
    def __init__(self, text: str, buttons: list[list[_FakeButton]] | None = None) -> None:
        self.message = text
        self.buttons = buttons or []
        self.clicked: tuple[int, int] | None = None

    async def click(self, row: int, col: int) -> None:
        self.clicked = (row, col)


class _FakeConversation:
    """Stands in for @BotFather so the fragile dialogue can be tested offline."""

    def __init__(self, script: list[_FakeMessage]) -> None:
        self.script = list(script)
        self.sent: list[str] = []

    async def send_message(self, text: str) -> None:
        self.sent.append(text)

    async def get_response(self, timeout: float | None = None) -> _FakeMessage:
        if not self.script:
            raise asyncio.TimeoutError
        return self.script.pop(0)

    async def __aenter__(self) -> "_FakeConversation":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeClient:
    def __init__(self, script: list[_FakeMessage]) -> None:
        self.conv = _FakeConversation(script)

    def conversation(self, *args: object, **kwargs: object) -> _FakeConversation:
        return self.conv


async def bots_regression() -> None:
    """Token storage, button syntax, and every step of the BotFather conversation."""
    import tgx_bots
    import tgx_buttons

    # registry: tokens are credentials
    store = tgx_bots.Registry(fresh(OUT / "bots-probe.json"))
    store.save({})
    store.add(tgx_bots.Bot(username="probe_bot", name="Проба", token="123456789:AAE-secret-value-0123456789abcdef"))
    mode = oct(store.path.stat().st_mode)[-3:]
    check("bot registry is written 0600", mode == "600")
    check("listing masks the token", "secret" not in store.get("probe_bot").public()["token"])
    check("revealing is explicit", store.get("probe_bot").public(reveal=True)["token"].endswith("abcdef"))
    check("forgetting a bot works", store.remove("probe_bot") and not store.load())

    # buttons, including Mini Apps
    rows = tgx_bots.parse_buttons("Сайт=https://x.io, Приложение=webapp:https://app.x.io ; Копия=copy:промокод")
    kinds = [tgx_buttons.kind(button) for row in rows for button in row]
    check("link and web-app buttons are built", kinds == ["url", "web_view", "copy"])
    for bad, why in (("ПлохоеПриложение=webapp:http://insecure", "web app over http"),
                     ("Профиль=user:абв", "non-numeric profile id"),
                     ("Просто текст", "a button with no target")):
        refused = False
        try:
            tgx_bots.parse_buttons(bad)
        except tgx_bots.BotError:
            refused = True
        check(f"refuses {why}", refused)

    # name / about / description / commands go through the plain API now, so the
    # command list has to be parsed and validated locally
    parsed = tgx_bots.BotSession.parse_commands("start - Запустить\n/help - Справка")
    check("bot commands are parsed", [(c.command, c.description) for c in parsed]
          == [("start", "Запустить"), ("help", "Справка")])
    for bad, why in (("простоТекст", "a line without a description"),
                     ("плохое имя - описание", "a command name with a space"),
                     ("", "an empty list")):
        refused = False
        try:
            tgx_bots.BotSession.parse_commands(bad)
        except tgx_bots.BotError:
            refused = True
        check(f"refuses {why}", refused)

    # BotFather: the happy path
    client = _FakeClient([
        _FakeMessage("Alright, a new bot. How are we going to call it?"),
        _FakeMessage("Good. Now let's choose a username for your bot."),
        _FakeMessage("Done! Use this token to access the HTTP API:\n"
                     "123456789:AAE-ExampleTokenValue_0123456789abcd\nKeep it secure."),
    ])
    created = await tgx_bots.BotFather(client).create("Мой бот", "my_probe_bot")
    check("token is picked out of BotFather's reply",
          created.token == "123456789:AAE-ExampleTokenValue_0123456789abcd")
    check("the dialogue sent the right things", client.conv.sent == ["/newbot", "Мой бот", "my_probe_bot"])

    # BotFather: a refusal must surface its own wording, not a generic failure
    refusing = _FakeClient([
        _FakeMessage("Alright, a new bot. How are we going to call it?"),
        _FakeMessage("Good. Now let's choose a username for your bot."),
        _FakeMessage("Sorry, this username is already taken. Try something different."),
    ])
    message = ""
    try:
        await tgx_bots.BotFather(refusing).create("Мой бот", "taken_probe_bot")
    except tgx_bots.BotError as exc:
        message = str(exc)
    check("BotFather's refusal is quoted back", "already taken" in message)

    rejected = False
    try:
        await tgx_bots.BotFather(_FakeClient([])).create("Имя", "not_ending_in_b0t")
    except tgx_bots.BotError:
        rejected = True
    check("a username that cannot work is refused before sending anything", rejected)

    # picking a bot from BotFather's keyboard
    chooser = _FakeMessage("Choose a bot", [[_FakeButton("@one_bot"), _FakeButton("@two_bot")]])
    picker = _FakeClient([_FakeMessage("Token for @two_bot: 987654321:BBB-another-token-value-012345")])
    father = tgx_bots.BotFather(picker)
    await father._pick(picker.conv, chooser, "two_bot")
    check("the right bot button is clicked", chooser.clicked == (0, 1))
    missing = ""
    try:
        await father._pick(picker.conv, chooser, "absent_bot")
    except tgx_bots.BotError as exc:
        missing = str(exc)
    check("an unknown bot lists what is available", "one_bot" in missing and "two_bot" in missing)

    # Bot API 10.5, setMySettings: уходит только сказанное, остальное не трогается
    body = tgx_bots.settings_payload({"inline": True, "all_messages": False, "groups": None},
                                     placeholder="", feedback=10, callback_mode="auto")
    check("настройки бота: уходит только то, что меняли",
          body == {"supports_inline_queries": True, "can_read_all_group_messages": False,
                   "inline_query_placeholder": "", "inline_feedback_share_denominator": 10,
                   "callback_query_mode": "auto"})
    check("настройки бота: без ключей запрос пуст — только чтение",
          tgx_bots.settings_payload({flag: None for flag in tgx_bots.SETTINGS}) == {})
    refused = []
    for bad in ({"feedback": 5}, {"callback_mode": "always"}):
        try:
            tgx_bots.settings_payload({}, **bad)
        except tgx_bots.BotError:
            refused.append(bad)
    check("настройки бота: неверная доля и режим отвергаются до сети", len(refused) == 2)


def rich_message_regression() -> None:
    """Rich messages (Bot API 10.1) go out over HTTP with a bot token, so the payload
    is built here — and the documented limits are checked before the request."""
    import tgx_rich

    class FakeChat:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    check("a public channel is addressed by @username",
          tgx_rich.bot_chat_id(FakeChat(username="news", id=1, kind="channel")) == "@news")
    check("a private channel gets the -100 prefix back",
          tgx_rich.bot_chat_id(FakeChat(username="", id=1847120914, kind="channel")) == "-1001847120914")
    check("a person keeps a bare id",
          tgx_rich.bot_chat_id(FakeChat(username="", id=778899, kind="user")) == "778899")

    keyboard = tgx_rich.buttons_json("Скачать=https://x.io ; Открыть=webapp:https://app.x.io, Копия=copy:код")
    check("buttons become Bot API json",
          keyboard == {"inline_keyboard": [
              [{"text": "Скачать", "url": "https://x.io"}],
              [{"text": "Открыть", "web_app": {"url": "https://app.x.io"}},
               {"text": "Копия", "copy_text": {"text": "код"}}]]})

    for markdown, why in (("x" * (tgx_rich.MAX_CHARS + 1), "text over the character limit"),
                          ("| a |" + " b |" * 25, "a table wider than 20 columns"),
                          ("   ", "an empty message")):
        refused = False
        try:
            tgx_rich.check_limits(markdown)
        except tgx_rich.RichError:
            refused = True
        check(f"refuses {why}", refused)

    check("media references are found in the text",
          tgx_rich.media_ids("![](tg://photo?id=cover) ![](tg://video?id=demo) ![](tg://photo?id=cover)")
          == ["cover", "demo"])

    sent: list[tuple[str, dict]] = []
    original = tgx_rich.call
    tgx_rich.call = lambda token, method, payload: sent.append((method, payload)) or {"message_id": 7}
    try:
        tgx_rich.send_rich("123:TOKEN", "@news", "# Заголовок\n\n- [x] сделано",
                           buttons="Сайт=https://x.io", silent=True, reply_to=42)
        method, payload = sent[-1]
        check("it calls sendRichMessage", method == "sendRichMessage")
        check("markdown travels inside rich_message",
              payload["rich_message"]["markdown"].startswith("# Заголовок"))
        check("options land where the API expects them",
              payload["chat_id"] == "@news" and payload["disable_notification"] is True
              and payload["reply_parameters"] == {"message_id": 42}
              and payload["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://x.io")

        sent.clear()
        tgx_rich.send_rich("123:TOKEN", "@news", "текст", draft=True)
        check("a draft uses the streaming method", sent[-1][0] == "sendRichMessageDraft")

        clashed = False
        try:
            tgx_rich.send_rich("123:TOKEN", "@news", "текст", html="<b>тоже</b>")
        except tgx_rich.RichError:
            clashed = True
        check("markdown and html cannot be given together", clashed)

        # Bot API 10.4: цитата кусками богатого текста и эфемерный ответ на нажатие
        sent.clear()
        tgx_rich.send_rich("123:TOKEN", "@news", "ответ", reply_to=5,
                           quote_rich_texts=["первый ", {"type": "bold", "text": "кусок"}])
        check("a rich quote travels as quote_rich_texts",
              sent[-1][1]["reply_parameters"] == {"message_id": 5, "quote_rich_texts": [
                  "первый ", {"type": "bold", "text": "кусок"}]})
        tgx_rich.send_rich("123:TOKEN", "@news", "ответ", reply_to=5, quote="кусок")
        check("a plain quote travels as quote", sent[-1][1]["reply_parameters"]["quote"] == "кусок")

        sent.clear()
        tgx_rich.send_rich("123:TOKEN", "", "только тебе", ephemeral_callback="777")
        method, payload = sent[-1]
        check("an ephemeral reply to a button press needs no chat_id",
              "chat_id" not in payload
              and payload["ephemeral_message_parameters"] == {"callback_query_id": "777"})
        tgx_rich.send_rich("123:TOKEN", "-100777", "тебе", ephemeral_to=42)
        check("an ephemeral message names its receiver",
              sent[-1][1]["ephemeral_message_parameters"] == {"receiver_user_id": 42}
              and sent[-1][1]["chat_id"] == "-100777")

        for kwargs, why in (({"chat_id": ""}, "no chat and no button press"),
                            ({"quote": "кусок"}, "a quote without a reply"),
                            ({"reply_to": 5, "quote": "x" * 1025}, "a quote over 1024 characters"),
                            ({"reply_to": 5, "quote_rich_texts": ["x"] * 33}, "more than 32 quote pieces"),
                            ({"reply_to": 5, "quote": "a", "quote_rich_texts": ["a"]}, "both kinds of quote"),
                            ({"ephemeral_to": 1, "replace_callback_message": True},
                             "replacing a message without a button press")):
            chat = kwargs.pop("chat_id", "@news")
            refused = False
            try:
                tgx_rich.send_rich("123:TOKEN", chat, "текст", **kwargs)
            except tgx_rich.RichError:
                refused = True
            check(f"refuses {why}", refused)

        check("a TON address is a rich text piece",
              tgx_rich.ton_address("UQAbc") == {"type": "ton_address", "text": "UQAbc",
                                                "address": "UQAbc"})
    finally:
        tgx_rich.call = original

    class TextTonAddress:                      # как это может прийти из слоя MTProto
        def __init__(self, text):
            self.text = text

    class TextPlain:
        def __init__(self, text):
            self.text = text

    shown = tgx_rich.rich_text(TextTonAddress(TextPlain("UQAbc")))
    check("a TON address in a received rich message keeps its text and is coloured",
          shown.plain == "UQAbc" and any(span.style for span in shown.spans))


async def business_regression() -> None:
    """Connecting a bot to your private chats is a permission grant — the flags and
    the schedule have to be parsed exactly, and refused when they are not understood."""
    import tgx_business

    rights = tgx_business.parse_rights("reply,read_messages")
    check("named rights are set and the rest cleared",
          rights["reply"] and rights["read_messages"] and not rights["edit_username"])
    check("all means all", all(tgx_business.parse_rights("all").values()))
    check("none means none", not any(tgx_business.parse_rights("none").values()))
    refused = False
    try:
        tgx_business.parse_rights("reply,вседозволенность")
    except tgx_business.BusinessError:
        refused = True
    check("an unknown right is refused with the list of valid ones", refused)

    scope = tgx_business.parse_scope("contacts")
    check("scope limits the bot to contacts",
          scope["contacts"] and not scope["non_contacts"] and not scope["new_chats"])

    hours = tgx_business.parse_hours("пн-пт 9:00-18:00; сб 10:00-14:00")
    check("a weekly schedule expands to one range per day", len(hours) == 6)
    check("minutes are counted from Monday midnight", hours[0] == (9 * 60, 18 * 60))
    check("Saturday lands on the sixth day", hours[-1][0] == 5 * 24 * 60 + 10 * 60)
    check("it reads back as human text", "сб 10:00–14:00" in tgx_business.describe_hours(hours))
    for bad, why in (("пн 25:00-26:00", "hours outside a day"),
                     ("абв 9:00-10:00", "an unknown weekday"),
                     ("пн 18:00-9:00", "an end before the start")):
        refused = False
        try:
            tgx_business.parse_hours(bad)
        except tgx_business.BusinessError:
            refused = True
        check(f"refuses {why}", refused)

    # `exclude_selected` puts the excluded users in `users`, not in `exclude_users`
    # — reading the wrong field reported "no exclusions" for an account with 26.
    excluding = {"existing_chats": False, "new_chats": False, "contacts": False,
                 "non_contacts": False, "exclude_selected": True}
    check("an excluding scope is described as all-but-N",
          tgx_business.describe_scope(excluding, [], list(range(26))) == "все чаты, кроме 26")
    everything = {"existing_chats": True, "new_chats": True, "contacts": True,
                  "non_contacts": True, "exclude_selected": False}
    check("all four categories read as every chat",
          tgx_business.describe_scope(everything) == "все чаты")
    check("a partial scope names its categories",
          tgx_business.describe_scope({**everything, "contacts": False, "new_chats": False})
          == "существующие, не-контакты")

    class OneBot:
        """Telegram keeps a single connected bot — connecting a second displaces it."""
        async def get_input_entity(self, who):
            return type("U", (), {"user_id": 111})()

        async def __call__(self, request):
            raise AssertionError("connect must refuse before touching the account")

    biz = tgx_business.Business(OneBot())
    biz.connected_bots = lambda: _resolved([{"bot_id": 999, "rights": [], "recipients": {}}])
    biz._name = lambda bot_id: _resolved("@incumbent")
    refused = ""
    try:
        await biz.connect("@newcomer", tgx_business.parse_rights("reply"),
                          tgx_business.parse_scope("all"))
    except tgx_business.BusinessError as exc:
        refused = str(exc)
    check("connecting over an existing bot is refused by name", "@incumbent" in refused)
    check("the refusal points at the way through", "--replace" in refused)

    # The rollback exists because a --replace silently disconnects the incumbent;
    # it is worth nothing unless it reconstructs the connection exactly.
    with tempfile.TemporaryDirectory() as home:
        os.environ["TGX_HOME"] = home
        original = {
            "bot_id": 7982180734, "bot_username": "incumbent", "bot_access_hash": 4242,
            "rights": {name: name in {"reply", "read_messages", "manage_stories"}
                       for name, _ in tgx_business.RIGHTS},
            "flags": {"existing_chats": False, "new_chats": False, "contacts": False,
                      "non_contacts": False, "exclude_selected": True},
            "users": [[i, i * 7] for i in range(1000, 1026)], "exclude_users": [],
        }
        sent = {}

        class Recorder:
            async def __call__(self, request):
                sent["request"] = request

        biz = tgx_business.Business(Recorder())
        saved = biz._save_rollback(original)
        check("the rollback file is owner-only", oct(saved.stat().st_mode)[-3:] == "600")
        check("it survives a round trip through disk",
              json.loads(saved.read_text()) == original)

        result = await biz.restore()
        request = sent["request"]
        check("restore names the bot it brings back", result["restored"] == "@incumbent")
        check("restore reconnects rather than deletes", request.deleted is False)
        check("restore keeps the bot's access hash", request.bot.access_hash == 4242)
        granted = request.rights
        check("restore returns every right that was granted",
              granted.reply and granted.read_messages and granted.manage_stories)
        check("restore leaves ungranted rights off", not granted.edit_username)
        check("restore keeps all 26 excluded users", len(request.recipients.users) == 26)
        check("restore keeps the exclusion flag", request.recipients.exclude_selected is True)
        os.environ.pop("TGX_HOME", None)


async def _resolved(value):
    return value


def appearance_regression() -> None:
    """Аватар — четыре разных формата за одним аргументом. Перепутать их нельзя:
    видео уйдёт файлом, а эмодзи — мусорным id, и всё это заметно только в чужом
    профиле, поэтому разбор проверяется здесь."""
    import tgx_banner
    import tgx_profile

    with tempfile.TemporaryDirectory() as folder:
        picture = Path(folder) / "avatar.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n")
        clip = Path(folder) / "avatar.mp4"
        clip.write_bytes(b"\x00\x00\x00\x18ftypmp42")

        check("картинка распознаётся как статичный аватар",
              tgx_profile.parse_avatar(str(picture)).kind == "image")
        video = tgx_profile.parse_avatar(str(clip), start=2.5)
        check("видео распознаётся как видеоаватар", video.kind == "video")
        check("кадр обложки доезжает до запроса", video.start == 2.5)

        refused = ""
        try:
            tgx_profile.parse_avatar(str(picture), start=1)
        except tgx_profile.ProfileError as exc:
            refused = str(exc)
        check("--start у картинки отвергается", "видеоаватар" in refused)

        for bad, why in ((str(Path(folder) / "нет.png"), "несуществующий файл"),
                         (str(Path(folder) / "avatar.txt"), "неподходящее расширение"),
                         ("emoji:кот", "нечисловой id эмодзи"),
                         ("sticker:набор", "стикер без id"), ("", "пустой источник")):
            if bad.endswith(".txt"):
                Path(bad).write_text("не картинка")
            refused = False
            try:
                tgx_profile.parse_avatar(bad)
            except tgx_profile.ProfileError:
                refused = True
            check(f"отказывает: {why}", refused)

    emoji = tgx_profile.parse_avatar("emoji:5366316836101038579", colors="#e8a,ff00aa")
    check("эмодзи-аватар несёт id", emoji.emoji_id == 5366316836101038579)
    check("трёхзначный цвет разворачивается в шестизначный", emoji.colors[0] == 0xEE88AA)
    sticker = tgx_profile.parse_avatar("sticker:мой_набор:42")
    check("стикер-аватар помнит набор и номер",
          sticker.stickerset == "мой_набор" and sticker.sticker_id == 42)

    for bad, why in (("#ff00aa,#00ff00,#0000ff,#ffffff,#000000", "пять цветов"),
                     ("не-цвет", "не HEX")):
        refused = False
        try:
            tgx_profile.parse_colors(bad)
        except tgx_profile.ProfileError:
            refused = True
        check(f"градиент отвергает {why}", refused)

    check("дата без года", tgx_profile.parse_birthday("14.03") == (14, 3, None))
    check("дата с годом", tgx_profile.parse_birthday("14.03.1990") == (14, 3, 1990))
    check("дата в ISO", tgx_profile.parse_birthday("1990-03-14") == (14, 3, 1990))
    for bad, why in (("32.01", "несуществующий день"), ("14.13", "несуществующий месяц"),
                     ("14.03.1200", "год-опечатка"), ("вчера", "не дата")):
        refused = False
        try:
            tgx_profile.parse_birthday(bad)
        except tgx_profile.ProfileError:
            refused = True
        check(f"дата отвергает {why}", refused)

    # Баннер: цвета терминала и обрезка пустых полей
    check("именованный цвет ANSI разворачивается",
          tgx_banner._colour("brightcyan", "#000000") == "#B8EEFF")
    check("24-битный цвет проходит как есть",
          tgx_banner._colour("229ED9", "#000000") == "#229ED9")
    check("цвет по умолчанию берёт запасной",
          tgx_banner._colour("default", "#123456") == "#123456")

    blank = [[(" ", "#fff")] * 10 for _ in range(6)]
    framed = [[(" ", "#fff")] * 10 for _ in range(6)]
    framed[3][4] = ("█", "#229ED9")
    with tempfile.TemporaryDirectory() as folder:
        images = tgx_banner.draw([blank, framed], Path(folder), size=64, font_size=12)
        check("кадры рисуются все", len(images) == 2)
        from PIL import Image
        with Image.open(images[1]) as picture:
            check("кадр укладывается в квадрат", picture.size == (64, 64))
            colours = {picture.getpixel((x, y)) for x in range(64) for y in range(64)}
            check("залитый блок виден на кадре", len(colours) > 1)


def autotools_regression() -> None:
    """Инструменты MCP теперь не пишутся руками, а выводятся из CLI. Значит,
    сломать их можно, ничего не трогая в MCP, — поэтому проверяется сам вывод."""
    import inspect

    import tgx
    import tgx_autotools

    async def runner(path, picks, values):
        return {"path": path, "picks": picks, "values": values}

    tools = tgx_autotools.build(tgx.build_parser, runner)
    names = {t["name"]: t for t in tools}
    check("из CLI выведено много инструментов", len(tools) > 80)
    check("имена уникальны", len(names) == len(tools))
    check("вложенная команда становится инструментом", "cli_profile_photo" in names)
    check("бизнес-режим тоже выведен", "cli_business_connect" in names)
    check("заставка в аватар выведена", "cli_profile_banner" in names)

    for interactive in ("cli_ui", "cli_auth"):
        check(f"{interactive} не предлагается агенту", interactive not in names)

    signature = inspect.signature(names["cli_profile_photo"]["function"])
    check("обязательный позиционный аргумент остаётся обязательным",
          signature.parameters["source"].default is inspect.Parameter.empty)
    check("необязательный флаг получает значение по умолчанию",
          signature.parameters["suggest"].default is False)
    check("число остаётся числом",
          signature.parameters["start"].annotation == "float | None")
    check("вывод в jsonl из схемы убран", "jsonl" not in signature.parameters)

    description = names["cli_business_connect"]["description"]
    check("описание берёт человеческую подсказку команды",
          "вытеснил" in names["cli_business_restore"]["description"]
          or "подключить" in description)
    check("описание объясняет аргументы",
          "replace: отключить уже подключённого бота" in description)
    check("описание перечисляет допустимые значения",
          "(all, contacts, non-contacts, existing, new)" in description)

    # `profile photos` и плоский псевдоним `profile-photos` дают одно имя:
    # побеждает вложенная форма, иначе один из инструментов терялся молча.
    check("столкновение имён разрешается в пользу вложенной команды",
          names["cli_profile_photos"]["path"] == ("profile", "photos"))

    check("одиночный JSON разбирается", tgx_autotools.parse('{"ok": true}') == {"ok": True})
    check("строки JSONL собираются в список",
          tgx_autotools.parse('{"a": 1}\n{"a": 2}') == [{"a": 1}, {"a": 2}])
    check("обычный текст отдаётся как есть",
          tgx_autotools.parse("просто текст") == {"output": "просто текст"})
    check("пустой вывод — это успех", tgx_autotools.parse("  ") == {"ok": True})


async def forum_regression() -> None:
    """Тема — тред служебного сообщения, а не папка, и у сервера на этот счёт свои
    правила. Их легко нарушить молча, поэтому они проверяются здесь."""
    import tgx_forum

    check("«Общая» тема — это id 1", tgx_forum.GENERAL_ID == 1)
    check("цвет по названию", tgx_forum.parse_color("зелёный") == 0x8EEE98)
    check("цвет по-английски", tgx_forum.parse_color("green") == 0x8EEE98)
    check("цвет кодом", tgx_forum.parse_color("8EEE98") == 0x8EEE98)
    check("пустой цвет — это отсутствие цвета", tgx_forum.parse_color(None) is None)
    for bad, why in (("бирюзовый", "цвет не из палитры"), ("123456", "код вне шести разрешённых")):
        refused = False
        try:
            tgx_forum.parse_color(bad)
        except tgx_forum.ForumError:
            refused = True
        check(f"отвергает {why}", refused)

    class Topic:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    row = tgx_forum.topic_row(Topic(id=7, title="Релизы", closed=True, pinned=False,
                                    hidden=False, unread_count=3, icon_color=0x8EEE98,
                                    date=None, my=True))
    check("тема разбирается в плоскую запись", row["title"] == "Релизы" and row["unread"] == 3)
    check("обычная тема не помечена общей", row["general"] is False)
    check("живая тема не помечена удалённой", row["deleted"] is False)

    # forumTopicDeleted не имеет ни названия, ни флагов — только id.
    gone = tgx_forum.topic_row(Topic(id=7))
    check("удалённая тема распознаётся по отсутствию названия", gone == {"id": 7, "deleted": True})
    check("«Общая» помечается как общая", tgx_forum.topic_row(Topic(id=1, title="General"))["general"])

    calls = []

    class Server:
        """Считает запросы и отвечает так же, как сервер на нарушение правил."""
        async def get_input_entity(self, peer):
            return peer

        async def __call__(self, request):
            calls.append(type(request).__name__)
            return None

    forum = tgx_forum.Forum(Server())

    for coro, why, marker in (
            (forum.delete("g", 1), "удаление «Общей» темы", "удалить нельзя"),
            (forum.edit("g", 5, hidden=True), "скрытие обычной темы", "только «Общую»"),
            (forum.edit("g", 5), "правку без единого изменения", "нечего менять"),
            (forum.create("g", "  "), "тему без названия", "название"),
            (forum.create("g", "t", color="зелёный", icon_emoji_id=1), "две иконки сразу", "либо"),
            (forum.reorder("g", []), "порядок из пустого списка", "перечислите")):
        refused = ""
        try:
            await coro
        except tgx_forum.ForumError as exc:
            refused = str(exc)
        check(f"отвергает {why}", marker in refused)

    # Сервер отвечает TOPIC_CLOSE_SEPARATELY на попытку сделать это одним запросом.
    calls.clear()
    await forum.edit("g", 5, title="Архив", closed=True)
    check("переименование и закрытие уходят двумя запросами", len(calls) == 2)
    calls.clear()
    await forum.edit("g", 5, title="Архив")
    check("одна правка — один запрос", len(calls) == 1)

    check("«Общую» скрыть можно",
          (await forum.edit("g", tgx_forum.GENERAL_ID, hidden=True))["hidden"] is True)


async def transcribe_regression() -> None:
    """Готовый текст расшифровки приходит отдельным апдейтом. Если подписаться на
    него после запроса, быстрый ответ проскочит мимо и команда молча вернёт
    пустую строку — поэтому порядок здесь и проверяется."""
    import tgx_transcribe

    from telethon.tl import types

    class Attr:
        """Лёгкая заглушка: важны только поля, которые читает модуль."""
        def __init__(self, **kw):
            self.__dict__.update(kw)

    voice = types.DocumentAttributeAudio(duration=3, voice=True)
    music = types.DocumentAttributeAudio(duration=200, voice=False)
    round_note = types.DocumentAttributeVideo(duration=5, w=240, h=240, round_message=True)

    def message(*attrs):
        return Attr(media=Attr(document=Attr(attributes=list(attrs))))

    check("голосовое распознаётся", tgx_transcribe.is_voice(message(voice)))
    check("кружок распознаётся", tgx_transcribe.is_voice(message(round_note)))
    check("музыка — не голосовое", not tgx_transcribe.is_voice(message(music)))
    check("текст — не голосовое", not tgx_transcribe.is_voice(Attr(media=None)))
    check("музыка так и называется в отказе",
          tgx_transcribe.describe_kind(message(music)) == "музыка")
    check("текстовое сообщение названо своим именем",
          tgx_transcribe.describe_kind(Attr(media=None)) == "текстовое сообщение")

    # Сервер отвечает pending и досылает текст апдейтом.
    class Server:
        def __init__(self):
            self.handler = None
            self.subscribed_before_request = False

        async def get_input_entity(self, peer):
            return peer

        async def get_messages(self, entity, ids=None):
            return message(voice)

        def add_event_handler(self, callback, event):
            self.handler = callback
            return callback

        def remove_event_handler(self, callback, handler):
            self.handler = None

        async def __call__(self, request):
            self.subscribed_before_request = self.handler is not None
            asyncio.get_running_loop().call_soon(self._deliver)
            return types.messages.TranscribedAudio(
                transcription_id=77, text="", pending=True)

        def _deliver(self):
            update = types.UpdateTranscribedAudio(
                peer=None, msg_id=5, transcription_id=77, text="готовый текст", pending=False)
            asyncio.ensure_future(self.handler(update))

    server = Server()
    result = await tgx_transcribe.Transcriber(server).transcribe("chat", 5, wait=5)
    check("на апдейт подписались до запроса, а не после", server.subscribed_before_request)
    check("дождались готового текста", result["text"] == "готовый текст")
    check("флаг ожидания снят", result["pending"] is False)
    check("обработчик апдейта снят после работы", server.handler is None)

    # Не дождались — отдаём что есть и честно говорим об этом.
    class Silent(Server):
        async def __call__(self, request):
            return types.messages.TranscribedAudio(
                transcription_id=78, text="начало", pending=True)

    slow = await tgx_transcribe.Transcriber(Silent()).transcribe("chat", 5, wait=0.2)
    check("по таймауту отдаётся то, что успело прийти", slow["text"] == "начало")
    check("и честно помечается незаконченным", slow["pending"] is True)

    refused = ""
    try:
        await tgx_transcribe.Transcriber(Server()).transcribe("chat", 5, wait=1)
    except tgx_transcribe.TranscribeError as exc:
        refused = str(exc)
    check("голосовое не отвергается", refused == "")


async def guard_regression() -> None:
    """Сторож удаляет людей из чата — решение об этом обязано быть проверяемым
    без живых людей, поэтому оно вынесено в отдельную функцию."""
    import tgx_guard

    row = {"for_user_id": 651287, "for_label": "@makros23"}
    check("никто не вошёл — ждём", tgx_guard.verdict(row, []) == ("ждёт", []))
    check("вошёл тот, кого звали", tgx_guard.verdict(row, [651287]) == ("использована", []))
    status, strangers = tgx_guard.verdict(row, [999])
    check("вошёл чужой — ссылка нарушена", status == "нарушена")
    check("и чужой назван поимённо", strangers == [999])
    status, strangers = tgx_guard.verdict(row, [651287, 999])
    check("если вошли оба, удаляют только лишнего", status == "нарушена" and strangers == [999])

    with tempfile.TemporaryDirectory() as home:
        os.environ["TGX_HOME"] = home
        journal = Path(home) / "data" / "invite-guard.json"

        calls = []

        class Server:
            """Отвечает так же, как Telegram: по ссылке вошёл не тот человек."""
            async def get_entity(self, who):
                return type("U", (), {"id": 651287, "username": "makros23"})()

            async def get_input_entity(self, who):
                return who

            async def __call__(self, request):
                name = type(request).__name__
                calls.append(name)
                if name == "ExportChatInviteRequest":
                    check("ссылка выписана на одно использование", request.usage_limit == 1)
                    check("в заголовке ссылки — кому она", "makros23" in (request.title or ""))
                    return type("I", (), {"link": "https://t.me/+test"})()
                if name == "GetChatInviteImportersRequest":
                    return type("R", (), {"importers": [
                        type("P", (), {"user_id": 424242})()]})()
                return None

        server = Server()
        guard = tgx_guard.Guard(server, journal)
        row = await guard.issue("chat", "@makros23")
        check("журнал записан на диск", journal.exists())
        check("журнал закрыт от чужих глаз", oct(journal.stat().st_mode)[-3:] == "600")
        check("в журнале запомнили, кого звали", row["for_user_id"] == 651287)

        report = await guard.check("chat", kick=True)
        check("нарушение замечено", report[0]["status"] == "нарушена")
        check("чужого выгнали", report[0]["kicked"] == [424242])
        check("выгоняют баном и сразу разбаном, без вечного бана",
              calls.count("EditBannedRequest") == 2)
        check("нарушенная ссылка отзывается", "DeleteExportedChatInviteRequest" in calls)

        # Тот же прогон без права выгонять — только отчёт.
        calls.clear()
        guard2 = tgx_guard.Guard(Server(), journal)
        await guard2.issue("chat", "@makros23")
        calm = await guard2.check("chat", kick=False)
        check("с --no-kick никого не трогают",
              all("EditBannedRequest" != c for c in calls) and calm[-1]["kicked"] == [])
        os.environ.pop("TGX_HOME", None)


def multipart_regression() -> None:
    """Bot API берёт медиа либо по публичному URL, либо частью формы. Файл с диска
    публичного URL не имеет, поэтому он уезжает как attach:// плюс multipart —
    и если ссылку на него не поставить в текст, Telegram молча его выбросит."""
    import tgx_net
    import tgx_rich

    with tempfile.TemporaryDirectory() as folder:
        picture = Path(folder) / "banner.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\nbody")

        remote = tgx_rich.photo_media("banner", "https://example.com/b.png")
        check("публичная ссылка идёт как есть",
              remote["media"]["media"] == "https://example.com/b.png" and "_upload" not in remote)

        local = tgx_rich.photo_media("banner", str(picture))
        check("файл с диска превращается в attach://",
              local["media"]["media"] == "attach://banner")
        check("и запоминается для загрузки", local["_upload"] == picture)

        refused = False
        try:
            tgx_rich.photo_media("banner", str(Path(folder) / "нет.png"))
        except tgx_rich.RichError:
            refused = True
        check("несуществующий файл отвергается", refused)

        sent = {}

        def fake_multipart(url, fields, files, what="сервис"):
            sent.update(url=url, fields=fields, files=files)
            return {"ok": True, "result": {"message_id": 7}}

        original = tgx_net.post_multipart
        tgx_net.post_multipart = fake_multipart
        try:
            result = tgx_rich.send_rich("123:AA", "-100777", "# Заголовок\n\n![](tg://photo?id=banner)",
                                        media=[tgx_rich.photo_media("banner", str(picture))],
                                        buttons="Сайт[primary]=https://example.com", topic=4)
        finally:
            tgx_net.post_multipart = original

        check("ушло multipart-ом", bool(sent))
        check("файл лежит частью формы под своим именем", "banner" in sent["files"])
        check("и это его настоящие байты", sent["files"]["banner"][1].startswith(b"\x89PNG"))
        check("тип файла определён", sent["files"]["banner"][2] == "image/png")
        check("вложенные поля ушли строками JSON",
              isinstance(sent["fields"]["rich_message"], str))
        check("тема формы доехала", sent["fields"]["message_thread_id"] == "4")
        check("кнопки доехали", "reply_markup" in sent["fields"])
        check("метка стиля снята с подписи", "[primary]" not in sent["fields"]["reply_markup"])
        check("вернулся разобранный ответ", result == {"message_id": 7})

    # сам сборщик формы: одна граница на всё, части с именами, хвостовая граница
    seen = {}

    def capture(request, what):
        seen["body"] = request.data
        seen["type"] = request.headers.get("Content-type", "")
        return '{"ok": true, "result": 1}'

    original_open = tgx_net._open
    tgx_net._open = capture
    try:
        tgx_net.post_multipart("https://example.com/x", {"chat_id": "-100", "n": 5},
                               {"pic": ("b.png", b"\x89PNG", "image/png")})
    finally:
        tgx_net._open = original_open

    body, kind = seen["body"], seen["type"]
    boundary = kind.split("boundary=")[-1]
    check("граница объявлена в заголовке и стоит в теле", boundary.encode() in body)
    check("текстовое поле подписано именем", b'name="chat_id"' in body)
    check("число уходит как JSON", b"\r\n\r\n5\r\n" in body)
    check("файл несёт имя и тип", b'filename="b.png"' in body and b"image/png" in body)
    check("байты файла на месте", b"\x89PNG" in body)
    check("форма закрыта хвостовой границей", body.rstrip().endswith(f"--{boundary}--".encode()))


async def resolve_peer_regression() -> None:
    """«Чат не найден» — самый частый ответ CLI, и он врал: любая ошибка Telegram
    выглядела так же. Из-за этого переименованный чат и обрыв связи неотличимы."""
    import tgx

    class Dialog:
        def __init__(self, name):
            self.name, self.entity = name, f"entity:{name}"

    class Client:
        """Ищет только по точному значению — как Telethon: строка ≠ число."""
        def __init__(self, known=None, boom=None):
            self.known, self.boom, self.asked = known or {}, boom, []

        async def get_entity(self, value):
            self.asked.append(value)
            if self.boom:
                raise self.boom
            if value in self.known:
                return self.known[value]
            raise ValueError(f'Cannot find any entity corresponding to "{value}"')

        async def iter_dialogs(self, limit=None):
            for name in ("AllCrew Cockpit", "Заметки", "Playgama Bridge"):
                yield Dialog(name)

        def __aiter__(self):
            return self

    # числовой id надо отдать числом — строку Telethon ищет как имя
    client = Client(known={4330416518: "чат"})
    check("числовой id разрешается", await tgx.resolve_peer(client, "4330416518") == "чат")
    check("и передаётся именно числом", client.asked[0] == 4330416518)

    # поиск по названию среди диалогов
    found = await tgx.resolve_peer(Client(), "cockpit")
    check("находит чат по куску названия", found == "entity:AllCrew Cockpit")

    # не найдено — сообщение объясняет и подсказывает
    refused = ""
    try:
        await tgx.resolve_peer(Client(), "AllCrew Bridge")
    except tgx.PeerError as exc:
        refused = str(exc)
    check("говорит, что именно искали", "AllCrew Bridge" in refused)
    check("подсказывает похожее название", "AllCrew Cockpit" in refused)
    check("приводит ответ Telegram", "Cannot find any entity" in refused)
    check("называет, сколько диалогов просмотрено", "3 диалог" in refused)

    # чужая ошибка не маскируется под «не найдено»
    class Flood(Exception):
        pass

    leaked = None
    try:
        await tgx.resolve_peer(Client(boom=Flood("FLOOD_WAIT_420")), "что угодно")
    except Flood as exc:
        leaked = str(exc)
    except tgx.PeerError:
        leaked = "проглочено"
    check("ошибка Telegram доходит как есть, а не как «чат не найден»",
          leaked == "FLOOD_WAIT_420")

    refused = ""
    try:
        await tgx.resolve_peer(Client(), "   ")
    except tgx.PeerError as exc:
        refused = str(exc)
    check("пустой чат отвергается сразу", "не указан чат" in refused)


def rich_edit_regression() -> None:
    """Богатое сообщение можно не только отправить, но и переписать.

    Отдельного метода в Bot API для этого нет: правит его тот же
    `editMessageText`, которому вместо `text` дают `rich_message`. Без этого tgx
    умел собрать документ и не умел исправить в нём опечатку — создать и
    бросить. Тело у отправки и правки общее, иначе пределы разъедутся.
    """
    import tgx_rich

    sent: list[tuple[str, dict]] = []
    original = tgx_rich.call
    tgx_rich.call = lambda token, method, payload: sent.append((method, payload)) or {"message_id": 7}
    try:
        tgx_rich.edit_rich("123:TOKEN", "@news", 42, "# Исправлено")
        method, payload = sent[-1]
        check("правка идёт тем же editMessageText", method == "editMessageText")
        check("адрес сообщения на месте",
              payload["chat_id"] == "@news" and payload["message_id"] == 42)
        check("тело уехало как rich_message, а не text",
              payload["rich_message"] == {"markdown": "# Исправлено"} and "text" not in payload)

        tgx_rich.edit_rich("123:TOKEN", "@news", 42, html="<b>вот так</b>")
        check("html-форма правится тоже",
              sent[-1][1]["rich_message"] == {"html": "<b>вот так</b>"})

        tgx_rich.edit_rich("123:TOKEN", "@news", 42, blocks=[tgx_rich.paragraph("абзац")],
                           buttons="Сайт=https://x.io")
        payload = sent[-1][1]
        check("блочная форма правится тоже", "blocks" in payload["rich_message"])
        check("клавиатура уходит вместе с правкой",
              "inline_keyboard" in (payload.get("reply_markup") or {}))

        # Пределы и взаимоисключения у правки те же, что у отправки: тело одно.
        for kwargs, why in (({"markdown": ""}, "пустое тело"),
                            ({"markdown": "текст", "html": "<b>и то</b>"}, "два тела сразу"),
                            ({"markdown": "x" * (tgx_rich.MAX_CHARS + 1)}, "текст сверх предела")):
            refused = False
            try:
                tgx_rich.edit_rich("123:TOKEN", "@news", 42, **kwargs)
            except tgx_rich.RichError:
                refused = True
            check(f"правка отказывает: {why}", refused)

        for chat, message_id, why in (("", 42, "без чата"), ("@news", 0, "без id сообщения")):
            refused = False
            try:
                tgx_rich.edit_rich("123:TOKEN", chat, message_id, "текст")
            except tgx_rich.RichError:
                refused = True
            check(f"правка отказывает: {why}", refused)
    finally:
        tgx_rich.call = original

    check("тело собирается общей функцией",
          tgx_rich.rich_payload("# Один\n\nдва", is_rtl=True)
          == {"markdown": "# Один\n\nдва", "is_rtl": True})

    # Файлы вынимаются из тела отдельно — и у отправки, и у правки одинаково.
    body = {"media": [{"id": "cover", "_upload": "/tmp/cover.png"}]}
    check("файл вынимается из тела под своим именем",
          tgx_rich.take_uploads(body) == {"cover": "/tmp/cover.png"}
          and "_upload" not in body["media"][0])

    # Своё богатое сообщение правится по MTProto: слой 227 принимает
    # rich_message и в EditMessageRequest, не только в SendMessageRequest.
    import inspect

    from telethon.tl import functions

    fields = inspect.signature(functions.messages.EditMessageRequest.__init__).parameters
    check("MTProto правит богатое сообщение тем же полем", "rich_message" in fields)


def rich_blocks_regression() -> None:
    """Блочная форма Bot API 10.2–10.3: единственный способ положить кнопки и файл
    ВНУТРЬ документа. Сборщики отдают готовый JSON, поэтому проверяются им же."""
    import tgx_rich as R

    check("отрисовщик и сборщик текста — разные функции",
          R.rich_text is not R.as_text)
    check("сборщик оставляет обычную строку строкой",
          isinstance(R.heading("Заголовок", 2)["text"], str))

    check("заголовок несёт размер", R.heading("x", 3) == {"type": "heading", "text": "x", "size": 3})
    check("раскрывающаяся цитата — отдельный тип",
          R.quote("x", expandable=True)["type"] == "expandable_blockquote")
    check("обычная цитата осталась прежней", R.quote("x")["type"] == "blockquote")
    # Bot API 10.5: у раскрывающейся цитаты блоки вместо строки — со строкой
    # сервер её больше не примет
    folded = R.quote("x", expandable=True)
    check("раскрывающаяся цитата держит блоки, а не строку",
          "text" not in folded and folded["blocks"] == [R.paragraph("x")])
    check("в раскрывающуюся цитату можно положить любые блоки",
          R.quote([R.divider()], expandable=True)["blocks"] == [R.divider()])
    check("плотная таблица помечается", R.table([["a"]], compact=True)["is_compact"] is True)
    check("у обычной таблицы флага нет", "is_compact" not in R.table([["a"]]))
    check("список раскладывается по пунктам",
          len(R.bullet_list(["a", "b"])["items"]) == 2)

    row = R.button_row("Скачать[primary]=https://a.b, Ещё=https://c.d", align="center")
    check("кнопки собираются в блок", row["type"] == "buttons" and len(row["buttons"]) == 2)
    check("стиль переезжает в кнопку", row["buttons"][0]["style"] == "primary")
    check("метка стиля снята с подписи", row["buttons"][0]["text"] == "Скачать")
    check("выравнивание сохраняется", row["align"] == "center")

    for bad, why in (("", "пустой список кнопок"),
                     (", ".join(f"К{i}=https://a.b" for i in range(9)), "девять кнопок в ряду")):
        refused = False
        try:
            R.button_row(bad)
        except R.RichError:
            refused = True
        check(f"отвергает {why}", refused)

    refused = False
    try:
        R.button_row("Плохо[фиолетовый]=https://a.b")
    except R.RichError as exc:
        refused = "фиолетовый" in str(exc)
    check("отвергает несуществующий стиль кнопки", refused)

    with tempfile.TemporaryDirectory() as folder:
        blob = Path(folder) / "build.zip"
        blob.write_bytes(b"PK\x03\x04")
        doc = R.document_block("build", caption="сборка", source=str(blob))
        check("блок-документ ссылается на attach://",
              doc["document"]["media"] == "attach://build")
        check("и помнит файл для загрузки", doc["_upload"] == blob)

    R.check_blocks([R.paragraph("a"), R.divider(), R.quote("b", expandable=True)])
    for bad, why in (([], "пустой документ"),
                     ([{"type": "паровоз"}], "неизвестный тип блока"),
                     ([{"type": "buttons", "buttons": []}], "блок кнопок без кнопок")):
        refused = False
        try:
            R.check_blocks(bad)
        except R.RichError:
            refused = True
        check(f"проверка отвергает {why}", refused)



def poll_regression() -> None:
    """Опросы: сервер объясняет отказ скупо, поэтому всё, что можно проверить
    заранее, проверяется заранее."""
    import tgx_poll as P

    P.check("Вопрос?", ["А", "Б"])
    P.check("Вопрос?", ["Один"])          # с Bot API 10.0 хватает одного варианта
    for question, options, quiz, why in (
            ("", ["А"], None, "пустой вопрос"),
            ("Q", [], None, "ни одного варианта"),
            ("Q", ["А"] * 13, None, "тринадцать вариантов"),
            ("Q" * 301, ["А"], None, "слишком длинный вопрос"),
            ("Q", ["x" * 101], None, "слишком длинный вариант"),
            ("Q", ["А", "Б"], 5, "правильный ответ вне списка")):
        refused = False
        try:
            P.check(question, options, quiz_answer=quiz)
        except P.PollError:
            refused = True
        check(f"отвергает {why}", refused)

    check("ключ варианта — его номер в байтах", P.option_key(2) == b"\x02")
    check("страны разбираются", P.parse_countries("ru, de") == ["RU", "DE"])
    check("без стран — без ограничения", P.parse_countries("") is None)
    refused = False
    try:
        P.parse_countries("россия")
    except P.PollError:
        refused = True
    check("отвергает страну не двумя буквами", refused)

    class Thing:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    poll = Thing(question=Thing(text="Вопрос?"), quiz=False, multiple_choice=False,
                 public_voters=False, closed=False, subscribers_only=True,
                 countries_iso2=["RU"],
                 answers=[Thing(text=Thing(text="А"), option=b"\x00"),
                          Thing(text=Thing(text="Б"), option=b"\x01")])
    results = Thing(total_voters=4, results=[Thing(option=b"\x00", voters=3),
                                             Thing(option=b"\x01", voters=1)])
    view = P.describe(poll, results)
    check("вопрос разворачивается из обёртки", view["question"] == "Вопрос?")
    check("доли считаются", [a["share"] for a in view["answers"]] == [75, 25])
    check("голоса раскладываются по вариантам",
          [a["voters"] for a in view["answers"]] == [3, 1])
    check("ограничение подписчиками видно", view["members_only"] is True)
    check("страны видны", view["countries"] == ["RU"])

    empty = P.describe(poll, None)
    check("без результатов доли нулевые", all(a["share"] == 0 for a in empty["answers"]))

    check("викторина от своего имени отклоняется с объяснением",
          "Telethon" in P.QUIZ_NEEDS_BOT and "--as" in P.QUIZ_NEEDS_BOT)

    # Bot API 9.6: правильных ответов может быть несколько, срок автозакрытия — до месяца
    P.check("Q", ["А", "Б", "В"], quiz_answer=[0, 2])
    refused = False
    try:
        P.check("Q", ["А", "Б"], quiz_answer=[0, 5])
    except P.PollError:
        refused = True
    check("отвергает список, где один ответ вне диапазона", refused)
    P.check("Q", ["А"], close_in=P.MAX_CLOSE_PERIOD)
    refused = False
    try:
        P.check("Q", ["А"], close_in=P.MAX_CLOSE_PERIOD + 1)
    except P.PollError:
        refused = True
    check("отвергает срок автозакрытия больше месяца", refused)


def date_entity_regression() -> None:
    """Сущность «дата и время» (Bot API 9.5, в слое — MessageEntityFormattedDate):
    сервер хранит момент, клиент решает, как его показать."""
    from datetime import datetime, timezone

    from telethon.tl.types import MessageEntityFormattedDate as D

    import tgx_format as F

    when = datetime(2026, 8, 29, 14, 30, 5, tzinfo=timezone.utc)
    check("короткая дата", F.describe_date(D(0, 4, when, short_date=True)) == "29.08.2026")
    check("короткое время", F.describe_date(D(0, 4, when, short_time=True)) == "14:30")
    check("длинное время", F.describe_date(D(0, 4, when, long_time=True)) == "14:30:05")
    check("день недели впереди",
          F.describe_date(D(0, 4, when, day_of_week=True, short_date=True)).startswith("сб"))
    check("без флагов — дата и время",
          F.describe_date(D(0, 4, when)) == "29.08.2026 14:30")
    check("без даты — пусто", F.describe_date(D(0, 4, None)) == "")

    rendered = F.render("дата: XXXX", [D(offset=6, length=4, date=when, short_date=True)])
    check("дата подставляется в текст вместо заглушки", "29.08.2026" in rendered.plain)


def command_surface_regression() -> None:
    """Команды, дошедшие из журнала Bot API, должны быть на месте: разбор легко
    сломать соседней правкой, и тогда пропадает целая ветка."""
    import tgx
    import tgx_autotools

    # Ключи нормализуем так же, как генератор инструментов MCP: дефис → подчёркивание.
    def key(path):
        return "_".join(path).replace("-", "_")

    leaves = {key(path) for path, _, _, _ in tgx_autotools.leaves(tgx.build_parser())}
    for wanted, why in (("poll_create", "создание опроса"), ("poll_vote", "голосование"),
                        ("poll_results", "результаты"), ("poll_close", "закрытие"),
                        ("copy", "копия без подписи «переслано»"),
                        ("boosts_status", "уровень бустов"), ("boosts_mine", "свои слоты"),
                        ("forum_topics", "темы форума"), ("guard_invite", "именные приглашения"),
                        ("transcribe_get", "расшифровка"), ("profile_banner", "баннер в аватар")):
        check(f"команда на месте: {why}", wanted in leaves)

    parser = tgx.build_parser()
    flags = {}
    for path, leaf, _, _ in tgx_autotools.leaves(parser):
        flags[key(path)] = {o for a in leaf._actions for o in a.option_strings}
    check("у send есть обложка видео", "--cover" in flags.get("send", set()))
    check("у send есть точка старта", "--start-at" in flags.get("send", set()))
    check("у bot rich есть блоки", "--blocks" in flags.get("bot_rich", set()))
    check("у react есть снятие чужих реакций",
          "--remove-from" in flags.get("react", set()))
    # Реакции уходят набором, потому что Telegram заменяет его целиком: если
    # `emoji` снова станет одиночным, семь вызовов подряд оставят последнюю.
    react = next(leaf for path, leaf, _, _ in tgx_autotools.leaves(parser) if path == ("react",))
    check("react берёт несколько эмодзи за один вызов",
          next(a.nargs for a in react._actions if a.dest == "emoji") == "*")
    check("реакции делятся и по пробелу, и по запятой",
          tgx.split_reactions(["❤ 🥰", "😘,💋"]) == ["❤", "🥰", "😘", "💋"])
    check("составная эмодзи не разваливается на части",
          tgx.split_reactions(["❤\u200d🔥"]) == ["❤\u200d🔥"])
    check("у poll create есть несколько правильных ответов",
          "--quiz" in flags.get("poll_create", set()))
    check("у send есть эффект", "--effect" in flags.get("send", set()))
    check("команда эффектов на месте", "effects" in leaves)
    check("у copy есть сброс подписей", "--drop-captions" in flags.get("copy", set()))

    # Каждое тратящее действие обязано уметь спросить человека.
    for command in ("pay_convert_gift", "pay_transfer_gift", "pay_react", "pay_apply_code",
                    "pay_clear_saved", "pay_cancel_subscription", "pay_send"):
        check(f"{command} умеет спросить человека",
              "--confirm-to" in flags.get(command, set()))
    check("у delete тоже есть ворота", "--confirm-to" in flags.get("delete", set()))
    check("у guard check тоже", "--confirm-to" in flags.get("guard_check", set()))


def version_line_regression() -> None:
    """Карта команд открывается строкой с версией — иначе по одному запуску `tgx`
    не понять, какая сборка установлена. Значение берётся из единственной
    константы `tgx.VERSION`, той же, что отдаёт `tgx --version`."""
    import contextlib
    import io

    from rich.console import Console

    import tgx
    import tgx_render as render
    import tgx_splash

    parser = tgx.build_parser()

    # В конвейере карта команд — это справка argparse; версия идёт над ней.
    buf = io.StringIO()
    render.set_plain(True)
    try:
        with contextlib.redirect_stdout(buf):
            tgx.overview(parser)
    finally:
        render.set_plain(False)
    lines = buf.getvalue().splitlines()
    check("в машинном выводе версия — первая строка",
          len(lines) > 0 and lines[0].startswith(f"tgx {tgx.VERSION} "))
    check("справка под версией осталась целой", any(l.startswith("usage:") for l in lines))

    # В терминале — те же панели, что и раньше, но с версией над ними.
    buf = io.StringIO()
    saved_console, saved_pretty, saved_play = render._CONSOLE, render.pretty, tgx_splash.play
    render._CONSOLE = Console(file=buf, width=200, no_color=True)
    render.pretty = lambda: True
    tgx_splash.play = lambda *a, **k: True      # заставка в тесте только мешает
    try:
        tgx.overview(parser)
    finally:
        render._CONSOLE, render.pretty, tgx_splash.play = saved_console, saved_pretty, saved_play
    shown = [l.strip() for l in buf.getvalue().splitlines() if l.strip()]
    check("в терминале карта команд тоже начинается с версии",
          bool(shown) and shown[0].startswith(f"tgx {tgx.VERSION} "))
    check("под версией по-прежнему группы команд", any("сообщения" in l for l in shown))
    flag = next(a for a in parser._actions if "--version" in a.option_strings)
    check("карта и --version говорят об одной и той же версии",
          flag.version == f"tgx {tgx.VERSION}" and bool(shown) and shown[0].startswith(flag.version))


def command_count_line_regression() -> None:
    """Рядом с версией в первой строке карты стоит общее число команд — по одному
    запуску `tgx` видно масштаб инструмента. Цифра считается по самому разборщику,
    поэтому новая команда меняет шапку сама, и обе ветки вывода (терминал и
    конвейер) показывают одно и то же число."""
    import argparse
    import contextlib
    import io

    from rich.console import Console

    import tgx
    import tgx_render as render
    import tgx_splash

    parser = tgx.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    total = len(sub.choices)

    def first_line_plain() -> str:
        buf = io.StringIO()
        render.set_plain(True)
        try:
            with contextlib.redirect_stdout(buf):
                tgx.overview(parser)
        finally:
            render.set_plain(False)
        return buf.getvalue().splitlines()[0]

    def first_line_rich() -> str:
        buf = io.StringIO()
        saved = render._CONSOLE, render.pretty, tgx_splash.play
        render._CONSOLE = Console(file=buf, width=200, no_color=True)
        render.pretty = lambda: True
        tgx_splash.play = lambda *a, **k: True
        try:
            tgx.overview(parser)
        finally:
            render._CONSOLE, render.pretty, tgx_splash.play = saved
        return next(l.strip() for l in buf.getvalue().splitlines() if l.strip())

    plain, rich_line = first_line_plain(), first_line_rich()
    check("в машинном выводе рядом с версией стоит число команд",
          plain.startswith(f"tgx {tgx.VERSION}") and f"{total} команд" in plain)
    check("в терминале первая строка карты говорит то же самое", rich_line == plain)

    # Цифра не вписана руками: новая команда у разборщика — новая цифра в шапке.
    sub.add_parser("zzz-smoke-probe", help="проба")
    grown_plain, grown_rich = first_line_plain(), first_line_rich()
    check("число команд считается по разборщику, а не захардкожено",
          f"{total + 1} команд" in grown_plain and grown_rich == grown_plain)


def group_count_regression() -> None:
    """У каждой группы в карте команд рядом с названием стоит число её команд:
    по шапке видно, насколько велика группа, ещё до чтения списка. Цифра
    считается по тем именам группы, что нашлись у разборщика, и обе ветки вывода
    (терминал и конвейер) показывают одни и те же группы с одними числами."""
    import argparse
    import contextlib
    import io

    from rich.console import Console

    import tgx
    import tgx_render as render
    import tgx_splash

    parser = tgx.build_parser()

    def plain_text() -> str:
        buf = io.StringIO()
        render.set_plain(True)
        try:
            with contextlib.redirect_stdout(buf):
                tgx.overview(parser)
        finally:
            render.set_plain(False)
        return buf.getvalue()

    def rich_text() -> str:
        buf = io.StringIO()
        saved = render._CONSOLE, render.pretty, tgx_splash.play
        render._CONSOLE = Console(file=buf, width=200, no_color=True)
        render.pretty = lambda: True
        tgx_splash.play = lambda *a, **k: True      # заставка в тесте только мешает
        try:
            tgx.overview(parser)
        finally:
            render._CONSOLE, render.pretty, tgx_splash.play = saved
        return buf.getvalue()

    def counts() -> list[tuple[str, int]]:
        helps = tgx.subcommand_help(parser)
        return [(title, len([n for n in names if n in helps])) for title, names in tgx.GROUPS]

    plain, rich_out = plain_text(), rich_text()
    for title, size in counts():
        # В конвейере — строка группы, в терминале — заголовок панели; в обоих
        # случаях название и число стоят рядом, разделённые той же точкой, что и
        # в первой строке карты.
        head = f"{title} · {size} "
        check(f"в машинном выводе у группы «{title}» стоит её число команд", head in plain)
        check(f"в терминале у панели «{title}» стоит то же число", head in rich_out)

    check("в машинном выводе справка argparse осталась целой",
          any(l.startswith("usage:") for l in plain.splitlines()))

    # Цифра не вписана руками: команда, доехавшая до группы, меняет её шапку.
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    sub.add_parser("zzz-group-probe", help="проба")
    saved_groups = tgx.GROUPS
    tgx.GROUPS = [(t, [*names, "zzz-group-probe"] if t == "голос" else names)
                  for t, names in saved_groups]
    try:
        grown_plain, grown_rich = plain_text(), rich_text()
    finally:
        tgx.GROUPS = saved_groups
    was = dict(counts())["голос"]
    check("число команд группы считается по разборщику, а не захардкожено",
          f"голос · {was + 1} " in grown_plain and f"голос · {was + 1} " in grown_rich)

    # Имя из карты, которого у разборщика нет, в число не попадает: иначе шапка
    # обещает команду, которой в панели не будет.
    tgx.GROUPS = [(t, [*names, "zzz-not-a-command"] if t == "голос" else names)
                  for t, names in saved_groups]
    try:
        ghost_plain, ghost_rich = plain_text(), rich_text()
    finally:
        tgx.GROUPS = saved_groups
    check("несуществующая команда не раздувает число в шапке группы",
          f"голос · {was} " in ghost_plain and f"голос · {was} " in ghost_rich)


def group_examples_hint_regression() -> None:
    """У шапки каждой группы, помимо числа команд, есть подсказка, какой
    командой посмотреть примеры этой группы — иначе видно, сколько в группе
    команд, но не видно, с чего начать. Подсказка называет настоящую команду
    группы и стоит в обеих ветках вывода. Мало того, что команда существует:
    её --help должен и правда печатать пример вызова, а не только строку
    usage — раньше `--help` нигде в tgx примеров не показывал, и подсказка на
    самом деле никуда не вела."""
    import argparse
    import contextlib
    import io
    import subprocess
    import sys

    from rich.console import Console

    import tgx
    import tgx_render as render
    import tgx_splash

    parser = tgx.build_parser()
    helps = tgx.subcommand_help(parser)
    rows = [(title, [n for n in names if n in helps]) for title, names in tgx.GROUPS]
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))

    def plain_text() -> str:
        buf = io.StringIO()
        render.set_plain(True)
        try:
            with contextlib.redirect_stdout(buf):
                tgx.overview(parser)
        finally:
            render.set_plain(False)
        return buf.getvalue()

    def rich_text() -> str:
        buf = io.StringIO()
        saved = render._CONSOLE, render.pretty, tgx_splash.play
        render._CONSOLE = Console(file=buf, width=200, no_color=True)
        render.pretty = lambda: True
        tgx_splash.play = lambda *a, **k: True      # заставка в тесте только мешает
        try:
            tgx.overview(parser)
        finally:
            render._CONSOLE, render.pretty, tgx_splash.play = saved
        return buf.getvalue()

    plain, rich_out = plain_text(), rich_text()
    for title, names in rows:
        if not names:
            continue
        hint = f"tgx {names[0]} --help"
        check(f"в машинном выводе у группы «{title}» есть подсказка про примеры", hint in plain)
        check(f"в терминале у панели «{title}» та же подсказка", hint in rich_out)

    # Подсказка не выдумана: у названной в ней команды в разборщике задан
    # epilog с рабочим вызовом, и он реально доезжает до отрисованной справки
    # — «usage:» само по себе не в счёт, «--help» тут никогда примеров не
    # показывал (это и была причина отклонения прошлой попытки).
    for title, names in rows:
        if not names:
            continue
        cmd_parser = sub.choices[names[0]]
        epilog = cmd_parser.epilog or ""
        check(f"«{title}»: у справки «{names[0]}» задан пример вызова", "пример" in epilog)
        check(f"«{title}»: пример называет рабочий вызов «tgx {names[0]} …»",
              f"tgx {names[0]}" in epilog)
        check(f"«{title}»: пример доезжает до отрисованного --help",
              "пример" in cmd_parser.format_help())

    # И на живом процессе: команда из первой группы правда печатает пример,
    # а не только строку usage.
    first_title, first_names = next((t, n) for t, n in rows if n)
    probe = subprocess.run(
        [sys.executable, "tgx.py", first_names[0], "--help"],
        cwd=Path(__file__).resolve().parent, capture_output=True, text=True,
    )
    check("названная в подсказке команда реально запускается",
          probe.returncode == 0 and probe.stdout.strip().startswith("usage:"))
    check("и печатает пример вызова, а не только usage/список подкоманд",
          "пример" in probe.stdout and f"tgx {first_names[0]}" in probe.stdout)


async def settings_path_line_regression() -> None:
    """Карта команд заканчивается одной строкой с путём, размером и местным временем
    изменения файла настроек без секунд — иначе
    расположение `config.json` можно узнать только отдельной командой `tgx
    config` или чтением исходников. Путь сверяем не с тем же `tgx.CONFIG`,
    переписанным ещё раз, а с тем, что и правда печатает сама команда `tgx
    config` — иначе проверка ничего не гарантирует и не заметит, если карта и
    команда когда-нибудь разойдутся. Строка стоит последней в обеих ветках
    вывода (терминал и конвейер).

    Путь у пробника нарочно длиннее двухсот знаков: сверяется последняя строка,
    и стоило ей не влезть в консоль стенда, как сверялся хвост переноса. Длину
    задавал сам вызывающий — папкой для скриншотов, — и проверка падала, ничего
    не сообщая про саму карту команд."""
    import contextlib
    import io
    import shutil
    from datetime import datetime

    from rich.console import Console

    import tgx
    import tgx_render as render
    import tgx_splash

    parser = tgx.build_parser()
    original_config = tgx.CONFIG
    # Пробник живёт в своей временной папке, а не в папке прогона: путь к той
    # задают аргументом командной строки, и проверка строки настроек не должна
    # зависеть ни от того, что в папке осталось, ни от того, какой она длины.
    probe_home = Path(tempfile.mkdtemp(prefix="tgx-overview-"))
    # Длину набираем нарочно за двести знаков — это ровно тот случай, на котором
    # консоль с прибитой `width=200` переносила строку, и проверка сверяла хвост
    # переноса вместо самой строки. Теперь стенд всегда работает в этом режиме.
    config_dir = probe_home
    while len(str(config_dir / "overview-config.json")) < 220:
        config_dir = config_dir / "длинная-вложенная-папка"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "overview-config.json"
    config_path.write_bytes(b"x" * 1536)
    modified_at = 1_700_000_000
    os.utime(config_path, (modified_at, modified_at))
    tgx.CONFIG = config_path

    # Настоящий вызов `tgx config`, как в config_command_regression, — не
    # повторное чтение tgx.CONFIG, а то, что команда реально отвечает.
    config_buf = io.StringIO()
    render.set_plain(True)
    try:
        with contextlib.redirect_stdout(config_buf):
            await tgx.cmd_config(None)
    finally:
        render.set_plain(False)
    reported_path = json.loads(config_buf.getvalue())["путь"]
    changed = datetime.fromtimestamp(modified_at).strftime("%d.%m.%Y %H:%M")
    expected = f"настройки: {reported_path} · 1.5 КБ · изменён {changed}"

    buf = io.StringIO()
    render.set_plain(True)
    try:
        with contextlib.redirect_stdout(buf):
            tgx.overview(parser)
    finally:
        render.set_plain(False)
    lines = [l for l in buf.getvalue().splitlines() if l.strip()]
    check("в машинном выводе последняя строка карты — путь, размер и время настроек",
          bool(lines) and lines[-1] == expected)

    buf = io.StringIO()
    saved = render._CONSOLE, render.pretty, tgx_splash.play
    # Ширину берём по содержимому: проверяются текст строки и её положение, а
    # перенос по краю консоли — свойство стенда, которое подменяет и то и
    # другое (`shown[-1]` становится хвостом переноса), и притом молча.
    render._CONSOLE = Console(file=buf, width=max(200, len(expected) + 4), no_color=True)
    render.pretty = lambda: True
    tgx_splash.play = lambda *a, **k: True      # заставка в тесте только мешает
    try:
        tgx.overview(parser)
    finally:
        render._CONSOLE, render.pretty, tgx_splash.play = saved
        tgx.CONFIG = original_config
        shutil.rmtree(probe_home, ignore_errors=True)
    shown = [l.strip() for l in buf.getvalue().splitlines() if l.strip()]
    check("в терминале последняя строка карты — те же путь, размер и время настроек",
          bool(shown) and shown[-1] == expected)


async def config_command_regression() -> None:
    """`tgx config` называет путь к файлу настроек, прямо говорит, есть ли он
    на диске, и — если да — когда он менялся в последний раз. До этой команды
    расположение `config.json` можно было узнать только чтением исходников.
    Обе ветки вывода должны сойтись на одном и том же пути, одном и том же
    состоянии `.exists()` и одной и той же дате изменения."""
    import contextlib
    import io
    from datetime import datetime

    from rich.console import Console

    import tgx
    import tgx_render as render

    path = str(tgx.CONFIG)
    exists = tgx.CONFIG.exists()
    mtime = (
        datetime.fromtimestamp(tgx.CONFIG.stat().st_mtime).strftime("%d.%m.%Y %H:%M:%S")
        if exists else None
    )

    buf = io.StringIO()
    render.set_plain(True)
    try:
        with contextlib.redirect_stdout(buf):
            await tgx.cmd_config(None)
    finally:
        render.set_plain(False)
    payload = json.loads(buf.getvalue())
    check("в машинном выводе — путь к файлу настроек", payload.get("путь") == path)
    check("в машинном выводе — реальное состояние файла на диске", payload.get("существует") is exists)
    if exists:
        check("в машинном выводе — дата последнего изменения", payload.get("изменён") == mtime)
    else:
        check("в машинном выводе нет даты изменения, если файла нет", "изменён" not in payload)

    buf = io.StringIO()
    saved_console, saved_pretty = render._CONSOLE, render.pretty
    render._CONSOLE = Console(file=buf, width=200, no_color=True)
    render.pretty = lambda: True
    try:
        await tgx.cmd_config(None)
    finally:
        render._CONSOLE, render.pretty = saved_console, saved_pretty
    shown = buf.getvalue()
    check("в терминале тоже виден путь к файлу настроек", path in shown)
    check("в терминале явно видно, есть ли файл",
          ("yes" in shown) if exists else ("no" in shown))
    if exists:
        check("в терминале тоже видна дата последнего изменения", mtime in shown)
    else:
        check("в терминале нет строки про изменение, если файла нет", "изменён" not in shown)


def collapsed_quote_regression() -> None:
    """Свёрнутая цитата (Bot API 7.4) в терминале не сворачивается, но и молчать
    о ней нельзя: иначе длинная врезка выглядит обычным текстом."""
    from telethon.tl.types import MessageEntityBlockquote as Q

    import tgx_format as F

    plain = F.render("цитата\nвторая", [Q(offset=0, length=13)])
    folded = F.render("цитата\nвторая", [Q(offset=0, length=13, collapsed=True)])
    check("обычная цитата помечается полосой", plain.plain.startswith("▌ "))
    check("свёрнутая помечается уголком", folded.plain.startswith("▾ "))
    check("продолжение свёрнутой — обычной полосой", "\n▌ " in folded.plain)


def pay_regression() -> None:
    """Платежи: одна ошибка в масштабе суммы — и счёт выписан не на ту сумму,
    а заметно это только у плательщика."""
    import tgx_pay as Y

    # Звёзды целые: 50 — это пятьдесят звёзд, а не полста сотых.
    check("звёзды не делятся на сотые", Y.minor_units("XTR", 50) == 50)
    check("рубли уходят в копейках", Y.minor_units("RUB", 12.5) == 1250)
    check("доллары уходят в центах", Y.minor_units("USD", 9.99) == 999)
    check("иена без дробной части", Y.minor_units("JPY", 1200) == 1200)
    check("регистр валюты не важен", Y.minor_units("usd", 1) == 100)

    class Amount:
        def __init__(self, amount, nanos=0):
            self.amount, self.nanos = amount, nanos

    check("сумма собирается из целых и нанозвёзд",
          Y.amount_of(Amount(2, 500_000_000)) == 2.5)
    check("отсутствующая сумма — ноль", Y.amount_of(None) == 0.0)

    class Row:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    # Поле называется amount: на stars приходили сплошные нули.
    spent = Y.describe_transaction(Row(id="x", amount=Amount(-1), date=None,
                                       peer=None, title="Paid message"))
    check("расход виден по знаку", spent["направление"] == "расход" and spent["сумма"] == -1.0)
    got = Y.describe_transaction(Row(id="y", amount=Amount(7), date=None, peer=None))
    check("приход тоже", got["направление"] == "приход" and got["сумма"] == 7.0)

    refused = ""
    try:
        Y.Pay.bot_invoice_link("123:AA", title="t", description="d", currency="USD",
                               prices=[("Услуга", 10)])
    except Y.PayError as exc:
        refused = str(exc)
    check("обычная валюта требует провайдера", "провайдер" in refused)
    refused = ""
    try:
        Y.Pay.bot_invoice_link("123:AA", title="t", description="d", currency="XTR", prices=[])
    except Y.PayError as exc:
        refused = str(exc)
    check("счёт без строк отвергается", "хотя бы одна строка" in refused)
    refused = ""
    try:
        Y.Pay.bot_invoice_link("123:AA", title="t", description="d", currency="USD",
                               prices=[("x", 1)], provider="tok", subscription_period=2592000)
    except Y.PayError as exc:
        refused = str(exc)
    check("подписка — только за звёзды", "только за звёзды" in refused)

    # Оплата есть, но только за воротами подтверждения — это и проверяем.
    check("оплата звёздами реализована", hasattr(Y.Pay, "pay_stars"))
    check("модуль требует согласия человека", "нажал «Разрешить»" in (Y.__doc__ or ""))

    # Денежные ветки должны существовать все — их легко забыть подключить.
    for name, why in (("gift_catalogue", "каталог подарков"), ("my_gifts", "свои подарки"),
                      ("convert_gift", "обмен подарка"), ("transfer_gift", "передача подарка"),
                      ("subscriptions", "подписки"), ("cancel_subscription", "отмена подписки"),
                      ("revenue", "доходы"), ("check_code", "проверка кода"),
                      ("apply_code", "применение кода"), ("giveaway", "розыгрыш"),
                      ("paid_reaction", "платная реакция"), ("saved_info", "платёжные данные"),
                      ("clear_saved", "стирание данных")):
        check(f"ветка на месте: {why}", hasattr(Y.Pay, name))
    for name, why in (("withdrawal_url", "вывод средств"), ("card_bank", "банк по карте"),
                      ("upgrade_gift", "улучшение подарка"), ("upgrade_preview", "предпросмотр"),
                      ("set_price", "цена перепродажи"), ("resale", "вторичный рынок"),
                      ("show_gift", "витрина"), ("pin_gift", "закрепление"),
                      ("collections", "коллекции"), ("create_collection", "новая коллекция"),
                      ("topup_options", "пакеты звёзд"), ("refund", "возврат"),
                      ("referral_bots", "партнёрские программы"), ("auctions", "аукционы"),
                      ("unique_gift", "уникальный подарок"), ("gift_details", "подробности"),
                      ("can_send_gift", "можно ли дарить"),
                      ("auction_state", "состояние аукциона"), ("auction_won", "выигранные"),
                      ("craftable", "из чего собрать"), ("craft", "сборка подарка"),
                      ("offer_gift", "предложение выкупа"), ("answer_offer", "ответ на предложение"),
                      ("suggested_referrals", "предложенные программы"),
                      ("connect_referral", "подключение программы"),
                      ("revoke_referral", "отзыв ссылки"), ("referral_bot", "одна программа"),
                      ("edit_collection", "правка коллекции"),
                      ("delete_collection", "удаление коллекции"),
                      ("reorder_collections", "порядок коллекций"),
                      ("transaction", "операции по id"),
                      ("gift_notifications", "уведомления о подарках"),
                      ("ads_account", "рекламный кабинет"),
                      ("premium_options", "цены на Premium"),
                      ("giveaway_options", "варианты розыгрышей"),
                      ("unique_value", "оценка уникального"),
                      ("upgrade_attributes", "варианты оформления"),
                      ("fulfil_subscription", "доплата за подписку"),
                      ("bot_cancel_subscription", "отмена ботом"),
                      ("launch_giveaway", "запуск розыгрыша"),
                      ("gift_to_blockchain", "вывод подарка"),
                      ("pay_card", "оплата сохранённой картой"),
                      ("validate_info", "проверка данных")):
        check(f"ветка на месте: {why}", hasattr(Y.Pay, name))

    # Покрытие поверхности: сколько методов payments задействовано.
    import re
    from telethon.tl import functions as TF
    source = Path("bin/tgx_pay.py").read_text()
    used = set(re.findall(r"payments\.(\w+)Request", source))
    total = [n[:-7] for n in dir(TF.payments) if n.endswith("Request") and n != "TLRequest"]
    covered = [n for n in total if n in used]
    check(f"покрыто методов payments: {len(covered)} из {len(total)}",
          len(covered) >= 60)

    # Цена приходит списком: одна вещь стоит и звёзд, и TON.
    class Stars:
        def __init__(self, amount, nanos=0):
            self.amount, self.nanos = amount, nanos

    class StarsTonAmount:
        def __init__(self, amount):
            self.amount = amount

    both = Y.prices_of([Stars(425), StarsTonAmount(4_680_000_000)])
    check("звёзды читаются из списка", both["звёзды"] == 425.0)
    # У TON нет nanos: вся сумма в amount, в нанотонах. Разделить обязан модуль.
    check("TON переводится из нанотонов", both["TON"] == 4.68)
    check("пустая цена — пустой словарь", Y.prices_of(None) == {})
    check("одиночная сумма тоже принимается", Y.prices_of(Stars(10)) == {"звёзды": 10.0})


def secret_input_regression() -> None:
    """Секреты не должны попадать в аргументы команды: там их видит история
    оболочки, список процессов и логи. Читаем скрыто — или честно отказываем."""
    import tgx

    os.environ.pop("TGX_TEST_SECRET", None)

    class NoTty:
        @staticmethod
        def isatty():
            return False

    original = sys.stdin
    sys.stdin = NoTty()
    refused = ""
    try:
        tgx.read_secret("пароль: ", "TGX_TEST_SECRET")
    except tgx_pay_error() as exc:
        refused = str(exc)
    finally:
        sys.stdin = original
    check("без терминала команда отказывает, а не ждёт вечно", "терминала нет" in refused)
    check("и подсказывает переменную окружения", "TGX_TEST_SECRET" in refused)

    os.environ["TGX_TEST_SECRET"] = "из-переменной"
    try:
        check("для автоматизации читает переменную окружения",
              tgx.read_secret("пароль: ", "TGX_TEST_SECRET") == "из-переменной")
    finally:
        os.environ.pop("TGX_TEST_SECRET", None)

    import inspect
    source = inspect.getsource(tgx.read_secret)
    check("секрет читается getpass, а не input", "getpass" in source and "input(" not in source)


def tgx_pay_error():
    import tgx_pay
    return tgx_pay.PayError


def confirm_regression() -> None:
    """Человек в контуре: подтверждение бессмысленно, если нажать может любой
    или если оно срабатывает дважды."""
    import tgx_confirm as C

    text = C.card("Удалить сообщения?", "Чат: тест\nСообщений: 3", "удаление необратимо")
    check("в карточке есть заголовок", "Удалить сообщения?" in text)
    check("в карточке есть подробности", "Сообщений: 3" in text)
    check("в карточке есть предупреждение", "⚠️" in text and "необратимо" in text)
    check("карточка обещает бездействие до нажатия", "не выполнится" in text)

    sent = []

    class Server:
        """Отвечает как Bot API: сначала чужое нажатие, потом нужное."""
        def __init__(self, presses):
            self.presses, self.step = presses, 0

        def __call__(self, token, method, payload):
            sent.append((method, payload))
            if method == "sendMessage":
                return {"message_id": 11}
            if method == "getUpdates":
                if self.step >= len(self.presses):
                    return []
                who, data = self.presses[self.step]
                self.step += 1
                return [{"update_id": 100 + self.step,
                         "callback_query": {"id": "q", "from": {"id": who}, "data": data}}]
            return True

    nonce_holder = {}
    original = C.call
    try:
        server = Server([])
        C.call = server
        approval = C.Approval("123:AA")
        # ключ запроса читаем из отправленной клавиатуры
        approval.ask(1, "Проба", timeout=0.2)
        keyboard = sent[0][1]["reply_markup"]
        nonce_holder["n"] = keyboard.split("ok:")[1].split('"')[0]
        check("кнопки уходят вместе с запросом", "Разрешить" in keyboard and "Отклонить" in keyboard)
        check("без ответа — время вышло", sent[-1][0] == "editMessageText"
              and "время вышло" in sent[-1][1]["text"])

        # чужой нажал, потом свой
        sent.clear()
        approval2 = C.Approval("123:AA")
        holder = {}

        class Two(Server):
            def __call__(self, token, method, payload):
                if method == "sendMessage":
                    holder["n"] = payload["reply_markup"].split("ok:")[1].split('"')[0]
                    self.presses = [(999, f"ok:{holder['n']}"), (7, f"ok:{holder['n']}")]
                return Server.__call__(self, token, method, payload)

        C.call = Two([])
        verdict = approval2.ask(1, "Проба", approver_id=7, timeout=5)
        check("чужое нажатие не считается решением", verdict["strangers"] == [999])
        check("решение принимает только адресат", verdict["decision"] == "approved"
              and verdict["by"] == 7)
        alerts = [p for m, p in sent if m == "answerCallbackQuery" and p.get("show_alert")]
        check("чужому объясняют, почему не сработало", len(alerts) == 1)
    finally:
        C.call = original


async def contacts_regression() -> None:
    """Контакт, блокировка и близкие друзья — три разные вещи, и путать их
    дорого: «удалил контакт» не значит «запретил писать»."""
    import tgx_contacts as C

    class User:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    row = C.person(User(id=7, first_name="Роман", last_name="Махлин", username="makros23",
                        phone="79872332235", bot=False, mutual_contact=True,
                        close_friend=False, premium=True, status=None))
    check("имя склеивается из двух частей", row["имя"] == "Роман Махлин")
    check("взаимность видна", row["взаимный"] is True)
    check("premium виден", row["premium"] is True)
    check("бот отличается от человека", row["бот"] is False)
    bare = C.person(User(id=8, first_name=None, last_name=None, username=None))
    check("без имени поле пустое, а не строка «None»", bare["имя"] is None)

    class Server:
        def __init__(self, reply):
            self.reply, self.calls = reply, []

        async def get_input_entity(self, who):
            return who

        async def get_entity(self, who):
            return User(id=1, first_name="Кто", last_name="То", username="kto")

        async def __call__(self, request):
            self.calls.append(type(request).__name__)
            return self.reply

    class Disabled:
        pass
    Disabled.__name__ = "TopPeersDisabled"

    book = C.Contacts(Server(Disabled()))
    refused = ""
    try:
        await book.top_peers()
    except C.ContactError as exc:
        refused = str(exc)
    check("выключенный учёт объясняется, а не молчит",
          "выключен в настройках" in refused)

    # Удаление контакта не равно блокировке — и ответ обязан это говорить.
    server = Server(None)
    book2 = C.Contacts(server)
    answer = await book2.remove(["@кто"])
    check("удаление контакта поясняет, что писать он всё равно сможет",
          "не запрещает писать" in answer["примечание"])
    check("вызван именно DeleteContacts", "DeleteContactsRequest" in server.calls)

    # Номер по умолчанию не раскрывается.
    server2 = Server(None)
    book3 = C.Contacts(server2)
    added = await book3.add("@кто")
    check("свой номер по умолчанию не показывается", added["номер показан"] is False)


def stories_regression() -> None:
    """История — не сообщение: у неё своя приватность, свой срок и свой счётчик
    просмотров. Промах в приватности виден всем сразу, поэтому она проверяется."""
    import tgx_stories as S

    check("по умолчанию — близкие друзья, а не «всем»",
          "CloseFriends" in type(S.privacy("close")[0]).__name__)
    check("«всем» задаётся явно", "AllowAll" in type(S.privacy("everyone")[0]).__name__)
    check("контакты — отдельная аудитория",
          "AllowContacts" in type(S.privacy("contacts")[0]).__name__)

    rules = S.privacy("contacts", allow=[1], deny=[2])
    check("правила складываются, а не заменяют друг друга", len(rules) == 3)
    check("исключения попадают в правила",
          any("Disallow" in type(r).__name__ for r in rules))

    refused = False
    try:
        S.privacy("никому")
    except S.StoryError:
        refused = True
    check("незнакомая аудитория отвергается", refused)
    refused = False
    try:
        S.privacy("selected")          # «выбранным» без списка — пусто
    except S.StoryError:
        refused = True
    check("«выбранным» без списка отвергается", refused)

    check("сроки заданы явно", sorted(S.PERIODS) == [6, 12, 24, 48])
    check("сутки — это 86400 секунд", S.PERIODS[24] == 86400)

    class Story:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    row = S.story_row(Story(id=490, caption="привет", date=None, expire_date=None,
                            views=Story(views_count=29, reactions_count=4),
                            pinned=True, out=True, media=None))
    check("просмотры и реакции читаются", row["просмотров"] == 29 and row["реакций"] == 4)
    check("закреплённая история помечена", row["закреплена"] is True)
    check("длинная подпись обрезается",
          len(S.story_row(Story(id=1, caption="я" * 200, views=None))["подпись"]) == 60)


def error_explain_regression() -> None:
    """Половину ошибок Telethon отдаёт типизированными классами, и кода Telegram
    в их тексте нет. Пока сверка шла по строке, подсказки молча не срабатывали и
    вместо объяснения человек видел трассировку."""
    import tgx_net

    class Plain(Exception):
        pass

    class FilterNotSupportedError(Exception):
        pass

    typed = FilterNotSupportedError("The specified filter cannot be used in this context")
    raw = Plain("RPCError 400: FILTER_NOT_SUPPORTED")

    check("код в тексте распознаётся", tgx_net.error_matches(raw, "FILTER_NOT_SUPPORTED"))
    check("типизированная ошибка распознаётся по имени класса",
          tgx_net.error_matches(typed, "FILTER_NOT_SUPPORTED"))
    check("чужой код не совпадает", not tgx_net.error_matches(typed, "PEERS_LIST_EMPTY"))

    class Wrapped(RuntimeError):
        pass

    hints = {"FILTER_NOT_SUPPORTED": "это обычная папка"}
    check("объяснение подставляется",
          str(tgx_net.explain(typed, hints, Wrapped)) == "это обычная папка")
    check("незнакомая ошибка отдаётся как есть",
          tgx_net.explain(Plain("что-то ещё"), hints, Wrapped) is not None
          and not isinstance(tgx_net.explain(Plain("что-то ещё"), hints, Wrapped), Wrapped))

    # Все модули должны пользоваться общим разбором, а не своей копией.
    import pathlib
    own = [p.name for p in pathlib.Path("bin").glob("tgx_*.py")
           if "_explain" in p.read_text() and "tgx_net.explain(" not in p.read_text()]
    check(f"никто не разбирает ошибки по-своему: {own or 'все через общий'}", not own)


def stickers_stats_regression() -> None:
    """Стикер адресуется документом, а не номером: номер меняется при каждой
    перестановке. И статистика приходит числами плюс токенами графиков."""
    import tgx_stats as T
    import tgx_stickers as K

    check("png — статичный стикер", K.kind_of(Path("a.png")) == "static")
    check("tgs — анимированный", K.kind_of(Path("a.tgs")) == "animated")
    check("webm — видео", K.kind_of(Path("a.webm")) == "video")
    refused = False
    try:
        K.kind_of(Path("a.gif"))
    except K.StickerError:
        refused = True
    check("неподходящий формат отвергается", refused)

    check("набор берётся из ссылки",
          K.set_ref("https://t.me/addstickers/HotCherry").short_name == "HotCherry")
    check("и из короткого имени", K.set_ref("HotCherry").short_name == "HotCherry")

    refused = ""
    try:
        K.Stickers(None)._editor()
    except K.StickerError as exc:
        refused = str(exc)
    check("правка без бота отвергается с объяснением", "правит бот" in refused)

    class Item:
        def __init__(self, current=None, previous=None):
            self.current, self.previous = current, previous

    grew = T.value(Item(120, 100))
    check("рост считается в процентах", grew["процентов"] == 20.0)
    check("и в абсолюте", grew["изменение"] == 20)
    check("без прошлого значения процентов нет", T.value(Item(50))["процентов"] is None)
    check("пустая метрика — пустая запись", T.value(Item()) == {})

    class Summary:
        views_graph = object()
        growth_graph = object()
        empty_graph = None
        followers = None

    check("графики перечисляются по именам",
          sorted(T.graphs(Summary())) == ["growth_graph", "views_graph"])


async def pending_regression() -> None:
    """Четыре способа отложить сообщение Telegram держит порознь, и путать их
    опасно: черновик не уйдёт никогда, а отложенное уйдёт само."""
    from datetime import datetime, timedelta, timezone

    import tgx_pending as P

    now = datetime.now(timezone.utc)
    check("«+30m» — через полчаса", abs((P.when("+30m") - now).total_seconds() - 1800) < 5)
    check("«+2h» — через два часа", abs((P.when("+2h") - now).total_seconds() - 7200) < 5)
    check("«+3d» — через три дня", abs((P.when("+3d") - now).total_seconds() - 259200) < 5)
    future = (now + timedelta(days=1)).replace(microsecond=0)
    check("полное время принимается",
          P.when(future.isoformat()).replace(microsecond=0) == future)

    for bad, why in (("вчера", "слово вместо времени"),
                     ("2020-01-01T10:00", "время в прошлом"),
                     ("+5x", "неизвестная единица"),
                     ("+часа", "не число")):
        refused = False
        try:
            P.when(bad)
        except P.PendingError:
            refused = True
        check(f"отвергает {why}", refused)

    # Метка бывает премиум-эмодзи: у него нет emoticon, и поле пустовало.
    class Thing:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class Server:
        def __init__(self, tags):
            self.tags = tags

        async def __call__(self, request):
            return Thing(tags=self.tags)

    rows = await P.Pending(Server([
        Thing(reaction=Thing(emoticon="🔥"), count=4, title="Важное"),
        Thing(reaction=Thing(document_id=555), count=15, title=None),
    ])).tags()
    check("обычная метка читается как эмодзи", rows[0]["метка"] == "🔥")
    check("название метки сохраняется", rows[0]["название"] == "Важное")
    check("премиум-метка не теряется", "555" in rows[1]["метка"])
    check("безымянная метка помечается", rows[1]["название"] == "без названия")


def security_regression() -> None:
    """Приватность Telegram хранит парами правил, и напечатанные подряд они
    читаются как противоречие: «контактам, никому». Ошибка в этом месте стоит
    дорого — человек решает по ней, что видно посторонним."""
    import tgx_security as S

    def rule(name, **kw):
        """Правило сервера подделывается именем класса — по нему и различают."""
        return type(name, (), kw)()

    only_contacts = [rule("PrivacyValueAllowContacts"), rule("PrivacyValueDisallowAll")]
    check("«разрешить контактам + запретить всем» читается как «контактам»",
          S.describe_rules(only_contacts) == "контактам")
    check("«всем» остаётся «всем»",
          S.describe_rules([rule("PrivacyValueAllowAll")]) == "всем")
    check("«никому» остаётся «никому»",
          S.describe_rules([rule("PrivacyValueDisallowAll")]) == "никому")
    check("пустое правило названо",
          S.describe_rules([]) == "не задано")

    with_extra = [rule("PrivacyValueAllowContacts"), rule("PrivacyValueDisallowAll"),
                  rule("PrivacyValueDisallowUsers", users=[1, 2, 3])]
    shown = S.describe_rules(with_extra)
    check("исключения дописываются к основе", shown.startswith("контактам ·"))
    check("и считаются", "3" in shown)

    check("предмет переводится в ключ",
          type(S.topic_key("last-seen")).__name__ == "InputPrivacyKeyStatusTimestamp")
    for bad in ("никому", "phone-number"):
        refused = False
        try:
            S.topic_key(bad)
        except S.SecurityError:
            refused = True
        check(f"неизвестный предмет «{bad}» отвергается", refused)

    # Основа обязательна: без неё правило молча оставит прежнюю аудиторию.
    refused = False
    try:
        S.rules("")
    except S.SecurityError:
        refused = True
    check("правило без основы отвергается", refused)
    check("основа идёт первой", len(S.rules("nobody", deny=[1])) == 2)


def calls_regression() -> None:
    """Звук в звонке идёт по WebRTC, и его из терминала не сыграть. Проверяем то,
    что вокруг: разбор участников и страницу, которая их показывает."""
    import tgx_calls as C
    import tgx_callweb as W

    class Thing:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    names = {7: "Роман"}
    speaking = C.participant_row(Thing(peer=Thing(user_id=7), muted=False, video=None,
                                       volume=15000, raise_hand_rating=None), names)
    check("имя подставляется из справочника", speaking["кто"] == "Роман")
    check("говорящий не заглушён", speaking["заглушён"] is False)
    check("громкость приводится к процентам", speaking["громкость"] == 150)

    hand = C.participant_row(Thing(peer=Thing(user_id=7), muted=True,
                                   raise_hand_rating=5, volume=None), names)
    check("поднятая рука видна", hand["рука поднята"] is True)
    check("громкость по умолчанию — сто процентов", hand["громкость"] == 100)
    unknown = C.participant_row(Thing(peer=Thing(user_id=999), muted=True), {})
    check("незнакомый участник показывается номером", unknown["кто"] == 999)

    # Страница: сервер отдаёт и разметку, и данные, и живёт только на 127.0.0.1
    people = [{"кто": "Роман", "заглушён": False, "рука поднята": True, "видео": False}]
    board = W.Dashboard("Проверка", "ссылка", lambda: people)
    url = board.start()
    try:
        check("страница поднялась на локальном адресе", url.startswith("http://127.0.0.1:"))
        import urllib.request

        page = urllib.request.urlopen(url, timeout=5).read().decode()
        check("в разметке есть заголовок звонка", "Проверка" in page)
        check("и объяснение про звук", "Telegram" in page)
        data = json.loads(urllib.request.urlopen(url + "data", timeout=5).read().decode())
        check("данные отдаются страницей", data["count"] == 1)
        check("участник переведён для страницы", data["people"][0]["who"] == "Роман")
        check("поднятая рука доезжает", data["people"][0]["hand"] is True)
    finally:
        board.stop()


def ai_compose_regression() -> None:
    """Правку от сервера показываем целиком: результат и что именно изменилось.
    Разметка правок приходит поверх слитого текста, и разобрать её надо ровно
    один раз — иначе в глазах пользователя окажется каша из старого и нового."""
    import tgx_ai as A
    from telethon.tl import types

    diff = types.TextWithEntities(
        text="Привет, как дела?",
        entities=[types.MessageEntityDiffReplace(offset=0, length=7, old_text="превет"),
                  types.MessageEntityDiffInsert(offset=13, length=4),
                  types.MessageEntityDiffDelete(offset=7, length=1)])
    marked, rows = A._edits(diff)
    check("замена показана обеими сторонами", "[-превет-]{+Привет,+}" in marked)
    check("вставка помечена плюсами", "{+" in marked and "+}" in marked)
    check("правки разобраны по одной", len(rows) == 3)
    kinds = {r["правка"] for r in rows}
    check("виды правок названы по-русски", kinds == {"замена", "добавлено", "убрано"})
    check("у замены видно, что было", rows[0]["было"] == "превет")

    empty, none_rows = A._edits(types.TextWithEntities(text="без правок", entities=[]))
    check("без правок остаётся исходный текст", empty == "без правок")
    check("и пустой список", none_rows == [])
    check("пустую разметку не роняем", A._edits(None) == ("", []))

    # тоны: встроенные по имени, свои по слагу, чужие по паре чисел
    check("встроенный тон узнаётся", type(A._tone("viking")).__name__ == "InputAiComposeToneDefault")
    check("свой тон идёт слагом", type(A._tone("my-voice")).__name__ == "InputAiComposeToneSlug")
    check("собачка в слаге не мешает", A._tone("@my-voice").slug == "my-voice")
    pair = A._tone("42:99")
    check("пара чисел — это ссылка на тон", (pair.id, pair.access_hash) == (42, 99))
    check("без тона возвращаем пустоту", A._tone("") is None)


async def qr_login_regression() -> None:
    """Вход по QR: код рисуется из матрицы полблоками, а ожидание не отпускает.

    Две вещи легко сделать молча неправильно. Полярность: нарисовать тёмные
    модули чернилами значит отдать сканеру негатив, и он не прочтёт код — без
    ошибки, просто никогда. И истечение токена: он живёт меньше минуты, и если
    счесть таймаут отказом, вход сорвётся на ровном месте.
    """
    import asyncio

    import tgx_qr as Q

    check("кодировщик на месте", Q.available())

    url = "tg://login?token=AQAAAAABBBBBCCCCC"
    drawn = Q.render(url, border=2)
    lines = drawn.splitlines()
    check("код нарисован", len(lines) > 8)
    check("строки одной ширины", len({len(x) for x in lines}) == 1)
    check("знаки только полблочные", set(drawn) <= set("█▀▄ \n"))

    # Рисунок должен быть точным отпечатком матрицы, а не похожим на неё:
    # разбираем его обратно в модули и сверяем с самим кодировщиком.
    import segno

    matrix = [[bool(c) for c in row] for row in segno.make(url, error="l").matrix]
    back: list[list[bool]] = []
    for line in lines:
        upper, lower = [], []
        for ch in line:
            upper.append(ch in "█▀")
            lower.append(ch in "█▄")
        back.append(upper)
        back.append(lower)
    # чернила = светлый модуль, поэтому обратно это «не тёмный»
    inner = [[not cell for cell in row[2:-2]] for row in back[2:2 + len(matrix)]]
    check("рисунок — точный отпечаток матрицы", inner == matrix)

    border_row = lines[0]
    check("зона тишины по краю светлая", set(border_row) == {"█"})

    inverted = Q.render(url, border=2, invert=True)
    check("инверсия меняет рисунок", inverted != drawn)
    check("и меняет именно полярность",
          set(inverted.splitlines()[0]) == {" "})

    check("один и тот же токен рисуется одинаково", Q.render(url) == Q.render(url))
    check("разные токены — разные коды", Q.render(url) != Q.render(url + "X"))

    # --- ожидание: истёкший код сменяется, а не считается отказом ---
    class Qr:
        def __init__(self, outcomes):
            self.url = "tg://login?token=FIRST"
            self.outcomes = list(outcomes)
            self.recreated = 0

        async def wait(self, timeout=None):
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        async def recreate(self):
            self.recreated += 1
            self.url = f"tg://login?token=AGAIN{self.recreated}"

    class Client:
        def __init__(self, qr):
            self.qr = qr
            self.signed_with = None

        async def qr_login(self):
            return self.qr

        async def sign_in(self, password=None):
            self.signed_with = password
            return "вошёл по паролю"

    shown: list[str] = []
    qr = Qr([asyncio.TimeoutError(), "вошёл"])
    client = Client(qr)
    who = await Q.login(client, show=shown.append, ask_password=lambda: "")
    check("истёкший код не роняет вход", who == "вошёл")
    check("а заменяется новым", qr.recreated == 1)
    check("и новый код тоже показан", len(shown) == 2 and shown[0] != shown[1])

    from telethon.errors import SessionPasswordNeededError

    asked = []
    qr2 = Qr([SessionPasswordNeededError(request=None)])
    client2 = Client(qr2)
    who2 = await Q.login(client2, show=lambda code: None,
                         ask_password=lambda: asked.append(1) or "тайна")
    check("двухфакторная доводится до пароля", who2 == "вошёл по паролю")
    check("пароль спросили один раз", asked == [1])
    check("и отдали серверу как есть", client2.signed_with == "тайна")


async def msgextra_regression() -> None:
    """Голоса в опросе задаются номерами, а сервер ждёт байты вариантов — их
    нельзя угадать, надо взять из самого сообщения. Промах здесь означал бы
    голос не за то."""
    import tgx_msgextra as M

    class Thing:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class Poller:
        """Дублёр клиента: опрос с тремя вариантами."""

        async def get_messages(self, peer, ids=None):
            answers = [Thing(option=b"\x00"), Thing(option=b"\x01"), Thing(option=b"\x02")]
            return Thing(media=Thing(poll=Thing(answers=answers)))

    class Fake(M.Extra):
        def __init__(self):
            self.sent = []
            self.client = Poller()

        async def _call(self, request):
            self.sent.append(request)
            return Thing(updates=[])

    fake = Fake()
    got = await fake.vote(None, 5, [2])
    check("проголосовали за названный номер", got["проголосовано"] == [2])
    check("а серверу ушёл байт этого варианта", fake.sent[0].options == [b"\x01"])

    try:
        await Fake().vote(None, 5, [9])
        check("вариант вне списка должен ругаться", False)
    except M.MsgError as exc:
        check("и назвать границы", "вне 1" in str(exc))

    check("отзыв голоса — пустой список",
          (await Fake().retract_vote(None, 5))["голос"] == "отозван")

    # предпросмотр не роняется на пустой странице
    class Empty(M.Extra):
        def __init__(self):
            pass

        async def _call(self, request):
            page = Thing()
            page.__class__.__name__ = "WebPageEmpty"
            return Thing(media=Thing(webpage=page))

    check("пустой предпросмотр — это «нет»",
          (await Empty().link_preview("текст"))["предпросмотр"] == "нет")

    check("закрытый опрос объяснён", "MESSAGE_POLL_CLOSED" in M.HINTS)

    # фильтры вложений: неизвестный вид отвергаем сразу, а не шлём серверу
    check("видов вложений девять", len(M.FILTERS) == 9)
    check("фото среди них", M.FILTERS["photo"] == "InputMessagesFilterPhotos")
    check("«любое» тоже есть", "any" in M.FILTERS)
    try:
        M._filter("шляпа")
        check("неизвестный вид должен ругаться", False)
    except M.MsgError as exc:
        check("и перечислять известные", "photo" in str(exc))

    # ключ рекламы — байты; в командную строку он идёт шестнадцатеричным
    class Ads(M.Extra):
        def __init__(self):
            self.sent = []

        async def _call(self, request):
            self.sent.append(request)
            return Thing(messages=[Thing(random_id=b"\xab\xcd", message="реклама",
                                         button_text="Открыть", can_report=True)])

    ads = Ads()
    rows = await ads.sponsored(None)
    check("ключ отдаётся шестнадцатеричным", rows[0]["ключ"] == "abcd")
    await ads.sponsored_seen("abcd")
    check("и разворачивается обратно в байты", ads.sent[-1].random_id == b"\xab\xcd")

    check("протухшее приглашение объяснено", "INVITE_HASH_EXPIRED" in M.HINTS)

    # название предлагаемой папки лежит внутри самой папки, а не на обёртке —
    # читая с обёртки, получаешь null там, где есть «Unread»
    class Folders(M.Extra):
        def __init__(self):
            pass

        async def _call(self, request):
            return [Thing(filter=Thing(title=Thing(text="Непрочитанные")),
                          description="все новые"),
                    Thing(filter=Thing(title="Простая строка"), description="")]

    rows = await Folders().suggested_folders()
    check("название берётся изнутри папки", rows[0]["папка"] == "Непрочитанные")
    check("и простая строка тоже годится", rows[1]["папка"] == "Простая строка")
    check("описание — с обёртки", rows[0]["описание"] == "все новые")

    # Просмотренное содержимое и прочитанный чат — разные вещи, и отправитель
    # видит второе: пока не сказать отдельно, точка у голосового остаётся. У
    # канала для этого свой метод, и он требует сам канал — вариант из messages
    # адресует сообщение одним id, без чата, и там не годится.
    from telethon.tl import types as T

    fake_private = Fake()
    marked = await fake_private.read_contents(None, [11, 12])
    sent = fake_private.sent[0]
    check("в личном чате зовётся messages-вариант",
          type(sent).__name__ == "ReadMessageContentsRequest"
          and not hasattr(sent, "channel"))
    check("и уходят все названные сообщения", list(sent.id) == [11, 12])
    check("ответ говорит, сколько отмечено", marked["сообщений"] == 2)

    fake_channel = Fake()
    await fake_channel.read_contents(T.InputPeerChannel(channel_id=7, access_hash=9), [5])
    sent = fake_channel.sent[0]
    check("у канала зовётся channels-вариант", hasattr(sent, "channel"))
    check("и канал в запросе тот самый", sent.channel.channel_id == 7)

    try:
        await Fake().read_contents(None, [])
        check("пустой список должен ругаться", False)
    except M.MsgError as exc:
        check("и объяснять, что нужно", "сообщение" in str(exc))


async def webapp_button_regression() -> None:
    """Кнопка, открывающая мини-приложение, — не callback. У Telethon для неё
    нет ветки в click(), и нажатие молча возвращает пустоту: со стороны «нажал,
    и ничего», хотя запрос никуда не уходил. Худший вид поломки — тихий."""
    import tgx_buttons
    import tgx_inline as I

    class Thing:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    def markup(*buttons):
        return Thing(rows=[Thing(buttons=list(buttons))])

    web = tgx_buttons.inline("Открыть", "web_view", url="https://app/x")
    plain = tgx_buttons.inline("Обычная", "callback", data=b"x")

    class Fake(I.Inline):
        def __init__(self, message):
            self.message = message
            self.asked = []

        async def _call(self, request):
            self.asked.append(request)
            return Thing(url="https://signed/app#tgWebAppData=xx")

        async def get_messages(self, peer, ids=None):
            return self.message

        async def get_input_entity(self, who):
            return who

        @property
        def client(self):
            return self

    fake = Fake(Thing(reply_markup=markup(web), sender_id=7))
    got = await fake.press_web_button(None, 1, text="Открыть")
    check("адрес приложения получен", got["адрес"].startswith("https://signed/"))
    check("надпись кнопки названа", got["кнопка"] == "Открыть")
    check("предупреждение о подписи на месте", "не передавайте" in got["осторожно"])
    check("серверу ушёл адрес из кнопки", fake.asked[0].url == "https://app/x")

    # обычную кнопку сюда пускать нельзя — для неё есть message-click
    try:
        await Fake(Thing(reply_markup=markup(plain), sender_id=7)).press_web_button(
            None, 1, text="Обычная")
        check("обычная кнопка должна отвергаться", False)
    except I.InlineError as exc:
        check("и отсылать к message-click", "message-click" in str(exc))

    # ненайденная кнопка перечисляет, что есть — иначе искать наугад
    try:
        await Fake(Thing(reply_markup=markup(web), sender_id=7)).press_web_button(
            None, 1, text="Нет такой")
        check("отсутствующая кнопка должна ругаться", False)
    except I.InlineError as exc:
        check("и показывать список", "Открыть" in str(exc))

    # выбор по ряду и месту, когда надписи нет
    by_place = await Fake(Thing(reply_markup=markup(web), sender_id=7)).press_web_button(
        None, 1, row=0, col=0)
    check("кнопка находится по ряду и месту", by_place["кнопка"] == "Открыть")


def palette_regression() -> None:
    """Список команд окна выведен из дерева разбора — оттуда же, откуда его
    берёт коннектор. Написанный руками второй список однажды разошёлся бы с
    первым, и понять это можно было бы только по жалобе."""
    import tgx_palette

    found = tgx_palette.commands()
    check("команд больше сотни", len(found) > 100)
    check("у каждой есть путь", all(c.path for c in found))
    check("имя начинается с tgx", all(c.name.startswith("tgx ") for c in found))

    names = {" ".join(c.path) for c in found}
    check("окно себя не предлагает", "ui" not in names)
    check("вход по коду тоже", not any(n.startswith("auth") for n in names))
    check("но обычные команды на месте", "dialogs" in names)

    by_name = {c.name: c for c in found}
    simple = by_name.get("tgx dialogs")
    check("у простой команды нет обязательных полей",
          simple is not None and not simple.positional)
    asking = by_name.get("tgx history")
    check("у команды с чатом поле есть",
          asking is not None and any(p["dest"] == "peer" for p in asking.positional))

    # поиск: имя весит больше описания, и совпадение ближе к началу — выше
    hits = sorted(tgx_palette.search(found, "wallpaper"), key=lambda p: -p[0])
    check("поиск по имени находит", hits and "wallpaper" in hits[0][1].name)
    check("несуществующее не находится",
          list(tgx_palette.search(found, "щщщщ-такого-нет")) == [])
    check("пустой запрос отдаёт всё",
          len(list(tgx_palette.search(found, ""))) == len(found))

    # Поля ввода отдают строки, а команды ждут числа. Командная строка приводит
    # их сама при разборе, а палитра разбор обходит — без приведения ломается не
    # у нас, а глубоко внутри: «'>' not supported between int and str» или
    # «struct.error». По такому сообщению до причины не добраться.
    history = by_name["tgx history"]
    check("число приводится к числу",
          tgx_palette.coerce(history, {"limit": "3"})["limit"] == 3)
    check("строка остаётся строкой",
          tgx_palette.coerce(history, {"peer": "durov"})["peer"] == "durov")
    views = by_name["tgx views"]
    check("список чисел приводится поэлементно",
          tgx_palette.coerce(views, {"id": ["5", "6"]})["id"] == [5, 6])
    check("уже готовое число не портится",
          tgx_palette.coerce(history, {"limit": 7})["limit"] == 7)
    try:
        tgx_palette.coerce(history, {"limit": "много"})
        check("негодное значение должно ругаться", False)
    except ValueError as exc:
        check("и называть поле", "limit" in str(exc))


def webapp_dom_regression() -> None:
    """Глаза и руки агента внутри приложения. Ключевое решение — textContent, а
    не innerText: innerText отражает отрисованный текст и в фоновой вкладке
    пуст, а textContent живёт в дереве и есть всегда. Проверку видимости ведём
    обходом предков по вычисляемому стилю — offsetParent и геометрия в невидимой
    вкладке тоже врут."""
    import tgx_webapp as W

    page = W.Host("x", "https://a/b").page()

    # действия внутри приложения объявлены
    for tool in ("page", "elements", "click", "fill", "scroll", "go", "back", "layout",
                 "forward", "reload", "home"):
        check(f"объявлено действие {tool}", f"registerTool('{tool}'" in page)

    # Навигация окна. Из приложения иначе некуда деться: кнопку «назад» рисует
    # само приложение и далеко не всегда, а история браузера внутри есть всегда.
    for control in ("nav-back", "nav-fwd", "nav-reload", "nav-home", "where"):
        check(f"в шапке есть {control}", f'id="{control}"' in page)
    check("адрес внутри приложения показывается", "location.pathname" in page)
    check("начальный адрес запомнен", "const HOME" in page)

    # Ссылки на элементы объявлены до первого использования: snapshot() читает
    # их сразу, и объявление ниже роняло весь скрипт в мёртвой зоне — молча,
    # с единственным следом в консоли браузера.
    body = page[page.index("const frame ="):]
    for name in ("where", "navBack", "HOME"):
        first = body.index(name)
        declared = body.index(f"const {name}") if f"const {name}" in body else 10 ** 9
        check(f"{name} объявлен до использования", declared <= first)

    # не отрисовкозависимые источники
    check("текст берётся из дерева, а не из отрисовки",
          "node.textContent" in page and ".innerText" not in page)
    check("надписи тоже из textContent", "el.textContent" in page)
    check("видимость — обходом предков по стилю",
          "parentElement" in page and "getComputedStyle" in page)
    check("на offsetParent видимость не завязана",
          "offsetParent !== null" not in page)

    # поле заполняется нативным сеттером, иначе React не заметит
    check("значение ставится нативным сеттером", "getOwnPropertyDescriptor" in page)
    check("и шлётся событие input", "new Event('input'" in page)

    # без проводника внутрь не заглянуть — это надо сказать, а не молчать
    check("отказ объяснён происхождением", "одного происхождения" in page)

    # Часть приложений шлёт сообщения на конкретный адрес (web.telegram.org).
    # Мы не он, браузер такое молча выбрасывает, и приложение решает, что
    # запущено вне Telegram: «Environment Error» через 200 мс.
    check("чужой адрес назначения не мешает доставке",
          "window.postMessage = function" in page)
    check("и об этом видно в журнале", "принимаем как своё" in page)

    # Событиям, которые ждут ответа, надо отвечать — иначе приложение висит.
    for kind in ("web_app_request_fullscreen", "web_app_exit_fullscreen",
                 "web_app_check_home_screen", "web_app_invoke_custom_method"):
        check(f"{kind} получает ответ", kind in page)
    check("полноэкранный отвечает своим событием", "fullscreen_changed" in page)

    # Представиться телефоном. Смены платформы в подписанном адресе мало:
    # приложение смотрит и на устройство — касания, угол экрана. Подменять надо
    # до загрузки, иначе поздно: приложение измеряет себя первым делом.
    phone = W.Host("x", "https://a/b", phone=True).page()
    plain = W.Host("x", "https://a/b").page()
    check("по умолчанию ничем не притворяемся", "const AS_PHONE = false" in plain)
    check("а по просьбе — притворяемся", "const AS_PHONE = true" in phone)
    check("подменяются касания", "maxTouchPoints" in phone)
    check("и угол экрана", "angle: 90" in phone)
    check("подмена ставится до загрузки рамки",
          phone.index("pretendPhone(inside()") < phone.index("setInterval(place"))
    check("свой метод отвечает с тем же номером",
          "custom_method_invoked" in page and "req_id: data.req_id" in page)

    # то, чего человек не видит, в вывод попадать не должно
    check("невидимые теги перечислены", "UNSEEN" in page)
    # Скрытое в вывод попадать не должно. Сырой textContent берёт и его: на этом
    # я обжёгся, приняв всегда присутствующий, но невидимый блок «поверни
    # телефон» за состояние приложения — и пять раз искал несуществующую
    # причину. Инструмент отвечал верно, ошибалась проба.
    check("видимость проверяется у каждого узла", "if (!visible(node)) return;" in page)
    for tag in ("SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE"):
        check(f"{tag} отсеивается", tag in page)

    # приложение подаётся по своему пути, иначе его маршрутизатор не сработает
    import urllib.parse

    host = W.Host("x", "https://app.example/bot/simcards/7?a=1#tgWebAppData=z")
    check("рамка идёт по родному пути приложения",
          host.framed() == "/bot/simcards/7?a=1#tgWebAppData=z")
    check("происхождение известно заранее", host.fetcher.origin == "https://app.example")
    check("и закреплено за приложением", host.fetcher.pinned is True)
    check("без проводника адрес остаётся чужим",
          W.Host("x", "https://a/b", through=False).framed() == "https://a/b")

    # У многих приложений путь — просто «/». Оставшись в корне, окно грузило бы
    # в рамку само себя: шапка рисовалась дважды, приложение не появлялось.
    check("страница окна живёт не в корне", W.HOST_PATH.strip("/") != "")
    root_app = W.Host("x", "https://app.example/")
    check("корень отдан приложению", root_app.framed() == "/")
    check("а окно ушло на свой путь", W.HOST_PATH in root_app.url)

    # Точки мостика живут в корне, а адрес окна теперь с путём: приклеивать к
    # нему нельзя, иначе выходит «/__tgx/mcp/ask», которого нет.
    import tgx_windows as N

    check("основа адреса берётся без пути",
          N._root("http://127.0.0.1:900/__tgx/") == "http://127.0.0.1:900")


async def account_regression() -> None:
    """Оформление аккаунта: вкладки профиля, причины жалоб, автосохранение.
    Тонкое место — путать основной и дополнительный адрес нельзя, иначе профиль
    останется без адреса вовсе."""
    import tgx_account as A

    check("вкладок профиля девять", len(A.TABS) == 9)
    check("посты среди них", A.TABS["posts"] == "ProfileTabPosts")
    check("причин жалобы десять", len(A.REPORT_REASONS) == 10)
    check("спам среди них", A.REPORT_REASONS["spam"] == "InputReportReasonSpam")

    # автосохранение сводит три раздела к понятному виду
    class Thing:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class Fake(A.Account):
        def __init__(self, answer):
            self.answer = answer

        async def _call(self, request):
            return self.answer

    settings = Thing(users_settings=Thing(photos=True, videos=True, video_max_size=10485760),
                     chats_settings=Thing(photos=False, videos=False, video_max_size=0),
                     broadcasts_settings=Thing(photos=True, videos=False, video_max_size=0))
    got = await Fake(settings).autosave()
    check("личные разобраны", got["личные"]["фото"] is True)
    check("предел видео в мегабайтах", got["личные"]["видео до, МБ"] == 10)
    check("нулевой предел не показываем", got["группы"]["видео до, МБ"] is None)

    # деликатный контент: без аргумента спрашиваем, с аргументом ставим
    quiz = Thing(sensitive_enabled=True, sensitive_can_change=True)
    shown = await Fake(quiz).sensitive(None)
    check("статус деликатного читается", shown["деликатный контент"] == "показывать")
    check("и видно, можно ли менять", shown["можно менять"] is True)

    check("непонятная вкладка объяснена", "USERNAME_INVALID" in A.HINTS)


def proxy_regression() -> None:
    """Приложение подаётся с нашего адреса — иначе его нельзя ни прочитать, ни
    нажать. Переписывание адресов тут — самое хрупкое место, и каждая из этих
    проверок стоит поломки, которую я на живом приложении и увидел."""
    import tgx_proxy as P

    check("адрес превращается в путь",
          P.to_path("https://h/a/b?q=1") == "/x/https/h/a/b?q=1")
    check("и обратно", P.from_path("/x/https/h/a/b?q=1") == "https://h/a/b?q=1")

    # якорь: в нём приезжают подписанные данные запуска, и без него приложение
    # останавливается на «Telegram initData is missing»
    check("якорь сохраняется",
          P.to_path("https://h/wv#tgWebAppData=xy") == "/x/https/h/wv#tgWebAppData=xy")
    check("на сервер якорь не уходит",
          P.from_path("/x/https/h/wv#tgWebAppData=xy") == "https://h/wv")

    for bad in ("/нет", "/x/ftp/h/a", "/x/https/"):
        try:
            P.from_path(bad)
            check(f"путь «{bad}» должен отвергаться", False)
        except ValueError:
            check(f"путь «{bad}» отвергнут", True)

    # абсолютные адреса
    check("обычный уводится",
          b'"/x/https/cdn/a.js"' in P.rewrite(b'"https://cdn/a.js"', ""))
    check("в стилях тоже",
          b"(/x/https/f/g.woff)" in P.rewrite(b"(https://f/g.woff)", ""))
    got = P.rewrite(b'"https:\\/\\/a.b\\/c\\/d"', "")
    check("экранированный не разваливается", b"\\/\\/" not in got.replace(b'"', b""))
    check("и остаётся экранированным", b"\\/x\\/https\\/a.b\\/c\\/d" in got)

    # пути от корня
    rooted = P.rewrite_rooted(b'src="/assets/a.js"', "https://w.me")
    check("корневой путь уводится на приложение", b'"/x/https/w.me/assets/a.js"' in rooted)
    check("протокол-относительный не трогаем",
          P.rewrite_rooted(b'src="//cdn/x"', "https://w.me") == b'src="//cdn/x"')
    check("уже наш путь не трогаем",
          P.rewrite_rooted(b'src="/x/https/w.me/a"', "https://w.me")
          == b'src="/x/https/w.me/a"')

    # заголовки, которые нельзя пересылать
    for header in ("content-security-policy", "x-frame-options", "content-length",
                   "server", "date", "access-control-allow-origin"):
        check(f"{header} не пересылается", header in P.DROP_RESPONSE)

    # скрипт-перехватчик
    check("подставляется происхождение", "__APP_ORIGIN__" in P.HOOK)
    check("вебсокеты возвращаются на настоящий сервер", "function back(" in P.HOOK)

    # Приложение может строить адрес, приклеивая поддомен к текущему хосту:
    # «alectryon.walletbot.me» у себя дома и «alectryon.127.0.0.1:51805» у нас.
    # Такое браузер не разбирает вовсе — fetch падает до сети, а Wallet уходил
    # в init_failed.
    check("склейка поддомена с нашим хостом чинится", "function unglue(" in P.HOOK)
    check("и служба возвращается в свой дом", "APP_HOST" in P.HOOK)
    check("и по верной схеме", "'wss:' : 'ws:'" in P.HOOK)

    # происхождение закрепляется: иначе виджет поддержки внутри приложения
    # уводит запасной путь к себе, и приложение встаёт белым экраном
    fetcher = P.Fetcher()
    check("по умолчанию не закреплено", fetcher.pinned is False)
    fetcher.origin, fetcher.pinned = "https://app", True
    check("закреплённое не меняется ответами", fetcher.origin == "https://app")
    for hooked in ("window.fetch", "XMLHttpRequest.prototype.open", "window.Worker"):
        check(f"перехвачен {hooked}", hooked in P.HOOK)
    check("служебный работник обезврежен", "serviceWorker" in P.HOOK)

    html = P._inject(b"<html><head><title>x</title></head>", "https://w.me")
    check("скрипт встаёт первым в head", html.index(b"<script>") < html.index(b"<title>"))
    check("и знает происхождение", b'"https://w.me"' in html)
    check("без head всё равно встаёт", P._inject(b"<div>x</div>", "https://w").startswith(b"<script>"))


def windows_registry_regression() -> None:
    """Реестр окон — единственное, что связывает поднявшую окно команду и того,
    кто про него спрашивает: процессы разные, общей памяти нет. Ошибиться в
    проверке живости значит вычистить рабочее окно."""
    import os

    import tgx_windows as W

    check("свой процесс жив", W._alive(os.getpid()))
    check("нулевой pid — не процесс", not W._alive(0))
    check("отрицательный тоже", not W._alive(-5))
    check("не-число не процесс", not W._alive("нет"))
    # процесс 1 существует и чужой: отказ в праве послать сигнал — это «жив»
    check("чужой процесс считается живым", W._alive(1))

    saved = W._load()
    try:
        W._save([])
        try:
            W.find()
            check("без окон должно ругаться", False)
        except W.WindowError as exc:
            check("и подсказывать, чем их поднять", "inline run" in str(exc))

        mine = os.getpid()
        W._save([{"имя": "а", "вид": "х", "адрес": "http://127.0.0.1:1/", "pid": mine},
                 {"имя": "а", "вид": "х", "адрес": "http://127.0.0.1:2/", "pid": mine},
                 {"имя": "б", "вид": "х", "адрес": "http://127.0.0.1:3/", "pid": mine}])
        check("живые окна видны", len(W.listing()) == 3)
        try:
            W.find()
            check("выбор из нескольких должен ругаться", False)
        except W.WindowError as exc:
            check("совпавшие имена показаны с адресами",
                  "а (http://127.0.0.1:1/)" in str(exc))
            check("а уникальное — без адреса", "б," in str(exc) or str(exc).endswith("б"))
        try:
            W.find("а")
            check("одинаковые имена должны ругаться", False)
        except W.WindowError as exc:
            check("и требовать адрес", "назовите адрес" in str(exc))
        check("по адресу находится однозначно",
              W.find("http://127.0.0.1:2/")["адрес"] == "http://127.0.0.1:2/")
        check("уникальное имя находится", W.find("б")["имя"] == "б")

        W._save([{"имя": "мёртвое", "вид": "х", "адрес": "http://127.0.0.1:9/", "pid": 999999}])
        check("мёртвая запись выбрасывается", W.listing() == [])

        # наружу ходить нельзя: окна живут только на своей машине
        try:
            W._http("https://example.org/mcp/snapshot")
            check("чужой адрес должен отвергаться", False)
        except W.WindowError as exc:
            check("и объяснять почему", "127.0.0.1" in str(exc))
    finally:
        W._save(saved)

    check("страница получает голос", "registerTool" in W.BRIDGE_JS)
    check("и умеет слать состояние", "setState" in W.BRIDGE_JS)
    check("поручения забираются опросом", "/mcp/pending" in W.BRIDGE_JS)
    # Ждать надо на сервере, а не по таймеру: браузер душит таймеры в фоновой
    # вкладке вплоть до одного срабатывания в минуту, и окно отвечало пустотой
    # просто потому, что на него не смотрели.
    check("таймерного опроса больше нет", "setInterval(poll" not in W.BRIDGE_JS)
    check("спрашиваем снова сразу после ответа", "forever()" in W.BRIDGE_JS)


def window_bridge_regression() -> None:
    """Поручение ждёт ответа, а не отправки: «нажал» без результата — отчёт о
    намерении, по которому агент не может судить, что вышло."""
    import threading

    import tgx_windows as W

    bridge = W.Bridge()
    bridge.push_tools([{"name": "press", "description": "жать"}])
    check("действия видны", [t["name"] for t in bridge.tools] == ["press"])
    bridge.push_state({"кнопка": "Отправить"})
    check("состояние видно", bridge.state["кнопка"] == "Отправить")

    # страница забирает поручение и отвечает — как это делает браузер
    def page():
        for _ in range(100):
            jobs = bridge.take_pending()
            for job in jobs:
                bridge.push_result(job["ticket"], {"нажато": job["args"].get("что")})
            if jobs:
                return
            __import__("time").sleep(0.01)

    threading.Thread(target=page, daemon=True).start()
    got = bridge.ask("press", {"что": "главную"}, timeout=3)
    check("ответ вернулся, а не подтверждение отправки", got == {"нажато": "главную"})
    check("выполненное поручение из очереди убрано", bridge.pending == [])

    # Ожидание на сервере: пустая очередь держит запрос, появление будит сразу.
    import time as _time

    started = _time.monotonic()
    check("пустая очередь ждёт, а не отвечает сразу",
          bridge.take_pending(wait=0.3) == [] and _time.monotonic() - started >= 0.25)

    def later():
        _time.sleep(0.1)
        bridge.ask_nowait = None
        with bridge._lock:
            bridge.pending.append({"ticket": "9", "tool": "x", "args": {}})
        bridge.arrived.set()

    threading.Thread(target=later, daemon=True).start()
    started = _time.monotonic()
    got_jobs = bridge.take_pending(wait=3.0)
    check("появившееся поручение будит ожидание", len(got_jobs) == 1)
    check("и будит сразу, а не по сроку", _time.monotonic() - started < 1.0)
    check("и результат не копится", bridge.results == {})

    # никто не отвечает — говорим об этом, а не висим молча
    try:
        bridge.ask("press", {}, timeout=0.3)
        check("молчание должно кончаться ошибкой", False)
    except W.WindowError as exc:
        check("и называть вероятную причину", "окно закрыли" in str(exc))


def webapp_host_regression() -> None:
    """Мини-приложение ждёт вокруг себя хозяина: шлёт «я готов» и ждёт ответов.
    Голая вкладка им не является, поэтому окно рисуем сами. Проверяем, что
    страница отвечает по протоколу и не выдумывает ответов там, где их нет."""
    import json
    import urllib.request

    import tgx_webapp as W

    got = []
    host = W.Host("проба", 'https://app.example/x?k=1&t="кавычка"',
                  on_data=got.append)
    where = host.start()
    try:
        check("окно поднялось на локальном адресе", where.startswith("http://127.0.0.1:"))
        page = urllib.request.urlopen(where, timeout=5).read().decode()
        check("окно отвечает по своему пути", W.HOST_PATH in where)

        check("рамка идёт по родному пути приложения", 'src="/x?k=1' in page)
        check("кавычка в адресе экранирована", '&quot;' in page and 't="кавычка"' not in page)
        check("амперсанд тоже", "k=1&amp;t=" in page)

        # хозяин обязан отвечать на то, что приложение спрашивает первым
        for kind in ("web_app_ready", "web_app_request_theme", "web_app_request_viewport",
                     "web_app_setup_main_button", "web_app_data_send", "web_app_close"):
            check(f"страница знает {kind}", kind in page)
        check("ответ уходит строкой, а не объектом", "JSON.stringify({eventType" in page)

        # чего у нас нет — отказываем вслух, а не молчим
        check("оплату не изображаем", "web_app_open_invoice" in page)
        check("и говорим почему", "только в настоящем Telegram" in page)
        check("номер телефона не отдаём", "web_app_request_phone" in W.REFUSED)
        check("камеры нет", "web_app_open_scan_qr_popup" in W.REFUSED)

        check("тема тёмная, как окно вокруг", W.THEME["bg_color"] == "#121212")
        check("в теме есть всё, что спрашивают", len(W.THEME) >= 12)

        # Точки мостика живут в корне, а адрес окна — с путём: берём основу,
        # ровно как это делает `tgx_windows._root`.
        import tgx_windows as N

        root = N._root(where)

        # данные из приложения доходят до терминала
        urllib.request.urlopen(urllib.request.Request(
            root + "/sent", data="привет".encode()), timeout=5)
        check("присланное сохранено", host.received == ["привет"])
        check("и отдано наружу", got == ["привет"])

        # просьба закрыться поднимает флаг, по которому команда заканчивается
        check("до просьбы окно ждёт", not host.closed.is_set())
        urllib.request.urlopen(urllib.request.Request(
            root + "/closed", data=b""), timeout=5)
        check("просьба закрыться услышана", host.closed.is_set())
        check("и ожидание кончается сразу", host.wait(0.1) is True)

        # запрет встраивания надо показать словами, а не белым прямоугольником
        check("отказ объяснён", "отказалось открываться в рамке" in page)
        check("и назван обходной путь", "Открыть вкладкой" in page)
        check("тишина — единственный признак", "let heard" in page)
    finally:
        host.stop()


async def takeout_only_regression() -> None:
    """Часть списков сервер отдаёт только внутри выгрузки: он считает их
    персональными данными, а не состоянием. Просить человека открыть режим
    экспорта ради списка покинутых каналов — странно, поэтому открываем сами."""
    import tgx_chanadmin as C
    import tgx_contacts as K

    check("требование выгрузки объяснено у каналов",
          "выгрузк" in C.HINTS["TAKEOUT_REQUIRED"])
    check("и у контактов", "выгрузк" in K.MORE_HINTS["TAKEOUT_REQUIRED"])
    check("пауза названа защитой, а не поломкой",
          "защита" in C.HINTS["TAKEOUT_INIT_DELAY"])

    # оба места обязаны снимать пустую метку перед открытием — иначе
    # выгрузка не начнётся из-за b'' в сессии
    for name, text in (("каналы", open("bin/tgx_chanadmin.py").read()),
                       ("контакты", open("bin/tgx_contacts.py").read())):
        check(f"{name}: метка сессии снимается перед выгрузкой", "_tidy()" in text)
        check(f"{name}: выгрузка закрывается сама", "finalize=True" in text)


def contacts_more_regression() -> None:
    """Ссылку «добавь меня» сервер отдаёт готовой. Собирать её из токена значит
    однажды собрать неправильно: в настоящем токене есть вторая половина после
    двоеточия, и без неё ссылка не работает."""
    import tgx_contacts as K

    text = open("bin/tgx_contacts.py").read()
    check("ссылка берётся из ответа, а не собирается",
          'getattr(result, "url", None)' in text and "t.me/contact/{token}" not in text)

    check("разрядов «часто пишете» восемь",
          len([n for n in ("correspondents", "bots", "inline", "groups", "channels",
                           "calls", "forwards", "apps")]) == 8)
    check("номер объяснён международным видом",
          "+7" in K.MORE_HINTS["PHONE_NUMBER_INVALID"])


def stories_more_regression() -> None:
    """У правки истории отсутствие поля значит «не трогать», а не «стереть»."""
    import tgx_stories as S

    check("правка знает про неизменённое", "STORY_NOT_MODIFIED" in S.MORE_HINTS)
    check("альбом с чужим номером объяснён", "ALBUM_ID_INVALID" in S.MORE_HINTS)
    text = open("bin/tgx_stories.py").read()
    check("caption передаётся как есть, а не через or",
          "caption=caption," in text)
    check("эфир честно говорит, что смотреть его нечем",
          "видео терминал не покажет" in text)


async def chanadmin_regression() -> None:
    """Управление каналом: вкладки профиля, доля партнёра, объяснения ошибок,
    которые сервер даёт мимо сути."""
    import tgx_bots as B
    import tgx_chanadmin as C

    check("вкладок профиля девять", len(C.TABS) == 9)
    check("посты среди них", C.TABS["posts"] == "ProfileTabPosts")
    check("подарки тоже", "gifts" in C.TABS)

    # PEER_ID_INVALID здесь значит не «нет чата», а «нельзя писать от чужого имени»
    peer_hint = C.HINTS["PEER_ID_INVALID"]
    check("двусмысленность PEER_ID_INVALID объяснена", "и когда" in peer_hint)
    check("и сказано, у кого выбор бывает", "анонимных" in peer_hint)
    check("требование выгрузки объяснено", "выгрузк" in C.HINTS["TAKEOUT_REQUIRED"])

    # доля партнёра считается в тысячных — легко перепутать с процентами
    class Fake(B.Shop):
        def __init__(self):
            self.sent = []

        async def _call(self, request):
            self.sent.append(request)

        async def _bot(self, bot):
            return bot

    got = await Fake().referrals("b", 150)
    check("тысячные переводятся в проценты", got["доля партнёра"] == "15%")
    check("бессрочная программа так и подписана", got["срок"] == "бессрочно")

    for bad in (-1, 1001):
        try:
            await Fake().referrals("b", bad)
            check(f"доля {bad} должна ругаться", False)
        except B.BotError as exc:
            check(f"доля {bad} отвергнута с объяснением", "тысячных" in str(exc))

    # превью принимают только публичный адрес — локальный путь надо отвергнуть
    try:
        B.Shop._media("/tmp/картинка.png")
        check("локальный файл в превью не пускаем", False)
    except B.BotError as exc:
        check("и сказано почему", "публичный адрес" in str(exc))
    check("ролик распознаётся по расширению",
          type(B.Shop._media("https://a/b.mp4")).__name__ == "InputMediaDocumentExternal")
    check("картинка тоже",
          type(B.Shop._media("https://a/b.jpg")).__name__ == "InputMediaPhotoExternal")


def groups_regression() -> None:
    """Обычная группа адресуется голым числом — единственное место в схеме, где
    так. Перепутать легко, а сервер отвечает невнятным CHAT_ID_INVALID."""
    import tgx_groups as G

    class Thing:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    check("chat_id берётся из chat_id", G.chat_id_of(Thing(chat_id=42)) == 42)
    check("и из id, когда chat_id нет", G.chat_id_of(Thing(id=7)) == 7)

    supergroup = Thing(channel_id=5, id=5)
    try:
        G.chat_id_of(supergroup)
        check("супергруппу сюда пускать нельзя", False)
    except G.GroupError as exc:
        check("и сказано, куда идти", "channel-" in str(exc))

    try:
        G.chat_id_of(Thing())
        check("пустое должно ругаться", False)
    except G.GroupError:
        check("пустое ругается", True)

    check("действий набора больше десятка", len(G.ACTIONS) >= 12)
    check("отмена набора есть", G.ACTIONS["cancel"] == "SendMessageCancelAction")
    check("доля выполненного только у загрузок",
          "SendMessageTypingAction" not in G.WITH_PROGRESS
          and "SendMessageUploadDocumentAction" in G.WITH_PROGRESS)
    check("одиночную группу не завести", "USERS_TOO_FEW" in G.HINTS)
    check("и объяснено почему", "в одиночку" in G.HINTS["USERS_TOO_FEW"])


async def peer_ambiguity_regression() -> None:
    """Название своего чата может совпасть с чужим адресом: «PLOMBIR» — это и
    мой канал, и посторонний @Plombir. Глобальный поиск отдавал постороннего, и
    сообщение ушло бы не туда. Свои чаты должны выигрывать спор."""
    import tgx

    class Dialog:
        def __init__(self, name, entity):
            self.name, self.entity = name, entity

    class Client:
        def __init__(self):
            self.asked = []

        async def get_entity(self, value):
            self.asked.append(value)
            return f"глобально:{value}"

        def iter_dialogs(self, limit=None):
            async def gen():
                for d in (Dialog("PLOMBIR", "мой канал"),
                          Dialog("AllCrew Cockpit", "мой форум")):
                    yield d
            return gen()

    client = Client()
    got = await tgx.resolve_peer(client, "PLOMBIR")
    check("своё название выигрывает у чужого адреса", got == "мой канал")
    check("и до глобального поиска дело не дошло", client.asked == [])

    client = Client()
    got = await tgx.resolve_peer(client, "durov")
    check("адрес в нижнем регистре идёт глобально", got == "глобально:durov")

    client = Client()
    got = await tgx.resolve_peer(client, "@PLOMBIR")
    check("собачка означает адрес, а не название", got == "глобально:@PLOMBIR")

    client = Client()
    got = await tgx.resolve_peer(client, "-100123")
    check("число остаётся числом", got == "глобально:-100123")
    check("и передаётся числом, а не строкой", client.asked[0] == -100123)

    client = Client()
    got = await tgx.resolve_peer(client, "allcrew cockpit")
    check("регистр в названии не важен", got == "мой форум")


async def self_peer_regression() -> None:
    """«me» — это переписка с собой («Избранное»), а не чужой чат, внутри названия
    которого есть «me». В коннекторе MCP адрес доходил до поиска по куску названия
    и совпадал с «Merlin Global. Денежные переводы в Израиле»: заметка агента
    уходила в посторонний канал. Тихое попадание не туда опаснее отказа, поэтому
    правило адресации теперь одно на все поверхности — `tgx.resolve_peer`."""
    import tgx
    import tgx_mcp
    from telethon.tl.types import Channel, User
    from tgx_tui import Chat, TelegramBackend

    me_entity = User(id=777000777, is_self=True, first_name="Александр")
    merlin = Channel(id=1700811690, title="Merlin Global. Денежные переводы в Израиле",
                     photo=None, date=None, broadcast=True)
    notes = Channel(id=5001, title="Заметки", photo=None, date=None, megagroup=True)
    notes_long = Channel(id=5002, title="Заметки о работе", photo=None, date=None, megagroup=True)

    class Dialog:
        def __init__(self, entity, name):
            self.entity, self.name = entity, name

    class Client:
        """Отвечает только на точное значение — как Telethon: «me» значит себя."""

        def __init__(self):
            self.asked = []

        async def get_entity(self, value):
            self.asked.append(value)
            if str(value).lower() in ("me", "self"):
                return me_entity
            raise ValueError(f'Cannot find any entity corresponding to "{value}"')

        def iter_dialogs(self, limit=None):
            async def gen():
                for entity in (merlin, notes_long, notes):
                    yield Dialog(entity, entity.title)
            return gen()

    class Backend:
        _kind = TelegramBackend._kind
        _can_post = staticmethod(TelegramBackend._can_post)

        def __init__(self):
            self.client, self.me = Client(), me_entity

        async def dialogs(self, limit=None):
            # «Заметки о работе» стоит раньше «Заметок»: поиск по куску названия
            # отдавал первое совпадение, а значит — не тот чат.
            return [Chat(id=merlin.id, name=merlin.title, kind="channel", entity=merlin),
                    Chat(id=notes_long.id, name=notes_long.title, kind="group", entity=notes_long),
                    Chat(id=notes.id, name=notes.title, kind="group", entity=notes, unread=7),
                    Chat(id=4330416518, name="AllCrew Cockpit", kind="group", username="allcrew")]

    fake = Backend()
    saved = (tgx_mcp._backend, list(tgx_mcp._chats_cache), set(tgx_mcp.ALLOWED_PEERS))
    try:
        tgx_mcp._backend, tgx_mcp._chats_cache, tgx_mcp.ALLOWED_PEERS = fake, [], set()

        chat = await tgx_mcp.resolve("me")
        check("«me» в коннекторе — переписка с собой",
              chat.id == me_entity.id and chat.kind == "user")
        check("а не посторонний канал с «me» внутри названия", "Merlin" not in chat.name)
        check("и спрошено именно о себе", fake.client.asked == ["me"])

        for alias in ("self", "@me", "ME"):
            check(f"«{alias}» ведёт туда же", (await tgx_mcp.resolve(alias)).id == me_entity.id)

        exact = await tgx_mcp.resolve("Заметки")
        check("точное название важнее куска названия", exact.id == notes.id)
        check("и чат берётся из своего списка, со всеми сведениями", exact.unread == 7)

        check("@адрес из списка чатов разрешается без сети",
              (await tgx_mcp.resolve("@allcrew")).id == 4330416518)
        check("id, напечатанный самим коннектором, остаётся тем же чатом",
              (await tgx_mcp.resolve("1700811690")).id == merlin.id)

        tgx_mcp.ALLOWED_PEERS = {"allcrew"}
        refused = ""
        try:
            await tgx_mcp.resolve("me")
        except tgx_mcp.TgxError as exc:
            refused = str(exc)
        check("список TGX_MCP_PEERS закрывает и «Избранное»", "вне списка" in refused)
        tgx_mcp.ALLOWED_PEERS = {"me"}
        check("а «me» в списке — открывает его",
              (await tgx_mcp.resolve("me")).id == me_entity.id)
    finally:
        tgx_mcp._backend, tgx_mcp._chats_cache, tgx_mcp.ALLOWED_PEERS = saved

    # Та же адресация в командной строке — это её правило коннектор и зовёт.
    class CliClient(Client):
        async def get_entity(self, value):
            self.asked.append(value)
            if str(value).lower() in ("me", "self"):
                return "я сам"
            return f"глобально:{value}"

    for alias in ("me", "self", "@me", "ME"):
        client = CliClient()
        got = await tgx.resolve_peer(client, alias)
        check(f"в командной строке «{alias}» — тоже переписка с собой",
              got == "я сам" and client.asked == ["me"])


def markdown_to_blocks_regression() -> None:
    """Форма текста внутри блока выяснена опытом на живом сервере: строка даёт
    TextPlain, массив — TextConcat, {"type": "bold", …} — TextBold, узлы
    вкладываются. Привычная по обычным сообщениям пара text+entities здесь не
    принимается вовсе, поэтому переводчик обязан собирать именно дерево."""
    import tgx_rich as R

    check("голый текст остаётся строкой", R.inline_text("просто") == "просто")

    bold = R.inline_text("**жирный**")
    check("жирное — узел", bold == {"type": "bold", "text": "жирный"})

    mixed = R.inline_text("а **б** в")
    check("смесь становится массивом", isinstance(mixed, list) and len(mixed) == 3)
    check("части идут по порядку", mixed[0] == "а " and mixed[2] == " в")

    link = R.inline_text("[текст](https://example.org)")
    check("ссылка несёт адрес", link["url"] == "https://example.org")
    check("и подпись", link["text"] == "текст")

    code = R.inline_text("`x = 1`")
    check("код — узел без разбора внутри", code == {"type": "code", "text": "x = 1"})
    check("внутри кода разметка не ищется",
          R.inline_text("`**не жирный**`")["text"] == "**не жирный**")

    check("звёздочка в слове не курсив", R.inline_text("2*3*4") == "2*3*4")
    nested = R.inline_text("**[ссылка](https://a.b)**")
    check("узлы вкладываются", nested["type"] == "bold" and nested["text"]["type"] == "url")

    # блоки
    doc = R.blocks_from_markdown(
        "# Раз\n\nабзац\n\n## Два\n\n- пункт\n- ещё\n\n```py\nx=1\n```\n\n---\n\n> цитата")
    kinds = [b["type"] for b in doc]
    check("заголовки, абзац, список, код, черта, цитата",
          kinds == ["heading", "paragraph", "heading", "list", "pre", "divider", "blockquote"])
    check("первый заголовок крупнее", doc[0]["size"] == 1 and doc[2]["size"] == 2)
    check("в списке два пункта", len(doc[3]["items"]) == 2)
    check("у кода сохранён язык", doc[4]["language"] == "py")
    check("код не склеивается в строку", doc[4]["text"] == "x=1")

    # соседние строки — один абзац, пустая строка их разделяет
    two = R.blocks_from_markdown("первая\nвторая\n\nтретья")
    check("перенос внутри абзаца не рвёт его", len(two) == 2)
    check("строки склеиваются пробелом", two[0]["text"] == "первая вторая")

    # вложение
    with_video = R.blocks_from_markdown("![](tg://video?id=b)", attachments={"b": __file__})
    check("ссылка на видео даёт видеоблок", with_video[0]["type"] == "video")
    check("и цепляет файл", "_upload" in with_video[0])
    no_file = R.blocks_from_markdown("![](tg://photo?id=c)")
    check("без файла блок всё равно собирается", no_file[0]["type"] == "photo")
    check("но ничего не цепляет", "_upload" not in no_file[0])

    check("пустая разметка даёт пустой список", R.blocks_from_markdown("\n\n  \n") == [])


def blocks_media_regression() -> None:
    """Ссылка attach:// лежит в поле, названном по типу блока. Пока её искали
    только в document, у видеоблока имя выходило пустым — и в форму уезжало поле
    без имени, на что сервер отвечал 400 с пустым телом. Ошибку в таком виде
    не прочесть, поэтому проверяем обе стороны: и сборку, и разбор."""
    from pathlib import Path

    import tgx_rich as R

    here = Path(__file__)

    video = R.media_block("video", "banner", source=str(here))
    check("тип блока — видео", video["type"] == "video")
    check("ссылка лежит в поле по имени типа",
          video["video"]["media"] == "attach://banner")
    check("вложенный тип тоже видео", video["video"]["type"] == "video")
    check("файл прицеплен к блоку", video["_upload"] == here)

    photo = R.media_block("photo", "cover")
    check("фотография собирается так же", photo["photo"]["media"] == "attach://cover")
    check("без файла ничего не цепляем", "_upload" not in photo)

    for bad, why in (("document", "документ идёт своим блоком"),
                     ("audio", "звук блоком не кладётся")):
        try:
            R.media_block(bad, "x")
            check(f"{why}: должно ругаться", False)
        except R.RichError as exc:
            check(f"{why}: сказано, что годится", "video" in str(exc))

    # блоки проходят общую проверку
    R.check_blocks([video, {"type": "paragraph", "text": "рядом"}])
    check("видеоблок принимается проверкой", True)

    # и разбор на отправке находит ссылку по типу блока
    uploads = {}
    for block in [dict(video)]:
        source = block.pop("_upload", None)
        holder = block.get(block.get("type") or "")
        name = str(holder.get("media", "")).removeprefix("attach://")
        uploads[name] = source
    check("имя поля формы не пустое", list(uploads) == ["banner"])

    # ошибка про tg://video теперь называет рабочий путь целиком
    hint = R.SEND_HINTS["RICH_MESSAGE_PHOTO_INVALID"]
    check("подсказка ведёт к блокам", "--blocks" in hint and "attach://" in hint)


def media_label_regression() -> None:
    """Сообщение без подписи не должно быть пустой строкой. Стикер, голосовое,
    фотография без текста — в ленте они выглядели одинаково никак, и читать её
    было невозможно."""
    import tgx as T
    from telethon.tl import types

    class Msg:
        def __init__(self, media=None, message=""):
            self.media, self.message = media, message
            self.id, self.date, self.sender = 1, None, None

    def doc(*attrs, size=0, mime=""):
        return types.MessageMediaDocument(document=types.Document(
            id=1, access_hash=1, file_reference=b"", date=None, mime_type=mime,
            size=size, dc_id=1, attributes=list(attrs)))

    check("без вложения ничего не выдумываем", T.media_label(Msg()) == "")

    sticker = doc(types.DocumentAttributeSticker(
        alt="🔥", stickerset=types.InputStickerSetEmpty()))
    check("стикер виден со своим эмодзи", T.media_label(Msg(sticker)) == "[стикер 🔥]")

    voice = doc(types.DocumentAttributeAudio(duration=63, voice=True))
    check("голосовое показывает длину", T.media_label(Msg(voice)) == "[голосовое 1:03]")

    song = doc(types.DocumentAttributeAudio(duration=200, voice=False,
                                            performer="Кто-то", title="Что-то"))
    check("у музыки видно исполнителя", "Кто-то — Что-то" in T.media_label(Msg(song)))

    circle = doc(types.DocumentAttributeVideo(duration=10, w=240, h=240,
                                              round_message=True))
    check("кружок отличается от видео", T.media_label(Msg(circle)) == "[кружок 0:10]")

    plain = doc(types.DocumentAttributeFilename(file_name="отчёт.pdf"), size=2202009)
    check("у файла видно имя и вес", T.media_label(Msg(plain)) == "[файл отчёт.pdf 2.1 МБ]")

    nameless = doc(size=0)
    check("без имени и веса скобки не пустуют", T.media_label(Msg(nameless)) == "[файл]")

    poll = types.MessageMediaPoll(
        poll=types.Poll(id=1, hash=0,
                        question=types.TextWithEntities(text="Идём?", entities=[]),
                        answers=[]),
        results=types.PollResults())
    check("у опроса виден вопрос", T.media_label(Msg(poll)) == "[опрос: Идём?]")

    # текст всегда важнее подписи вложения
    captioned = T.msg_to_obj(Msg(sticker, message="подпись"))
    check("подпись не затирается описанием", captioned["text"] == "подпись")
    check("но вложение всё равно названо", captioned["media"] == "[стикер 🔥]")
    bare = T.msg_to_obj(Msg(sticker))
    check("без подписи в тексте оказывается вложение", bare["text"] == "[стикер 🔥]")


def service_label_regression() -> None:
    """Служебное сообщение — тоже сообщение. Без разбора `action` в ленте и в
    выгрузке на его месте оставалась пустая строка: кто вступил, что закрепили,
    за что списали звёзды — всё одинаково никак."""
    import tgx as T
    import tgx_format as F
    import tgx_tui as U
    from datetime import datetime, timezone
    from telethon.tl import types

    # Главная гарантия: ни одно действие этого слоя не остаётся без слов.
    # requirements разрешают две версии Telethon, CI гоняет обе — значит
    # проверка держит оба набора действий, а не тот, что стоял при написании.
    actions = sorted(n for n in dir(types) if n.startswith("MessageAction"))
    check("действий в слое больше пятидесяти", len(actions) > 50)
    silent, broken = [], []
    for name in actions:
        cls = getattr(types, name)
        bare = cls.__new__(cls)               # без полей: сервер их тоже не всегда шлёт
        try:
            if not F.service_label(bare):
                silent.append(name)
        except Exception:
            broken.append(name)
    if silent or broken:                      # чтобы падение было с именами, а не «не равно»
        print(f"  молчат: {silent[:8]}   падают: {broken[:8]}")
    check("каждое действие слоя читается словами", not silent)
    check("пустое действие никого не ломает", not broken)

    # Запасной вид — транслит с имени типа — нужен в бою, чтобы действие из
    # нового слоя не пропало. Но держать его в выпуске незачем: requirements
    # поднимают потолок Telethon нарочно и вместе с CI, так что здесь это
    # напоминание дать новому действию русское имя, а не поломка.
    nameless = [n for n in actions
                if n.replace("MessageAction", "") not in F.SERVICE_ACTIONS]
    if nameless:
        print(f"  вне таблицы, читаются транслитом: {nameless}")
    check("на этом слое все действия названы по-русски", not nameless)

    check("обычному сообщению ярлык не выдумывается", F.service_label(None) == "")

    # Подробности важнее названия типа: без них «тема изменена» ничего не говорит.
    check("видно новое название чата",
          F.service_label(types.MessageActionChatEditTitle(title="Проектная"))
          == "[название: «Проектная»]")
    check("одного добавленного не называют числом",
          F.service_label(types.MessageActionChatAddUser(users=[5])) == "[добавлен в чат]")
    check("нескольких добавленных считают",
          F.service_label(types.MessageActionChatAddUser(users=[5, 6, 7]))
          == "[в чат добавлено: 3]")
    check("тему закрыли, а не просто изменили",
          F.service_label(types.MessageActionTopicEdit(closed=True)) == "[тема закрыта]")
    check("переименование темы видно",
          "«Багов нет»" in F.service_label(types.MessageActionTopicEdit(title="Багов нет")))

    # Длительность: час звонка не должен выглядеть как «60:00».
    check("у звонка видно длину",
          F.service_label(types.MessageActionPhoneCall(call_id=1, duration=83))
          == "[звонок: 1:23]")
    check("пропущенный видеозвонок назван пропущенным",
          F.service_label(types.MessageActionPhoneCall(
              call_id=1, video=True, reason=types.PhoneCallDiscardReasonMissed()))
          == "[видеозвонок: пропущен]")
    check("час разговора — с часами",
          F.service_label(types.MessageActionGroupCall(
              call=types.InputGroupCall(id=1, access_hash=1), duration=3600))
          == "[групповой звонок: 1:00:00]")

    # Деньги приходят в минимальных единицах, и делить их на сто можно не везде.
    check("звёзды не делятся на сто",
          F.service_label(types.MessageActionPaymentSent(currency="XTR", total_amount=50))
          == "[оплачено: 50 звёзд]")
    check("доллары делятся",
          F.service_label(types.MessageActionPaymentSent(currency="USD", total_amount=1250))
          == "[оплачено: 12.5 USD]")
    check("иены не делятся",
          F.service_label(types.MessageActionPaymentSent(currency="JPY", total_amount=500))
          == "[оплачено: 500 JPY]")
    check("цена платных сообщений видна",
          F.service_label(types.MessageActionPaidMessagesPrice(stars=15))
          == "[платные сообщения: 15 звёзд]")

    check("выключенный таймер — это не «0 с»",
          F.service_label(types.MessageActionSetMessagesTTL(period=0))
          == "[таймер удаления выключен]")
    check("включённый таймер — словами",
          F.service_label(types.MessageActionSetMessagesTTL(period=86400))
          == "[таймер удаления: 1 д]")
    check("своё служебное сообщение сервера печатается как есть",
          F.service_label(types.MessageActionCustomAction(message="Платёж проверен"))
          == "[Платёж проверен]")

    # Действие из будущего слоя: тип Telethon ещё не знает, строка всё равно есть.
    class MessageActionSomethingBrandNew:
        pass

    future = F.service_label(MessageActionSomethingBrandNew())
    check("незнакомое действие читается именем", future == "[something brand new]")

    # Лента и выгрузка: раньше здесь был пустой text.
    date = datetime(2026, 11, 11, tzinfo=timezone.utc)
    pinned = types.MessageService(id=7, peer_id=types.PeerChat(1), date=date,
                                  action=types.MessageActionPinMessage())
    row = T.msg_to_obj(pinned)
    check("служебное больше не пустая строка", row["text"] == "[закреплено сообщение]")
    check("и лежит отдельным полем", row["service"] == "[закреплено сообщение]")
    check("вложения у него нет", row["media"] is None)

    plain = types.Message(id=8, peer_id=types.PeerChat(1), date=date, message="просто текст")
    plain_row = T.msg_to_obj(plain)
    check("обычному сообщению поле не дописывают", plain_row["service"] is None)
    check("и текст его не трогают", plain_row["text"] == "просто текст")

    # Полноэкранный клиент берёт те же слова — иначе CLI и TUI расходятся.
    framed = U.service_label(types.MessageActionPinMessage())
    check("в ленте TUI то же самое, но без скобок", framed == "— закреплено сообщение —")
    check("по-русски, а не chat add user",
          "add user" not in U.service_label(types.MessageActionChatAddUser(users=[1, 2])))


async def inline_regression() -> None:
    """Инлайн-бот отдаёт разнородные результаты: у одних заголовок, у других
    только вложение. Печатать надо всё, но без пустых полей — иначе список
    из тридцати гифок превращается в простыню из null."""
    import tgx_inline as I

    class Thing:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    gif = I._describe(Thing(id="gif1", type="gif", document=Thing(), title=None))
    check("вид результата виден", gif["вид"] == "gif")
    check("вложение названо по-русски", gif["вложение"] == "документ")
    check("пустых полей нет", "заголовок" not in gif and "описание" not in gif)

    page = I._describe(Thing(id="a2", type="article", title="Заголовок",
                             description="Пояснение", url="https://example.org"))
    check("заголовок попадает в вывод", page["заголовок"] == "Заголовок")
    check("адрес тоже", page["адрес"] == "https://example.org")
    check("несуществующего вложения не выдумываем", "вложение" not in page)

    # меню вложений: типы чатов должны читаться словами
    check("личные чаты названы", I.WHERE["PM"] == "в личных чатах")
    check("каналы названы", I.WHERE["Broadcast"] == "в каналах")

    # адрес мини-приложения подписан сессией — предупреждение обязано быть
    sent = []

    class Fake(I.Inline):
        def __init__(self):
            pass

        async def _call(self, request):
            sent.append(request)
            return Thing(url="https://app.example/x?hash=секрет")

        async def get_input_entity(self, who):
            return who

        @property
        def client(self):
            return self

    got = await Fake().web_app("bot")
    check("адрес возвращается", got["адрес"].startswith("https://"))
    check("предупреждение о подписи на месте", "не передавайте" in got["осторожно"])
    check("боковое меню запрошено явно", sent[0].from_side_menu is True)
    check("выдуманного срока жизни нет", "живёт секунд" not in got)

    check("протухшие результаты объяснены сроком годности",
          "протухли" in I.HINTS["INLINE_RESULT_EXPIRED"])
    check("отсутствие приложения отсылает к BotFather",
          "BotFather" in I.HINTS["URL_INVALID"])

    # Платформа выбирается: многие приложения рисуют себя по-разному на
    # телефоне и на настольном клиенте, а иные показывают заглушку.
    check("платформ несколько", len(I.PLATFORMS) >= 4)
    check("настольная среди них", "tdesktop" in I.PLATFORMS)
    check("телефонные тоже", "android" in I.PLATFORMS and "ios" in I.PLATFORMS)


async def safety_regression() -> None:
    """Жалоба идёт по меню сервера: причины меняются, зашивать их к себе —
    значит устареть. Варианты приходят байтами, а в терминал их надо отдать
    строкой и принять обратно ровно теми же байтами."""
    import base64
    import tgx_safety as S

    class Thing:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    sent = []

    class Fake(S.Safety):
        def __init__(self, answer):
            self.answer = answer

        async def _call(self, request):
            sent.append(request)
            return self.answer

    menu = Thing(title="За что?", options=[
        Thing(text="Спам", option=b"\x09"), Thing(text="Другое", option=b"a")])
    menu.__class__.__name__ = "ReportResultChooseOption"
    shown = await Fake(menu).report(None, [1])
    check("меню показано словами сервера", shown["шаг"] == "За что?")
    check("вариантов столько, сколько прислали", len(shown["варианты"]) == 2)
    key = shown["варианты"][0]["ключ"]
    check("ключ пригоден для командной строки", key.isalnum() or "-" in key or "_" in key)
    check("ключ разворачивается в те же байты",
          base64.urlsafe_b64decode(key + "==") == b"\x09")
    check("первый шаг ничего не выбирает", sent[0].option == b"")

    sent.clear()
    await Fake(menu).report(None, [1], option=key)
    check("выбранный вариант уходит байтами", sent[0].option == b"\x09")

    done = Thing()
    done.__class__.__name__ = "ReportResultReported"
    check("отправленная жалоба так и называется",
          (await Fake(done).report(None, [1], option=key))["жалоба"] == "отправлена")

    # полоска над чатом — это ответ сервера, а не украшение
    bar = Thing(report_spam=True, block_contact=True, add_contact=False,
                charge_paid_message_stars=5, phone_country="IL")
    settings = await Fake(Thing(settings=bar)).peer_settings(None)
    check("поднятые признаки названы", len(settings["полоска"]) == 2)
    check("платное сообщение видно", settings["платное сообщение"] == "5 звёзд")
    check("страна номера видна", settings["номер из"] == "IL")

    quiet = await Fake(Thing(settings=Thing())).peer_settings(None)
    check("обычный собеседник так и подписан", quiet["полоска"] == ["обычный собеседник"])


def notify_regression() -> None:
    """Тишина у Telegram — это отметка времени, а не «сколько часов молчать».
    Отсюда две ловушки: незаглушённое приходит нулём, который становится
    началом эпохи, а «навсегда» — датой на краю тридцатидвухбитного времени."""
    import tgx_notify as N
    from datetime import datetime, timedelta, timezone

    check("ноль — это не тишина", N._when(0) is None)
    check("начало эпохи — тоже не тишина",
          N._when(datetime(1970, 1, 1, tzinfo=timezone.utc)) is None)
    check("вышедший срок больше не тишина",
          N._when(datetime.now(timezone.utc) - timedelta(hours=1)) is None)
    check("край времени называем словом", N._when(N.FOREVER) == "навсегда")
    ahead = datetime.now(timezone.utc) + timedelta(hours=2)
    check("будущее показываем датой", N._when(ahead).startswith(str(ahead.year)))

    # разбор срока: и словами, и числами с единицей
    now = datetime.now(timezone.utc)
    check("выключение — это отсутствие срока", N.mute_until("off") is None)
    check("пустое — тоже", N.mute_until("") is None)
    check("навсегда упирается в край времени",
          int(N.mute_until("forever").timestamp()) == N.FOREVER)
    two = N.mute_until("2h")
    check("два часа считаются от сейчас", 7100 < (two - now).total_seconds() < 7300)
    check("минуты понимаются", 1700 < (N.mute_until("30m") - now).total_seconds() < 1900)
    check("дни понимаются", 258000 < (N.mute_until("3d") - now).total_seconds() < 260000)
    check("голое число — это секунды", 590 < (N.mute_until("600") - now).total_seconds() < 610)

    try:
        N.mute_until("послезавтра")
        check("непонятный срок должен ругаться", False)
    except N.NotifyError as exc:
        check("непонятный срок объяснён примерами", "30m" in str(exc) and "forever" in str(exc))

    check("уже обработанная заявка объяснена",
          "уже обработана" in N.HINTS["HIDE_REQUESTER_MISSING"])


async def digest_regression() -> None:
    """Сводка по чату: длинное пересказать, короткое взять как есть. Лишний
    вызов к серверу за пересказом двух слов — это время и лимит частоты."""
    import tgx_ai as A

    class Msg:
        def __init__(self, mid, text):
            self.id, self.text, self.sender_id, self.sender = mid, text, 7, None

    calls = []

    class FakeReader(A.Reader):
        def __init__(self):
            pass

        async def summarize(self, peer, message_id, *, lang="", tone=""):
            calls.append(message_id)
            return {"пересказ": f"кратко про {message_id}"}

    long_text = "слово " * 100
    messages = [Msg(1, long_text), Msg(2, "ага"), Msg(3, ""), Msg(4, long_text)]
    out = await FakeReader().digest(None, messages, long_at=400)

    check("пустое сообщение в сводку не идёт", out["сообщений"] == 3)
    check("пересказаны только длинные", out["пересказано"] == 2)
    check("к серверу ходили только за длинными", calls == [1, 4])
    check("короткое осталось текстом", out["лента"][1]["текст"] == "ага")
    check("длинное стало пересказом", "кратко про 1" in out["лента"][0]["пересказ"])

    # если сервер не смог — это видно в ленте, а не роняет всю сводку
    class Broken(FakeReader):
        async def summarize(self, peer, message_id, *, lang="", tone=""):
            raise A.AIError("сервер отказался")

    hurt = await Broken().digest(None, [Msg(1, long_text)], long_at=400)
    check("отказ сервера не роняет сводку", hurt["сообщений"] == 1)
    check("и виден на своём месте", "сервер отказался" in hurt["лента"][0]["пересказ"])


def triage_regression() -> None:
    """Непрочитанное разбираем числами: в терминале нет бокового зрения."""
    import tgx_triage as T

    class Thing:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    long_body = "а" * 300
    brief = T.Triage._brief(Thing(id=5, message=long_body, date=1786542005,
                                  from_id=Thing(user_id=7)))
    check("длинный текст обрезается", len(brief["текст"]) == 161)
    check("и обрыв помечен многоточием", brief["текст"].endswith("…"))
    check("отправитель вынут из вложенного поля", brief["от"] == 7)
    check("число разворачивается в дату", brief["когда"].startswith("2026-08-12"))

    short = T.Triage._brief(Thing(id=6, message="  две\nстроки  ", date=None, from_id=None))
    check("перевод строки не ломает строку ленты", short["текст"] == "две строки")
    check("отсутствие даты — это отсутствие", short["когда"] is None)

    check("считаем десять видов вложений", len(T.COUNTED) == 10)
    check("скрытое время прочтения объяснено как взаимное",
          "взаимно" in T.HINTS["USER_PRIVACY_RESTRICTED"])


def takeout_regression() -> None:
    """Выгрузка спотыкается о пустой признак в сессии: b'' — это не None, и
    Telethon считает, что выгрузка идёт, а сервер такое даже не упакует.
    Проверяем, что метку снимаем и настоящий признак не трогаем."""
    import tgx_takeout as T

    class Session:
        def __init__(self, value):
            self.takeout_id = value

    class Client:
        def __init__(self, value):
            self.session = Session(value)

    empty = T.Takeout(Client(b""))
    check("пустые байты не считаются выгрузкой", empty._tidy() is None)
    check("и метка снимается", empty.client.session.takeout_id is None)

    blank = T.Takeout(Client(""))
    check("пустая строка тоже", blank._tidy() is None)

    real = T.Takeout(Client(12345))
    check("настоящий признак остаётся", real._tidy() == 12345)
    check("и в сессии не меняется", real.client.session.takeout_id == 12345)

    clean = T.Takeout(Client(None))
    check("отсутствие признака — это отсутствие", clean._tidy() is None)

    # подсказка про паузу должна объяснять, что это защита, а не поломка
    hint = T.HINTS["TAKEOUT_INIT_DELAY"]
    check("подсказка про паузу говорит, что делать", "подтвердите" in hint.lower())


def chatx_regression() -> None:
    """Даты приходят то числом, то датой — в вывод должны попадать одинаково."""
    import tgx_chatx as X
    from datetime import datetime, timezone

    check("число разворачивается в дату",
          X._when(1786542005) == "2026-08-12T13:40:05+00:00")
    check("дата приводится к UTC",
          X._when(datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)) == "2026-01-02T03:04:05+00:00")
    check("нуля не бывает", X._when(0) is None)
    check("пустоту не выдумываем", X._when(None) is None)
    check("сутки названы сутками", X.TTL_NAMES[86400] == "сутки")


def direct_bot_regression() -> None:
    """createBot — не замена BotFather: бота заводит бот-управляющий, и без
    выданного ему права сервер отвечает MANAGER_PERMISSION_MISSING. А токен и
    команды вообще спрашивает только сам бот. Это должно быть видно в коде."""
    import tgx_bots as B

    check("имя без bot на конце не проходит",
          "bot" in B.BOT_HINTS.get("USERNAME_INVALID", ""))
    check("занятый адрес объяснён", "занят" in B.BOT_HINTS["USERNAME_OCCUPIED"])
    check("продажу на Fragment называем", "Fragment" in B.BOT_HINTS["USERNAME_PURCHASE_AVAILABLE"])
    check("предел числа ботов объяснён", "BOTS_TOO_MUCH" in B.BOT_HINTS)

    doc = B.Direct.__doc__ or ""
    check("в описании сказано про управляющего", "управляющ" in doc)
    check("и про то, что часть вызовов — для бота", "USER_BOT_REQUIRED" in doc)


def rich_render_regression() -> None:
    """A received rich message is an Instant-View block tree — it has to become
    readable terminal text, not a bare "unsupported media" chip."""
    from telethon.tl import types

    import tgx_rich

    message = types.RichMessage(
        blocks=[
            types.PageBlockHeading1(text=types.TextPlain("Заголовок")),
            types.PageBlockParagraph(text=types.TextConcat([
                types.TextPlain("обычный "),
                types.TextBold(types.TextPlain("жирный")),
                types.TextPlain(" и "),
                types.TextUrl(types.TextPlain("ссылка"), "https://x.io", 0),
            ])),
            types.PageBlockList(items=[
                types.PageListItemText(text=types.TextPlain("раз")),
                types.PageListItemText(text=types.TextPlain("два")),
            ]),
            types.PageBlockDivider(),
            types.PageBlockBlockquote(text=types.TextPlain("цитата"), caption=types.TextEmpty()),
        ],
        photos=[], documents=[], rtl=False, part=False,
    )
    caption = types.PageCaption(types.TextPlain("Сравнение"), types.TextEmpty())
    message.blocks.extend([
        types.PageBlockSlideshow([types.PageBlockPhoto(i, caption) for i in [4, 7]], caption),
        types.PageBlockButtonRow([types.PageButton(types.TextPlain("Релиз"), types.InlineButtonTypeUrl("https://example.org"))]),
    ])
    blocks = tgx_rich.block_info(message)
    check("карусель сохраняет порядок фото", [b["photo_id"] for b in blocks[-2]["items"]] == ["4", "7"])
    rendered = str(tgx_rich.render_message(message))
    check("видны карусель и ссылка кнопки", "[карусель: 2]" in rendered and "[Релиз] https://example.org" in rendered)
    check("headings are marked as headings", "# Заголовок" in rendered)
    check("inline styles survive into the text", "жирный" in rendered and "ссылка" in rendered)
    check("list items each get their own line", "• раз" in rendered and "• два" in rendered)
    check("a quote gets its bar", "▌ цитата" in rendered)
    check("a divider is drawn", "─────" in rendered)
    check("blocks are separated by blank lines", "\n\n" in rendered)

    # Блок, которого отрисовщик не знает, рисуется пустотой — и сообщение молча
    # теряет кусок, без всякого следа. Перебираем все блоки слоя, чтобы такой не
    # завёлся: их число растёт вместе со слоем, а requirements разрешают две
    # версии Telethon, и CI гоняет обе.
    names = sorted(n for n in dir(types) if n.startswith("PageBlock"))
    check("блоков в слое больше тридцати", len(names) > 30)
    probe = types.TextPlain("проба")
    plain_item = types.PageListItemText(text=probe)
    numbered = types.PageListOrderedItemText(num="1", text=probe)
    mute = []
    for name in names:
        block = getattr(types, name).__new__(getattr(types, name))
        for field, value in (("text", probe), ("title", probe), ("caption", probe),
                             ("name", "якорь"), ("url", "https://x.io"),
                             ("rows", []), ("blocks", [])):
            if not hasattr(block, field):
                setattr(block, field, value)
        if not hasattr(block, "items"):
            block.items = [numbered if "Ordered" in name else plain_item]
        holder = types.RichMessage.__new__(types.RichMessage)
        holder.blocks = [block]
        if not tgx_rich.render_message(holder).plain.strip():
            mute.append(name.replace("PageBlock", ""))
    if mute:
        print(f"  рисуются пустотой: {mute}")
    check("каждый блок слоя что-то рисует", not mute)


def article_regression() -> None:
    """Markdown must land on the narrow tag set Telegraph accepts — and the token
    that can edit every published page is a credential like any other."""
    import tgx_article

    nodes = tgx_article.markdown_to_nodes(
        "# Заголовок\n\n## Подзаголовок\n\nАбзац с **жирным** и [ссылкой](https://x.io).\n\n"
        "- раз\n- два\n\n1. первый\n2. второй\n\n> цитата\n> продолжение\n\n```\ncode\n```\n\n---\n\n"
        "![кот](https://x.io/cat.png)")
    tags = [n["tag"] for n in nodes]
    check("markdown maps onto Telegraph's tags",
          tags == ["h3", "h4", "p", "ul", "ol", "blockquote", "pre", "hr", "p"])
    check("# is h3 and ## is h4 — Telegraph has no h1/h2", tags[0] == "h3" and tags[1] == "h4")
    paragraph = nodes[2]["children"]
    kinds = [n["tag"] for n in paragraph if isinstance(n, dict)]
    check("inline bold and links survive", kinds == ["b", "a"])
    check("quoted lines are joined", nodes[5]["children"] == ["цитата продолжение"])
    check("images become img nodes",
          nodes[8]["children"][0]["attrs"]["src"] == "https://x.io/cat.png")

    probe = fresh(OUT / "telegraph-probe.json")
    original = tgx_article.token_path
    tgx_article.token_path = lambda: probe
    try:
        tgx_article.save_account({"access_token": "abcd1234567890efgh", "short_name": "tgx"})
        check("the telegraph token file is 0600", oct(probe.stat().st_mode)[-3:] == "600")
        check("the token is masked when shown", tgx_article.mask("abcd1234567890efgh") == "abcd…efgh")
        probe.unlink()
        refused = False
        try:
            tgx_article.create_page("Заголовок", "текст")     # no account: must not touch the network
        except tgx_article.ArticleError as exc:
            refused = "аккаунт" in str(exc)
        check("publishing without an account explains what to do", refused)
    finally:
        tgx_article.token_path = original


def video_regression() -> None:
    """A video must go out as a video. Without hachoir, Telethon cannot read its
    duration or dimensions and falls back to a 1×1 stub — which Telegram then
    shows as a plain file attachment."""
    import importlib.util
    import shutil
    import subprocess

    from telethon import utils

    import tgx_media

    check("hachoir is installed — that is what fills duration and size",
          importlib.util.find_spec("hachoir") is not None)
    if shutil.which("ffmpeg") is None:
        return
    clip = OUT / "clip.mp4"
    subprocess.run(["ffmpeg", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25", "-t", "2",
                    "-pix_fmt", "yuv420p", "-y", str(clip)], capture_output=True, timeout=60)
    attributes, mime = utils.get_attributes(str(clip), supports_streaming=True)
    video = next((a for a in attributes if type(a).__name__ == "DocumentAttributeVideo"), None)
    check("telethon describes it as a video", video is not None and mime == "video/mp4")
    check("with real duration and dimensions, not a 1×1 stub",
          video is not None and video.duration >= 1 and video.w == 640 and video.h == 360)
    check("streaming stays on", video is not None and video.supports_streaming)
    poster = tgx_media.poster_frame(clip)
    check("a cover frame is extracted", poster is not None and poster.stat().st_size > 500)


def folder_and_paging_regression() -> None:
    """Folders are mostly built from categories ("all groups"), not from explicit
    peer lists — filtering on include_peers alone hides nearly everything."""
    from tgx_tui import Chat, Folder, merge_chats

    groups = Folder(id=1, title="группы", groups=True)
    check("category folder catches groups", groups.matches(Chat(id=1, name="", kind="group")))
    check("category folder skips channels", not groups.matches(Chat(id=2, name="", kind="channel")))

    mixed = Folder(id=2, title="mixed", include=frozenset({5}), exclude=frozenset({6}), groups=True)
    check("explicit include beats the categories", mixed.matches(Chat(id=5, name="", kind="user")))
    check("explicit exclude beats everything", not mixed.matches(Chat(id=6, name="", kind="group")))

    unread_only = Folder(id=3, title="unread", groups=True, exclude_read=True)
    check("unread-only folder hides read chats", not unread_only.matches(Chat(id=7, name="", kind="group")))
    check("unread-only folder keeps unread ones", unread_only.matches(Chat(id=8, name="", kind="group", unread=2)))

    people = Folder(id=4, title="contacts", contacts=True)
    check("contacts and strangers are told apart",
          people.matches(Chat(id=9, name="", kind="user", contact=True))
          and not people.matches(Chat(id=10, name="", kind="user")))

    old = [Chat(id=1, name="a", unread=1), Chat(id=2, name="b")]
    merged = merge_chats(old, [Chat(id=1, name="a!", unread=0), Chat(id=3, name="c")])
    check("background page keeps the open chat object", merged[0] is old[0] and merged[0].name == "a!")
    check("background page adds the missing chats", any(c.id == 3 for c in merged))


async def viewed_contents_regression() -> None:
    """Открыть вложение и отметить его просмотренным — разные вещи.

    Прочитанный чат вторую не заменяет: `send_read_acknowledge` двигает границу
    прочитанного, а точка у голосового у отправителя гаснет от другого запроса.
    Полноэкранный клиент умел открыть кружок и ничего об этом не сказать — с
    той стороны выходило «получено и проигнорировано».
    """
    from tgx_tui import Chat, DemoBackend, TelegramBackend

    sent = []

    class Client:
        async def __call__(self, request):
            sent.append(request)
            return None

    backend = TelegramBackend.__new__(TelegramBackend)
    backend.client = Client()
    await backend.mark_contents_viewed(Chat(id=7, name="проба"), 42)
    check("клиент говорит серверу о просмотре", len(sent) == 1)
    check("и именно про это сообщение", list(sent[0].id) == [42])
    check("в личном чате — вариант без канала", not hasattr(sent[0], "channel"))

    from telethon.tl import types as T

    sent.clear()
    channel = Chat(id=8, name="канал", kind="channel",
                   entity=T.InputPeerChannel(channel_id=8, access_hash=1))
    await backend.mark_contents_viewed(channel, 5)
    check("у канала — свой вариант запроса", hasattr(sent[0], "channel"))

    # Демо никому не пишет, но и падать не должно: иначе v и o роняли бы
    # клиент на демо-данных, где отправителя попросту нет.
    await DemoBackend().mark_contents_viewed(Chat(id=1, name="демо"), 1)
    check("в демо отметка безвредна", True)


async def preview_cache_regression() -> None:
    """Previews must come from the cache, and interrupted downloads must not
    leave a zero-byte file that makes the same message refetch on every open."""
    from tgx_tui import Chat, TelegramBackend

    backend = TelegramBackend.__new__(TelegramBackend)
    backend._raw, backend._paths, backend.client = {}, {}, None
    cache = fresh(OUT / "cache-probe")
    cache.mkdir(parents=True, exist_ok=True)
    chat = Chat(id=7, name="probe")

    good = cache / "7_42.jpg"
    good.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
    partial = cache / "7_42.part"
    partial.write_bytes(b"")

    found = await backend.thumbnail(chat, 42, cache)
    check("cached preview is reused, not refetched", found == good)
    check("interrupted download is cleaned up", not partial.exists())
    check("path is remembered in memory", backend._paths.get((7, 42, False)) == good)

    unusable = cache / "7_44.bin"
    unusable.write_bytes(b"not an image at all")
    check("undrawable file yields no preview", await backend.thumbnail(chat, 44, cache) is None)

    import tgx_media

    truncated = cache / "broken.png"
    truncated.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40)   # header only, no pixels
    check("corrupt image never reaches the renderer", tgx_media.make_widget(truncated) is None)
    check("that verdict is remembered too", backend._paths.get((7, 44, False)) is None)

    stale = cache / "7_43.download"
    stale.write_bytes(b"")
    try:
        await backend.thumbnail(chat, 43, cache)   # no client: fails after the cleanup
    except Exception:
        pass
    check("stale partial of a missing preview is removed", not stale.exists())


async def eager_task_regression() -> None:
    """A real terminal run installs asyncio's eager task factory (textual/app.py).

    Under it, `create_task` runs the coroutine synchronously, which used to break
    Telethon's send/receive loops and hang the UI at "connecting…".  Lock in that
    `plain_task_factory()` undoes it — headless run_test() alone never sees this.
    """
    loop = asyncio.get_running_loop()
    loop.set_task_factory(asyncio.eager_task_factory)
    ran: list[str] = []

    async def probe() -> None:
        ran.append("eager")

    loop.create_task(probe())
    check("eager task factory runs coroutines synchronously", ran == ["eager"])

    plain_task_factory()
    ran.clear()
    task = loop.create_task(probe())
    check("plain_task_factory() restores deferred tasks", ran == [])
    await task


def file_type_regression() -> None:
    """A cached JPEG named `.thumb` gets a dynamic UTI on macOS and `open` fails
    silently — every cached file must carry its real extension."""
    import tgx_media

    probe = OUT / "suffix-probe.thumb"
    probe.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
    fixed = tgx_media.with_real_suffix(probe)
    check("cached files get their real extension", fixed.suffix == ".jpg")
    fixed.unlink(missing_ok=True)
    check("failed opens are reported, not swallowed",
          tgx_media.open_external(Path("/nonexistent/tgx-probe.jpg")) is not None)


def media_probe_regression() -> None:
    """Терминал, не сказавший размер окна, гасит превью — а не весь `tgx ui`.

    `import textual_image.widget` зовёт `get_cell_size()` прямо на уровне модуля,
    а та делит пиксельную ширину окна на число колонок. В pty, которому никто не
    задал `TIOCSWINSZ` (запуск из скрипта, демо под запись), обе величины нули —
    импорт вылетает `ZeroDivisionError`. Это не `ModuleNotFoundError`, поэтому он
    проходил сквозь `available()` и `probe()` и уносил с собой весь запуск.
    Живой pty отсюда не поднять, так что импорт подменён: проверяется ровно то,
    что из `available()` не вылетает ничего, кроме False.
    """
    import importlib.abc
    import importlib.util

    import tgx_media

    WIDGET = "textual_image.widget"

    class Boom(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        """Загрузчик, который валит импорт `WIDGET` заданной ошибкой."""

        def __init__(self, error: BaseException) -> None:
            self.error = error

        def find_spec(self, name, path=None, target=None):
            return importlib.util.spec_from_loader(name, self) if name == WIDGET else None

        def create_module(self, spec):
            return None

        def exec_module(self, module):
            raise self.error

    def attempt(error: BaseException) -> tuple[str, bool, str, str]:
        """Что скажут available()/probe()/missing(), когда импорт падает так.

        Первым — то, что вылетело из них наружу (пусто, если ничего). Ловим это
        здесь, чтобы регрессия стала красной проверкой с текстом ошибки, а не
        оборванным на середине прогоном.
        """
        tgx_media._MISSING.clear()
        tgx_media._BROKEN = False
        for name in [n for n in sys.modules if n == WIDGET or n.startswith(WIDGET + ".")]:
            del sys.modules[name]          # иначе импорт возьмёт готовый модуль
        finder = Boom(error)
        sys.meta_path.insert(0, finder)
        try:
            return "", tgx_media.available(), tgx_media.probe("auto"), tgx_media.missing()
        except BaseException as exc:
            return repr(exc), True, "", ""
        finally:
            sys.meta_path.remove(finder)

    saved = {n: m for n, m in sys.modules.items() if n.startswith("textual_image")}
    was_missing, was_broken = set(tgx_media._MISSING), tgx_media._BROKEN
    try:
        leak, alive, where, absent = attempt(ZeroDivisionError("division by zero"))
        check(f"молчащий терминал ничем не стреляет из available() {leak}".strip(), not leak)
        check("он гасит превью, а не весь tgx ui", alive is False)
        check("probe() в этом случае отвечает off", where == "off")
        check("ставить при этом нечего — пакеты в совете не поминаются", absent == "")

        leak, alive, _, absent = attempt(ModuleNotFoundError("No module named 'PIL'", name="PIL"))
        check("а ненайденный пакет по-прежнему назван по имени",
              not leak and alive is False and absent == "PIL")
    finally:
        sys.modules.update(saved)
        tgx_media._MISSING.clear()
        tgx_media._MISSING.update(was_missing)
        tgx_media._BROKEN = was_broken
    check("после подмены превью снова на месте", tgx_media.available())


def thumbnail_choice_regression() -> None:
    """A preview must download a thumbnail — never the full-size photo."""
    from telethon.tl import types

    from tgx_tui import TelegramBackend

    class FakeMessage:
        media = None

    photo = types.Photo(
        id=1, access_hash=1, file_reference=b"", date=None, dc_id=2, has_stickers=False, video_sizes=[],
        sizes=[
            types.PhotoStrippedSize(type="i", bytes=b"\x01\x02"),
            types.PhotoSize(type="s", w=90, h=60, size=1200),
            types.PhotoSize(type="m", w=320, h=213, size=14000),
            types.PhotoSizeProgressive(type="y", w=1280, h=853, sizes=[200000]),
        ],
    )
    message = FakeMessage()
    message.media = types.MessageMediaPhoto(photo=photo)
    chosen = TelegramBackend._pick_thumb(message)
    check("photo preview picks a thumbnail, not the original", chosen is not None and chosen.w == 320)

    # The full-size view must ask for something Telethon's _get_thumb accepts:
    # a PhotoSizeProgressive *object* is rejected there and silently yields None.
    from telethon.client.downloads import DownloadMethods

    full_choice = TelegramBackend._pick_thumb(message, full=True)
    resolved = DownloadMethods._get_thumb(photo.sizes, full_choice)
    check("full-size view resolves to a real size", resolved is not None and getattr(resolved, "w", 0) >= 320)

    progressive_only = FakeMessage()
    progressive_only.media = types.MessageMediaPhoto(photo=types.Photo(
        id=2, access_hash=1, file_reference=b"", date=None, dc_id=2, has_stickers=False, video_sizes=[],
        sizes=[types.PhotoSizeProgressive(type="y", w=1280, h=853, sizes=[200000])]))
    choice = TelegramBackend._pick_thumb(progressive_only, full=True)
    resolved = DownloadMethods._get_thumb(progressive_only.media.photo.sizes, choice)
    check("progressive-only photo still resolves", resolved is not None)

    voice = types.Document(id=2, access_hash=1, file_reference=b"", date=None, mime_type="audio/ogg",
                           size=999, dc_id=2, attributes=[], thumbs=[])
    message2 = FakeMessage()
    message2.media = types.MessageMediaDocument(document=voice)
    check("audio has no preview", TelegramBackend._pick_thumb(message2) is None)


def shadowed_method_regression() -> None:
    """Python keeps only the last definition, so a method written twice in one class
    loses its earlier body without a word. Шесть живых реализаций из TelegramBackend
    однажды так и лежали мёртвыми внутри DemoBackend — их перекрывали offline-заглушки
    ниже. Чистый `ast` по исходникам: без интерфейса и без сети."""
    import ast

    def shadowed(source: str) -> list[str]:
        """Имена, объявленные в теле класса дважды, если хотя бы одно из них — метод."""
        found: list[str] = []
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.ClassDef):
                continue
            where: dict[str, list[int]] = {}
            methods: set[str] = set()
            for stmt in node.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names = [stmt.name]
                    methods.add(stmt.name)
                elif isinstance(stmt, ast.Assign):
                    names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
                elif (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
                      and stmt.value is not None):
                    names = [stmt.target.id]
                else:
                    continue
                for name in names:
                    where.setdefault(name, []).append(stmt.lineno)
            found += [f"{node.name}.{name} (строки {', '.join(str(n) for n in lines)})"
                      for name, lines in where.items() if len(lines) > 1 and name in methods]
        return found

    # Сначала о самой проверке: она должна ловить подделку, иначе тихо станет пустой.
    check("проверка затенения находит дубликат в образце",
          shadowed("class C:\n    def a(self): ...\n    def a(self): ...\n") != [])

    offenders: list[str] = []
    for module in sorted((Path(__file__).resolve().parent).glob("*.py")):
        offenders += [f"{module.name}: {hit}" for hit in shadowed(module.read_text())]
    for hit in offenders:
        print(f"   затенено: {hit}")
    check("ни один класс в bin/*.py не объявляет метод дважды", not offenders)


async def layer_233_regression() -> None:
    """Слой 233 (Telethon 1.46) сменил два вызова так, что старый падает до сети.

    `channels.toggleForum` получил обязательное `sidebar`, а вывод подарка берёт
    временный пароль вместо проверки SRP. Обе ветки проверяются на установленном
    слое — CI гоняет все, что разрешает requirements.txt, — а новые команды на
    старом слое обязаны отказать словами, не дойдя до сети.
    """
    import inspect

    from telethon.tl import functions, types

    import tgx_bots
    import tgx_contacts
    import tgx_forum
    import tgx_pay
    import tgx_transcribe

    new_layer = tgx_forum.sidebar_supported()
    request = tgx_forum.toggle_forum_request(types.InputChannel(1, 2), True, tabs=True)
    check("включение форума собирается на этом слое", bytes(request) != b"")
    check("боковая панель уходит только туда, где она есть",
          ("sidebar" in request.to_dict()) == new_layer)

    sent: list = []

    class Client:
        """Отвечает ровно тем, чего ждёт вызов, и запоминает запросы."""

        async def get_input_entity(self, peer):
            return types.InputPeerChannel(1, 2)

        async def get_entity(self, peer):
            return types.Channel(id=1, title="x", photo=types.ChatPhotoEmpty(), date=None,
                                 forum=True, **({"forum_sidebar": True} if new_layer else {}))

        async def __call__(self, request):
            sent.append(request)
            name = type(request).__name__
            if name == "GetPasswordRequest":
                return types.account.Password(
                    new_algo=types.PasswordKdfAlgoUnknown(),
                    new_secure_algo=types.SecurePasswordKdfAlgoUnknown(),
                    secure_random=b"", has_password=True)
            if name == "GetTmpPasswordRequest":
                return types.account.TmpPassword(tmp_password=b"tmp", valid_until=0)
            if name == "GetStarGiftWithdrawalUrlRequest":
                return types.payments.StarGiftWithdrawalUrl(url="https://fragment.com/x")
            if name == "GetTranscriptionLangsRequest":
                return ["ru", "en"]
            if name == "GetCurrencyRatesRequest":
                return types.payments.CurrencyRates(rates=[types.CurrencyRate("USD", 1.0)])
            if name == "ExportNoPaidMessagesTokenRequest":
                return types.ExportedNoPaidMessagesToken(token="t", url="https://t.me/x?t=t")
            return True

    async def run() -> None:
        forum = tgx_forum.Forum(Client())
        await forum.set_tabs("чат", True)
        last = sent[-1].to_dict()
        check("вкладки включаются", last["tabs"] is True and last["enabled"] is True)
        if new_layer:
            check("переключение вкладок не гасит боковую панель", last["sidebar"] is True)
            await forum.set_sidebar("чат", False)
            check("боковая панель выключается сама по себе",
                  sent[-1].to_dict()["sidebar"] is False)
        else:
            refused = ""
            try:
                await forum.set_sidebar("чат", True)
            except tgx_forum.ForumError as exc:
                refused = str(exc)
            check("на старом слое боковая панель отказывает словами", "1.46" in refused)

        # Вывод подарка: пароль считает SRP, его здесь подменяем — проверяется
        # только то, какой запрос уходит на каком слое.
        from telethon import password as srp
        real, srp.compute_check = srp.compute_check, lambda state, secret: types.InputCheckPasswordEmpty()
        try:
            got = await tgx_pay.Pay(Client()).gift_to_blockchain(5, "пароль")
        finally:
            srp.compute_check = real
        check("ссылка на вывод подарка получена", got["ссылка"] == "https://fragment.com/x")
        asked_tmp = any(type(r).__name__ == "GetTmpPasswordRequest" for r in sent)
        fields = inspect.signature(functions.payments.GetStarGiftWithdrawalUrlRequest.__init__).parameters
        check("временный пароль спрашивается там, где метод его ждёт",
              asked_tmp == ("tmp_password" in fields))

        calls = (("ещё один адрес бота", lambda: tgx_bots.Shop(Client()).add_username("bot", "@new"),
                  tgx_bots.BotError, lambda r: r == {"адрес": "new", "добавлен": True}),
                 ("снятие адреса бота", lambda: tgx_bots.Shop(Client()).remove_username("bot", "new"),
                  tgx_bots.BotError, lambda r: r["убран"] is True),
                 ("ссылка бесплатной переписки", lambda: tgx_contacts.More(Client()).free_chat_token(),
                  tgx_contacts.ContactError, lambda r: r["ссылка"] == "https://t.me/x?t=t"),
                 ("языки расшифровки", lambda: tgx_transcribe.Transcriber(Client()).languages(),
                  tgx_transcribe.TranscribeError, lambda r: r["языки"] == ["ru", "en"]),
                 ("курсы валют", lambda: tgx_pay.Pay(Client()).currency_rates(),
                  tgx_pay.PayError, lambda r: r == [{"валюта": "USD", "курс": 1.0}]))
        for what, call, error, good in calls:
            before = len(sent)
            try:
                result = await call()
            except error as exc:
                check(f"{what}: на старом слое отказ словами и без сети",
                      not new_layer and "1.46" in str(exc) and len(sent) == before)
            else:
                check(f"{what}: работает на слое 233", new_layer and good(result))

    await run()


async def wallet_and_callbacks_regression() -> None:
    """Кошелёк TON (слой 233) и нажатия на кнопки со стороны бота (Bot API 10.5).

    Сети здесь нет: клиент Telegram и Bot API подменены. Проверяется то, что
    можно испортить молча, — суммы в нанотонах, адрес сообщения в трёх режимах
    callback_query_mode, разбор ответа обработчика и границы кошелька: всё, что
    требует ключа, обязано отказывать словами, а не собираться вслепую."""
    import sys
    import types as pytypes

    from telethon.tl import functions

    import tgx_callbacks as C
    import tgx_pay
    import tgx_transcribe
    import tgx_wallet as W

    layer233 = hasattr(functions, "wallet")

    # ── суммы и проверки до сети ──
    check("нанотоны читаются как TON без потери знаков",
          W.ton(1_500_000_000) == "1.5 TON" and W.ton(1) == "0.000000001 TON" and W.ton(0) == "0 TON"
          and W.ton(-2 * W.NANO) == "-2 TON")
    refused = []
    for bad in ({"provider": "", "crypto": "TON", "address": "x"},
                {"provider": "p", "crypto": "TON", "address": "x", "base_amount": "5", "crypto_amount": "1"},
                {"provider": "p", "crypto": "TON", "address": "x", "base_amount": "-5"}):
        try:
            W.onramp_payload(**bad)
        except W.WalletError:
            refused.append(bad)
    check("покупка криптовалюты: пустое, двойная сумма и минус — до сети", len(refused) == 3)
    check("покупка криптовалюты: тело запроса собирается",
          W.onramp_payload("prov", "ton", "UQabc", base="usd", base_amount="50")
          == {"provider": "prov", "crypto_currency": "TON", "address": "UQabc",
              "base_currency": "USD", "base_amount": "50"})
    try:
        W.Wallet.needs_key()
        said = ""
    except W.WalletError as exc:
        said = str(exc)
    check("перевод и сид-фраза отказывают словами, а не собираются вслепую",
          "ключ" in said and "приложении Telegram" in said)

    tx = pytypes.SimpleNamespace(id="t1", amount=2 * W.NANO, fee=5_000_000, date=None, incoming=False,
                                 failed=True, gasless=False, key_change=False, comment="за кофе",
                                 comment_encrypted=None, nft=None,
                                 peer=type("WalletTransactionPeerAddress", (), {"address": "UQx", "domain": "shop.ton"})())
    row = W.transaction(tx)
    check("операция кошелька: знак, комиссия, получатель и отметка о сбое",
          row["сумма"] == "−2 TON" and row["комиссия"] == "0.005 TON"
          and row["с кем"] == "shop.ton" and "не прошла" in row["отметки"])

    class FakeClient:
        def __init__(self, reply: Any) -> None:
            self.reply, self.sent = reply, []

        async def __call__(self, request: Any) -> Any:
            self.sent.append(request)
            return self.reply

    if layer233:
        empty = type("WalletStateEmpty", (), {"creating": False})()
        check("кошелька нет — так и сказано", await W.Wallet(FakeClient(empty)).state() == {"кошелёк": "не создан"})
        full = type("WalletState", (), {"address": "UQme", "balance": 3 * W.NANO, "backup_enabled": True,
                                        "can_export_phrase": False})()
        check("кошелёк: адрес и баланс в TON", (await W.Wallet(FakeClient(full)).state())["баланс"] == "3 TON")
        fake = FakeClient(True)
        await W.Wallet(fake).decline(7, 9, "app-1")
        check("запрос приложения отклоняется флагом declined, без подписи",
              fake.sent[0].declined is True and fake.sent[0].challenge_answer is None)
    else:
        try:
            await W.Wallet(FakeClient(None)).state()
            gate = ""
        except W.WalletError as exc:
            gate = str(exc)
        check("кошелёк на старом Telethon — отказ с версией", "1.46" in gate)

    # ── подарки ──
    check("подарок адресуется номером сообщения или слагом",
          type(tgx_pay.Pay._gift_ref("42")).__name__ == "InputSavedStarGiftUser"
          and tgx_pay.Pay._gift_ref("https://t.me/nft/Cap-7").slug == "Cap-7")

    # ── расшифровка файла ──
    try:
        await tgx_transcribe.Transcriber(FakeClient(None)).transcribe_file(str(OUT / "нет-такого.ogg"))
        said = ""
    except tgx_transcribe.TranscribeError as exc:
        said = str(exc)
    check("расшифровка файла: нет файла или старый Telethon — словами",
          ("нет" in said) if layer233 else ("1.46" in said))

    # ── нажатия: три режима адресации ──
    chat_msg = {"update_id": 1, "callback_query": {
        "id": "q1", "from": {"id": 5, "username": "ann"}, "data": "vote:yes", "chat_instance": "ci",
        "message": {"message_id": 77, "date": 1700000000, "chat": {"id": -100}, "text": "Голосуем?"}}}
    gone_msg = {"update_id": 2, "callback_query": {
        "id": "q2", "from": {"id": 5}, "data": "vote:no",
        "message": {"message_id": 78, "date": 0, "chat": {"id": -100}}}}
    inline_msg = {"update_id": 3, "callback_query": {
        "id": "q3", "from": {"id": 6, "first_name": "Bo"}, "data": "vote:yes", "inline_message_id": "AbC"}}
    check("нажатие в чате: адрес — чат и номер",
          C.target(chat_msg["callback_query"]) == {"chat_id": -100, "message_id": 77}
          and C.normalize(chat_msg)["сообщение"] == "доступно")
    check("нажатие в режиме inline/auto: адрес — inline_message_id",
          C.target(inline_msg["callback_query"]) == {"inline_message_id": "AbC"}
          and C.normalize(inline_msg)["сообщение"] == "инлайн")
    try:
        C.target(gone_msg["callback_query"])
        hint = ""
    except C.CallbackError as exc:
        hint = str(exc)
    check("недоступное сообщение не правится и подсказывает --callback-mode auto",
          "--callback-mode auto" in hint and C.normalize(gone_msg)["сообщение"] == "недоступно")
    check("не нажатие — не запись", C.normalize({"update_id": 4, "message": {}}) is None)

    method, body = C.edit_payload({"inline_message_id": "AbC"}, text="Принято", buttons="")
    check("правка по inline_message_id: текст и снятые кнопки",
          method == "editMessageText" and body["inline_message_id"] == "AbC"
          and body["reply_markup"] == {"inline_keyboard": []} and "chat_id" not in body)
    method, body = C.edit_payload({"chat_id": 1, "message_id": 2}, buttons="Ещё=cb:more")
    check("только кнопки — свой метод",
          method == "editMessageReplyMarkup" and body["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "more")
    for bad in (lambda: C.answer_payload("q", text="x" * 201), lambda: C.answer_payload(""),
                lambda: C.address(chat=1, message_id=2, inline_message_id="A"), lambda: C.address()):
        try:
            bad()
            ok = False
        except C.CallbackError:
            ok = True
        if not ok:
            break
    check("ответ и адрес правки проверяются до сети", ok)

    # обработчик — настоящий подпроцесс
    py = [sys.executable, "-c"]
    reply = C.run_handler(py + ["import json,sys; d=json.load(sys.stdin); "
                                "print(json.dumps({'answer': 'ok ' + d['data'], 'edit': {'text': 'готово'}}))"],
                          C.normalize(inline_msg))
    check("обработчик получает нажатие и отвечает JSON-ом",
          reply == {"answer": "ok vote:yes", "edit": {"text": "готово"}})
    check("строка из обработчика — всплывающий ответ",
          C.run_handler(py + ["import os; print('ты нажал', os.environ['TGX_CALLBACK_DATA'])"],
                        C.normalize(chat_msg)) == {"answer": "ты нажал vote:yes"})
    check("упавший обработчик не оставляет часики крутиться",
          C.run_handler(py + ["raise SystemExit(3)"], {"id": "q"})["answer"] == "")
    check("зависший обработчик обрывается",
          "не уложился" in C.run_handler(py + ["import time; time.sleep(5)"], {"id": "q"}, timeout=0.5)["ошибка"])

    # serve целиком: подменённый Bot API, три нажатия, одно с чужим префиксом
    calls: list[tuple[str, dict[str, Any]]] = []
    real_call = C.call

    def fake_call(token: str, method: str, payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, payload or {}))
        return True

    class FakeUpdates:
        committed = False

        def stream(self, until: Any = None, limit: int = 0) -> Any:
            yield chat_msg
            yield {"update_id": 9, "callback_query": {"id": "q9", "from": {"id": 1}, "data": "other:1",
                                                      "message": {"message_id": 1, "date": 1, "chat": {"id": 1}}}}
            yield inline_msg

        def commit(self) -> None:
            FakeUpdates.committed = True

    C.call = fake_call
    try:
        out: list[dict[str, Any]] = []
        handled = C.serve("T", "handler", data_prefix="vote:", emit=out.append, updates=FakeUpdates(),
                          runner=lambda argv, press: {"answer": "есть", "edit": {"text": "учтено"}})
    finally:
        C.call = real_call
    edits = [p for m, p in calls if m == "editMessageText"]
    answers = [p["callback_query_id"] for m, p in calls if m == "answerCallbackQuery"]
    check("обработчик: два своих нажатия, чужое — пустым ответом", handled == 2 and answers == ["q1", "q9", "q3"])
    check("правка уходит по адресу из нажатия — и чатом, и inline",
          edits == [{"chat_id": -100, "message_id": 77, "text": "учтено"},
                    {"inline_message_id": "AbC", "text": "учтено"}])
    check("полученное подтверждается, чтобы не прийти снова", FakeUpdates.committed)


def button_layer_regression() -> None:
    """Кнопки читаются и собираются одинаково на слоях TL 227 и 229.

    В слое 229 вид кнопки переехал из её класса в поле `type`, и сравнение по
    имени класса перестало совпадать молча: «это приложение?» отвечало «нет» на
    любую кнопку, ничего не падало. Поэтому проверяется не только сам переходник,
    но и то, что мимо него к классам кнопок больше никто не ходит. Прогон идёт
    на установленном Telethon; CI гоняет его на обеих версиях."""
    import re

    from telethon.tl import types

    import tgx_buttons

    for what, fields, key in (("url", {"url": "https://x.io"}, "url"),
                              ("web_view", {"url": "https://app/x"}, "url"),
                              ("callback", {"data": b"cb"}, "data"),
                              ("switch_inline", {"query": "q", "same_peer": False}, "query"),
                              ("copy", {"copy_text": "код"}, "copy_text"),
                              ("user_profile", {"user_id": 42}, "user_id")):
        button = tgx_buttons.inline("Надпись", what, **fields)
        check(f"кнопка «{what}» собирается и узнаётся обратно",
              tgx_buttons.kind(button) == what and tgx_buttons.field(button, key) == fields[key]
              and tgx_buttons.field(button, "text") == "Надпись")
    try:
        tgx_buttons.inline("Игра", "game")
        refused = False
    except ValueError:
        refused = True
    check("вид, который tgx не собирает, отвергается вслух", refused)

    # Кнопка-меню с приложением бывает только в обычной клавиатуре, и у неё свой
    # запрос к серверу — ветку легко сломать, не заметив.
    if tgx_buttons.TYPED:
        menu = types.KeyboardButton(text="Меню",
                                    type=types.ButtonTypeSimpleWebView(url="https://app/m"))
    else:
        menu = types.KeyboardButtonSimpleWebView(text="Меню", url="https://app/m")
    check("кнопка-меню с приложением узнаётся", tgx_buttons.kind(menu) == "simple_web_view")
    check("и её адрес читается", tgx_buttons.field(menu, "url") == "https://app/m")

    layered = re.compile(r"\b(?:Input)?(?:KeyboardButton\w*|KeyboardInlineButton\w*"
                         r"|(?:Inline)?ButtonType\w+)\b")
    common = {"KeyboardButtonStyle", "KeyboardButtonRow"}      # одинаковы в обоих слоях
    check("сторож находит обход в образце",
          layered.findall("type(b).__name__ == 'KeyboardButtonWebView'") == ["KeyboardButtonWebView"])
    strays: list[str] = []
    for module in sorted(Path(__file__).resolve().parent.glob("*.py")):
        if module.name in {"tgx_buttons.py", "tgx_smoke.py"}:
            continue
        for number, line in enumerate(module.read_text().splitlines(), 1):
            strays += [f"{module.name}:{number} {name}"
                       for name in layered.findall(line) if name not in common]
    for stray in strays:
        print(f"   мимо tgx_buttons: {stray}")
    check("классы кнопок упоминает только tgx_buttons", not strays)


async def tl_compat_regression() -> None:
    """Слой 234 руками, пока Telethon не дошёл. Номер конструктора, ошибившийся
    на один бит, сервер примет за чужой вызов — поэтому номера сверяются с
    текстом схемы тем же правилом, каким их считает генератор Telethon."""
    import re
    import zlib

    from telethon.extensions import BinaryReader
    from telethon.tl import functions, types
    from telethon.tl.alltlobjects import LAYER, tlobjects

    import tgx_ai
    import tgx_bots
    import tgx_forum
    import tgx_tl_compat as C

    def infer_id(line: str) -> int:
        rep = (line.replace(":bytes ", ":string ").replace("?bytes ", "?string ")
               .replace("<", " ").replace(">", "").replace("{", "").replace("}", ""))
        return zlib.crc32(re.sub(r" \w+:flags\d*\.\d+\?true", "", rep).encode())

    for cls, line in C.SCHEMA.items():
        check(f"{cls.__name__[1:]}: номер совпадает со схемой",
              cls.CONSTRUCTOR_ID == infer_id(line))
        result = line.rsplit("= ", 1)[1]
        check(f"{cls.__name__[1:]}: тип результата совпадает",
              cls.SUBCLASS_OF_ID == zlib.crc32(result.encode()))

    check("ручные классы — только пока Telethon ниже 234", C.HANDWRITTEN == (LAYER < 234))
    check("«не спам» руками — только пока Telethon ниже 235",
          C.HANDWRITTEN_235 == (LAYER < 235)
          and (not C.HANDWRITTEN_235 or C.ReportNotSpamRequest is C._ReportNotSpamRequest))
    check("классы Telethon не подменены",
          tlobjects.get(0x3BA47BFF) is not C._GetForumTopicsRequest
          and (not C.HANDWRITTEN or C.GetForumTopicsRequest is C._GetForumTopicsRequest))

    peer = types.InputPeerChannel(channel_id=5, access_hash=7)
    user = types.InputUser(user_id=9, access_hash=11)
    tone = types.InputAiComposeToneDefault(tone="zen")
    samples = (
        C._InviteUsersToBotRequest(bot=user, users=[user, types.InputUserSelf()]),
        C._InputAiComposeStyle(proofread=True, tone=tone, to_lang="en"),
        C._SetChatStyleRequest(peer=peer, style=C._InputAiComposeStyle(emojify=True)),
        C._SetChatStyleRequest(peer=peer),
        C._GetForumTopicsRequest(peer=peer, offset_date=None, offset_id=0, offset_topic=0,
                                 limit=50, q="релиз", icon_emoji_id=123, closed=False),
        C._GetForumTopicsRequest(peer=peer, offset_date=None, offset_id=3, offset_topic=4,
                                 limit=10, closed=True),
        C._ReportNotSpamRequest(peer=peer),
    )
    for obj in samples:
        raw = bytes(obj)
        reader = BinaryReader(raw)
        reader.read_int()
        back = type(obj).from_reader(reader)
        check(f"{type(obj).__name__[1:]} читается обратно тем же",
              type(back) is type(obj) and bytes(back) == raw)

    # closed=False — это «только открытые», а не «фильтра нет»: флаг ставится.
    open_only = bytes(samples[4])
    check("«только открытые» уходит флагом и boolFalse",
          open_only[4:8] == (1 | 2 | 4).to_bytes(4, "little") and b"7\x97y\xbc" in open_only)

    sent = []

    class Server:
        async def get_input_entity(self, peer):
            return peer

        async def __call__(self, request):
            sent.append(request)
            return types.messages.ForumTopics(count=0, topics=[], messages=[], chats=[],
                                              users=[], pts=0) \
                if "ForumTopics" in type(request).__name__ else True

    forum = tgx_forum.Forum(Server())
    await forum.topics(peer)
    check("без фильтра темы идут обычным вызовом Telethon",
          type(sent[-1]) is functions.messages.GetForumTopicsRequest)
    await forum.topics(peer, closed=True)
    check("фильтр закрытых уходит вызовом слоя 234",
          sent[-1].CONSTRUCTOR_ID == 0xC68C219A and sent[-1].closed is True)

    style = tgx_ai.ChatStyle(Server())
    refused = False
    try:
        await style.set(peer)
    except tgx_ai.AIError:
        refused = True
    check("стиль чата без единого указания отвергается", refused)
    done = await style.set(peer, tone="viking", to_lang="de")
    check("стиль чата уходит с тоном и языком",
          sent[-1].style.to_lang == "de" and type(sent[-1].style.tone).__name__
          == "InputAiComposeToneDefault" and done["стиль"]["тон"] == "viking")
    done = await style.set(peer, clear=True)
    check("--clear снимает стиль пустым полем", sent[-1].style is None and done["стиль"] == "снят")

    refused = False
    try:
        await tgx_bots.Direct(Server()).invite(user, [])
    except tgx_bots.BotError:
        refused = True
    check("позвать в бота никого — отказ", refused)
    out = await tgx_bots.Direct(Server()).invite("@somebot", ["@a", "@b"])
    check("приглашение в бота уходит одним вызовом на всех",
          sent[-1].CONSTRUCTOR_ID == 0x1DB7EFFB and len(sent[-1].users) == 2 and out["ok"])

    import tgx_safety
    out = await tgx_safety.Safety(Server()).not_spam(peer)
    check("«не спам» уходит вызовом слоя 235 на этот чат",
          sent[-1].CONSTRUCTOR_ID == 0xCBC097BB and sent[-1].peer is peer
          and out["чат"] == "отмечен как не спам")


async def feed_regression() -> None:
    """Лента каналов: классы из схемы, склейка альбомов, страницы и отметки."""
    from datetime import datetime, timezone

    from telethon.extensions import BinaryReader
    from telethon.tl import types
    from telethon.tl.alltlobjects import LAYER

    import tgx_feed
    import tgx_mcp
    import tgx_tl_compat as C

    F = C.feed
    H = C.FEED_CLASSES
    check("лента руками — только пока Telethon ниже 237", C.HANDWRITTEN_FEED == (LAYER < 237))

    def stamp(n):
        return datetime.fromtimestamp(1_800_000_000 + n, timezone.utc)

    def pos(cls, n, channel=5):
        return cls(date=stamp(n), peer=types.PeerChannel(channel), id=n)

    channel = types.InputPeerChannel(channel_id=5, access_hash=7)
    settings = H["FeedSettings"](exclude_archive=True, filter_ids=[3, 4],
                                 for_you_translate_to_lang="ru",
                                 for_you_do_not_translate_langs=["en", "de"])
    samples = [
        settings, H["GetSettingsRequest"](),
        H["FeedSourcesSettings"](filter_ids=[]), H["FeedSourcesSettings"](exclude_archive=True),
        H["GetFeedRequest"](filter_id=0, offset_position=pos(H["FeedPosition"], 9), add_offset=-1,
                            limit=5, hash=1 << 40),
        H["GetForYouRequest"](limit=5, query="космос", refresh=True),
        H["SetInterestCategoriesRequest"](category_ids=[1, 2]),
        H["FeedMessages"](settings=settings, max_position=pos(H["FeedPosition"], 2),
                          messages=[], chats=[], users=[]),
        H["ReadFeedRequest"](filter_id=0, max_position=pos(H["FeedPosition"], 3)),
    ]
    for obj in samples:
        raw = bytes(obj)
        reader = BinaryReader(raw)
        reader.read_int()
        back = type(obj).from_reader(reader)
        check(f"{type(obj).__name__[1:]} читается обратно тем же",
              bytes(back) == raw and not reader.read()
              and all(bool(v) == bool(obj.to_dict()[k]) for k, v in back.to_dict().items()))
    refused = False
    try:
        H["GetFeedRequest"](limit=1)
    except TypeError:
        refused = True
    check("вызов без обязательного поля отвергается сразу", refused)

    def post(n, text="", album=None, channel_id=5):
        return types.Message(id=n, peer_id=types.PeerChannel(channel_id), date=stamp(n),
                             message=text, grouped_id=album)

    chat = types.Channel(id=5, title="Канал", photo=types.ChatPhotoEmpty(), date=stamp(0),
                         username="kanal", access_hash=7)
    # Альбом 77 разорван границей страницы.
    pages = [[post(9, "девять"), post(8, album=77)], [post(7, "подпись", album=77), post(6, "шесть")]]
    sent = []
    answers = {}

    class Server:
        async def get_input_entity(self, peer):
            return peer

        async def get_messages(self, _peer, ids):
            return post(ids) if ids != 404 else None

        async def __call__(self, request):
            sent.append(request)
            name = type(request).__name__.lstrip("_")
            if name in answers:
                if isinstance(answers[name], Exception):
                    raise answers[name]
                return answers[name]
            if name == "GetFeedRequest":
                number = 0 if request.offset_position is None else {8: 1}.get(
                    request.offset_position.id, 2)
                messages = pages[number] if number < 2 else []
                return F.FeedMessages(
                    settings=settings, messages=messages, chats=[chat], users=[],
                    min_position=pos(F.FeedPosition, messages[-1].id) if messages else None,
                    read_max_position=pos(F.FeedPosition, 7))
            return True

    feed = tgx_feed.Feed(Server())
    rows = await feed.added(limit=10)
    check("альбом через границу страниц — один пост с подписью",
          [r["id"] for r in rows] == [9, 7, 6] and rows[1]["text"] == "[альбом: 2] подпись")
    check("новое — то, что выше отметки прочтения", [r["новое"] for r in rows] == [True, True, False])
    check("у поста есть канал и адрес", rows[0]["канал"] == "Канал" and rows[0]["адрес"] == "@kanal")
    check("--limit считает посты, а не сообщения", len(await feed.added(limit=2)) == 2)

    answers["GetForYouRequest"] = F.ForYouFeed(
        items=[F.FeedItemMessage(message=post(3, "три")), F.FeedItemInterestCategories(),
               F.FeedItemMessageGroup(messages=[post(1), post(2, "два")])], chats=[chat], users=[])
    found = await feed.for_you()
    check("«Для вас» разбирает посты, альбомы и вопрос об интересах",
          [r["id"] for r in found["посты"]] == [3, 2] and found["спрашивает интересы"])

    entity = types.PeerChannel(5)
    await feed.mark_read(entity, 9)
    check("прочтение уходит с датой самого поста",
          sent[-1].max_position.id == 9 and sent[-1].max_position.date == stamp(9))
    refused = False
    try:
        await feed.mark_read(entity, 404)
    except tgx_feed.FeedError:
        refused = True
    check("прочесть до несуществующего поста нельзя", refused)

    answers["GetInterestCategoriesRequest"] = F.InterestCategories(
        categories=[F.InterestCategory(id=1, title="Наука", emoji="🔬")], selected=[1])
    before, refused = len(sent), False
    try:
        await feed.set_interests([1, 99])
    except tgx_feed.FeedError:
        refused = not any("SetInterest" in type(r).__name__ for r in sent[before:])
    check("неизвестный интерес не уходит на сервер", refused)

    answers["GetSettingsRequest"] = settings
    before = len(sent)
    await feed.configure(folders=[])
    source = next(r for r in sent[before:] if "GetFeed" in type(r).__name__).settings
    check("--all-channels не трогает настройку архива",
          source.exclude_archive is True and source.filter_ids == [])
    await feed.hide(channel, hidden=False)
    check("вернуть канал — тот же вызов с hidden=False", sent[-1].hidden is False)

    answers["GetSettingsRequest"] = RuntimeError("ACCESS_DENIED")
    said = ""
    try:
        await feed.settings()
    except tgx_feed.FeedError as exc:
        said = str(exc)
    check("закрытая лента объясняется словами", "недоступна" in said)

    saved = set(tgx_mcp.ALLOWED_PEERS)
    refused = False
    try:
        tgx_mcp.ALLOWED_PEERS = {"allowed"}
        await tgx_mcp._run_cli(("feed", "added"), {}, {})
    except tgx_mcp.TgxError as exc:
        refused = "TGX_MCP_PEERS" in str(exc)
    finally:
        tgx_mcp.ALLOWED_PEERS = saved
    check("при списке разрешённых чатов лента агенту закрыта", refused)


async def ai_provider_regression() -> None:
    """Свой ИИ-провайдер: классы слоя 239, страницы моделей, порядок настроек и ключ."""
    from telethon.extensions import BinaryReader
    from telethon.tl.alltlobjects import LAYER

    import tgx
    import tgx_ai
    import tgx_autotools
    import tgx_mcp
    import tgx_tl_compat as C

    A, H = C.agent, C.AGENT_CLASSES
    check("agent.* руками — только пока Telethon ниже 239", C.HANDWRITTEN_AGENT == (LAYER < 239))
    settings = H["Settings"](keys=[H["ProviderKey"](provider="acme", key_last4="wxyz",
                                                    date_connected=1_800_000_000)],
                             active_provider="acme", model="m1", model_name="Модель",
                             effort_supported=True)
    samples = [
        settings, H["GetSettingsRequest"](), H["GetProvidersRequest"](hash=1 << 40),
        H["ConnectRequest"](provider="acme", key="k"),
        H["GetModelsRequest"](provider="acme", offset="2", limit=5),
        H["Providers"](hash=1, providers=[H["AgentProvider"](
            id="acme", title="Acme", vendor="Acme Inc", key_url="https://example.com",
            icon_emoji_id=7)]),
        H["Models"](models=[H["AgentModel"](id="m1", name="Модель", effort_supported=True)],
                    next_offset="2"),
    ]
    for obj in samples:
        raw = bytes(obj)
        reader = BinaryReader(raw)
        reader.read_int()
        back = type(obj).from_reader(reader)
        check(f"agent {type(obj).__name__[1:]} читается обратно тем же",
              bytes(back) == raw and not reader.read())

    sent = []
    fail = None

    class Server:
        async def __call__(self, request):
            sent.append(request)
            if fail:
                raise fail
            if "GetModels" in type(request).__name__:
                start = int(request.offset or 0)
                return A.Models(models=[A.AgentModel(id=f"m{n}", name=f"М{n}")
                                        for n in range(start, start + 2)],
                                next_offset=str(start + 2) if start < 4 else None)
            return settings

    provider = tgx_ai.Provider(Server())
    row = await provider.status()
    check("без ответа об усилии показываем medium, от ключа — последние знаки",
          row["усилие"] == "medium" and row["ключи"][0]["ключ"] == "…wxyz")
    rows = await provider.models("acme", limit=10)
    check("модели собираются со всех страниц", [r["id"] for r in rows] == [f"m{n}" for n in range(6)])
    check("--limit режет список моделей", len(await provider.models("acme", limit=3)) == 3)
    sent.clear()
    await provider.choose(effort="fast", model="m1", provider="acme")
    check("сначала провайдер, потом модель, потом усилие",
          [type(r).__name__.lstrip("_") for r in sent]
          == ["SetActiveProviderRequest", "SetModelRequest", "SetEffortRequest"])
    sent.clear()
    said = []
    for call in (lambda: provider.choose(), lambda: provider.connect("acme", "  ")):
        try:
            await call()
        except tgx_ai.AIError as exc:
            said.append(str(exc))
    check("пустой выбор и пустой ключ не уходят на сервер", len(said) == 2 and not sent)
    fail, said = RuntimeError("RPCError 400: AGENT_NOT_AVAILABLE"), ""
    try:
        await provider.status()
    except tgx_ai.AIError as exc:
        said = str(exc)
    check("закрытый раздел объясняется словами", "недоступен" in said)

    names = {tool["name"] for tool in tgx_autotools.build(tgx.build_parser, None)}
    check("ключ API через агента не вводится, статус виден",
          "cli_ai_provider_connect" not in names and "cli_ai_provider" in names
          and ("ai", "provider") in tgx_mcp._AI_READ)


async def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    scratch_regression()
    await eager_task_regression()
    await viewed_contents_regression()
    await preview_cache_regression()
    folder_and_paging_regression()
    video_regression()
    await business_regression()
    appearance_regression()
    await forum_regression()
    await tl_compat_regression()
    await feed_regression()
    await ai_provider_regression()
    await transcribe_regression()
    await guard_regression()
    await contacts_regression()
    stories_regression()
    error_explain_regression()
    stickers_stats_regression()
    await pending_regression()
    security_regression()
    calls_regression()
    ai_compose_regression()
    await qr_login_regression()
    await msgextra_regression()
    await webapp_button_regression()
    palette_regression()
    webapp_dom_regression()
    await account_regression()
    proxy_regression()
    windows_registry_regression()
    window_bridge_regression()
    webapp_host_regression()
    await takeout_only_regression()
    contacts_more_regression()
    stories_more_regression()
    await chanadmin_regression()
    groups_regression()
    await peer_ambiguity_regression()
    await self_peer_regression()
    markdown_to_blocks_regression()
    blocks_media_regression()
    media_label_regression()
    service_label_regression()
    await inline_regression()
    await safety_regression()
    notify_regression()
    await digest_regression()
    triage_regression()
    takeout_regression()
    chatx_regression()
    direct_bot_regression()
    multipart_regression()
    rich_blocks_regression()
    rich_edit_regression()
    poll_regression()
    date_entity_regression()
    command_surface_regression()
    version_line_regression()
    command_count_line_regression()
    group_count_regression()
    group_examples_hint_regression()
    await settings_path_line_regression()
    await config_command_regression()
    collapsed_quote_regression()
    pay_regression()
    confirm_regression()
    secret_input_regression()
    await resolve_peer_regression()
    autotools_regression()
    rich_render_regression()
    article_regression()
    rich_message_regression()
    mcp_connector_regression()
    formatting_regression()
    await bots_regression()
    thumbnail_choice_regression()
    file_type_regression()
    media_probe_regression()
    shadowed_method_regression()
    button_layer_regression()
    await wallet_and_callbacks_regression()
    await layer_233_regression()
    # drive the UI under the same task factory the real terminal driver installs
    asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
    home = fresh(OUT / "tui-home")
    check("прошлый прогон не оставил тёплый кэш превью", not home.exists())
    os.environ["TGX_HOME"] = str(home)
    app = TgxApp(DemoBackend())
    async with app.run_test(size=(132, 40)) as pilot:
        await pilot.pause()
        await asyncio.sleep(1.2)
        await pilot.pause()
        messages = app.query_one(MessageList)
        check("chat opened", app.current is not None)
        check("history rendered", len(messages.rows) > 0)
        app.save_screenshot(str(OUT / "01-main.svg"))

        # channel posts: comments instead of plain messages
        check("channel is comment-only", app.current is not None and not app.current.can_post)
        check("composer says so", "комментарий" in app.query_one("#composer").placeholder)
        messages.focus()
        await pilot.press("end")
        await pilot.pause()
        await pilot.press("c")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("comments screen opens", any(type(s).__name__ == "CommentsScreen" for s in app.screen_stack))
        thread = app.screen.query_one("#comments-list", MessageList)
        check("thread loaded", len(thread.msgs) >= 2)
        await pilot.press(*"спасибо")
        await pilot.press("enter")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("comment posted into the thread", any(m.out and m.text == "спасибо" for m in thread.msgs))
        app.save_screenshot(str(OUT / "01a-comments.svg"))
        await pilot.press("escape")
        await pilot.pause()

        # typing in a comment-only channel becomes a comment, not a failed send
        app.set_focus(app.query_one("#composer"))
        posted = len(app.backend._comments)
        await pilot.press(*"из инпута")
        await pilot.press("enter")
        await asyncio.sleep(0.8)
        await pilot.pause()
        sent_as_comment = any(
            any(m.out and m.text == "из инпута" for m in thread_msgs)
            for thread_msgs in app.backend._comments.values()
        )
        check("composer text routes to comments in a channel", sent_as_comment)

        # inline media preview
        await asyncio.sleep(1.2)
        await pilot.pause()
        picture_bubbles = [r.bubble for r in messages.rows if r.bubble.has_image]
        check("media preview is requested after history rows mount", app.backend.downloads >= 1)
        check("media preview mounted in a bubble", len(picture_bubbles) >= 1)
        if picture_bubbles:
            widget = picture_bubbles[0].query(".media").first()
            check("preview has a real cell size", widget.styles.width.value >= 4 and widget.styles.height.value >= 2)
        app.save_screenshot(str(OUT / "01b-media.svg"))

        # full-pane picture viewer
        media_msg = next((r.bubble.msg for r in messages.rows if r.bubble.has_image), None)
        if media_msg is not None:
            messages.focus()                 # `v` is a key binding, not text for the composer
            messages.focus_message(media_msg.id)
            await pilot.pause()
            await pilot.press("v")
            await asyncio.sleep(0.8)
            await pilot.pause()
            check("full-screen viewer opens", any(type(s).__name__ == "MediaScreen" for s in app.screen_stack))
            app.save_screenshot(str(OUT / "01c-media-full.svg"))
            await pilot.press("escape")
            await pilot.pause()

        # clicking a bubble selects it (so v / o / ctrl+r work without arrow keys).
        # Let the viewer finish closing and drop toasts first — either would eat the click.
        app.clear_notifications()
        while len(app.screen_stack) > 1:
            await asyncio.sleep(0.2)
            await pilot.pause()
        await asyncio.sleep(0.3)
        # the viewer left the pane scrolled to the picture; bring the tail back into view
        messages.scroll_end(animate=False)
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        index = len(messages.rows) - 1
        messages.selected = None
        await pilot.click(messages.rows[index].bubble)
        await pilot.pause()
        check("click selects a message", messages.selected == index)

        # the media chip advertises the keys
        media_bubble = next((r.bubble for r in messages.rows if r.bubble.msg.media), None)
        check("media chip shows the v / o hint", media_bubble is not None and "v — открыть" in str(media_bubble.text()))

        # chat filter
        app.set_focus(app.query_one("#filter"))
        await pilot.press(*"мария")
        await pilot.pause()
        check("filter narrows the list", len(app.query_one("#chats").visible_chats) == 1)
        for _ in range(5):
            await pilot.press("backspace")
        await pilot.pause()

        # folders
        await pilot.press("ctrl+k")
        app.query_one("#folders").active = "f-3"
        await pilot.pause()
        await asyncio.sleep(0.3)
        check("folder tab filters chats", 0 < len(app.query_one("#chats").visible_chats) < 8)
        app.query_one("#folders").active = "f-all"
        await pilot.pause()

        # sidebar collapse
        await pilot.press("ctrl+b")
        await asyncio.sleep(0.4)
        await pilot.pause()
        check("sidebar collapses", app.query_one("#sidebar").has_class("collapsed"))
        app.save_screenshot(str(OUT / "02-focus-mode.svg"))
        await pilot.press("ctrl+b")
        await asyncio.sleep(0.4)

        # selection + reply
        messages.focus()
        await pilot.press("up", "up")
        await pilot.pause()
        check("message selection works", messages.selected_msg() is not None)
        await pilot.press("ctrl+r")
        await pilot.pause()
        check("reply chip shown", app.query_one("#reply-chip").has_class("visible"))
        await pilot.press("escape")
        await pilot.pause()

        # search: scope, media type, sender and dates
        await pilot.press("ctrl+f")
        await pilot.pause()
        await asyncio.sleep(0.4)
        finder = app.screen
        check("search screen opens", type(finder).__name__ == "SearchScreen")
        check("it offers the filters", all(finder.query(sel) for sel in
              ("#search-scope", "#search-kind", "#search-from", "#search-since", "#search-until")))
        await pilot.press(*"поиск")
        await pilot.press("enter")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("search returned hits", len(finder.hits) > 0)

        finder.query_one("#search-scope", Select).value = "all"
        finder.query_one("#search-input", Input).value = "созвон"   # present in every demo chat
        finder.query_one("#search-input", Input).focus()
        await pilot.press("enter")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("global scope reaches several chats at once",
              len({chat.id for chat, _ in finder.hits if chat}) >= 2)

        finder.query_one("#search-input", Input).value = ""
        finder.query_one("#search-kind", Select).value = "photo"
        await asyncio.sleep(0.9)
        await pilot.pause()
        check("filtering by media type alone works",
              bool(finder.hits) and all("photo" in (m.media or "") for _, m in finder.hits))

        finder.query_one("#search-until", Input).value = "не дата"
        finder.query_one("#search-input", Input).focus()
        await pilot.press("enter")
        await asyncio.sleep(0.6)
        await pilot.pause()
        check("a broken date is reported, not crashed", type(app.screen).__name__ == "SearchScreen")
        finder.query_one("#search-until", Input).value = ""

        finder.query_one("#search-from", Input).value = "@someone"
        finder.query_one("#search-input", Input).value = "созвон"
        finder.query_one("#search-input", Input).focus()
        await pilot.press("enter")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("sender filter is refused for a global search, with an explanation", finder.hits == [])
        app.save_screenshot(str(OUT / "12-search.svg"))
        await pilot.press("escape")
        await pilot.pause()

        # move to a chat we may actually post in before testing plain sending
        writable = next(c for c in app.query_one(ChatList).chats if c.can_post)
        await app.open_chat(writable)
        await asyncio.sleep(0.4)
        await pilot.pause()
        messages = app.query_one(MessageList)

        # send — assert on the text, not on a count: the demo backend injects
        # incoming messages on a timer and would make a counter flaky
        app.set_focus(app.query_one("#composer"))
        await pilot.press(*"проверка связи")
        await pilot.press("enter")
        await asyncio.sleep(0.8)
        await pilot.pause()
        sent = [m for m in app.query_one(MessageList).msgs if m.out and m.text == "проверка связи"]
        check("message appended after send", len(sent) == 1)

        # attaching a file: picker, preview, options, send
        probe = OUT / "attach-probe.png"
        from PIL import Image as PILImage

        PILImage.new("RGB", (64, 40), (42, 171, 238)).save(probe)
        await pilot.press("ctrl+s")
        await asyncio.sleep(0.6)
        await pilot.pause()
        check("attach screen opens", any(type(s).__name__ == "AttachScreen" for s in app.screen_stack))
        picker = app.screen
        picker.query_one("#attach-path", Input).value = str(probe)
        picker.query_one("#attach-caption", Input).value = "смотри что нашёл"
        await asyncio.sleep(0.6)
        await pilot.pause()
        check("attach preview lists the file", any("attach-probe" in str(w.render()) for w in picker.query("#attach-preview Static")))
        await pilot.press("ctrl+s")
        await asyncio.sleep(1.0)
        await pilot.pause()
        attached = [m for m in app.query_one(MessageList).msgs if m.out and "attach-probe" in (m.media or "")]
        check("file message appended", len(attached) == 1)
        check("caption travelled with the file", bool(attached) and attached[0].text == "смотри что нашёл")
        app.save_screenshot(str(OUT / "06-attach.svg"))

        # ── post editor: markup, live preview, publishing ────────────────
        app.query_one(MessageList).focus()   # `p` is a binding, not text for the composer
        await pilot.pause()
        await pilot.press("p")
        await asyncio.sleep(0.6)
        await pilot.pause()
        check("post editor opens", any(type(s).__name__ == "PostScreen" for s in app.screen_stack))
        editor = app.screen
        editor.query_one("#post-text", TextArea).text = "**Заголовок**\n> цитата\n||секрет|| и [ссылка](https://x.io)"
        await asyncio.sleep(0.5)
        await pilot.pause()
        rendered = str(editor.query_one("#post-render").render())
        check("preview shows the formatted text, not the markup",
              "Заголовок" in rendered and "**" not in rendered)
        app.save_screenshot(str(OUT / "08-post.svg"))
        await pilot.press("ctrl+s")
        await asyncio.sleep(1.0)
        await pilot.pause()
        posted = [m for m in app.query_one(MessageList).msgs if m.out and "Заголовок" in (m.text or "")]
        check("post is published with entities", len(posted) == 1 and len(posted[0].entities) >= 3)

        # inline buttons: only a bot may hang them, and Mini Apps are allowed
        app.query_one(MessageList).focus()
        await pilot.press("p")
        await asyncio.sleep(0.6)
        await pilot.pause()
        editor = app.screen
        editor.query_one("#post-text", TextArea).text = "Пост с кнопками"
        editor.query_one("#post-buttons", Input).value = "Сайт=https://x.io, Приложение=webapp:https://app.x.io"
        await pilot.press("ctrl+s")
        await asyncio.sleep(0.6)
        await pilot.pause()
        check("buttons from a personal account are refused",
              any(type(s).__name__ == "PostScreen" for s in app.screen_stack))
        editor.query_one("#post-as", Select).value = "tgx_demo_bot"
        await pilot.press("ctrl+s")
        await asyncio.sleep(1.0)
        await pilot.pause()
        from_bot = [m for m in app.query_one(MessageList).msgs if m.text == "Пост с кнопками"]
        check("the bot posts it with its buttons",
              len(from_bot) == 1 and from_bot[0].buttons == (("Сайт", "Приложение"),)
              and from_bot[0].sender == "@tgx_demo_bot")
        app.save_screenshot(str(OUT / "10-bot-post.svg"))

        # spoilers stay hidden until asked for
        messages = app.query_one(MessageList)
        messages.focus()
        messages.focus_message(posted[0].id)
        bubble = messages.rows[messages.selected].bubble
        check("spoiler is masked in the bubble", "секрет" not in str(bubble.text()))
        await pilot.press("s")
        await pilot.pause()
        check("s reveals it", "секрет" in str(bubble.text()))

        # a rich message: the personal account sends it over MTProto (Telethon 1.44,
        # layer 227), a bot sends it over the HTTP Bot API — both paths are wired
        app.query_one(MessageList).focus()
        await pilot.press("p")
        await asyncio.sleep(0.6)
        await pilot.pause()
        editor = app.screen
        editor.query_one("#post-text", TextArea).text = "# Заголовок\n\n- [x] сделано\n- [ ] в работе"
        editor.query_one("#post-rich", Checkbox).value = True
        await pilot.press("ctrl+s")
        await asyncio.sleep(1.0)
        await pilot.pause()
        from_me = [m for m in app.query_one(MessageList).msgs
                   if m.media == "📄 rich-сообщение" and m.sender == "@you"]
        check("a personal account sends a rich message itself", len(from_me) == 1)

        app.query_one(MessageList).focus()
        await pilot.press("p")
        await asyncio.sleep(0.6)
        await pilot.pause()
        editor = app.screen
        editor.query_one("#post-text", TextArea).text = "## От бота\n\nчерез Bot API"
        editor.query_one("#post-rich", Checkbox).value = True
        editor.query_one("#post-as", Select).value = "tgx_demo_bot"
        await pilot.press("ctrl+s")
        await asyncio.sleep(1.0)
        await pilot.pause()
        from_bot = [m for m in app.query_one(MessageList).msgs
                    if m.media == "📄 rich-сообщение" and m.sender == "@tgx_demo_bot"]
        check("and a bot sends one too", len(from_bot) == 1)

        # ── reactions ────────────────────────────────────────────────────
        messages = app.query_one(MessageList)
        messages.focus()
        await pilot.press("end")
        await pilot.pause()
        target = messages.selected_msg()
        await pilot.press("plus")
        await asyncio.sleep(0.5)
        await pilot.pause()
        check("reaction picker opens", any(type(s).__name__ == "ReactionScreen" for s in app.screen_stack))
        await pilot.press("enter")
        await asyncio.sleep(0.7)
        await pilot.pause()
        check("reaction is set", any(mine for _, _, mine in target.reactions))
        await pilot.press("minus")
        await asyncio.sleep(0.7)
        await pilot.pause()
        check("reaction is cleared", not any(mine for _, _, mine in target.reactions))

        # Набор из нескольких реакций интерфейс не собирает — это умеет CLI, но
        # идёт он через тот же метод бэкенда, и проверять надо именно его.
        await app.backend.react(app.current, target.id, ["❤", "🥰", "😘"])
        stored = next(m for m in await app.backend.history(app.current, 80) if m.id == target.id)
        check("несколько реакций ложатся набором",
              [e for e, _, mine in stored.reactions if mine] == ["❤", "🥰", "😘"])
        await app.backend.react(app.current, target.id, [])
        stored = next(m for m in await app.backend.history(app.current, 80) if m.id == target.id)
        check("пустой набор снимает свои реакции",
              not any(mine for _, _, mine in stored.reactions))

        # ── edit ─────────────────────────────────────────────────────────
        own = next(m for m in reversed(messages.msgs) if m.out and m.text)
        messages.focus()
        messages.focus_message(own.id)
        await pilot.press("e")
        await pilot.pause()
        check("edit prefills the composer", app.query_one("#composer").value == own.text)
        app.query_one("#composer", Input).value = "исправленный текст"
        await pilot.press("enter")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("message is edited", own.text == "исправленный текст" and own.edited)

        # ── forward ──────────────────────────────────────────────────────
        chats = app.query_one(ChatList)
        elsewhere = next(c for c in chats.chats if c.id != app.current.id and c.can_post)
        before = len(app.backend._history.get(elsewhere.id, []))
        messages.focus()
        messages.focus_message(own.id)
        await pilot.press("f")
        await asyncio.sleep(0.5)
        await pilot.pause()
        check("forward picker opens", any(type(s).__name__ == "ChatPickScreen" for s in app.screen_stack))
        app.screen.query_one("#pick-filter", Input).value = elsewhere.name[:8]
        await pilot.pause()
        await pilot.press("enter")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("message lands in the other chat", len(app.backend._history.get(elsewhere.id, [])) == before + 1)

        # ── delete, behind a confirmation ────────────────────────────────
        messages.focus()
        messages.focus_message(own.id)
        await pilot.press("x")
        await asyncio.sleep(0.5)
        await pilot.pause()
        check("delete asks first", any(type(s).__name__ == "ConfirmScreen" for s in app.screen_stack))
        await pilot.press("y")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("message is gone", all(m.id != own.id for m in app.query_one(MessageList).msgs))

        # ── inline buttons of a bot ──────────────────────────────────────
        bot_chat = next(c for c in chats.chats if c.kind == "bot")
        pressed: list[tuple[int, int, int]] = []
        original = app.backend.press_button

        async def spy(chat, msg_id, row, col):
            pressed.append((msg_id, row, col))
            return await original(chat, msg_id, row, col)

        app.backend.press_button = spy
        await app.open_chat(bot_chat)
        await asyncio.sleep(0.8)
        await pilot.pause()
        thread = app.query_one(MessageList)
        with_buttons = next(m for m in thread.msgs if m.buttons)
        thread.focus()
        thread.focus_message(with_buttons.id)
        await pilot.press("b")
        await asyncio.sleep(0.5)
        await pilot.pause()
        check("button picker opens", any(type(s).__name__ == "ButtonScreen" for s in app.screen_stack))
        app.save_screenshot(str(OUT / "07-buttons.svg"))
        await pilot.press("enter")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("bot button is pressed", pressed == [(with_buttons.id, 0, 0)])
        app.backend.press_button = original

        # every remaining binding at least has to run without blowing up
        for key in ("ctrl+u", "ctrl+n", "ctrl+y", "R", "ctrl+g", "ctrl+j"):
            await pilot.press(key)
            await pilot.pause()
        await asyncio.sleep(0.6)
        await pilot.press("ctrl+e")
        await asyncio.sleep(0.3)
        await pilot.pause()
        check("multiline editor opens", any(type(s).__name__ == "ComposeScreen" for s in app.screen_stack))
        await pilot.press("escape")
        await pilot.pause()

        # themes
        await pilot.press("ctrl+t")
        await asyncio.sleep(0.4)
        await pilot.pause()
        check("theme switched", app.theme != "tgx-night")
        app.save_screenshot(str(OUT / "04-light.svg"))

        # ── checklists ───────────────────────────────────────────────────
        app.query_one(MessageList).focus()
        await pilot.press("l")
        await asyncio.sleep(0.7)
        await pilot.pause()
        check("checklist composer opens", any(type(s).__name__ == "NewChecklistScreen" for s in app.screen_stack))
        app.screen.query_one("#todo-title", Input).value = "План на неделю"
        app.screen.query_one("#todo-items", TextArea).text = "созвон\nмакеты\nрелиз"
        await pilot.press("ctrl+s")
        await asyncio.sleep(1.0)
        await pilot.pause()
        todo = next((m for m in app.query_one(MessageList).msgs if m.checklist), None)
        check("checklist is sent with its items", todo is not None and len(todo.checklist) == 3)
        bubble = next(r.bubble for r in app.query_one(MessageList).rows if r.bubble.msg is todo)
        check("the bubble draws empty boxes", "☐ созвон" in str(bubble.text()))

        app.query_one(MessageList).focus()
        app.query_one(MessageList).focus_message(todo.id)
        await pilot.press("l")
        await asyncio.sleep(0.7)
        await pilot.pause()
        check("checklist screen opens on a checklist message",
              any(type(s).__name__ == "ChecklistScreen" for s in app.screen_stack))
        board = app.screen
        board.query_one("#todo-list").highlighted = 0
        await pilot.press("enter")
        await asyncio.sleep(0.7)
        await pilot.pause()
        check("an item gets ticked", todo.checklist[0][2] is True)
        board.query_one("#todo-new", Input).focus()
        await pilot.press(*"ретро")
        await pilot.press("enter")
        await asyncio.sleep(0.7)
        await pilot.pause()
        check("an item can be appended", len(todo.checklist) == 4 and todo.checklist[-1][1] == "ретро")
        app.save_screenshot(str(OUT / "13-checklist.svg"))
        await pilot.press("escape")
        await pilot.pause()
        check("the bubble shows the progress", "1 из 4" in str(bubble.text()))

        # ── forum topics ─────────────────────────────────────────────────
        chats_widget = app.query_one(ChatList)
        forum = next(c for c in chats_widget.chats if c.forum)
        await app.open_chat(forum)
        tabs = app.query_one("#topics")
        await wait_until(lambda: tabs.display and app.current_topic is not None
                         and bool(app.query_one(MessageList).msgs), pilot)
        check("topic bar appears for a forum", tabs.display and app.current_topic is not None)
        check("pinned topic comes first", app.current_topic.title == "Общее")
        # Сверяем только историю темы: демо-бэкенд подсыпает болтовню в другие.
        loaded = [m for m in app.query_one(MessageList).msgs if not m.service]
        check("history is filtered to the topic",
              bool(loaded) and all(m.reply_to == 1 or m.id == 1 for m in loaded))

        tabs.active = "t-2"
        await wait_until(lambda: app.current_topic is not None and app.current_topic.id == 2, pilot)
        check("switching the tab switches the thread",
              app.current_topic is not None and app.current_topic.id == 2
              and any(m.text == "макеты на ревью" for m in app.query_one(MessageList).msgs))

        # pinning inside the topic
        messages = app.query_one(MessageList)
        messages.focus()
        messages.focus_message(203)
        await pilot.press("P")
        await asyncio.sleep(0.8)
        await pilot.pause()
        target = next(m for m in messages.msgs if m.id == 203)
        check("message gets pinned", target.pinned)
        check("the bubble shows the pin", "📌" in str(messages.rows[messages.selected].bubble.text()))
        await pilot.press("P")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("pressing again unpins it", not target.pinned)
        check("pinned listing reflects it", all(m.id != 203 for m in await app.backend.pinned(forum)))

        # the topics screen: create, close, pin
        messages.focus()
        await pilot.press("t")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("topics screen opens", any(type(s).__name__ == "TopicsScreen" for s in app.screen_stack))
        panel = app.screen
        panel.query_one("#topic-title", Input).value = "Новая тема"
        await pilot.press("n")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("topic is created", any(t.title == "Новая тема" for t in await app.backend.topics(forum)))
        app.save_screenshot(str(OUT / "11-topics.svg"))
        panel.query_one("#topic-list").highlighted = 0
        await pilot.press("c")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("a topic can be closed from the list",
              any(t.closed for t in await app.backend.topics(forum) if t.title == "Общее"))
        await pilot.press("escape")
        await pilot.pause()

        # ── creating a channel ───────────────────────────────────────────
        app.query_one(MessageList).focus()
        await pilot.press("n")
        await asyncio.sleep(0.6)
        await pilot.pause()
        check("new-chat dialog opens", any(type(s).__name__ == "NewChatScreen" for s in app.screen_stack))
        app.screen.query_one("#new-title", Input).value = "Тестовый канал"
        app.screen.query_one("#new-about", Input).value = "описание из теста"
        await pilot.press("ctrl+s")
        await asyncio.sleep(1.0)
        await pilot.pause()
        check("channel is created and opened", app.current is not None and app.current.name == "Тестовый канал")

        # ── managing it ──────────────────────────────────────────────────
        app.query_one(MessageList).focus()
        await pilot.press("i")
        await asyncio.sleep(1.0)
        await pilot.pause()
        check("manage screen opens", any(type(s).__name__ == "ManageScreen" for s in app.screen_stack))
        panel = app.screen
        check("manage screen shows what it read",
              panel.query_one("#manage-title", Input).value == "Тестовый канал"
              and panel.query_one("#manage-about", Input).value == "описание из теста")
        app.save_screenshot(str(OUT / "09-manage.svg"))
        panel.query_one("#manage-title", Input).value = "Переименованный"
        await pilot.press("ctrl+s")
        await asyncio.sleep(1.0)
        await pilot.pause()
        check("rename reaches the chat", app.current.name == "Переименованный")

        issued: list[int] = []
        original_link = app.backend.invite_link

        async def link_spy(chat, **kwargs):
            issued.append(chat.id)
            return await original_link(chat, **kwargs)

        app.backend.invite_link = link_spy
        await pilot.press("ctrl+l")
        await asyncio.sleep(0.8)
        await pilot.pause()
        check("invite link is issued for this chat", issued == [app.current.id])
        app.backend.invite_link = original_link
        await pilot.press("escape")
        await pilot.pause()

        # read tracking: a chat you actually stop on is marked read, one you
        # only pass through on the way to another is not.  Seed the counters so
        # the check does not depend on what earlier steps already read.
        chats = app.query_one(ChatList)
        skipped, stayed = chats.chats[0], chats.chats[1]
        skipped.unread, stayed.unread = 5, 7
        chats.rebuild()
        await app.open_chat(skipped)
        await asyncio.sleep(0.2)
        await app.open_chat(stayed)
        await asyncio.sleep(READ_DWELL + 0.8)
        await pilot.pause()
        check("chat you stayed in is marked read", stayed.unread == 0)
        # the demo backend keeps injecting traffic, so assert the badge survived
        # rather than a fixed number
        check("chat you passed through keeps its badge", skipped.unread > 0)

        # Палитра команд: в окно попадает всё, что умеет командная строка.
        # Список выводится из дерева разбора, поэтому проверяем не имена, а то,
        # что он непустой, ищется и открывается настоящим экраном.
        await pilot.press("ctrl+p")
        opened = await wait_until(
            lambda: isinstance(app.screen, PaletteScreen), pilot, timeout=8)
        check("палитра открывается по ctrl+p", opened)
        if opened:
            palette = app.screen
            check("команд в палитре больше сотни", len(palette.all_commands) > 100)
            check("показан не весь список разом", len(palette.shown) <= 60)
            palette.refresh_list("обои")
            found = [c.name for c in palette.shown]
            check("поиск находит обои", any("wallpaper" in n for n in found))
            palette.refresh_list("совершенно-такого-нет")
            check("несуществующее ничего не находит", palette.shown == [])
            palette.refresh_list("")
            check("пустой запрос показывает список", len(palette.shown) > 0)
            app.save_screenshot(str(OUT / "12-palette.svg"))
            await pilot.press("escape")
            await wait_until(lambda: not isinstance(app.screen, PaletteScreen), pilot)
            check("палитра закрывается по escape",
                  not isinstance(app.screen, PaletteScreen))

        # Истории: список слева, картинка справа. Их нельзя показать списком
        # подписей — они визуальные, — но и живой ленты в демо-данных нет,
        # поэтому проверяем, что экран открывается и честно говорит о пустоте.
        await pilot.press("ctrl+o")
        opened = await wait_until(
            lambda: isinstance(app.screen, StoriesScreen), pilot, timeout=8)
        check("истории открываются по ctrl+o", opened)
        if opened:
            screen = app.screen
            check("лента пуста без историй", screen.rows == [])
            check("скрытые переключаются", screen.hidden is False)
            screen.action_toggle_hidden()
            check("и переключились", screen.hidden is True)
            app.save_screenshot(str(OUT / "13-stories.svg"))
            await pilot.press("escape")
            closed = await wait_until(
                lambda: not isinstance(app.screen, StoriesScreen), pilot, timeout=3)
            check("истории закрываются по escape", closed)

        # Кнопка-меню бота — свойство самого бота, а не сообщения. Из чата её
        # жмут чаще всего, поэтому у неё своё сочетание, а не поиск по палитре.
        check("у приложения бота своё сочетание",
              any(b.action == "menu_button" for b in TgxApp.BINDINGS))
        check("встроенная палитра Textual отключена",
              TgxApp.ENABLE_COMMAND_PALETTE is False)

        # help
        await pilot.press("ctrl+t")
        await pilot.press("f1")
        await asyncio.sleep(0.3)
        await pilot.pause()
        app.save_screenshot(str(OUT / "05-help.svg"))
        await pilot.press("escape")
        await pilot.pause()

    os.environ.pop("TGX_HOME", None)
    failed = [name for name, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed · screenshots in {OUT}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
