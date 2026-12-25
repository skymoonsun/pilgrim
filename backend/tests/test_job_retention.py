"""Finished-job retention and the optional beat entries."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.crawl_config import CrawlConfiguration
from app.models.crawl_job import CrawlJob
from app.models.crawl_job_result import CrawlJobResult
from app.models.enums import CrawlJobStatus, ScraperProfile
from app.services.crawl_job_service import CrawlJobService
from app.workers.celery_app import build_beat_schedule
from app.workers.tasks.maintenance import delete_old_jobs

_NOW = datetime(2026, 1, 31, tzinfo=UTC)


async def _seed(
    session: AsyncSession, status: CrawlJobStatus, age_days: int
) -> CrawlJob:
    config = CrawlConfiguration(
        name=f"cfg-{status.value}-{age_days}",
        scraper_profile=ScraperProfile.FETCHER,
        fetch_options={},
        extraction_spec={"fields": {}},
        use_proxy=False,
    )
    session.add(config)
    await session.flush()
    job = CrawlJob(
        crawl_configuration_id=config.id,
        target_url="https://example.com/",
        status=status,
        created_at=_NOW - timedelta(days=age_days),
    )
    session.add(job)
    await session.flush()
    session.add(
        CrawlJobResult(crawl_job_id=job.id, source_url=job.target_url, payload={})
    )
    await session.commit()
    return job


async def test_only_old_finished_jobs_are_deleted(db_session: AsyncSession) -> None:
    await _seed(db_session, CrawlJobStatus.SUCCEEDED, 10)
    await _seed(db_session, CrawlJobStatus.FAILED, 9)
    recent = await _seed(db_session, CrawlJobStatus.SUCCEEDED, 1)
    running = await _seed(db_session, CrawlJobStatus.RUNNING, 10)
    keep = {recent.id, running.id}

    deleted = await CrawlJobService(db_session).delete_finished_before(
        _NOW - timedelta(days=7), batch_size=1
    )

    assert deleted == 2
    left = set((await db_session.execute(select(CrawlJob.id))).scalars())
    assert left == keep
    results = await db_session.scalar(select(func.count()).select_from(CrawlJobResult))
    assert results == 2


def test_the_task_does_nothing_without_a_retention_period() -> None:
    assert delete_old_jobs() == {"deleted": 0}


def test_optional_beat_entries_follow_the_settings() -> None:
    defaults = build_beat_schedule(get_settings())
    assert "catalog-tick-every-minute" in defaults
    assert "delete-old-crawl-jobs" not in defaults

    changed = build_beat_schedule(
        get_settings().model_copy(
            update={"catalog_enabled": False, "job_retention_days": 7}
        )
    )
    assert "catalog-tick-every-minute" not in changed
    assert (
        changed["delete-old-crawl-jobs"]["task"]
        == "pilgrim.maintenance.delete_old_jobs"
    )


@pytest.mark.parametrize("days", [-1])
def test_a_negative_retention_is_rejected(
    days: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PILGRIM_JOB_RETENTION_DAYS", str(days))
    get_settings.cache_clear()
    try:
        with pytest.raises(ValueError):
            get_settings()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
