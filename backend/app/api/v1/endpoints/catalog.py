"""Store catalog crawls: sources, runs, items and feeds.

The crawling itself happens in the ``catalog`` worker
(``pilgrim.catalog.tick``); these endpoints only read state and change
settings — starting a run records it, the next tick does the work.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_async_session
from app.core.config import get_settings
from app.models.catalog import CatalogItem, CatalogRun, CatalogSource
from app.schemas.catalog import (
    CatalogFeedResponse,
    CatalogItemListResponse,
    CatalogItemResponse,
    CatalogRunResponse,
    CatalogSourceResponse,
    CatalogSourceSummary,
    CatalogSourceUpdate,
)
from app.services.catalog_service import (
    cancel_run,
    ensure_sources,
    running_run,
    source_summary,
    start_run,
    write_feed,
)

router = APIRouter()


async def _source(session: AsyncSession, slug: str) -> CatalogSource:
    await ensure_sources(session)
    source = (
        await session.execute(select(CatalogSource).where(CatalogSource.slug == slug))
    ).scalar_one_or_none()
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No catalog source {slug!r}")
    return source


@router.get("/sources", response_model=list[CatalogSourceSummary])
async def list_sources(
    session: AsyncSession = Depends(get_async_session),
) -> list[CatalogSourceSummary]:
    """Every store with its latest run and how many offers it lists."""
    await ensure_sources(session)
    rows = await source_summary(session)
    return [
        CatalogSourceSummary(
            source=CatalogSourceResponse.model_validate(row["source"]),
            last_run=CatalogRunResponse.model_validate(row["last_run"]) if row["last_run"] else None,
            items_listed=row["items_listed"],
        )
        for row in rows
    ]


@router.patch("/sources/{slug}", response_model=CatalogSourceResponse)
async def update_source(
    body: CatalogSourceUpdate,
    slug: str = Path(..., description="Store slug"),
    session: AsyncSession = Depends(get_async_session),
) -> CatalogSourceResponse:
    """Switch a store on/off or change its pace."""
    source = await _source(session, slug)
    for name, value in body.model_dump(exclude_none=True).items():
        setattr(source, name, value)
    await session.commit()
    return CatalogSourceResponse.model_validate(source)


@router.post("/sources/{slug}/run", response_model=CatalogRunResponse, status_code=status.HTTP_202_ACCEPTED)
async def start_source_run(
    slug: str = Path(..., description="Store slug"),
    session: AsyncSession = Depends(get_async_session),
) -> CatalogRunResponse:
    """Start a full crawl now (the next tick picks it up)."""
    source = await _source(session, slug)
    if await running_run(session, source.id) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A run is already in progress")
    run = await start_run(session, source, now=datetime.now(UTC))
    return CatalogRunResponse.model_validate(run)


@router.post("/sources/{slug}/cancel", response_model=CatalogRunResponse)
async def cancel_source_run(
    slug: str = Path(..., description="Store slug"),
    session: AsyncSession = Depends(get_async_session),
) -> CatalogRunResponse:
    """Stop the running crawl of a store."""
    source = await _source(session, slug)
    run = await running_run(session, source.id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No run in progress")
    await cancel_run(session, run, now=datetime.now(UTC), reason="cancelled through the API")
    return CatalogRunResponse.model_validate(run)


@router.get("/sources/{slug}/runs", response_model=list[CatalogRunResponse])
async def list_runs(
    slug: str = Path(..., description="Store slug"),
    limit: int = Query(20, ge=1, le=200),
    session: AsyncSession = Depends(get_async_session),
) -> list[CatalogRunResponse]:
    source = await _source(session, slug)
    runs = (
        await session.execute(
            select(CatalogRun)
            .where(CatalogRun.source_id == source.id)
            .order_by(CatalogRun.started_at.desc())
            .limit(limit)
        )
    ).scalars()
    return [CatalogRunResponse.model_validate(r) for r in runs]


@router.get("/sources/{slug}/items", response_model=CatalogItemListResponse)
async def list_items(
    slug: str = Path(..., description="Store slug"),
    listed: bool | None = Query(None, description="true: in the feed; false: skipped/gone"),
    q: str | None = Query(None, max_length=200, description="Title contains"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    session: AsyncSession = Depends(get_async_session),
) -> CatalogItemListResponse:
    """Offers read from a store (newest first)."""
    source = await _source(session, slug)
    stmt = select(CatalogItem).where(CatalogItem.source_id == source.id)
    if listed is True:
        stmt = stmt.where(CatalogItem.skip.is_(None), CatalogItem.gone.is_(False))
    elif listed is False:
        stmt = stmt.where(or_(CatalogItem.skip.is_not(None), CatalogItem.gone.is_(True)))
    if q:
        stmt = stmt.where(CatalogItem.title.ilike(f"%{q}%"))
    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = await session.execute(stmt.order_by(CatalogItem.last_seen_at.desc()).offset(skip).limit(limit))
    return CatalogItemListResponse(
        items=[CatalogItemResponse.model_validate(i) for i in rows.scalars()],
        total=total,
    )


@router.post("/sources/{slug}/feed", response_model=CatalogFeedResponse)
async def write_source_feed(
    slug: str = Path(..., description="Store slug"),
    session: AsyncSession = Depends(get_async_session),
) -> CatalogFeedResponse:
    """Write the store's feed file now."""
    source = await _source(session, slug)
    path = await write_feed(session, source, get_settings())
    return CatalogFeedResponse(path=str(path) if path else None, items=source.last_feed_items or 0)
