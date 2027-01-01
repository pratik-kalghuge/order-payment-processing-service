"""One beat scheduler; workers may overlap safely through PostgreSQL row locks."""

from celery import Celery
from celery.signals import worker_process_init

from app.config import Settings, get_settings
from app.db import get_engine, get_session_factory
from app.workers import tasks


@worker_process_init.connect
def reset_database_pool(**kwargs):
    # A prefork child must not reuse a connection inherited from its parent.
    if get_engine.cache_info().currsize:
        get_engine().dispose(close=False)
    get_session_factory.cache_clear()
    get_engine.cache_clear()


def create_celery_app(settings: Settings | None = None, *, broker_url: str | None = None) -> Celery:
    settings = settings or get_settings()
    application = Celery("order_payment", broker=broker_url or str(settings.redis_url))
    application.conf.update(
        timezone="UTC", enable_utc=True, task_serializer="json", accept_content=["json"],
        task_ignore_result=True, task_acks_late=True, task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1, broker_connection_retry_on_startup=True,
        broker_transport_options={"visibility_timeout": 300},
        task_soft_time_limit=100, task_time_limit=120,
        beat_schedule={
            "deliver-pending-events": {
                "task": "orders.deliver_outbox", "schedule": settings.outbox_poll_interval_seconds,
            },
            "expire-unpaid-orders": {
                "task": "orders.expire_unpaid", "schedule": settings.expiry_sweep_interval_seconds,
            },
        },
    )
    application.task(name="orders.deliver_outbox")(tasks.deliver_outbox)
    application.task(name="orders.expire_unpaid")(tasks.expire_unpaid)
    return application


celery_app = create_celery_app()
