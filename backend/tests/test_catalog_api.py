"""``/api/v1/catalog``: store list, switches, runs and items."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_async_session
from app.core.security import authorize
from app.crawlers.catalog.profiles import PROFILES
from app.main import app
from app.models.catalog import CatalogItem, CatalogSource


@pytest.fixture
async def client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    async def _session() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_async_session] = _session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_async_session, None)


@pytest.fixture
def signed_in() -> AsyncIterator[None]:
    async def _allow() -> None:
        return None

    app.dependency_overrides[authorize] = _allow
    yield
    app.dependency_overrides.pop(authorize, None)


async def test_sources_list_every_store_switched_off(client: AsyncClient) -> None:
    response = await client.get("/api/v1/catalog/sources")
    assert response.status_code == 200
    rows = response.json()
    assert [r["source"]["slug"] for r in rows] == sorted(PROFILES)
    assert all(r["source"]["active"] is False and r["last_run"] is None for r in rows)


async def test_switching_a_store_needs_a_token(client: AsyncClient) -> None:
    response = await client.patch("/api/v1/catalog/sources/dlgamer", json={"active": True})
    assert response.status_code == 401


async def test_switch_start_and_cancel_a_run(client: AsyncClient, signed_in: None) -> None:
    response = await client.patch(
        "/api/v1/catalog/sources/dlgamer", json={"active": True, "interval_hours": 12}
    )
    assert response.status_code == 200
    assert (response.json()["active"], response.json()["interval_hours"]) == (True, 12)

    started = await client.post("/api/v1/catalog/sources/dlgamer/run")
    assert started.status_code == 202
    assert started.json()["status"] == "discovering"
    assert (await client.post("/api/v1/catalog/sources/dlgamer/run")).status_code == 409

    cancelled = await client.post("/api/v1/catalog/sources/dlgamer/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    runs = (await client.get("/api/v1/catalog/sources/dlgamer/runs")).json()
    assert [r["status"] for r in runs] == ["cancelled"]

    assert (await client.patch("/api/v1/catalog/sources/nope", json={"active": True})).status_code == 404


async def test_items_filter_listed_and_skipped(client: AsyncClient, db_session: AsyncSession) -> None:
    await client.get("/api/v1/catalog/sources")
    source = (
        await db_session.execute(select(CatalogSource).where(CatalogSource.slug == "etail"))
    ).scalar_one()
    now = datetime.now(UTC)
    for key, skip in (("https://etail.market/a", None), ("https://etail.market/b", "zero price")):
        db_session.add(
            CatalogItem(
                source_id=source.id, key=key, url=key, title=key[-1], price=Decimal("1.00"),
                skip=skip, gone=False, first_seen_at=now, last_seen_at=now,
            )
        )
    await db_session.commit()

    listed = (await client.get("/api/v1/catalog/sources/etail/items?listed=true")).json()
    skipped = (await client.get("/api/v1/catalog/sources/etail/items?listed=false")).json()
    assert [i["url"] for i in listed["items"]] == ["https://etail.market/a"]
    assert [(i["url"], i["skip"]) for i in skipped["items"]] == [("https://etail.market/b", "zero price")]
    summary = {r["source"]["slug"]: r for r in (await client.get("/api/v1/catalog/sources")).json()}
    assert summary["etail"]["items_listed"] == 1
