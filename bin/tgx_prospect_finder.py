"""Read-only, conservative discovery of single, explicitly solicited layout commissions."""
import hashlib
import re
import time
import unicodedata
from urllib.parse import urlsplit

from telethon import errors, types
from tgx_source_policy import source_status


# These limits bound both the history walk and the subsequent username resolutions.
MAX_SOURCES, MAX_DAYS, MAX_POSTS = 32, 7, 100
USERNAME = r'[A-Za-z][A-Za-z0-9_]{4,31}'
MENTION = re.compile(r'(?<![\w@/])@(' + USERNAME + r')(?![\w@/-]|\.\w)')
URL = re.compile(r'(?i)(?:\b(?:[a-z][\w+.-]*://|www\.)|(?<![\w./])(?:t\.me|telegram\.me)/)[^\s<>]+')


def _name(value):
    if not isinstance(value, str):
        return ''
    name = value.removeprefix('@')
    return name.lower() if re.fullmatch(USERNAME, name) else ''


def public_broadcast(entity, source):
    return (isinstance(entity, types.Channel) and bool(entity.broadcast) and not entity.megagroup
            and not entity.scam and not entity.fake and bool(_name(source))
            and _name(entity.username) == _name(source))


def _url_handle(value):
    # Accept username links only; never visit URLs, resolve deep links, or interpret invite links.
    try:
        url = urlsplit(value if '://' in value else 'https://' + value)
    except ValueError:
        return ''
    if (url.scheme not in ('https', 'http') or url.netloc.lower() not in ('t.me', 'telegram.me')
            or url.query or url.fragment or not re.fullmatch('/' + USERNAME + '/?', url.path)):
        return ''
    return url.path.strip('/').lower()


def _contact_text(msg):
    """Replace linked labels by their actual destination; Telegram indexes UTF-16 units."""
    text = msg.message
    links = []
    for ent in msg.entities or ():
        if isinstance(ent, (types.MessageEntityMentionName, types.MessageEntityEmail,
                            types.MessageEntityPhone, types.MessageEntityBotCommand)):
            return None
        if isinstance(ent, (types.MessageEntityTextUrl, types.MessageEntityUrl)):
            links.append(ent)
    if links:
        raw = text.encode('utf-16-le')
        end = len(raw)
        for ent in sorted(links, key=lambda e: e.offset, reverse=True):
            a, b = ent.offset * 2, (ent.offset + ent.length) * 2
            if not 0 <= a < b <= end:
                return None
            try:
                label = raw[a:b].decode('utf-16-le')
            except UnicodeDecodeError:
                return None
            handle = _url_handle(getattr(ent, 'url', label))
            if not handle or ('@' in label and label.strip().lower() != '@' + handle):
                return None
            if URL.search(label) and _url_handle(label) != handle:
                return None
            # Keep an anchor that is itself an application instruction ("Откликнуться").
            replacement = '@' + handle
            if isinstance(ent, types.MessageEntityTextUrl) and CTA.search(label.casefold() + ' @'):
                replacement = label.strip() + ' ' + replacement
            raw = raw[:a] + replacement.encode('utf-16-le') + raw[b:]
            end = a
        text = raw.decode('utf-16-le')
    def replace_url(match):
        handle = _url_handle(match.group().rstrip('.,;:!?)'))
        return '@' + handle if handle else '\x00'
    text = URL.sub(replace_url, text)
    if '\x00' in text:
        return None
    return unicodedata.normalize('NFKC', text).casefold().replace('ё', 'е')


