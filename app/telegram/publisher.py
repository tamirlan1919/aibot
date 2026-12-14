import logging

from telethon import TelegramClient
from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    FloodWaitError,
    MessageTooLongError,
    RPCError,
    ServerError
)

from app.config import settings


logger = logging.getLogger(__name__)

TELEGRAM_TEXT_LIMIT = 4096

class PublishError(Exception):
    """Этот пост не опубликовать: повтор не поможет - статус failed"""


class PublishConfigError(Exception):
    """Канал не неайден или нет прав. Нужен человек, посты остаются generated"""
    

class PublishFloodWait(Exception):
    """Telegram просит паузу: поавторить позже"""
    
    def __init__(self, seconds: int):
        super().__init__(f'FloodWait подождать {seconds} с')
        self.seconds: int = seconds
        

class PublishUnavailable(Exception):
    """Временная проблема"""


def format_post(text: str, url: str | None) -> str:
    if not url:
        return text
    return f'{text}\n\n [Источник]({url})'

    
async def resolve_channel(client: TelegramClient):
    if not settings.tg_session:
        raise PublishConfigError('TG_CHANNEL: пуст')
    try:
        return await client.get_entity(settings.tg_channel)
    except ValueError as e:
        raise PublishConfigError(f'Канал {settings.tg_channel} не найден {str(e)}')


async def send_post(client: TelegramClient, channel, text: str) -> int:
    if len(text) > TELEGRAM_TEXT_LIMIT:
        raise PublishError(f'Пост длиннее {TELEGRAM_TEXT_LIMIT} символов: {len(text)}')
    try:
        message = await client.send_message(
            channel,
            text,
            parse_mode='md',
            link_preview=False,
        )
    except FloodWaitError as e:
        raise PublishFloodWait(e.seconds) from e
    except RPCError as e:
        raise PublishUnavailable(e)
    except ChannelPrivateError as e:
        raise PublishUnavailable(e)
    except ChatAdminRequiredError as e:
        raise PublishUnavailable(e)
    except ChatWriteForbiddenError as e:
        raise PublishUnavailable(e)
    return message.id
