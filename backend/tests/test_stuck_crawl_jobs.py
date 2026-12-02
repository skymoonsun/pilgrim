"""A crawl job row must never stay ``RUNNING`` or ``QUEUED`` forever.

keytickr-core serialises its stealth crawl jobs on these rows (it waits
for the previous job to finish before submitting the next), so a stranded
row used to block it for good.  Three ways stranded one:

1. **Soft time limit.**  Celery raises ``SoftTimeLimitExceeded`` (SIGUSR1
   in the pool child) inside ``asyncio.run``.  When the coroutine is
   parked on a browser fetch in the executor, the exception lands in the
   event loop's ``select()``; ``asyncio.run`` then *cancels* the coroutine
   and its ``except Exception`` (which marks the job FAILED) never runs.
2. **Failed dispatch.**  ``apply_async`` raising after the QUEUED row was
   committed left the row QUEUED with no task behind it.
3. **Dead worker.**  A hard time limit / OOM kill / container restart
   leaves nothing in-process to record the failure, so a periodic sweep on
   the ``maintenance`` queue fails RUNNING and QUEUED rows that are too old.

The Celery-task tests are synchronous on purpose: the task bodies run
their own event loop, which can't nest inside pytest-asyncio's.
"""

import asyncio
import signal
import threading
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType, SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from billiard.exceptions import SoftTimeLimitExceeded
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings
from app.core.security import create_access_token, hash_password
from app.db.database import get_async_session
from app.main import app
from app.models import Base
from app.models.crawl_config import CrawlConfiguration
from app.models.crawl_job import CrawlJob
from app.models.enums import CrawlJobStatus, ScraperProfile
from app.models.user import User
from app.services.crawl_job_service import CrawlJobService
from app.workers.celery_app import celery_app
from app.workers.tasks.maintenance import (
    fail_stale_jobs,
    queued_max_age,
    running_max_age,
)
from app.workers.tasks.schedule import check_schedules
from app.workers.tasks.scrape import run_crawl_job
from tests.test_schedule_polling import _PAST, _seed_crawl_schedule

# ── Scratch-file database shared by the task tests ──────────────────


def _sqlite_url(db_file: Path) -> str:
    return f"sqlite+aiosqlite:///{db_file}"


def _patch_engine(monkeypatch: pytest.MonkeyPatch, db_file: Path) -> None:
    """Point every ``create_async_engine`` a task makes at *db_file*."""
    real_create_engine = create_async_engine

    def engine_factory(_url: Any, **_kw: Any) -> Any:
        return real_create_engine(_sqlite_url(db_file))

    monkeypatch.setattr(
        "sqlalchemy.ext.asyncio.create_async_engine", engine_factory
    )


async def _with_session(db_file: Path, fn: Any) -> Any:
    engine = create_async_engine(_sqlite_url(db_file))
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            return await fn(session)
    finally:
        await engine.dispose()


def _create_schema(db_file: Path) -> None:
    async def _create() -> None:
        engine = create_async_engine(_sqlite_url(db_file))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await engine.dispose()

    asyncio.run(_create())


async def _add_config(session: AsyncSession) -> CrawlConfiguration:
    config = CrawlConfiguration(
        name=f"cfg-{time.monotonic_ns()}",
        scraper_profile=ScraperProfile.FETCHER,
        fetch_options={},
        extraction_spec={"fields": {}},
        use_proxy=False,
    )
    session.add(config)
    await session.flush()
    return config


def _seed_job(db_file: Path, **job_fields: Any) -> UUID:
    """One config + one crawl job (QUEUED unless overridden)."""

    async def _seed(session: AsyncSession) -> UUID:
        config = await _add_config(session)
        job = CrawlJob(
            crawl_configuration_id=config.id,
            target_url="https://example.com/feed",
            **job_fields,
        )
        session.add(job)
        await session.commit()
        return cast(UUID, job.id)

    result: UUID = asyncio.run(_with_session(db_file, _seed))
    return result


def _job_row(db_file: Path, job_id: UUID) -> Any:
    """``(status, error_message, finished_at)`` straight from the table."""

    async def _load(session: AsyncSession) -> Any:
        return (
            await session.execute(
                select(
                    CrawlJob.status,
                    CrawlJob.error_message,
                    CrawlJob.finished_at,
                ).where(CrawlJob.id == job_id)
            )
        ).one()

    return asyncio.run(_with_session(db_file, _load))