BUYER = re.compile(r'\b(?:ищ(?:у|ем)|нуж(?:ен|на|ны|но)|требуется|ищется|задача\s*[:—-]|looking for|seeking|we need|hiring|need (?:a|an|someone))\b')
PAID = re.compile(r'\b(?:оплат[аыу]|оплачива\w*|бюджет\w*|гонорар\w*|paid|budget|fixed.fee|quote|(?:укажите|предложите|пришлите) (?:цену|стоимость)|(?:цен[уыа]|стоимость|ставка) (?:за|работы)|(?:rate|price) per)\b')
# A private offer is a verbatim scoped quote. Never infer that a numeric budget fits.
AMOUNT = re.compile(r'[$€£₽]|\b\d[\d \u202f.,–—-]*\s*(?:тыс|тысяч|руб|р\.|k\b|к\b|usd|eur|доллар|евро|за\s+(?:пост|карт|слайд|письмо))|\b(?:бюджет|оплата|ставка|потолок|цена|стоимость|budget|fee|rate)\b[^\n.!?]{0,18}\d')
UNIT_QUOTE = re.compile(r'\b(?:цен[ыу]|стоимость|ставк[уа]|(?:your )?(?:rate|price))\s+(?:за|per)\s+(?:одно? |one )?(?:изображение|пост|карусель|слайд|письмо|post|carousel|slide|email)\b')
SAMPLES = re.compile(r'\b(?:примеры?\s+работ|портфолио|кейсы|portfolio|work samples)\b')
LAYOUT = re.compile(r'\b(?:оформ\w*|дизайн\w*|верст\w*|сверст\w*|собрать|сборк\w*|адаптир\w*|разложить|перенести|макет\w*|layout|lay out|design(?:er)?|format|assemble|adapt)\b')
CAROUSEL = re.compile(r'\b(?:карусел\w*|carousels?|instagram cards?)\b')
DECK = re.compile(r'\b(?:презентаци\w*|presentations?|decks?)\b')
SLIDE = re.compile(r'\b(?:слайд\w*|slides?)\b')
EMAIL = re.compile(r'\b(?:e-?mails?|newsletters?|рассылк\w*|письм[аоу]|писем)\b')
TEMPLATE = re.compile(r'\b(?:шаблон\w*|образ(?:цу|ец)|templates?)\b')
# Without a template, require evidence of supplied material, not simply a file format.
MATERIAL = re.compile(r'(?:текст\w*|материал\w*|контент\w*|контент[- ]план|структур\w*)\s+(?:(?:уже|и фото)\s+)?(?:есть|готов\w*|дадим|предостав\w*|пришл\w*)|(?:готов\w*|дадим|предостав\w*|пришл\w*)\s+(?:весь\s+)?(?:текст\w*|материал\w*|контент\w*|структур\w*)|\b(?:provided|existing|supplied|ready) (?:copy|assets|content)|\b(?:copy|assets|content) (?:is |are )?(?:ready|provided|supplied)')
UNIT = re.compile(r'(?<![\w.,])(?P<count>\d{1,5}|одн[аоу]|один|one|a single)(?:\s*[-–—]\s*(?P<upper>\d{1,5}))?\s*[- ]?\s*(?P<unit>карточ(?:ек|ки|ку|ка)|слайд(?:ов|а)?|писем|письм[аоу]|cards?|slides?|emails?|newsletters?)(?!\w)')

EXCLUDE = re.compile(
    r'маркетплейс|wildberries|вайлдбер|карточ\w*\s+(?:для\s+)?товар|товарн\w*\s+карточ|'
    r'\b(?:ozon|озон|wb|вб)\b|'
    r'\b(?:казино|casino|gambl\w*|беттинг|betting|ставк[аи]\s+на\s+спорт|'
    r'букмекер\w*|bookmaker|лотере\w*|lottery|покер|poker|slots?|слот(?:ы|ов)?)\b')

