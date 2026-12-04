import hashlib
import logging
import logging.config
import secrets
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from redis.asyncio import Redis

from app.config import settings


LOG_FORMAT = '%(asctime)s | %(levelname)-8s | %(name)s | %(message)s'
DATE_FORMAT = '%Y-%m-%d %H:%M:%S'

# Сторонние библиотеки, которые на INFO/DEBUG пишут слишком много.
NOISY_LOGGERS = ('sqlalchemy.engine', 'httpx', 'httpcore', 'openai', 'telethon', 'asyncio')

CLAIM_TTL_SECONDS = 300
_RELEASE_CLAIM = '''
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
'''


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def normalize_url(url: str) -> str:
    """Нормализует адрес для ID, сохраняя значимые параметры запроса."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
        raise ValueError(f'Некорректный URL новости: {url!r}')
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f'Некорректный URL новости: {url!r}') from exc

    host = parts.hostname.lower()
    if ':' in host:  # IPv6 в netloc должен быть заключён в квадратные скобки.
        host = f'[{host}]'
    if port and (scheme, port) not in (('http', 80), ('https', 443)):
        host = f'{host}:{port}'
    return urlunsplit((scheme, host, parts.path or '/', parts.query, ''))


def news_id(kind: str, source_url: str, *, url: str | None = None,
            external_id: str | int | None = None) -> str:
    """Стабильный ID по URL сайта или внешнему ID записи источника."""
    if kind not in ('site', 'tg'):
        raise ValueError(f'Неизвестный тип источника: {kind!r}')
    if kind == 'site' and url:
        return f'site:{_sha256(normalize_url(url))}'
    key = str(external_id).strip() if external_id is not None else ''
    if not key:
        raise ValueError('Для ID новости нужен URL или внешний ID')
    if kind == 'tg':
        channel = urlsplit(normalize_url(source_url)).path.strip('/').split('/')[-1]
        return f'tg:{channel}:{key}'
    payload = f'{normalize_url(source_url)}\n{key}'
    return f'{kind}:{_sha256(payload)}'


def make_redis() -> Redis:
    """Клиент закрывается вызывающим кодом через await client.aclose()."""
    return Redis.from_url(settings.redis_url, decode_responses=True)


def _claim_key(item_id: str) -> str:
    return f'news:claim:{item_id}'


async def claim_news(redis: Redis, item_id: str,
                     ttl_seconds: int = CLAIM_TTL_SECONDS) -> str | None:
    """Возвращает токен владельца блокировки или None, если новость занята."""
    if ttl_seconds <= 0:
        raise ValueError('TTL блокировки должен быть положительным')
    token = secrets.token_urlsafe(24)
    claimed = await redis.set(_claim_key(item_id), token, nx=True, ex=ttl_seconds)
    return token if claimed else None


async def forget_news(redis: Redis, item_id: str, token: str) -> bool:
    """Снимает только собственную блокировку; сохранённую новость не удаляет."""
    return bool(await redis.eval(_RELEASE_CLAIM, 1, _claim_key(item_id), token))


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