def _all_job_rows(db_file: Path) -> list[Any]:
    async def _load(session: AsyncSession) -> list[Any]:
        rows = await session.execute(
            select(CrawlJob.id, CrawlJob.status, CrawlJob.error_message)
        )
        return list(rows.all())

    result: list[Any] = asyncio.run(_with_session(db_file, _load))
    return result


@pytest.fixture
def eager_celery() -> Iterator[None]:
    """Run task bodies in-process and propagate their exceptions."""
    celery_app.conf.update(task_always_eager=True, task_eager_propagates=True)
    yield
    celery_app.conf.update(task_always_eager=False, task_eager_propagates=False)


# ── 1. Soft time limit ──────────────────────────────────────────────


@pytest.fixture
def soft_limit_signal() -> Iterator[None]:
    """Install billiard's pool-child SIGUSR1 handler in this process.

    ``billiard.pool`` arms the soft time limit by sending SIGUSR1 to the
    child; its handler raises ``SoftTimeLimitExceeded`` in the main
    thread, wherever that thread happens to be.
    """

    def _soft_timeout_sighandler(signum: int, frame: FrameType | None) -> None:
        raise SoftTimeLimitExceeded()

    previous = signal.signal(signal.SIGUSR1, _soft_timeout_sighandler)
    try:
        yield
    finally:
        signal.signal(signal.SIGUSR1, previous)


class _SoftLimitInsideCoroutine:
    """The limit reaches the coroutine itself, at its ``await``."""

    def get(self, url: str, **kwargs: Any) -> Any:
        raise SoftTimeLimitExceeded()


class _SoftLimitWhileLoopWaits:
    """A hung browser fetch; the limit fires while the loop sits in select().

    Runs in the executor thread (``fetch_off_loop``): it lets the main
    thread park in the selector, then delivers SIGUSR1 to the main thread
    exactly as the pool does, and keeps "hanging" a little longer.
    """

    def __init__(self) -> None:
        main_ident = threading.main_thread().ident
        assert main_ident is not None
        self.main_ident = main_ident
        self.calls = 0

    def get(self, url: str, **kwargs: Any) -> Any:
        self.calls += 1
        time.sleep(0.1)
        signal.pthread_kill(self.main_ident, signal.SIGUSR1)
        time.sleep(0.3)
        return SimpleNamespace(status=200, html="<html></html>")


def _run_until_soft_limit(
    db_file: Path, monkeypatch: pytest.MonkeyPatch, fetcher: Any
) -> UUID:
    _create_schema(db_file)
    job_id = _seed_job(db_file)
    _patch_engine(monkeypatch, db_file)
    monkeypatch.setattr(
        "app.crawlers.factory.create_fetcher",
        lambda profile, options: fetcher,
    )
    with pytest.raises(SoftTimeLimitExceeded):
        run_crawl_job.apply(args=[str(job_id)])
    return job_id


class TestSoftTimeLimit:
    def test_limit_raised_inside_the_coroutine_fails_job_as_timed_out(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        eager_celery: None,
    ) -> None:
        job_id = _run_until_soft_limit(
            tmp_path / "soft-in-coro.sqlite3",
            monkeypatch,
            _SoftLimitInsideCoroutine(),
        )

        status, error_message, finished_at = _job_row(
            tmp_path / "soft-in-coro.sqlite3", job_id
        )
        assert status == CrawlJobStatus.FAILED
        assert "timed out" in error_message.lower()
        assert "soft time limit" in error_message.lower()
        assert finished_at is not None

    def test_limit_raised_in_the_event_loop_fails_job_as_timed_out(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        eager_celery: None,
        soft_limit_signal: None,
    ) -> None:
        """The production case: the limit lands in ``select()``.

        Before the fix the coroutine was cancelled by ``asyncio.run``'s
        teardown and the row stayed RUNNING forever.
        """
        db_file = tmp_path / "soft-in-loop.sqlite3"
        fetcher = _SoftLimitWhileLoopWaits()

        job_id = _run_until_soft_limit(db_file, monkeypatch, fetcher)

        assert fetcher.calls == 1
        status, error_message, finished_at = _job_row(db_file, job_id)
        assert status == CrawlJobStatus.FAILED
        assert "timed out" in error_message.lower()
        assert (
            f"{get_settings().celery_task_soft_time_limit_seconds}s"
            in error_message
        )
        assert finished_at is not None


# ── 2. Failed dispatch ──────────────────────────────────────────────


def _refusing_apply_async(*args: Any, **kwargs: Any) -> None:
    raise ConnectionError("Error 111 connecting to redis:6379")


