import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar

from celery import chain
from langdetect import DetectorFactory, LangDetectException, detect
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError, RedisError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ai.generator import generate_post
from app.ai.openai_client import AIError
from app.api.schemas import FetchResult, NewsItemCreate
from app.config import settings
from app.models import NewsItem, SessionLocal, Source, SourceType, engine, Post, PostStatus
from app.news_parser.sites import SiteParseException, parse_site
from app.news_parser.telegram import parse_channel, parse_channels
from app.telegram.bot import TelegramNotConfigured, connected_client
from app.telegram.publisher import resolve_channel, send_post, format_post, PublishError, PublishFloodWait
from app.utils import claim_news, forget_news, make_redis
from celery_worker import celery_app


logger = logging.getLogger(__name__)

T = TypeVar('T')

TELEGRAM_TASK = 'collect_telegram'
TELEGRAM_QUEUE = 'collect_telegram'
SITE_CONCURRENCY = 5

# Временные сбои сети, БД и брокера — Celery повторит задачу с паузой.
RETRY_ON = (OSError, OperationalError, InterfaceError, RedisConnectionError)

COOLDOWN_KEY='publish:cooldown'
SENT_KEY='published:post:{}'
SENT_TTL = 30 * 86400

# Не меньше task_time_limit: блокировка не должна истечь, пока пост генерируется.
GENERATE_CLAIM_TTL = 700


async def _generated_post_ids() -> list[int]:
    async with AsyncSession(engine) as session:
        stmt = (
            select(Post.id)
            .where(Post.status == PostStatus.generated)
            .order_by(Post.id)
            .limit(settings.publish_barch_size)
        )
        result = (await session.scalars(stmt)).all()
        return list(result)


async def publish_posts(post_ids: list[int] | None = None, force: bool = False) -> list[int]:
    if post_ids is None:
        post_ids = await _generated_post_ids()
    if not post_ids:
        return []

    published = []
    client = await connected_client()
    try:
        async with make_redis() as redis:
            channel = await resolve_channel(client)
            for post_id in post_ids[:settings.publish_barch_size]:
                async with SessionLocal() as session:
                    stmt = (
                        select(Post)
                        .where(Post.id == post_id, Post.status == PostStatus.generated)
                        .options(selectinload(Post.news))
                        .with_for_update(skip_locked=True)
                    )
                    post = await session.scalar(stmt)
                    if post is None:
                        continue

                    gap = settings.publish_min_interval * 60
                    if force and gap:
                        await redis.set(COOLDOWN_KEY, "1", ex=gap)

                    sent_key = SENT_KEY.format(post_id)
                    message_id = await redis.get(sent_key)

                    if message_id is None:
                        try:
                            message_id = await send_post(
                                client,
                                channel,
                                format_post(post.generated_text or "",
                                post.news.url)
                            )
                        except PublishError as e:
                            post.status = PostStatus.failed
                            await session.commit()
                            logger.error('Пост не опубликован')
                            continue
                        await redis.set(sent_key, message_id, ex=SENT_TTL)
                    else:
                        logger.warning('Пост уже отправлен')

                    post.status = PostStatus.published
                    post.published_at = datetime.now(timezone.utc)
                    await session.commit()
                    published.append(post.id)
                    logger.info('Опубликован пост')
    finally:
        await client.disconnect()

    return published



@celery_app.task(
    name='publish_posts',
    bind=True,
    autoretry_for=RETRY_ON,
    retry_backoff=True,
    max_retries=5
)
def publish_posts_task(self, post_ids: list[int] | None = None, force: bool = False) -> list[int]:
    try:
        return run_async(publish_posts(post_ids=post_ids, force=force))
    except PublishFloodWait as exc:
        raise self.retry(exc=exc, countdown=exc.seconds + 5)









