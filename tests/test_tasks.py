import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

from telethon.errors import FloodWaitError

from app import tasks
from app.ai.generator import build_prompt
from app.ai.openai_client import AIUnavailable
from app.api.schemas import FetchResult, NewsItemCreate
from app.models import NewsItem, PostStatus, Source, SourceType
from app.news_parser.sites import SiteParseException
from app.telegram.bot import TelegramNotConfigured
from app.telegram.publisher import PublishFloodWait, send_post
from celery_worker import celery_app


RU = 'Правительство утвердило новый план развития транспортной инфраструктуры регионов'
EN = 'The government approved a new plan for developing regional transport infrastructure'


def item(item_id: str, text: str, source: str = 'Example') -> NewsItemCreate:
    return NewsItemCreate(
        id=item_id, title=text, url=f'https://example.test/{item_id}', summary=text,
        source=source, published_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
    )


def source(source_id: int, type_: SourceType = SourceType.site) -> Source:
    return Source(id=source_id, type=type_, name=f'S{source_id}',
                  url=f'https://example.test/{source_id}', enabled=True)


class FilterNewsTests(unittest.TestCase):
    def test_keeps_only_allowed_languages(self):
        result = tasks.filter_news([item('1', RU), item('2', EN), item('3', '12345 🔥')],
                                   languages=['ru'], sources=[])
        self.assertEqual([i.id for i in result], ['1'])

    def test_filters_sources_case_insensitive(self):
        result = tasks.filter_news([item('1', RU, 'Lenta'), item('2', RU, 'Other')],
                                   languages=[], sources=['lenta'])
        self.assertEqual([i.id for i in result], ['1'])

    def test_empty_filters_keep_everything(self):
        items = [item('1', RU), item('2', EN)]
        self.assertEqual(tasks.filter_news(items, languages=[], sources=[]), items)


class CollectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = AsyncMock()
        patcher = patch.object(tasks, 'save_news', AsyncMock(side_effect=lambda s, r, items: len(items)))
        self.save_news = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(tasks, 'filter_news', side_effect=lambda items: items)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_collect_sites_skips_failed_site(self):
        sources = [source(1), source(2)]

        async def parse(src):
            if src.id == 1:
                raise SiteParseException('timeout')
            return [item('a', RU, src.name)]

        with patch.object(tasks, '_enabled_sources', AsyncMock(return_value=sources)), \
                patch.object(tasks, 'parse_site', side_effect=parse):
            results = await tasks.collect_sites(self.session, None)
        self.assertEqual(results, [FetchResult(source='S2', found=1, saved=1)])

    async def test_collect_channels_saves_each_channel(self):
        sources = [source(1, SourceType.tg), source(2, SourceType.tg)]
        parsed = {1: [item('a', RU)], 2: []}
        with patch.object(tasks, '_enabled_sources', AsyncMock(return_value=sources)), \
                patch.object(tasks, 'parse_channels', AsyncMock(return_value=parsed)):
            results = await tasks.collect_channels(self.session, None)
        self.assertEqual([(r.source, r.saved) for r in results], [('S1', 1), ('S2', 0)])

    async def test_collect_channels_without_telegram_config(self):
        with patch.object(tasks, '_enabled_sources', AsyncMock(return_value=[source(1, SourceType.tg)])), \
                patch.object(tasks, 'parse_channels', AsyncMock(side_effect=TelegramNotConfigured('нет'))):
            self.assertEqual(await tasks.collect_channels(self.session, None), [])
        self.save_news.assert_not_awaited()

    async def test_collect_source_dispatches_by_type(self):
        with patch.object(tasks, 'parse_channel', AsyncMock(return_value=[item('a', RU)])) as parse:
            result = await tasks.collect_source(self.session, None, source(7, SourceType.tg))
        parse.assert_awaited_once()
        self.assertEqual(result, FetchResult(source='S7', found=1, saved=1))


class GenerateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.claim = self._patch('claim_news', AsyncMock(return_value='token'))
        self.forget = self._patch('forget_news', AsyncMock())

    def _patch(self, name, mock):
        patcher = patch.object(tasks, name, mock)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def session(self, existing_post=None):
        session = AsyncMock()
        session.add = Mock(side_effect=lambda post: setattr(post, 'id', 10))
        session.get.return_value = NewsItem(**item('1', RU).model_dump())
        session.scalar.return_value = existing_post
        return session

    async def test_saves_generated_post(self):
        session = self.session()
        with patch.object(tasks, 'generate_post', AsyncMock(return_value=Mock(text='Пост'))):
            self.assertEqual(await tasks.generate_posts(session, None, ['1']), [10])
        post = session.add.call_args.args[0]
        self.assertEqual((post.news_id, post.generated_text, post.status),
                         ('1', 'Пост', PostStatus.generated))
        self.forget.assert_awaited_once()

    async def test_skips_news_with_post_or_claimed(self):
        generate = self._patch('generate_post', AsyncMock())
        self.assertEqual(await tasks.generate_posts(self.session(existing_post=5), None, ['1']), [])
        self.claim.return_value = None
        self.assertEqual(await tasks.generate_posts(self.session(), None, ['1']), [])
        generate.assert_not_awaited()

    async def test_stops_on_ai_error(self):
        generate = self._patch('generate_post', AsyncMock(side_effect=AIUnavailable('нет')))
        self.assertEqual(await tasks.generate_posts(self.session(), None, ['1', '2']), [])
        generate.assert_awaited_once()
        self.forget.assert_awaited_once()

    async def test_select_news_limits_batch(self):
        session = AsyncMock()
        session.scalars.return_value = Mock(all=Mock(
            return_value=[NewsItem(**item(str(i), RU).model_dump()) for i in range(3)]))
        with patch.object(tasks.settings, 'generate_batch_size', 2):
            self.assertEqual(await tasks.select_news(session, ['Example']), ['0', '1'])
        self.assertEqual(await tasks.select_news(session, []), [])

    def test_prompt_without_instruction(self):
        self.assertIn(RU, build_prompt(item('1', RU)))


class SendPostTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_message_id(self):
        client = Mock(send_message=AsyncMock(return_value=Mock(id=77)))
        self.assertEqual(await send_post(client, 'channel', 'текст'), 77)

    async def test_flood_wait_keeps_seconds(self):
        client = Mock(send_message=AsyncMock(side_effect=FloodWaitError(None, 42)))
        with self.assertRaises(PublishFloodWait) as ctx:
            await send_post(client, 'channel', 'текст')
        self.assertEqual(ctx.exception.seconds, 42)


class PipelineTests(unittest.TestCase):
    def test_chains_pass_data_between_tasks(self):
        celery_app.conf.task_always_eager = True
        self.addCleanup(setattr, celery_app.conf, 'task_always_eager', False)
        collected = [FetchResult(source='S1', found=1, saved=1)]

        def run(coro):
            return asyncio.run(coro)

        with patch.object(tasks, 'run_async', side_effect=run), \
                patch.object(tasks, '_with_resources', lambda func: func(None, None)), \
                patch.object(tasks, 'collect_sites', AsyncMock(return_value=collected)), \
                patch.object(tasks, 'collect_channels', AsyncMock(return_value=[])), \
                patch.object(tasks, 'select_news', AsyncMock(return_value=['n1'])) as select, \
                patch.object(tasks, 'generate_posts', AsyncMock(return_value=[10])) as generate, \
                patch.object(tasks, 'publish_posts', AsyncMock(return_value=[10])) as publish:
            result = tasks.run_pipeline_task()

        self.assertEqual(set(result), {'sites', 'telegram'})
        self.assertEqual([c.args[1] for c in select.await_args_list], [['S1'], []])
        self.assertEqual([c.args[2] for c in generate.await_args_list], [['n1'], ['n1']])
        publish.assert_awaited_with(post_ids=None, force=False)
        self.assertEqual(publish.await_count, 2)


class RunAsyncTests(unittest.TestCase):
    def test_returns_result_and_disposes_engine(self):
        async def job():
            return 42

        with patch.object(tasks, 'engine', Mock(dispose=AsyncMock())) as engine:
            self.assertEqual(tasks.run_async(job()), 42)
        engine.dispose.assert_awaited_once()

    def test_disposes_engine_on_error(self):
        async def job():
            raise RuntimeError('boom')

        with patch.object(tasks, 'engine', Mock(dispose=AsyncMock())) as engine:
            with self.assertRaises(RuntimeError):
                tasks.run_async(job())
        engine.dispose.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
