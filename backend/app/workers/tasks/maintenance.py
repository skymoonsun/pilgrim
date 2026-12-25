"""Housekeeping tasks on the ``maintenance`` queue.

``fail_stale_jobs`` (Celery Beat, every
``PILGRIM_STALE_JOB_SWEEP_INTERVAL_SECONDS``) is the backstop for crawl
jobs nothing in-process can finish: a worker killed by the hard time
limit, OOM or a container restart leaves its row RUNNING, and a task lost
between the committed row and the broker leaves it QUEUED.  Clients such
as keytickr-core wait on these rows, so they must reach a final status.

``delete_old_jobs`` (every 6 h, only with ``PILGRIM_JOB_RETENTION_DAYS`` > 0)
removes finished jobs and their results past the retention period.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from app.workers.celery_app import celery_app

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger(__name__)


def running_max_age(settings: Settings) -> timedelta:
    """Idle time after which a RUNNING job has no live worker behind it.

    No attempt outlives Celery's hard time limit; the grace covers the
    soft-limit cleanup and clock skew between the worker and the database.
    """
    return timedelta(
        seconds=settings.celery_task_time_limit_seconds
        + settings.stale_running_grace_seconds
    )


def queued_max_age(settings: Settings) -> timedelta:
    """Age after which a QUEUED job's task is taken as lost."""
    return timedelta(seconds=settings.stale_queued_max_age_seconds)


@celery_app.task(
    name="pilgrim.maintenance.fail_stale_jobs",
    queue="maintenance",
)
def fail_stale_jobs() -> dict[str, int]:
    """Fail RUNNING / QUEUED crawl jobs past their maximum age."""
    return asyncio.run(_fail_stale_jobs())


async def _fail_stale_jobs() -> dict[str, int]:
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from app.core.config import get_settings
    from app.services.crawl_job_service import CrawlJobService

    settings = get_settings()
    engine = create_async_engine(str(settings.database_url))
    try:
        session_factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        async with session_factory() as session:
            sweep = await CrawlJobService(session).fail_stale_jobs(
                running_max_age=running_max_age(settings),
                queued_max_age=queued_max_age(settings),
            )
    finally:
        await engine.dispose()

    if sweep.running or sweep.queued:
        logger.warning(
            "Stale-job sweep failed %d RUNNING job(s) %s and %d QUEUED job(s) %s",
            len(sweep.running),
            [str(job_id) for job_id in sweep.running],
            len(sweep.queued),
            [str(job_id) for job_id in sweep.queued],
        )
    return {"running": len(sweep.running), "queued": len(sweep.queued)}


@celery_app.task(
    name="pilgrim.maintenance.delete_old_jobs",
    queue="maintenance",
)
def delete_old_jobs() -> dict[str, int]:
    """Delete finished crawl jobs older than ``PILGRIM_JOB_RETENTION_DAYS``."""
    return asyncio.run(_delete_old_jobs())


async def _delete_old_jobs() -> dict[str, int]:
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from app.core.config import get_settings
    from app.services.crawl_job_service import CrawlJobService

    settings = get_settings()
    if settings.job_retention_days <= 0:
        return {"deleted": 0}
    cutoff = datetime.now(UTC) - timedelta(days=settings.job_retention_days)
    engine = create_async_engine(str(settings.database_url))
    try:
        session_factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        async with session_factory() as session:
            deleted = await CrawlJobService(session).delete_finished_before(cutoff)
    finally:
        await engine.dispose()
    if deleted:
        logger.info(
            "Deleted %d finished crawl job(s) older than %d day(s)",
            deleted,
            settings.job_retention_days,
        )
    return {"deleted": deleted}
