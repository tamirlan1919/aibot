from datetime import timedelta

from celery import Celery
from celery.signals import setup_logging as celery_setup_logging

from app.config import settings
from app.utils import setup_logging

celery_app = Celery(
    'aibot',
    broker=settings.broker_url,
    backend=settings.celery_backend_url,
    include=['app.tasks']
)

celery_app.conf.update(
    task_serializer='json',
    result_serializer='json',
    accept_content=['json'],
    timezone='UTC',
    enable_utc=True,

    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_soft_time_limit=600,
    task_time_limit=660,
    broker_connection_retry_on_startup=True,

    task_track_started=True,
    result_expires=timedelta(days=1),

    task_default_queue='default',
    # Telegram — отдельная очередь, её слушает воркер с concurrency=1:
    # одну StringSession нельзя использовать из нескольких процессов сразу.
    task_routes={
        'collect_telegram': {'queue': 'collect_telegram'},
        'publish_posts': {'queue': 'collect_telegram'},
    },

    beat_schedule={
        'run-pipeline': {
            'task': 'run-pipeline',
            'schedule': timedelta(minutes=settings.collect_interval_minutes),
        }
    }
)

@celery_setup_logging.connect
def _configure_logging(**kwargs) -> None:
    setup_logging()

