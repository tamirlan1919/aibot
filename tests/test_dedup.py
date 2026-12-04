import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock

from redis.exceptions import RedisError

from app.api.schemas import NewsItemCreate
from app.tasks import save_news
from app.utils import claim_news, forget_news, news_id, normalize_url


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.last_ttl = None

    async def set(self, key, value, *, nx, ex):
        self.last_ttl = ex
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    async def eval(self, script, count, key, token):
        assert count == 1
        if self.values.get(key) != token:
            return 0
        del self.values[key]
        return 1


def item(item_id: str) -> NewsItemCreate:
    return NewsItemCreate(
        id=item_id,
        title='Title',
        url=f'https://example.test/{item_id}',
        summary='Summary',
        source='Example',
        published_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
    )


class NewsIdentityTests(unittest.TestCase):
    def test_normalize_url_keeps_meaningful_query(self):
        self.assertEqual(
            normalize_url('HTTPS://Example.TEST:443/a?article=7#comments'),
            'https://example.test/a?article=7',
        )
        self.assertEqual(normalize_url('https://example.test'), 'https://example.test/')
        with self.assertRaises(ValueError):
            normalize_url('javascript:alert(1)')

    def test_news_id_is_stable_and_telegram_keeps_existing_format(self):
        first = news_id('site', 'https://example.test/news', url='HTTPS://EXAMPLE.TEST:443/a#comments')
        second = news_id('site', 'https://example.test/news', url='https://example.test/a')
        self.assertEqual(first, second)
        self.assertEqual(first, news_id('site', 'https://other.test/rss', url='https://example.test/a'))
        self.assertEqual(news_id('tg', 'https://t.me/channel', external_id=42), 'tg:channel:42')


class RedisClaimTests(unittest.IsolatedAsyncioTestCase):
    async def test_claim_is_exclusive_and_release_checks_token(self):
        redis = FakeRedis()
        token = await claim_news(redis, 'site:one')
        self.assertIsNotNone(token)
        self.assertEqual(redis.last_ttl, 300)
        self.assertIsNone(await claim_news(redis, 'site:one'))
        self.assertFalse(await forget_news(redis, 'site:one', 'someone-else'))
        redis.values['news:claim:site:one'] = 'new-owner'
        self.assertFalse(await forget_news(redis, 'site:one', token))
        self.assertEqual(redis.values['news:claim:site:one'], 'new-owner')
        redis.values['news:claim:site:one'] = token
        self.assertTrue(await forget_news(redis, 'site:one', token))
        self.assertIsNotNone(await claim_news(redis, 'site:one'))

    async def test_save_uses_database_conflict_result_and_releases_claim(self):
        redis = FakeRedis()
        session = AsyncMock()
        session.scalar.side_effect = ['site:one', None]
        saved = await save_news(session, redis, [item('site:one'), item('site:two')])
        self.assertEqual(saved, 1)
        self.assertEqual(session.commit.await_count, 2)
        self.assertEqual(redis.values, {})
        statement = session.scalar.await_args_list[0].args[0]
        self.assertIn('ON CONFLICT (id) DO NOTHING', str(statement))

    async def test_save_rolls_back_and_releases_claim_on_error(self):
        redis = FakeRedis()
        session = AsyncMock()
        session.scalar.side_effect = RuntimeError('database unavailable')
        with self.assertRaises(RuntimeError):
            await save_news(session, redis, [item('site:one')])
        session.rollback.assert_awaited_once()
        self.assertEqual(redis.values, {})

    async def test_save_uses_database_when_redis_is_unavailable(self):
        redis = FakeRedis()
        redis.set = AsyncMock(side_effect=RedisError('offline'))
        session = AsyncMock()
        session.scalar.return_value = 'site:one'
        self.assertEqual(await save_news(session, redis, [item('site:one')]), 1)
        session.commit.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
