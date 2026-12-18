"""Telegram job-source checks, independent of vacancy text and subscriber reach."""
import re
import unicodedata

from telethon import errors, functions

# Telegram's verification is a separate object; the icon need not appear in about.
REGISTRATION_ICON = 5800899949440800754
REGISTRATION_BOT = 7466429266
BADGE = re.compile(r'(?<!\w)[аa]\s*\+(?!\w)', re.I)
REGISTRY = re.compile(r'\b(?:ркн|rkn|роскомнадзор\w*)\b|gosuslugi\.ru/snet(?:/|\b)', re.I)


def profile_status(channel, full):
    if not full or full.id != channel.id or not isinstance(full.about, str):
        return 'unverified'
    badge = getattr(full, 'bot_verification', None)
    description = getattr(badge, 'description', '')
    labels = (channel.title, full.about, getattr(description, 'text', description) or '')
    text = unicodedata.normalize('NFKC', '\n'.join(labels))
    text = ''.join(c for c in text if unicodedata.category(c) != 'Cf')
    icon = getattr(channel, 'bot_verification_icon', None)
    if (icon == REGISTRATION_ICON or getattr(badge, 'icon', None) == REGISTRATION_ICON or
            getattr(badge, 'bot_id', None) == REGISTRATION_BOT or REGISTRY.search(text)):
        return 'rkn'
    if BADGE.search(text):
        return 'a_plus'
    count = getattr(full, 'participants_count', None)
    # This is not a registry lookup. Defer large channels without a clear
    # status and unidentified verification marks instead of assuming eligibility.
    if badge or icon or not isinstance(count, int) or count <= 0 or count >= 10_000:
        return 'unverified'
    return 'eligible'


async def source_status(client, channel):
    try:
        result = await client(functions.channels.GetFullChannelRequest(channel), flood_sleep_threshold=0)
    except errors.FloodError:
        raise
    except (ValueError, errors.BadRequestError, errors.ForbiddenError):
        return 'unverified'
    return profile_status(channel, result.full_chat)
