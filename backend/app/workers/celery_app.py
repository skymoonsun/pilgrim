"""Celery application instance and configuration.

Import this module in workers and beat to get the shared ``celery_app``.
"""

from typing import Any

from celery import Celery

from app.core.config import Settings, get_settings

settings = get_settings()


def build_beat_schedule(settings: Settings) -> dict[str, dict[str, Any]]:
    """Periodic tasks for *settings* (optional ones only when enabled)."""
    schedule: dict[str, dict[str, Any]] = {
        "check-schedules-every-30s": {
            "task": "pilgrim.schedule.check_schedules",
            "schedule": 30.0,  # seconds
        },
        "expire-proxies-every-hour": {
            "task": "pilgrim.proxy.expire_proxies",
            "schedule": 3600.0,  # every hour
        },
        # Backstop for crawl jobs stuck RUNNING (worker killed) or QUEUED
        # (task lost) — see app.workers.tasks.maintenance.
        "fail-stale-crawl-jobs": {
            "task": "pilgrim.maintenance.fail_stale_jobs",
            "schedule": float(settings.stale_job_sweep_interval_seconds),
        },
    }
    if settings.job_retention_days > 0:
        schedule["delete-old-crawl-jobs"] = {
            "task": "pilgrim.maintenance.delete_old_jobs",
            "schedule": 6 * 3600.0,
        }
    if settings.catalog_enabled:
        # Store catalog crawls (app.workers.tasks.catalog); a tick that
        # could not start within the minute is dropped, not queued up.
        schedule["catalog-tick-every-minute"] = {
            "task": "pilgrim.catalog.tick",
            "schedule": 60.0,
            "options": {"expires": 55},
        }
    return schedule


celery_app = Celery(
    "pilgrim",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=[
        "app.workers.tasks.scrape",
        "app.workers.tasks.schedule",
        "app.workers.tasks.callback",
        "app.workers.tasks.email_notification",
        "app.workers.tasks.proxy",
        "app.workers.tasks.maintenance",
        "app.workers.tasks.catalog",
    ],
)

celery_app.conf.update(
    # Serialization
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],

    # Timezone
    timezone="UTC",
    enable_utc=True,

    # Task behaviour
    task_track_started=True,
    task_time_limit=settings.celery_task_time_limit_seconds,
    task_soft_time_limit=settings.celery_task_soft_time_limit_seconds,

    # Fair scheduling for long IO tasks
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,

    # Queue routing
    task_routes={
        "pilgrim.scrape.run_job": {"queue": "crawl_default"},
        "pilgrim.schedule.*": {"queue": "maintenance"},
        "pilgrim.callback.*": {"queue": "maintenance"},
        "pilgrim.email_notification.*": {"queue": "maintenance"},
        "pilgrim.proxy.*": {"queue": "maintenance"},
        "pilgrim.maintenance.*": {"queue": "maintenance"},
        "pilgrim.catalog.*": {"queue": "catalog"},
    },

    # Beat schedule — polling-based scheduler
    beat_schedule=build_beat_schedule(settings),
)
