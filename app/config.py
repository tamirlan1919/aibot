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

    tg_api_id: int | None = None
    tg_api_hash: str = ""
    tg_session: str = ""
    tg_channel: str = ""

    log_level: str = 'INFO'

    parse_limit: int = 20
    parse_since_hours: int = 24
    http_timeout: int = 15
    dedup_ttl_days: int = 7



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