async def _claim_all(redis: Redis | None,
                     items: list[NewsItemCreate]) -> tuple[list[NewsItemCreate], dict[str, str]]:
    """Занимает записи в Redis; возвращает те, что надо вставлять, и токены блокировок."""
    claims: dict[str, str] = {}
    if redis is None:
        return items, claims
    try:
        for item in items:
            token = await claim_news(redis, item.id)
            if token is not None:
                claims[item.id] = token
    except RedisError as exc:
        # Без Redis дубли всё равно отсечёт первичный ключ PostgreSQL.
        logger.warning('Redis недоступен, проверяем дубли в PostgreSQL: %s', exc)
        return items, claims
    return [item for item in items if item.id in claims], claims


async def _release_all(redis: Redis | None, claims: dict[str, str]) -> None:
    if redis is None:
        return
    for item_id, token in claims.items():
        try:
            await forget_news(redis, item_id, token)
        except RedisError as exc:
            logger.warning('Не удалось снять блокировку новости %s: %s', item_id, exc)


async def save_news(session: AsyncSession, redis: Redis | None,
                    items: list[NewsItemCreate]) -> int:
    """Сохраняет новые записи; первичный ключ PostgreSQL решает вопрос дублей.

    Возвращает число реально вставленных записей.
    """
    unique = list({item.id: item for item in items}.values())
    fresh, claims = await _claim_all(redis, unique)
    try:
        if not fresh:
            return 0
        stmt = (
            pg_insert(NewsItem)
            .values([item.model_dump() for item in fresh])
            .on_conflict_do_nothing(index_elements=[NewsItem.id])
            .returning(NewsItem.id)
        )
        try:
            inserted = (await session.scalars(stmt)).all()
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
        return len(inserted)
    finally:
        # После коммита дубли отсекает PostgreSQL, держать блокировки до TTL незачем.
        await _release_all(redis, claims)


# ---------------------------------------------------------------- фильтрация

DetectorFactory.seed = 0  # без seed langdetect на одном тексте может отвечать по-разному


def _language(item: NewsItemCreate) -> str | None:
    text = ' '.join(part for part in (item.title, item.summary) if part)
    try:
        return detect(text).lower()
    except LangDetectException:  # пустой текст, только ссылки/эмодзи/цифры
        return None


def filter_news(items: list[NewsItemCreate], *,
                languages: list[str] | None = None,
                sources: list[str] | None = None) -> list[NewsItemCreate]:
    """Оставляет новости нужных языков и источников.

    По умолчанию берёт FILTER_LANGUAGES и FILTER_SOURCES из настроек.
    Пустой список — фильтр выключен. Источники сравниваются по имени без учёта регистра.
    Новость, язык которой определить не удалось, при включённом фильтре языков отбрасывается.
    """
    #TODO расширить фильтрацию
    languages = settings.filter_languages_list if languages is None else languages
    sources = settings.filter_sources_list if sources is None else sources
    allowed_languages = {lang.lower() for lang in languages}
    allowed_sources = {name.casefold() for name in sources}

    result: list[NewsItemCreate] = []
    for item in items:
        if allowed_sources and item.source.casefold() not in allowed_sources:
            continue
        if allowed_languages and _language(item) not in allowed_languages:
            continue
        result.append(item)
    return result



# ---------------------------------------------------------------- сбор

async def _enabled_sources(session: AsyncSession, type_: SourceType) -> list[Source]:
    stmt = (
        select(Source)
        .where(Source.enabled.is_(True), Source.type == type_)
        .order_by(Source.id)
    )
    return list((await session.scalars(stmt)).all())


async def _store(session: AsyncSession, redis: Redis | None, source: Source,
                 items: list[NewsItemCreate]) -> FetchResult:
    """Фильтрует и сохраняет то, что вернул парсер одного источника."""
    relevant = filter_news(items)
    saved = await save_news(session, redis, relevant)
    logger.info('%s: найдено %d, после фильтра %d, сохранено %d',
                source.name, len(items), len(relevant), saved)
    return FetchResult(source=source.name, found=len(items), saved=saved)


async def collect_source(session: AsyncSession, redis: Redis | None,
                         source: Source) -> FetchResult:
    """Разбирает один источник, фильтрует и сохраняет найденные новости."""
    if source.type is SourceType.site:
        items = await parse_site(source)
    elif source.type is SourceType.tg:
        items = await parse_channel(source)
    else:
        raise ValueError(f'Неизвестный тип источника: {source.type!r}')
    return await _store(session, redis, source, items)


