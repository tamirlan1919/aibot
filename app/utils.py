import logging
import logging.config
from pathlib import Path

from app.config import settings


LOG_FORMAT = '%(asctime)s | %(levelname)-8s | %(name)s | %(message)s'
DATE_FORMAT = '%Y-%m-%d %H:%M:%S'

# Сторонние библиотеки, которые на INFO/DEBUG пишут слишком много.
NOISY_LOGGERS = ('sqlalchemy.engine', 'httpx', 'httpcore', 'openai', 'telethon', 'asyncio')


def setup_logging(level: str | None = None, log_file: str | Path | None = None) -> None:
    """Настраивает логирование всего приложения.

    Вызывать один раз при старте процесса (FastAPI, Celery-воркер, бот).

    level    — уровень логов; по умолчанию settings.log_level (LOG_LEVEL в .env).
    log_file — если указан, логи дополнительно пишутся в файл с ротацией
               (10 МБ × 5 файлов), например 'logs/app.log'.
    """
    level_name = (level or settings.log_level).strip().upper()
    if level_name not in logging.getLevelNamesMapping():
        raise ValueError(f'Неизвестный уровень логов: {level_name!r}')

    handlers: dict[str, dict] = {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'default',
            'stream': 'ext://sys.stdout',  # stdout — его собирает `docker compose logs`
        },
    }

    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers['file'] = {
            'class': 'logging.handlers.RotatingFileHandler',
            'formatter': 'default',
            'filename': str(log_path),
            'maxBytes': 10 * 1024 * 1024,
            'backupCount': 5,
            'encoding': 'utf-8',
        }

    # Логи uvicorn пропускаем через наш корневой логгер, чтобы формат был единым.
    uvicorn_loggers = {
        name: {'handlers': [], 'propagate': True}
        for name in ('uvicorn', 'uvicorn.error', 'uvicorn.access')
    }
    noisy_loggers = {name: {'level': 'WARNING'} for name in NOISY_LOGGERS}

    logging.config.dictConfig({
        'version': 1,
        'disable_existing_loggers': False,
        'formatters': {
            'default': {'format': LOG_FORMAT, 'datefmt': DATE_FORMAT},
        },
        'handlers': handlers,
        'loggers': {**uvicorn_loggers, **noisy_loggers},
        'root': {'level': level_name, 'handlers': list(handlers)},
    })
