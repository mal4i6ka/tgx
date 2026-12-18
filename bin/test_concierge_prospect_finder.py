"""Synthetic public posts and users only. No Telegram sessions or network calls."""
from datetime import datetime, timezone
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import sqlite3

from telethon import types

import tgx_prospect_finder as finder
from tgx_source_policy import profile_status
from tgx_monitor import eligible_leads


NOW = 2_000_000_000
SOURCE = 'fixture_jobs'
HUMAN = 'fixture_editor'
BRIEF = 'Ищем дизайнера: оформить карусель на 8 карточек по нашему шаблону. Бюджет обсудим.'
CTA = 'Присылайте портфолио в ЛС: @' + HUMAN


def post(text, *, mid=10, at=NOW - 60, channel=100, **kwargs):
    return types.Message(id=mid, date=datetime.fromtimestamp(at, timezone.utc),
                         peer_id=types.PeerChannel(channel), message=text, post=True, **kwargs)


def parse(text, **kwargs):
    return finder.parse_post(post(text, **kwargs), SOURCE, now=NOW)


def offset(text, needle):
    return len(text[:text.index(needle)].encode('utf-16-le')) // 2


class ParseTests(unittest.TestCase):
    def test_concrete_small_orders(self):
        for text, kind, detail in [
            (BRIEF, 'carousel', '8 карточек'),
            ('Нужно сверстать презентацию на 12 слайдов. Текст готов, оплату обсудим.', 'slides', '12 слайдов'),
            ('Ищем подрядчика на макет письма для рассылки в Figma, есть шаблон. Работа оплачивается.', 'email', 'одно письмо'),
            ('We need a designer to format 6 slides using our template. Paid commission.', 'slides', '6 slides'),
            ('Нужны посты-карусели. Оформление для студии, нужны примеры работ и цены за пост.', 'carousel', 'цены за пост'),
        ]:
            with self.subTest(text=text):
                lead = parse(text + '\n' + CTA + '.')
                self.assertEqual((lead['kind'], lead['handle'], lead['source']), (kind, HUMAN, SOURCE))
                self.assertIn(detail, lead['summary'])
                self.assertNotIn('@', lead['summary'])
        lead = parse('Вакансия. Нужны ребята для оформления постов-каруселей. Что отправить: '
                     'ваши примеры работ и цены за изображение / пост. Откликаться в телеграмм: @' + HUMAN)
        self.assertIn('изображение', lead['summary'])
        self.assertNotIn('шаблон', lead['summary'])

    def test_entity_offsets_are_utf16_and_hidden_target_is_authoritative(self):
        label = 'Откликнуться'
        text = '📐 ' + BRIEF + '\n' + label
        entity = types.MessageEntityTextUrl(offset=offset(text, label), length=len(label), url='https://t.me/' + HUMAN)
        self.assertEqual(parse(text, entities=[entity])['handle'], HUMAN)
        entity.url += '?start=job'
        self.assertIsNone(parse(text, entities=[entity]))
        target = 'https://t.me/' + HUMAN
        text = '📰 ' + BRIEF + '\nПишите: ' + target
        visible = types.MessageEntityUrl(offset=offset(text, target), length=len(target))
        self.assertEqual(parse(text, entities=[visible])['handle'], HUMAN)
        self.assertEqual(parse(text)['handle'], HUMAN)
        text = BRIEF + '\n' + CTA
        wrong = types.MessageEntityTextUrl(offset=offset(text, '@'), length=len(HUMAN) + 1, url='https://t.me/fixture_other')
        self.assertIsNone(parse(text, entities=[wrong]))

    def test_text_is_not_authorization_for_other_contacts(self):
        for instruction in ['Редактор: @' + HUMAN, 'Откликнуться под постом. Автор: @' + HUMAN,
                            'Откликнуться по анкете. По вопросам рекламы пишите @' + HUMAN,
                            'Пишите @fixture_jobs', 'Пишите @fixture_applybot',
                            CTA + ' или @fixture_alternate', 'Пишите https://t.me/fixture_jobs/100',
                            'Пишите https://example.invalid/' + HUMAN, CTA + ' или hr@example.invalid',
                            CTA + '. Но отклики только через форму.']:
            with self.subTest(instruction=instruction):
                self.assertIsNone(parse(BRIEF + '\n' + instruction))
        self.assertIsNone(finder.parse_post(post(BRIEF + '\n' + CTA), SOURCE, now=NOW, sources=[HUMAN]))

    def test_scope_and_terms_veto_otherwise_plausible_job(self):
        for condition in ['Вакансия закрыта', 'Специалиста уже нашли', 'Нужно завтра к обеду',
                          'Прислать до 15 декабря', 'Офис два дня в неделю', 'Зарплата по итогам собеседования',
                          'Заказ только после тестового задания', 'Первые макеты без оплаты', 'Ищу работу',
                          'Нужно очень тонкое чувство вкуса', 'Обязателен PowerPoint', 'Финальный файл .pptx',
                          'Дополнительно требуется макет письма', 'Дайджест заказов', 'Бюджет до 5 000 руб.',
                          'Ставка 100 за карточку', 'Дополнительно 50 слайдов', 'Затем написать текст']:
            with self.subTest(condition=condition):
                self.assertIsNone(parse(f'{BRIEF}\n{condition}\n{CTA}'))
        self.assertIsNotNone(parse(f'{BRIEF}\nМожно в Figma или Canva.\n{CTA}'))
        for vague in ['Ищем дизайнера для презентаций. Бюджет обсуждается.',
                      'Ищем дизайнера на 5 слайдов, задача творческая. Бюджет обсуждается.',
                      'Нужен дизайнер каруселей, нужны примеры работ и цены.']:
            self.assertIsNone(parse(vague + '\n' + CTA))

    def test_only_fresh_original_posts(self):
        text = BRIEF + '\n' + CTA
        self.assertIsNone(parse(text, at=NOW - 7 * 86400 - 1))
        self.assertIsNone(parse(text, at=NOW + 60))
        self.assertIsNone(parse(text, fwd_from=types.MessageFwdHeader(date=datetime.fromtimestamp(NOW, timezone.utc))))
        self.assertIsNone(parse(text, reply_to=types.MessageReplyHeader(reply_to_msg_id=1)))
        self.assertIsNone(parse(text, via_bot_id=12345))

    def test_hash_identifies_brief_not_post_or_destination(self):
        first = parse(BRIEF + '\n' + CTA)
        repost = parse('#Фриланс\nВакансия\n' + BRIEF.upper() + '\nПишите: @fixture_another\n#design', mid=33)
        self.assertEqual(first['brief_hash'], repost['brief_hash'])
        self.assertNotEqual(first['brief_hash'], parse(BRIEF.replace('8', '7') + '\n' + CTA)['brief_hash'])