@pytest.fixture
async def client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    """Authenticated client on the in-memory SQLite session."""

    async def _override_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    user = User(
        username="dispatcher",
        password=hash_password("pw"),
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    db_session.add(user)
    await db_session.commit()
    token = create_access_token(user_id=str(user.id), username=user.username)

    app.dependency_overrides[get_async_session] = _override_session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        ) as async_client:
            yield async_client
    finally:
        app.dependency_overrides.pop(get_async_session, None)


async def _job_rows(session: AsyncSession) -> list[Any]:
    rows = await session.execute(
        select(CrawlJob.id, CrawlJob.status, CrawlJob.error_message)
    )
    return list(rows.all())


class TestDispatch:
    async def test_enqueue_success_keeps_response_and_queued_row(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            run_crawl_job,
            "apply_async",
            lambda *a, **kw: calls.append(kw),
        )
        config = await _add_config(db_session)
        await db_session.commit()

        resp = await client.post(
            "/api/v1/crawl/jobs",
            json={"config_id": str(config.id), "url": "https://example.com/a"},
        )

        assert resp.status_code == 202
        body = resp.json()
        assert body == {"crawl_job_id": body["crawl_job_id"], "status": "queued"}
        assert calls == [
            {"args": [body["crawl_job_id"]], "queue": "crawl_default"}
        ]
        [(job_id, status, error_message)] = await _job_rows(db_session)
        assert str(job_id) == body["crawl_job_id"]
        assert status == CrawlJobStatus.QUEUED
        assert error_message is None

    async def test_refused_enqueue_fails_the_job_and_returns_503(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(run_crawl_job, "apply_async", _refusing_apply_async)
        config = await _add_config(db_session)
        await db_session.commit()

        resp = await client.post(
            "/api/v1/crawl/jobs",
            json={"config_id": str(config.id), "url": "https://example.com/b"},
        )

        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "JOB_DISPATCH_FAILED"
        [(_, status, error_message)] = await _job_rows(db_session)
        assert status == CrawlJobStatus.FAILED
        assert error_message.startswith("Dispatch failed")
        assert "Error 111 connecting to redis" in error_message

    async def test_refused_manual_schedule_trigger_fails_its_jobs(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(run_crawl_job, "apply_async", _refusing_apply_async)
        schedule_id = await _seed_crawl_schedule(
            db_session, is_active=True, next_run_at=_PAST
        )

        resp = await client.post(f"/api/v1/schedules/{schedule_id}/trigger")

        # Response shape unchanged; the job itself records the failure.
        assert resp.status_code == 202
        body = resp.json()
        assert body["jobs_created"] == 1
        [(job_id, status, error_message)] = await _job_rows(db_session)
        assert body["job_ids"] == [str(job_id)]
        assert status == CrawlJobStatus.FAILED
        assert error_message.startswith("Dispatch failed")

    def test_refused_beat_dispatch_fails_the_job(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_file = tmp_path / "beat-dispatch.sqlite3"
        _create_schema(db_file)

        async def _seed(session: AsyncSession) -> Any:
            return await _seed_crawl_schedule(
                session, is_active=True, next_run_at=_PAST
            )

        asyncio.run(_with_session(db_file, _seed))
        _patch_engine(monkeypatch, db_file)
        monkeypatch.setattr(run_crawl_job, "apply_async", _refusing_apply_async)

        check_schedules()

        [(_, status, error_message)] = _all_job_rows(db_file)
        assert status == CrawlJobStatus.FAILED
        assert error_message.startswith("Dispatch failed")


# ── 3. Stale-job sweep ──────────────────────────────────────────────

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


async def _add_job(
    session: AsyncSession,
    config: CrawlConfiguration,
    status: CrawlJobStatus,
    *,
    created_ago: timedelta,
    updated_ago: timedelta,
    started_ago: timedelta | None = None,
) -> UUID:
    job = CrawlJob(
        crawl_configuration_id=config.id,
        target_url="https://example.com/x",
        status=status,
        created_at=NOW - created_ago,
        updated_at=NOW - updated_ago,
        started_at=None if started_ago is None else NOW - started_ago,
    )
    session.add(job)
    await session.flush()
    return cast(UUID, job.id)


class TestStaleJobSweep:
    def test_thresholds_follow_the_celery_limits(self) -> None:
        settings = get_settings()
        assert running_max_age(settings) == timedelta(
            seconds=settings.celery_task_time_limit_seconds
            + settings.stale_running_grace_seconds
        )
        assert running_max_age(settings) > timedelta(
            seconds=settings.celery_task_time_limit_seconds
        )
        assert queued_max_age(settings) == timedelta(
            seconds=settings.stale_queued_max_age_seconds
        )

    async def test_fails_only_jobs_past_their_age(
        self, db_session: AsyncSession
    ) -> None:
        config = await _add_config(db_session)
        hour = timedelta(hours=1)
        dead = await _add_job(
            db_session, config, CrawlJobStatus.RUNNING,
            created_ago=2 * hour, updated_ago=2 * hour, started_ago=2 * hour,
        )
        # An autoretried job keeps its first started_at, but every attempt
        # bumps updated_at when it flips back to RUNNING: still alive.
        retrying = await _add_job(
            db_session, config, CrawlJobStatus.RUNNING,
            created_ago=2 * hour, updated_ago=timedelta(minutes=1),
            started_ago=2 * hour,
        )
        running_fresh = await _add_job(
            db_session, config, CrawlJobStatus.RUNNING,
            created_ago=timedelta(minutes=5), updated_ago=timedelta(minutes=5),
            started_ago=timedelta(minutes=5),
        )
        queued_old = await _add_job(
            db_session, config, CrawlJobStatus.QUEUED,
            created_ago=2 * hour, updated_ago=2 * hour,
        )
        queued_fresh = await _add_job(
            db_session, config, CrawlJobStatus.QUEUED,
            created_ago=timedelta(minutes=10), updated_ago=timedelta(minutes=10),
        )
        done = await _add_job(
            db_session, config, CrawlJobStatus.SUCCEEDED,
            created_ago=48 * hour, updated_ago=48 * hour, started_ago=48 * hour,
        )
        await db_session.commit()

        sweep = await CrawlJobService(db_session).fail_stale_jobs(
            running_max_age=timedelta(seconds=660),
            queued_max_age=hour,
            now=NOW,
        )

        assert sweep.running == [dead]
        assert sweep.queued == [queued_old]
        rows = {
            row.id: row
            for row in (
                await db_session.execute(
                    select(
                        CrawlJob.id,
                        CrawlJob.status,
                        CrawlJob.error_message,
                        CrawlJob.finished_at,
                    )
                )
            ).all()
        }
        assert rows[dead].status == CrawlJobStatus.FAILED
        assert rows[dead].error_message.startswith("Timed out")
        assert "RUNNING" in rows[dead].error_message
        assert rows[dead].finished_at is not None
        assert rows[queued_old].status == CrawlJobStatus.FAILED
        assert rows[queued_old].error_message.startswith("Timed out")
        assert "QUEUED" in rows[queued_old].error_message
        assert rows[queued_old].finished_at is not None
        for alive in (retrying, running_fresh):
            assert rows[alive].status == CrawlJobStatus.RUNNING
            assert rows[alive].error_message is None
        assert rows[queued_fresh].status == CrawlJobStatus.QUEUED
        assert rows[done].status == CrawlJobStatus.SUCCEEDED
        assert rows[done].error_message is None

    def test_beat_task_sweeps_with_the_configured_ages(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_file = tmp_path / "sweep.sqlite3"
        _create_schema(db_file)
        long_ago = datetime.now(UTC) - timedelta(days=1)
        dead = _seed_job(
            db_file,
            status=CrawlJobStatus.RUNNING,
            created_at=long_ago,
            updated_at=long_ago,
            started_at=long_ago,
        )
        stranded = _seed_job(
            db_file,
            status=CrawlJobStatus.QUEUED,
            created_at=long_ago,
            updated_at=long_ago,
        )
        fresh = _seed_job(db_file, status=CrawlJobStatus.QUEUED)
        _patch_engine(monkeypatch, db_file)

        result = fail_stale_jobs()

        assert result == {"running": 1, "queued": 1}
        assert _job_row(db_file, dead)[0] == CrawlJobStatus.FAILED
        assert _job_row(db_file, stranded)[0] == CrawlJobStatus.FAILED
        assert _job_row(db_file, fresh)[0] == CrawlJobStatus.QUEUED

    def test_sweep_is_scheduled_on_the_maintenance_queue(self) -> None:
        settings = get_settings()
        assert "app.workers.tasks.maintenance" in celery_app.conf.include
        assert fail_stale_jobs.name == "pilgrim.maintenance.fail_stale_jobs"
        route = celery_app.amqp.router.route({}, fail_stale_jobs.name)
        assert route["queue"].name == "maintenance"
        entries = [
            entry
            for entry in celery_app.conf.beat_schedule.values()
            if entry["task"] == fail_stale_jobs.name
        ]
        assert len(entries) == 1
        assert entries[0]["schedule"] == float(
            settings.stale_job_sweep_interval_seconds
        )
