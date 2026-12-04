from contextlib import asynccontextmanager
from venv import logger

from fastapi import FastAPI

from app.api.endpoints import router
from app.utils import setup_logging


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging('INFO')
    logger.info('API запущен')
    yield
    logger.info('API остановлен')


app = FastAPI(
    title='AI Telegram Post Generator',
    version='1.0.0',
    description=(
        "Сервис собирает новости с сайтов и из Телеграм каналов"
        "Генерирует посты через OpenAI и публикует их в канал"
    ),
    lifespan=lifespan

)
app.include_router(router)  # подключить эндпоинты из endpoints.py (префикс /api уже в router)

@app.get("/")
def read_root():
    return {"Hello": "World"}