# Negative evidence vetoes the entire post, not only the application paragraph.
VETO = re.compile(r'''
    \b(?:закрыт\w*|неактуаль\w*|не\s+актуаль\w*|стоп[- ]?(?:набор|отклик)\w*|нашли\s+\w+|исполнитель\s+найден|обновление\s*:|отбой|выполнен\w*|отклики\s+не\s+принима\w*|closed|filled|expired|no\s+longer|not\s+(?:hiring|accepting))\b
  | \b(?:срочн\w*|сегодня|завтра|вчера|дедлайн\w*|успеть|до\s+(?:\d|понедельника|вторника|среды|четверга|пятницы|субботы|воскресенья|вечера|утра)|urgent\w*|asap|deadline|tonight|tomorrow|today|by\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|\d))\b
  | (?<!\d)\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?(?!\d)|\b\d{1,2}\s+(?:январ|феврал|март|апрел|мая|июн|июл|август|сентябр|октябр|ноябр|декабр)\w*
  | \b(?:оклад\w*|зарплат\w*|з\s*/\s*п|офис\w*|штат\w*|фулл?тайм\w*|постоян\w*\s+(?:работ\w*|основ\w*)|занятость|график|стажиров\w*|в\s+месяц|ежеднев\w*|еженедель\w*|трудоустрой\w*|salary|salaried|full[- ]time|part[- ]time|per\s+month|office|internship|weekly|ongoing)\b
  | \b(?:тестов\w*|бесплат\w*|без\s+оплат\w*|не\s+оплачива\w*|бартер\w*|за\s+(?:опыт|отзыв)|депозит\w*|взнос\w*|unpaid|free|test\s+(?:task|assignment)|spec\s+work)\b
  | \b(?:ищу\s+(?:себе\s+)?(?:заказ\w*|клиент\w*|подработ\w*|работу)|мои\s+услуги|предлагаю\s+(?:свои\s+)?услуги|возьму\s+(?:заказ\w*|в\s+работу)|(?:сделаю|оформлю|разработаю|сверстаю)\b|looking\s+for\s+(?:clients|work)|my\s+services|hire\s+me|available\s+for\s+work)\b
  | \b(?:насмотренн\w*|вкус\w*|креативн\w*\s+(?:мышлен\w*|концепц\w*)|с\s+нуля|вау[- ]?эффект|wow.factor|art\s+direction|creative\s+vision|from\s+scratch)\b
  | \b(?:дайджест\w*|подборк\w*\s+(?:ваканси\w*|заказ\w*)|digest|roundup|анимаци\w*|иллюстраци\w*\s+с\s+нуля|копирайт\w*|написать\s+текст\w*|монтаж\w*|html|mjml|css|лендинг\w*|логотип\w*|рилс\w*|reels|coding|copywriting|branding)\b
  | \b(?:без\s+шаблон\w*|оформление\s+подписки|продаж[аи]\s+рекламы|(?:по|с)\s+вопрос\w*|вопросы\s+(?:в|пиш\w*)|по\s+поводу\s+рекламы|разместить\s+вакансию|for\s+(?:questions|sponsorships)|для\s+(?:вопросов|рекламы)|сопроводительн\w*\s+письмо)\b
  | \b(?:чувств\w*\s+стиля|арт[- ]дирек\w*|нестандартн\w*\s+визуал\w*|визуальн\w*\s+концепци\w*|фирменн\w*\s+стиль|иллюстрировать)\b
  | \b(?:уже\s+нашли|нашли\s*[.!]|больше\s+не\s+(?:ищем|ищу|нуж\w*)|неоплач\w*|безвозмезд\w*|на\s+волонтерск\w*|волонтер\w*|нашелся|прекращен\w*)\b
  | (?:^|[^\w])\+\d(?:[\s()-]*\d){7,14}\b|\b(?:анкета|через\s+форму|отклик\w*\s+по\s+почте|apply\s+(?:by\s+email|online))\b
  | \b(?:не\s+(?:пиш\w*|писать|присылать)|не\s+в\s+лич\w*|только\s+(?:через|на\s+почту)|do\s+not\s+(?:message|dm|apply)|no\s+dms?|application\s+form)\b
''', re.X)
OTHER_TOOL = re.compile(r'\b(?:пауэрпоинт\w*|power\s*point|pptx?|keynote|канв[аеуы]|canva|фотошоп\w*|adobe|photoshop|indesign|illustrator|инди[зс]айн\w*|гугл[- ]?(?:слайд|презентаци)\w*|google\s+slides|mailchimp|юнисендер|unisender|tilda)\b')
OPTIONAL_BEFORE = re.compile(r'(?:\b(?:figma|фигм[ае])\s*(?:или|/|or)\s*(?:в\s+)?|\b(?:optional|по желанию)\s*:\s*)$')
OPTIONAL_AFTER = re.compile(r'\s*(?:(?:или|/|or)\s*(?:в\s+)?(?:figma|фигм[ае])\b|[-—:(]?\s*(?:необязатель\w*|по желанию|optional)\b)')
# Only an instruction adjacent to the contact counts. In particular, a signature,
# an author credit or a "questions" address on a vacancy is not a solicitation.
CTA = re.compile(r'\b(?:отклик(?:и|аться|нуться|айтесь|нитесь)?|для отклика|пишите|напишите|написать|писать|присылайте|присылать|пришлите|отправляйте|отправить|подавайте заявку|apply|applications?|send|message|dm)\b'
                 r'(?:[ \t]+(?:отклик\w*|заявк\w*|кейс\w*|пример\w*|портфолио|работ\w*|цен\w*|стоимость|ставк\w*|ссылк\w*|мне|нам|сюда|личк\w*|личны\w*|сообщени\w*|на|в|лс|к|телеграм\w*|telegram|и|с|your|work|portfolio|rate|quote|to|via|at|me|us|on|and)){0,12}'
                 r'[\s:→—–-]{0,12}(?=@)')