class EligibilityTests(unittest.TestCase):
    def test_profile_not_post(self):
        src = SimpleNamespace(id=10, title='Студия')
        full = SimpleNamespace(id=10, about='Новые брифы', participants_count=8000)
        self.assertEqual(profile_status(src,full), 'eligible')
        for text,expected in [('Канал A+', 'a_plus'), ('А\u200b＋', 'a_plus'),
                              ('РКН: https://vk.cc/example', 'rkn'),
                              ('https://www.gosuslugi.ru/snet/example', 'rkn')]:
            full.about = text
            with self.subTest(description=text):
                self.assertEqual(profile_status(src,full), expected)
        full.about = ''
        src.bot_verification_icon = 5800899949440800754
        self.assertEqual(profile_status(src,full), 'rkn')
        src.bot_verification_icon = None
        for count in (None, 10000, 12000):
            full.participants_count = count
            self.assertEqual(profile_status(src,full), 'unverified')

    def test_alerts_require_recent_eligibility_for_the_same_channel(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript('''CREATE TABLE leads(source,mid,category,digest,posted);
            INSERT INTO leads VALUES('studio', 3, 'slides', 'first', 9900),
                                    ('other', 7, 'email', 'second', 9901);''')
        self.assertEqual(list(eligible_leads(db,0,10000)), [])
        db.executescript('''CREATE TABLE source_status(source,status,checked);
            INSERT INTO source_status VALUES('studio','eligible',9980),('other','rkn',9990);''')
        self.assertEqual(list(eligible_leads(db,0,10000)), [('studio',3,'slides','first')])
        self.assertEqual(list(eligible_leads(db,0,15000)), [])


class ScanTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_allowlist_actual_humans_and_recent_window(self):
        def channel(id, username, broadcast):
            return types.Channel(id=id, title='Fixture', photo=types.ChatPhotoEmpty(),
                                 date=datetime.fromtimestamp(NOW, timezone.utc), username=username,
                                 broadcast=broadcast, megagroup=not broadcast)
        src = channel(100, SOURCE, True)
        directory = {SOURCE: src, 'fixture_group': channel(101, 'fixture_group', False),
                     HUMAN: types.User(1, username=HUMAN), 'fixture_system': types.User(2, username='fixture_system', bot=True),
                     'fixture_alias': types.User(3, username='fixture_changed')}
        history = [post(BRIEF + '\n' + CTA, mid=18), post(BRIEF + '\n' + CTA, mid=17),
                   post(BRIEF.replace('8', '6') + '\nПишите @fixture_system', mid=16),
                   post(BRIEF.replace('8', '4') + '\nПишите @fixture_alias', mid=15),
                   post(BRIEF + '\nПишите @fixture_unknown', mid=14, at=NOW - 10 * 86400)]
        class Reader:
            async def __call__(self, req, *, flood_sleep_threshold):
                return SimpleNamespace(full_chat=SimpleNamespace(id=100, about='', participants_count=950))
            async def get_entity(self, key):
                return directory[key.removeprefix('@')]

            async def iter_messages(self, entity, limit):
                assert entity is src and limit == 9
                for msg in history[:limit]:
                    yield msg
        with patch.object(finder.time, 'time', return_value=NOW):
            leads = await finder.find(Reader(), ['@' + SOURCE.upper(), SOURCE, 'fixture_group'], limit=9)
        self.assertEqual([(lead['source_mid'], lead['peer_id'], lead['source_id']) for lead in leads], [(18, 1, 100)])
        src.title='Fixture А+'
        with patch.object(finder.time, 'time', return_value=NOW):
            self.assertEqual(await finder.find(Reader(), [SOURCE], limit=9), [])
        src.title='Fixture'
        # The same opening now points at a different contact. Do not choose either,
        # or resolve the otherwise unknown destination of the conflicting repost.
        history.insert(0, post(BRIEF + '\nПишите @fixture_conflict', mid=19))
        with patch.object(finder.time, 'time', return_value=NOW):
            self.assertEqual(await finder.find(Reader(), [SOURCE], limit=9), [])

    async def test_invalid_limits_and_non_username_sources_do_not_fetch(self):
        for sources, kwargs in [(['https://t.me/fixture_jobs'], {}), ([SOURCE], {'max_age_days': 8}),
                                ([SOURCE], {'limit': 101}), ([SOURCE] * 33, {})]:
            with self.assertRaises(ValueError):
                await finder.find(None, sources, **kwargs)
