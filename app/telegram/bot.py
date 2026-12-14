import asyncio
from telethon import TelegramClient
from telethon.sessions import StringSession

from app.config import settings

class TelegramNotConfigured(RuntimeError):
    pass


def make_client() -> TelegramClient:
    if not settings.tg_api_id or not settings.tg_api_hash:
        raise TelegramNotConfigured('Заполнение TG_API_ID, TG_API_HASH in .env')
    if not settings.tg_session:
        raise TelegramNotConfigured('TG_Session пуст. Получите строку: python -m app.telegram.bot')

    client = TelegramClient(
        StringSession(settings.tg_session),
        settings.tg_api_id,
        settings.tg_api_hash
    )
    client.flood_sleep_threshold = 60
    return client


async def _login() -> None:
    api_id = settings.tg_api_id or int(input('TG_API_ID: '))
    api_hash = settings.tg_api_hash or input('TG_API_HASH: ')
    async with TelegramClient(StringSession(), api_id, api_hash) as client:
        me = await client.get_me()
        print(f'Вы вошли как {me.first_name}')


async def connected_client() -> TelegramClient:
    client = make_client()
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise TelegramNotConfigured('TG SESSION недействительна. Получите новую python -m app.telegram.bot')
    return client



if __name__ == '__main__':
    asyncio.run(_login())