# Numbered openings in one channel post can share a recruiter; one application
# instruction cannot be assumed to authorize a pitch for any one of the jobs.
OPENING = re.compile(r'(?m)^\s*(?:\d+[.)]\s+(?=\w)|(?:вакансия|заказ|job)\s*(?:[№#]\s*)?\d+\b)')
FOOTER = re.compile(r'^\s*(?:вакансия|фриланс|заказ|freelance|job opening|подписаться|подписывайтесь|опубликовать вакансию)[\s.!:—-]*$')


def _scope(text):
    carousel, deck, email = bool(CAROUSEL.search(text)), bool(DECK.search(text)), bool(EMAIL.search(text))
    slides = bool(SLIDE.search(text))
    if sum((carousel, deck or (slides and not carousel), email)) != 1:
        return None
    kind = 'carousel' if carousel else 'email' if email else 'slides'
    template, material = TEMPLATE.search(text), MATERIAL.search(text)
    unit_quote = UNIT_QUOTE.search(text)
    if not LAYOUT.search(text) or not (template or material or (unit_quote and SAMPLES.search(text))):
        return None
    matches = list(UNIT.finditer(text))
    if any(int(m['upper'] or '0') > 20 or (m['count'].isdigit() and int(m['count']) not in range(1, 21)) for m in matches):
        return None
    scope = [m for m in matches if (kind == 'email') == bool(re.match(r'пис|email|newsletter', m['unit']))]
    noun = {'slides': 'презентация', 'carousel': 'карусель', 'email': 'макет рассылки'}[kind]
    if scope:
        quantity = scope[0].group()
    elif unit_quote and SAMPLES.search(text):
        # A request for a per-item quote bounds the proposed unit, not the whole project.
        return kind, f'{noun}: оформление, запрошены примеры и {unit_quote.group()}'
    elif kind == 'email' and re.search(r'(?:макет|дизайн|шаблон)\s+(?:одного\s+)?(?:email[- ]?)?письма\b|\b(?:one|single|an?) (?:email|newsletter)\b', text):
        quantity = 'одно письмо'
    else:
        return None
    detail = 'по шаблону' if template else 'из готовых материалов' if material else 'с запросом цены за единицу'
    return kind, f'{noun}: {quantity}, {detail}'