async def collect_sites(session: AsyncSession, redis: Redis | None) -> list[FetchResult]:
    """Собирает все включённые сайты.

    Сайты качаются параллельно (не больше SITE_CONCURRENCY сразу), а сохраняются
    по очереди: AsyncSession нельзя использовать из нескольких корутин одновременно.
    Ошибка одного сайта не останавливает остальные.
    """
    sources = await _enabled_sources(session, SourceType.site)
    semaphore = asyncio.Semaphore(SITE_CONCURRENCY)

    async def parse(source: Source) -> list[NewsItemCreate]:
        async with semaphore:
            return await parse_site(source)

    parsed = await asyncio.gather(*(parse(s) for s in sources), return_exceptions=True)

    results: list[FetchResult] = []
    for source, items in zip(sources, parsed):
        if isinstance(items, SiteParseException):
            logger.warning('Сайт %s пропущен: %s', source.name, items)
            continue
        if isinstance(items, BaseException):
            logger.error('Сайт %s: ошибка парсера', source.name, exc_info=items)
            continue
        results.append(await _store(session, redis, source, items))
    return results


async def collect_channels(session: AsyncSession, redis: Redis | None) -> list[FetchResult]:
    """Собирает все включённые Telegram-каналы одним подключением клиента.

    Если Telegram не настроен, пишет предупреждение и ничего не делает:
    иначе задача по расписанию падала бы каждые N минут.
    """
    sources = await _enabled_sources(session, SourceType.tg)
    if not sources:
        return []
    try:
        parsed = await parse_channels(sources)
    except TelegramNotConfigured as exc:
        logger.warning('Telegram-каналы пропущены: %s', exc)
        return []
    return [await _store(session, redis, source, parsed.get(source.id, []))
            for source in sources]


# ---------------------------------------------------------------- генерация

async def select_news(session: AsyncSession, source_names: list[str]) -> list[str]:
    """Возвращает id свежих новостей этих источников, по которым ещё нет поста."""
    if not source_names:
        return []
    since = datetime.now(timezone.utc) - timedelta(hours=settings.parse_since_hours)
    stmt = (
        select(NewsItem)
        .where(
            NewsItem.source.in_(source_names),
            NewsItem.published_at >= since,
            ~NewsItem.posts.any(),
        )
        .order_by(NewsItem.published_at.desc())
    )
    news = (await session.scalars(stmt)).all()
    # Повторный фильтр: настройки могли измениться после сохранения новости.
    relevant = filter_news([NewsItemCreate.model_validate(n, from_attributes=True) for n in news])
    return [item.id for item in relevant[:settings.generate_batch_size]]


async def _generate_one(session: AsyncSession, news_id: str) -> int | None:
    """Генерирует и сохраняет пост по новости; None, если публиковать нечего."""
    news = await session.get(NewsItem, news_id)
    if news is None:
        return None
    if await session.scalar(select(Post.id).where(Post.news_id == news_id).limit(1)):
        return None

    completion = await generate_post(NewsItemCreate.model_validate(news, from_attributes=True))
    post = Post(
        news_id=news_id,
        generated_text=completion.text,
        status=PostStatus.generated if completion.text else PostStatus.failed,
    )
    session.add(post)
    await session.commit()
    if not completion.text:
        logger.error('Новость %s: модель вернула пустой текст', news_id)
        return None
    return post.id


async def generate_posts(session: AsyncSession, redis: Redis, news_ids: list[str]) -> list[int]:
    """Генерирует посты по новостям и возвращает id созданных.

    Блокировка в Redis не даёт двум воркерам сгенерировать пост по одной новости.
    При ошибке OpenAI останавливается: оставшиеся новости возьмёт следующий запуск.
    """
    post_ids: list[int] = []
    for news_id in news_ids:
        claim_id = f'generate:{news_id}'
        token = await claim_news(redis, claim_id, GENERATE_CLAIM_TTL)
        if token is None:
            continue
        try:
            post_id = await _generate_one(session, news_id)
        except AIError as exc:
            logger.error('Генерация остановлена на новости %s: %s', news_id, exc)
            break
        finally:
            await forget_news(redis, claim_id, token)
        if post_id is not None:
            post_ids.append(post_id)
    logger.info('Сгенерировано постов: %d из %d', len(post_ids), len(news_ids))
    return post_ids


