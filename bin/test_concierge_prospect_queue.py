"""Synthetic public posts and handles only. No Telegram sessions, sends, resolutions or network calls."""
from datetime import datetime, timezone
import sqlite3
import unittest

from telethon import types

import tgx_prospect_queue as queue
import tgx_prospect_finder as finder


NOW = 2_000_000_000
ACCOUNT = 42
SOURCE = 'studio_jobs'
HUMAN = 'fixture_buyer'
# The real brief the operator must be able to review: third-person "Ищут" after the #ищу tag, a numeric
# budget, a projected range of work with a daily rate and no single unit count, posts + carousels +
# stories, and one directly addressed contact behind an application instruction.
POSITIVE = ('#ищу #дизайнер\n'
            'Ищут графического дизайнера для Instagram. Разработка постов и каруселей. Создание сториз. '
            '40–45 постов/каруселей. 2–3 единицы контента в день. Оплата — 40 000 ₽. '
            'Отклики без портфолио рассматриваться не будут. Контакт: @' + HUMAN)


def post(text, *, mid=10, at=NOW - 60, channel=100, **kwargs):
    return types.Message(id=mid, date=datetime.fromtimestamp(at, timezone.utc),
                         peer_id=types.PeerChannel(channel), message=text, post=True, **kwargs)


def review(text, **kwargs):
    return queue.review(post(text, **kwargs), SOURCE, NOW)


def fresh_db():
    db = sqlite3.connect(':memory:')
    queue.ensure_schema(db)
    db.commit()
    return db


class ReviewTests(unittest.TestCase):
    def test_real_positive_is_admitted_with_metadata_only(self):
        meta = review(POSITIVE)
        self.assertIsNotNone(meta)
        self.assertEqual((meta['source'], meta['mid'], meta['posted'], meta['handle'], meta['kind']),
                         (SOURCE, 10, NOW - 60, HUMAN, 'carousel'))
        self.assertEqual(len(meta['digest']), 64)
        # The autosender stays strict on the very same post: admitting it here never weakens what it sends.
        self.assertIsNone(finder.parse_post(post(POSITIVE), SOURCE, now=NOW))

    def test_numeric_budget_and_projected_workload_without_unit_count(self):
        # Finder rejects this on the numeric amount; the review queue accepts it for a human reply.
        text = ('Ищем дизайнера: оформить карусель для бренда. Бюджет 30 000 руб. '
                'Присылайте портфолио в ЛС: @' + HUMAN)
        self.assertIsNotNone(finder.AMOUNT.search(text.casefold()))
        self.assertIsNone(finder.parse_post(post(text), SOURCE, now=NOW))
        self.assertEqual(review(text)['kind'], 'carousel')

    def test_each_layout_family_classified(self):
        cases = {
            'carousel': 'Ищем дизайнера оформить карусель для Instagram. Оплата есть. Контакт: @' + HUMAN,
            'slides': 'Нужен дизайнер собрать презентацию на 20 слайдов. Текст готов, оплата есть. Писать: @' + HUMAN,
            'email': 'Нужен дизайнер оформить макет письма для рассылки. Бюджет 15 000. Контакт: @' + HUMAN,
            'banner': 'Ищем дизайнера сверстать баннеры для сайта. Оплата сдельная. Контакт: @' + HUMAN,
            'stories': 'Ищем дизайнера для оформления сторис бренда. Оплата по договоренности. Писать: @' + HUMAN,
            'menu': 'Ищем дизайнера сверстать меню кафе. Оплата фикс. Контакт: @' + HUMAN,
        }
        for kind, text in cases.items():
            with self.subTest(kind=kind):
                meta = review(text)
                self.assertIsNotNone(meta, text)
                self.assertEqual(meta['kind'], kind)

    def test_requires_single_directly_tied_human_contact(self):
        body = 'Ищем дизайнера оформить карусель. Оплата есть.\n'
        for bad in ['Автор: @' + HUMAN,                          # signature, not an invitation
                    'Пишите @fixture_studiobot',                 # a bot
                    'Контакт: @' + HUMAN + ' или @fixture_alt',  # two contacts
                    'Контакт: @' + SOURCE,                       # the channel itself
                    'По вопросам рекламы пишите @' + HUMAN]:      # ads contact, not a job solicitation
            with self.subTest(bad=bad):
                self.assertIsNone(review(body + bad))
        self.assertIsNotNone(review(body + 'Контакт: @' + HUMAN))

    def test_link_obfuscation_and_hidden_contacts_rejected(self):
        text = 'Ищем дизайнера оформить карусель. Оплата есть. Контакт: тут'
        hidden = types.MessageEntityMentionName(offset=text.index('тут'), length=3, user_id=777)
        self.assertIsNone(queue.review(post(text, entities=[hidden]), SOURCE, NOW))

    def test_conservative_vetoes_still_apply(self):
        body = 'Ищем дизайнера оформить карусель.\n'
        tie = '\nКонтакт: @' + HUMAN
        for veto in ['Оплата есть, но вакансия закрыта',         # closed
                     'Первые макеты без оплаты',                 # unpaid test
                     'Оплата есть. Офис, зарплата по итогам',    # staff employment
                     'Оплата есть. Нужно тонкое чувство вкуса',  # taste / art direction
                     'Дайджест оплачиваемых заказов',            # aggregator
                     'Оплата есть. Обязателен PowerPoint']:      # required non-Figma tool
            with self.subTest(veto=veto):
                self.assertIsNone(review(body + veto + tie))

    def test_marketplace_cards_and_gambling_excluded(self):
        tie = ' Оплата есть. Контакт: @' + HUMAN
        for niche in ['Ищем дизайнера оформить карточки товара для маркетплейса.',
                      'Ищем дизайнера на карточки для Wildberries.',
                      'Ищем дизайнера оформить баннеры для казино.',
                      'Ищем дизайнера сверстать сторис для ставки на спорт.']:
            with self.subTest(niche=niche):
                self.assertIsNone(review(niche + tie))

    def test_no_handled_layout_family_rejected(self):
        self.assertIsNone(review('Ищем дизайнера оформить обложку книги. Оплата есть. Контакт: @' + HUMAN))

    def test_only_fresh_original_posts(self):
        self.assertIsNotNone(review(POSITIVE, at=NOW - queue.MAX_AGE))
        self.assertIsNone(review(POSITIVE, at=NOW - queue.MAX_AGE - 1))
        self.assertIsNone(review(POSITIVE, at=NOW + 60))
        self.assertIsNone(review(POSITIVE, fwd_from=types.MessageFwdHeader(
            date=datetime.fromtimestamp(NOW, timezone.utc))))
        self.assertIsNone(review(POSITIVE, via_bot_id=123))
        self.assertIsNone(review(POSITIVE, reply_to=types.MessageReplyHeader(reply_to_msg_id=1)))


