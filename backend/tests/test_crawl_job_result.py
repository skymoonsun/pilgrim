"""GET /api/v1/crawl/jobs/{id}/result — stored result of a crawl job."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.database import get_async_session
from app.main import app
from app.models.crawl_config import CrawlConfiguration
from app.models.crawl_job import CrawlJob
from app.models.crawl_job_result import CrawlJobResult

RAW_PAYLOAD = {"body_b64": "PHJzcy8+", "bytes": 7, "content_type": None}


@pytest.fixture
async def client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    async def _override_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_async_session] = _override_session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as async_client:
            yield async_client
    finally:
        app.dependency_overrides.pop(get_async_session, None)


@pytest.fixture
async def job(db_session: AsyncSession) -> CrawlJob:
    config = CrawlConfiguration(name="result-cfg")
    db_session.add(config)
    await db_session.flush()
    row = CrawlJob(
        crawl_configuration_id=config.id,
        target_url="https://example.com/feed",
    )
    db_session.add(row)
    await db_session.commit()
    return row


@pytest.fixture
def strict_mode(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PILGRIM_AUTH_MODE", "strict")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_result_of_a_finished_job(
    client: AsyncClient, db_session: AsyncSession, job: CrawlJob
) -> None:
    db_session.add(
        CrawlJobResult(
            crawl_job_id=job.id,
            source_url="https://example.com/feed",
            http_status=200,
            payload=RAW_PAYLOAD,
        )
    )
    await db_session.commit()

    resp = await client.get(f"/api/v1/crawl/jobs/{job.id}/result")

    assert resp.status_code == 200
    body = resp.json()
    assert body["crawl_job_id"] == str(job.id)
    assert body["source_url"] == "https://example.com/feed"
    assert body["http_status"] == 200
    assert body["payload"] == RAW_PAYLOAD
    assert body["created_at"]


async def test_result_returns_the_latest_of_several(
    client: AsyncClient, db_session: AsyncSession, job: CrawlJob
) -> None:
    for day, http_status in ((1, 500), (3, 200), (2, 503)):
        db_session.add(
            CrawlJobResult(
                crawl_job_id=job.id,
                source_url="https://example.com/feed",
                http_status=http_status,
                payload={"day": day},
                created_at=datetime(2026, 12, day, tzinfo=UTC),
            )
        )
    await db_session.commit()

    resp = await client.get(f"/api/v1/crawl/jobs/{job.id}/result")

    assert resp.status_code == 200
    assert resp.json()["payload"] == {"day": 3}


async def test_result_404_while_the_job_has_none(
    client: AsyncClient, job: CrawlJob
) -> None:
    resp = await client.get(f"/api/v1/crawl/jobs/{job.id}/result")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "JOB_RESULT_NOT_FOUND"


async def test_result_404_for_an_unknown_job(client: AsyncClient) -> None:
    resp = await client.get(f"/api/v1/crawl/jobs/{uuid4()}/result")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "JOB_NOT_FOUND"


async def test_result_needs_auth_in_strict_mode(
    client: AsyncClient, job: CrawlJob, strict_mode: None
) -> None:
    resp = await client.get(f"/api/v1/crawl/jobs/{job.id}/result")
    assert resp.status_code == 401
