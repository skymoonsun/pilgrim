"""Service for creating and managing crawl jobs."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConfigNotFoundError,
    JobDispatchError,
    JobNotFoundError,
    JobResultNotFoundError,
)
from app.models.crawl_config import CrawlConfiguration
from app.models.crawl_job import CrawlJob
from app.models.crawl_job_result import CrawlJobResult
from app.models.enums import CrawlJobStatus
from app.schemas.crawl import CrawlJobCreate

TERMINAL_STATUSES = {CrawlJobStatus.SUCCEEDED, CrawlJobStatus.FAILED, CrawlJobStatus.CANCELLED}

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StaleJobSweep:
    """Ids of the jobs one ``fail_stale_jobs`` call moved to FAILED."""

    running: list[UUID] = field(default_factory=list)
    queued: list[UUID] = field(default_factory=list)


class CrawlJobService:
    """Service layer for crawl job lifecycle."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_jobs(
        self, skip: int = 0, limit: int = 50
    ) -> tuple[list[CrawlJob], int]:
        """List jobs with pagination, newest first."""
        count_query = select(func.count()).select_from(CrawlJob)
        total = (await self.session.execute(count_query)).scalar() or 0

        result = await self.session.execute(
            select(CrawlJob)
            .order_by(CrawlJob.created_at.desc())
            .offset(skip)
            .limit(limit)
        )
        return list(result.scalars().all()), total

    async def create_and_enqueue(self, data: CrawlJobCreate) -> CrawlJob:
        """Create a QUEUED job row and hand it to Celery.

        Validates that the referenced config exists before persisting.
        Raises ``JobDispatchError`` (the row is then FAILED) when the
        task can't be sent.
        """
        # Verify config exists
        result = await self.session.execute(
            select(CrawlConfiguration).where(
                CrawlConfiguration.id == data.config_id
            )
        )
        config = result.scalar_one_or_none()
        if config is None:
            raise ConfigNotFoundError(str(data.config_id))

        job = CrawlJob(
            crawl_configuration_id=data.config_id,
            target_url=data.url,
            queue=data.queue or "crawl_default",
            priority=data.priority,
            idempotency_key=data.idempotency_key,
            status=CrawlJobStatus.QUEUED,
        )
        self.session.add(job)
        await self.session.commit()
        await self.session.refresh(job)
        logger.info("Created crawl job: %s for url %s", job.id, job.target_url)
        await self.dispatch(job)
        return job

    async def dispatch(self, job: CrawlJob) -> None:
        """Send *job*'s ``run_crawl_job`` task to its queue.

        The row is already committed as QUEUED, so a refused send must not
        leave it there (nothing would ever pick it up): the job is marked
        FAILED and ``JobDispatchError`` is raised.
        """
        from app.workers.tasks.scrape import run_crawl_job

        try:
            run_crawl_job.apply_async(args=[str(job.id)], queue=job.queue)
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            logger.error("Dispatch of crawl job %s failed: %s", job.id, reason)
            await self.update_status(
                job.id,
                CrawlJobStatus.FAILED,
                error_message=f"Dispatch failed: could not enqueue the Celery task ({reason})",
            )
            raise JobDispatchError(str(job.id), reason) from exc

    async def dispatch_many(self, jobs: Sequence[CrawlJob]) -> list[CrawlJob]:
        """``dispatch`` every job; return the ones that failed to send.

        Failed jobs are already marked FAILED; the rest are still tried.
        """
        failed: list[CrawlJob] = []
        for job in jobs:
            try:
                await self.dispatch(job)
            except JobDispatchError:
                failed.append(job)
        return failed

    async def fail_unless_finished(
        self, job_id: UUID, error_message: str
    ) -> CrawlJob | None:
        """Mark the job FAILED unless it already reached a terminal status.

        Returns the job when this call failed it, ``None`` otherwise.
        """
        job = await self.get_by_id(job_id)
        if job.status in TERMINAL_STATUSES:
            return None
        return await self.update_status(
            job.id, CrawlJobStatus.FAILED, error_message=error_message
        )

    async def fail_stale_jobs(
        self,
        *,
        running_max_age: timedelta,
        queued_max_age: timedelta,
        now: datetime | None = None,
    ) -> StaleJobSweep:
        """Fail jobs that no worker can still be working on.

        - RUNNING rows whose ``updated_at`` is older than *running_max_age*.
          Every attempt (autoretries included) bumps ``updated_at`` when it
          flips the row to RUNNING, and no attempt outlives Celery's hard
          time limit, so such a row's worker was killed or lost.
          ``started_at`` is kept from the first attempt and can't be used.
        - QUEUED rows created more than *queued_max_age* ago: the task was
          lost or never sent.

        Each status is changed with one conditional UPDATE, so a job a
        worker moves on in the meantime is left alone.
        """
        now = now or datetime.now(UTC)
        running_secs = int(running_max_age.total_seconds())
        queued_secs = int(queued_max_age.total_seconds())
        running = await self._fail_where(
            CrawlJob.status == CrawlJobStatus.RUNNING,
            CrawlJob.updated_at < now - running_max_age,
            error_message=(
                f"Timed out: still RUNNING with no update for over "
                f"{running_secs}s (past the Celery hard time limit); the "
                "worker was killed or lost. Failed by the stale-job sweep."
            ),
        )
        queued = await self._fail_where(
            CrawlJob.status == CrawlJobStatus.QUEUED,
            CrawlJob.created_at < now - queued_max_age,
            error_message=(
                f"Timed out: still QUEUED {queued_secs}s after creation; no "
                "worker picked the task up (lost or never sent). Failed by "
                "the stale-job sweep."
            ),
        )
        await self.session.commit()
        return StaleJobSweep(running=running, queued=queued)

    async def delete_finished_before(
        self, cutoff: datetime, *, batch_size: int = 1000
    ) -> int:
        """Delete finished jobs (and their results) older than *cutoff*.

        Works in committed batches, so a large backlog never holds one long
        transaction.  Returns the number of deleted jobs.
        """
        deleted = 0
        while True:
            result = await self.session.execute(
                select(CrawlJob.id)
                .where(
                    CrawlJob.status.in_(TERMINAL_STATUSES),
                    CrawlJob.created_at < cutoff,
                )
                .limit(batch_size)
            )
            ids = list(result.scalars().all())
            if not ids:
                return deleted
            await self.session.execute(
                delete(CrawlJobResult).where(CrawlJobResult.crawl_job_id.in_(ids))
            )
            await self.session.execute(delete(CrawlJob).where(CrawlJob.id.in_(ids)))
            await self.session.commit()
            deleted += len(ids)

    async def _fail_where(self, *conditions: Any, error_message: str) -> list[UUID]:
        result = await self.session.execute(
            update(CrawlJob)
            .where(*conditions)
            .values(
                status=CrawlJobStatus.FAILED,
                error_message=error_message,
                finished_at=func.coalesce(CrawlJob.finished_at, func.now()),
                updated_at=func.now(),
            )
            .returning(CrawlJob.id)
            .execution_options(synchronize_session=False)
        )
        return list(result.scalars().all())

    async def get_by_id(self, job_id: UUID) -> CrawlJob:
        """Get job by ID or raise ``JobNotFoundError``."""
        result = await self.session.execute(
            select(CrawlJob).where(CrawlJob.id == job_id)
        )
        job = result.scalar_one_or_none()
        if job is None:
            raise JobNotFoundError(str(job_id))
        return job

    async def get_result(self, job_id: UUID) -> CrawlJobResult:
        """Latest stored result of a job.

        Raises ``JobNotFoundError`` for an unknown job and
        ``JobResultNotFoundError`` while the job has no result yet.
        """
        await self.get_by_id(job_id)
        result = await self.session.execute(
            select(CrawlJobResult)
            .where(CrawlJobResult.crawl_job_id == job_id)
            .order_by(CrawlJobResult.created_at.desc(), CrawlJobResult.id.desc())
            .limit(1)
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise JobResultNotFoundError(str(job_id))
        return row

    async def update_status(
        self,
        job_id: UUID,
        status: CrawlJobStatus,
        *,
        error_message: str | None = None,
        result_summary: dict | None = None,
        celery_task_id: str | None = None,
    ) -> CrawlJob:
        """Update the authoritative status of a crawl job.

        Automatically sets started_at when transitioning to RUNNING
        and finished_at when transitioning to a terminal status.
        """
        job = await self.get_by_id(job_id)
        now = func.now()

        if status == CrawlJobStatus.RUNNING and job.started_at is None:
            job.started_at = now
        if status in TERMINAL_STATUSES and job.finished_at is None:
            job.finished_at = now

        job.status = status
        if error_message is not None:
            job.error_message = error_message
        if result_summary is not None:
            job.result_summary = result_summary
        if celery_task_id is not None:
            job.celery_task_id = celery_task_id
        await self.session.commit()
        await self.session.refresh(job)
        logger.info("Job %s status → %s", job_id, status.value)
        return job
