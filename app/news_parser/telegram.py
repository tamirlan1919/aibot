import logging
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError
from app.api.schemas import NewsItemCreate
from app.config import settings
from app.models import Source, NewsItem
from app.telegram.bot import TelegramNotConfigured, make_client
from app.utils import news_id

logger = logging.getLogger(__name__)

TITLE_LIMIT = 200
SUMMARY_LIMIT = 1000

class TelegramParseError(Exception):
    pass


async def fetch_channel(client: TelegramClient, source: Source) -> list[NewsItemCreate]:
    since = datetime.now(timezone.utc) - timedelta(hours=settings.parse_since_hours)
    items: list = []
    try:
        async for msg in client.iter_messages(source.url, limit = settings.parse_limit):
            if msg.date < since:
                break
            text = msg.message
            if not text or not text.strip():
                continue

            first_line = text.strip().split('\n', 1)[0]
            items.append(
                NewsItemCreate(
                    id=news_id('tg', source.url, external_id=msg.id),
                    title=first_line[:TITLE_LIMIT],
                    url=f'{source.url.rstrip("/")}/{msg.id}',
                    summary=text[:SUMMARY_LIMIT],
                    source=source.name,
                    published_at=msg.date,
                    raw_text=text
                )
            )
    except FloodWaitError as e:
        raise TelegramParseError(f"@{source.url}: FloodWaitError")

    except (ValueError, RPCError) as e:
        raise TelegramParseError(f"@{source.url}: RPCError")

    logger.info(f'{source.name} Найдено {len(items)}')
    return items




async def _connected_client() -> TelegramClient:
    client = make_client()
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise TelegramNotConfigured('TG_SESSION недействителен')
    return client

async def parse_channel(source: Source) -> list[NewsItemCreate]:
    client = await _connected_client()
    try:
        return await fetch_channel(client, source)
    finally:
        await client.disconnect()

async def parse_channels(sources: list[Source]) -> dict[int, list[NewsItemCreate]]:
    result: dict[int, list[NewsItemCreate]] = {}
    client = await _connected_client()
    try:
        for source in sources:
            try:
                result[source.id] = await fetch_channel(client, source)
            except TelegramParseError as e:
                logger.error(str(e))
                result[source.id] = []
    finally:
        await client.disconnect()

    return result