# ---------------------------------------------------------------- Celery

def run_async(coro: Coroutine[Any, Any, T]) -> T:
    """Выполняет корутину из синхронной Celery-задачи.

    Каждый вызов — новый event loop (asyncio.run). Соединения asyncpg привязаны
    к loop, в котором созданы, поэтому пул движка закрывается в том же loop:
    иначе следующая задача получит «attached to a different loop».
    """
    async def runner() -> T:
        try:
            return await coro
        finally:
            await engine.dispose()

    return asyncio.run(runner())


async def _with_resources(func: Callable[[AsyncSession, Redis], Awaitable[T]]) -> T:
    async with SessionLocal() as session, make_redis() as redis:
        return await func(session, redis)


def _dump(results: list[FetchResult]) -> list[dict]:
    return [result.model_dump() for result in results]


RETRY_OPTIONS = dict(
    autoretry_for=RETRY_ON,
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=3,
)


@celery_app.task(name='collect_sites', **RETRY_OPTIONS)
def collect_sites_task() -> list[dict]:
    return _dump(run_async(_with_resources(collect_sites)))


@celery_app.task(name=TELEGRAM_TASK, **RETRY_OPTIONS)
def collect_channels_task() -> list[dict]:
    """Идёт в отдельную очередь: одну TG-сессию нельзя открывать из нескольких процессов."""
    return _dump(run_async(_with_resources(collect_channels)))


@celery_app.task(name='collect_source', **RETRY_OPTIONS)
def collect_source_task(source_id: int) -> dict | None:
    """Собирает один источник. Ставить в очередь через enqueue_source()."""
    async def job(session: AsyncSession, redis: Redis) -> FetchResult | None:
        source = await session.get(Source, source_id)
        if source is None or not source.enabled:
            logger.warning('Источник %s не найден или выключен', source_id)
            return None
        return await collect_source(session, redis, source)

    result = run_async(_with_resources(job))
    return result.model_dump() if result else None


def enqueue_source(source: Source):
    """Ставит сбор одного источника в очередь; Telegram — в очередь TG-воркера."""
    queue = TELEGRAM_QUEUE if source.type is SourceType.tg else None
    return collect_source_task.apply_async(args=[source.id], queue=queue)


@celery_app.task(name='filter_news', **RETRY_OPTIONS)
def filter_news_task(collected: list[dict]) -> list[str]:
    """Принимает результат сбора, возвращает id новостей для генерации."""
    names = [result['source'] for result in collected]

    async def job(session: AsyncSession, redis: Redis) -> list[str]:
        return await select_news(session, names)

    return run_async(_with_resources(job))


@celery_app.task(name='generate_post', **RETRY_OPTIONS)
def generate_post_task(news_ids: list[str]) -> list[int]:
    """Принимает id новостей, возвращает id созданных постов."""
    async def job(session: AsyncSession, redis: Redis) -> list[int]:
        return await generate_posts(session, redis, news_ids)

    return run_async(_with_resources(job))


@celery_app.task(name='run-pipeline')
def run_pipeline_task() -> dict[str, str]:
    """Запускается по расписанию beat: сайты и Telegram собираются параллельно в своих очередях.

    publish_posts_task.si() не получает id от генерации, а сам берёт из БД все неопубликованные
    посты: иначе не влезшие в лимит публикации остались бы неотправленными навсегда.
    """
    sites = chain(
        collect_sites_task.s(),
        filter_news_task.s(),
        generate_post_task.s(),
        publish_posts_task.si()
    ).apply_async()
    telegram = chain(
        collect_channels_task.s(),
        filter_news_task.s(),
        generate_post_task.s(),
        publish_posts_task.si()
    ).apply_async()
    logger.info('Конвейер запущен')
    return {'sites': sites.id, 'telegram': telegram.id}
