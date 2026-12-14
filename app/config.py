from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', extra='ignore', env_ignore_empty=True)

    postgres_user: str = 'aibot'
    postgres_password: str = 'aibot'
    postgres_db: str = 'aibot'
    postgres_host: str = 'localhost'
    postgres_port: int = 5432

    rabbitmq_user: str = 'aibot'
    rabbitmq_password: str = 'aibot'
    rabbitmq_host: str = 'localhost'
    rabbitmq_port: int = 5672

    redis_host: str = 'localhost'
    redis_port: int = 6379

    openai_api_key: str = ''
    openai_model: str = 'gpt-4o-mini'

    openai_proxy: str = ''
    openai_timeout: int  = 60
    openai_max_retries: int = 3
    openai_max_tokens: int = 800
    openai_temperature: float | None = None
    generate_batch_size: int = 10

    tg_api_id: int | None = None
    tg_api_hash: str = ""
    tg_session: str = ""
    tg_channel: str = ""

    log_level: str = 'INFO'

    parse_limit: int = 20
    parse_since_hours: int = 24
    http_timeout: int = 15
    dedup_ttl_days: int = 1

    filter_languages: str = 'ru'
    filter_sources: str = ""
    collect_interval_minutes: int = 30

    publish_min_interval: int = 10
    publish_barch_size: int = 3



    @property
    def celery_backend_url(self) -> str:
        return f"redis://{self.redis_host}:{self.redis_port}/1"

    @staticmethod
    def _split(value: str) -> list[str]:
        return [part.strip() for part in value.split(",") if part.strip()]

    @property
    def filter_languages_list(self) -> list[str]:
        return [lang.lower() for lang in self._split(self.filter_languages)]

    @property
    def filter_sources_list(self) -> list[str]:
        return self._split(self.filter_sources)


    @property
    def database_url(self):
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def redis_url(self):
        return (
            f"redis://{self.redis_host}:{self.redis_port}"
        )

    @property
    def broker_url(self):
        return (
            f"amqp://{self.rabbitmq_user}:{self.rabbitmq_password}"
            f"@{self.rabbitmq_host}:{self.rabbitmq_port}"
        )

settings = Settings()
