"""Review queue of paid design commissions a human will answer; metadata only, no post text, no network.

The autosend finder (tgx_prospect_finder) is deliberately strict: it demands a verbatim per-project
quote and an exact unit count because it writes the first message itself. This queue is the broader,
human-in-the-loop counterpart. It admits a paid design brief even when the budget is a plain number and
the workload is only a projected range with no specified unit count, because the operator — not an
automation — decides whether and how to reply. It stays conservative by reusing the finder's own vetoes
*unchanged*, so admitting a lead here never relaxes what the autosender is willing to send.

`collect` is called synchronously while the caller is already walking a channel it has confirmed eligible
(tgx_source_policy.source_status) and a genuine public broadcast (tgx_prospect_finder.public_broadcast)
whose id matches the message. It never sends, resolves usernames, or reaches the network; it records only
metadata (never the post text) and leaves committing to the parent.
"""
import hashlib
import re

from telethon import types

import tgx_prospect_finder as _f

# Posts older than this are stale for an outbound reply; the finder's window is longer and text-agnostic.
MAX_AGE = 72 * 3600

# Layout families the operator takes on, beyond the autosender's carousel/slides/email.
BANNER = re.compile(r'\b(?:баннер\w*|banners?|ресайз\w*|resize|перекро\w*)\b')
STORIES = re.compile(r'\b(?:стори(?:с|з)\w*|stories|story|инстастори\w*)\b')
MENU = re.compile(r'\b(?:меню|menus?)\b')

# A contact label that directly introduces the single @handle. Mirrors the finder's CTA adjacency rule
# (the handle must sit right after the instruction, never a stray signature or author credit) but also
# accepts an explicit "контакт"/"для связи" marker, which channels often use in place of a verb.
TIE = re.compile(
    r'\b(?:отклик(?:и|аться|нуться|айтесь|нитесь)?|для отклика|как откликнуться|пишите|напишите|'
    r'написать|писать|присылайте|присылать|пришлите|отправляйте|отправить|подавайте заявку|заявк\w*|'
    r'контакт\w*|для связи|связаться|связь|tg|тг|телеграм\w*|telegram|apply|applications?|contact|'
    r'send|message|dm|write|reach)\b'
    r'(?:[ \t]+(?:отклик\w*|заявк\w*|кейс\w*|пример\w*|портфолио|работ\w*|цен\w*|стоимость|ставк\w*|'
    r'ссылк\w*|мне|нам|сюда|личк\w*|личны\w*|сообщени\w*|на|в|лс|к|телеграм\w*|telegram|и|с|your|work|'
    r'portfolio|rate|quote|to|via|at|me|us|on|and|out)){0,12}'
    r'[\s:→—–()\[\].,-]{0,12}(?=@)')


def ensure_schema(db):
    """Create the metadata-only queue once. Called by the parent; collect() never touches the schema."""
    db.executescript('''CREATE TABLE IF NOT EXISTS prospect_queue(
        account INTEGER, source TEXT, mid INTEGER, posted INTEGER, handle TEXT, kind TEXT, digest TEXT,
        PRIMARY KEY(account,source,mid), UNIQUE(account,digest));''')


def _kind(text):
    """First matching layout family, or None. Carousel outranks slides so a posts/carousels brief lands там."""
    if _f.CAROUSEL.search(text):
        return 'carousel'
    if _f.DECK.search(text) or _f.SLIDE.search(text):
        return 'slides'
    if _f.EMAIL.search(text):
        return 'email'
    if BANNER.search(text):
        return 'banner'
    if STORIES.search(text):
        return 'stories'
    if MENU.search(text):
        return 'menu'
    return None


def review(msg, source, now):
    """Return queue metadata for an original, paid, soliciting design post, else None. No network, no sends."""
    source = _f._name(source)
    if (not source or not isinstance(msg, types.Message)
            or not isinstance(msg.peer_id, types.PeerChannel) or not msg.post or not msg.date
            or msg.id <= 0 or msg.fwd_from or msg.via_bot_id or msg.reply_to or msg.reply_markup
            or not msg.message or len(msg.message) > 4096):
        return None
    posted = int(msg.date.timestamp())
    if not 0 <= now - posted <= MAX_AGE:
        return None
    # _contact_text normalises links and rejects obfuscated contacts, hidden mentions, emails and phones.
    text = _f._contact_text(msg)
    # A numeric budget is allowed here (no AMOUNT veto), but every spam/closed/unpaid/staff/taste/aggregator
    # signal the finder vetoes still disqualifies the post outright.
    if (not text or _f.VETO.search(text) or _f.EXCLUDE.search(text) or not _f.BUYER.search(text)
            or not _f.PAID.search(text) or len(_f.OPENING.findall(text)) > 1):
        return None
    handles = _f.MENTION.findall(text)
    if len(set(handles)) != 1 or len(handles) != text.count('@'):
        return None
    handle = handles[0]
    if handle.endswith('bot') or handle == source:
        return None
    tie = TIE.search(text)
    if not tie or not text.startswith('@' + handle, tie.end()):
        return None
    # A non-Figma tool disqualifies only when it is required, exactly as the finder treats optionality.
    if any(not (_f.OPTIONAL_BEFORE.search(text[:m.start()]) or _f.OPTIONAL_AFTER.match(text, m.end()))
           for m in _f.OTHER_TOOL.finditer(text)):
        return None
    brief = TIE.sub('', text)
    brief = re.sub(r'(?<!\w)#\w+|(?<!\w)@' + _f.USERNAME, '', brief)
    brief = '\n'.join(line for line in brief.splitlines() if not _f.FOOTER.fullmatch(line))
    if not _f.LAYOUT.search(brief):
        return None
    kind = _kind(brief)
    if not kind:
        return None
    # Digest ignores post id, source, hashtags, footers, the contact and case, so reposts of one brief
    # collapse under UNIQUE(account,digest).
    canonical = ' '.join(re.findall(r'\w+', brief))
    return dict(source=source, mid=msg.id, posted=posted, handle=handle, kind=kind,
                digest=hashlib.sha256(canonical.encode()).hexdigest())


def collect(db, account, msg, source, now):
    """Store review metadata for one post from an already-verified eligible source. Returns whether inserted."""
    meta = review(msg, source, now)
    if meta is None:
        return False
    cur = db.execute(
        'INSERT OR IGNORE INTO prospect_queue(account,source,mid,posted,handle,kind,digest) '
        'VALUES(?,?,?,?,?,?,?)',
        (account, meta['source'], meta['mid'], meta['posted'], meta['handle'], meta['kind'], meta['digest']))
    return cur.rowcount == 1