class CollectTests(unittest.TestCase):
    def test_schema_is_metadata_only(self):
        db = fresh_db()
        cols = [row[1] for row in db.execute('PRAGMA table_info(prospect_queue)')]
        self.assertEqual(cols, ['account', 'source', 'mid', 'posted', 'handle', 'kind', 'digest'])

    def test_collect_stores_only_metadata_and_reports_insertion(self):
        db = fresh_db()
        self.assertTrue(queue.collect(db, ACCOUNT, post(POSITIVE), SOURCE, NOW))
        row = db.execute('SELECT account,source,mid,posted,handle,kind,digest FROM prospect_queue').fetchone()
        self.assertEqual(row[:6], (ACCOUNT, SOURCE, 10, NOW - 60, HUMAN, 'carousel'))
        self.assertEqual(len(row[6]), 64)
        # No column anywhere carries the post text.
        for value in row:
            self.assertNotIn('каруселей', str(value))

    def test_rejected_post_inserts_nothing(self):
        db = fresh_db()
        self.assertFalse(queue.collect(db, ACCOUNT, post('Просто новость канала без заказа.'), SOURCE, NOW))
        self.assertEqual(db.execute('SELECT count(*) FROM prospect_queue').fetchone()[0], 0)

    def test_same_post_is_idempotent(self):
        db = fresh_db()
        self.assertTrue(queue.collect(db, ACCOUNT, post(POSITIVE), SOURCE, NOW))
        self.assertFalse(queue.collect(db, ACCOUNT, post(POSITIVE), SOURCE, NOW))
        self.assertEqual(db.execute('SELECT count(*) FROM prospect_queue').fetchone()[0], 1)

    def test_reposted_brief_deduped_across_sources_by_digest(self):
        db = fresh_db()
        self.assertTrue(queue.collect(db, ACCOUNT, post(POSITIVE), SOURCE, NOW))
        repost = post('#фриланс\n' + POSITIVE.upper().replace('@FIXTURE_BUYER', '@FIXTURE_OTHER'),
                      mid=77, channel=200)
        self.assertIsNotNone(queue.review(repost, 'rival_jobs', NOW))
        self.assertFalse(queue.collect(db, ACCOUNT, repost, 'rival_jobs', NOW))
        self.assertEqual(db.execute('SELECT count(*) FROM prospect_queue').fetchone()[0], 1)

    def test_distinct_accounts_do_not_collide(self):
        db = fresh_db()
        self.assertTrue(queue.collect(db, ACCOUNT, post(POSITIVE), SOURCE, NOW))
        self.assertTrue(queue.collect(db, ACCOUNT + 1, post(POSITIVE), SOURCE, NOW))
        self.assertEqual(db.execute('SELECT count(*) FROM prospect_queue').fetchone()[0], 2)

    def test_collect_does_not_commit(self):
        db = fresh_db()
        self.assertTrue(queue.collect(db, ACCOUNT, post(POSITIVE), SOURCE, NOW))
        db.rollback()
        self.assertEqual(db.execute('SELECT count(*) FROM prospect_queue').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
