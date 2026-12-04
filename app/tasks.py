import logging

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import FetchResult, NewsItemCreate
from app.models import NewsItem, Source, SourceType
from app.news_parser.sites import parse_site
from app.news_parser.telegram import parse_channel
from app.utils import claim_news, forget_news


logger = logging.getLogger(__name__)


async def save_news(session: AsyncSession, redis: Redis | None,
                    items: list[NewsItemCreate]) -> int:
    """Сохраняет новые записи; первичный ключ PostgreSQL решает вопрос дублей."""
    saved = 0
    for item in items:
        token = None
        if redis is not None:
            try:
                token = await claim_news(redis, item.id)
            except RedisError as exc:
                logger.warning('Redis недоступен, проверяем дубль в PostgreSQL: %s', exc)
            else:
                if token is None:
                    continue

        try:
            statement = (
                pg_insert(NewsItem)
                .values(**item.model_dump())
                .on_conflict_do_nothing(index_elements=[NewsItem.id])
                .returning(NewsItem.id)
            )
            inserted_id = await session.scalar(statement)
            await session.commit()
            if inserted_id is not None:
                saved += 1
        except BaseException:
            await session.rollback()
            raise
        finally:
            if token is not None and redis is not None:
                try:
                    await forget_news(redis, item.id, token)
                except RedisError as exc:
                    logger.warning('Не удалось снять блокировку новости %s: %s', item.id, exc)
    return saved


async def fetch_source(session: AsyncSession, redis: Redis | None,
                       source: Source) -> FetchResult:
    """Разбирает один источник и сохраняет найденные новости."""
    if source.type is SourceType.site:
        items = await parse_site(source)
    elif source.type is SourceType.tg:
        items = await parse_channel(source)
    else:
        raise ValueError(f'Неизвестный тип источника: {source.type!r}')
    saved = await save_news(session, redis, items)
    return FetchResult(source=source.name, found=len(items), saved=saved)