def parse_post(msg, source, *, now=None, max_age_days=7, sources=()):
    """Parse an original channel post. Never interpret a parsed handle as proof of peer identity."""
    source = _name(source)
    if (not source or not 1 <= max_age_days <= MAX_DAYS or not isinstance(msg, types.Message)
            or not isinstance(msg.peer_id, types.PeerChannel) or not msg.post or not msg.date
            or msg.id <= 0 or msg.fwd_from or msg.via_bot_id or msg.reply_to or msg.reply_markup
            or not msg.message or len(msg.message) > 4096):
        return None
    now = time.time() if now is None else now
    posted = int(msg.date.timestamp())
    if not 0 <= now - posted <= max_age_days * 86400:
        return None
    text = _contact_text(msg)
    if (not text or VETO.search(text) or AMOUNT.search(text) or not BUYER.search(text)
            or EXCLUDE.search(text)
            or not PAID.search(text) or len(OPENING.findall(text)) > 1):
        return None
    handles = MENTION.findall(text)
    if len(set(handles)) != 1 or len(handles) != text.count('@'):
        return None
    handle = handles[0]
    if handle.endswith('bot') or handle in {source, *map(_name, sources)}:
        return None
    cta = CTA.search(text)
    if not cta or not text.startswith('@' + handle, cta.end()):
        return None
    # Optionality applies to that named editor only, never to requirements elsewhere in the ad.
    if any(not (OPTIONAL_BEFORE.search(text[:m.start()]) or OPTIONAL_AFTER.match(text, m.end()))
           for m in OTHER_TOOL.finditer(text)):
        return None
    # Strip just the solicitation, preserving the substance when both are on one line.
    brief = CTA.sub('', text)
    brief = re.sub(r'(?<!\w)#\w+|(?<!\w)@' + USERNAME, '', brief)
    brief = '\n'.join(line for line in brief.splitlines() if not FOOTER.fullmatch(line))
    scope = _scope(brief)
    if not scope:
        return None
    canonical = ' '.join(re.findall(r'\w+', brief))
    return dict(source=source, source_mid=msg.id, posted_at=posted,
                brief_hash=hashlib.sha256(canonical.encode()).hexdigest(), handle=handle,
                kind=scope[0], summary=' '.join(scope[1].split()))


async def _resolve(client, name):
    try:
        return await client.get_entity('@' + name)
    except (ValueError, errors.UsernameInvalidError, errors.UsernameNotOccupiedError):
        return None


async def find(client, sources: list[str], *, max_age_days: int = 7, limit: int = 40, review=None) -> list[dict]:
    """Scan up to `limit` latest posts per allowlisted username; propagate transport/flood errors."""
    if (not isinstance(sources, list) or len(sources) > MAX_SOURCES
            or type(limit) is not int or not 1 <= limit <= MAX_POSTS
            or type(max_age_days) is not int or not 1 <= max_age_days <= MAX_DAYS):
        raise ValueError('invalid source list or prospect scan limits')
    names = dict.fromkeys(map(_name, sources))
    if '' in names:
        raise ValueError('sources must be plain public channel usernames')
    now = time.time()
    briefs, humans, found = {}, {}, []
    for name in names:
        # Telethon resolves string usernames over the network even when the
        # channel is in the session. Refresh by ID, then verify its current name.
        if review is not None:
            try:
                channel = await client.get_entity(await client.get_input_entity('@'+name))
            except (ValueError, errors.UsernameInvalidError, errors.UsernameNotOccupiedError,
                    errors.ChannelPrivateError, errors.ChannelInvalidError):
                continue
        else:
            channel = await _resolve(client, name)
        if not public_broadcast(channel, name) or await source_status(client, channel) != 'eligible':
            continue
        async for msg in client.iter_messages(channel, limit=limit):
            if msg.date and msg.date.timestamp() < now - max_age_days * 86400:
                break
            if not isinstance(msg.peer_id, types.PeerChannel) or msg.peer_id.channel_id != channel.id:
                continue
            candidate = parse_post(msg, name, now=now, max_age_days=max_age_days, sources=names)
            if not candidate:
                if review is not None:
                    review(msg, name)
                continue
            key = candidate['brief_hash']
            previous = briefs.get(key)
            if key in briefs and (previous is None or previous['handle'] != candidate['handle']):
                briefs[key] = None  # conflicting reposts do not establish a safe destination
            elif previous is None or (candidate['posted_at'], candidate['source_mid']) > (previous['posted_at'], previous['source_mid']):
                candidate['source_id'] = channel.id
                briefs[key] = candidate
    for candidate in briefs.values():
        if candidate is None:
            continue
        handle = candidate['handle']
        if handle not in humans:
            peer = await _resolve(client, handle)
            humans[handle] = (peer.id if isinstance(peer, types.User) and not (peer.bot or
                              peer.deleted or peer.is_self or peer.scam or peer.fake or peer.support)
                              and _name(peer.username) == handle else None)
        if humans[handle]:
            candidate['peer_id'] = humans[handle]
            found.append(candidate)
    return sorted(found, key=lambda c: (-c['posted_at'], c['source'], -c['source_mid']))
