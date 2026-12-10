"""Store catalog crawl tick on the ``catalog`` queue.

Celery Beat sends ``pilgrim.catalog.tick`` every minute; a dedicated worker
(``-Q catalog --concurrency=1``) runs it.  A Redis lock keeps ticks from
overlapping when one runs long; the work itself lives in
:mod:`app.services.catalog_service`.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.core.config import get_settings
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

TICK_LOCK_KEY = "pilgrim:catalog:tick"
# A tick stops starting new pages after PILGRIM_CATALOG_TICK_SECONDS, but a
# large sitemap download (discovery) can run past that; give it room before
# Celery's limits cut it off.
_TICK_SECONDS = get_settings().catalog_tick_seconds


@celery_app.task(
    name="pilgrim.catalog.tick",
    queue="catalog",
    soft_time_limit=_TICK_SECONDS + 300,
    time_limit=_TICK_SECONDS + 360,
)
def tick() -> dict[str, Any]:
    """Advance every store catalog crawl for one time slice."""
    return asyncio.run(_tick())


async def _tick() -> dict[str, Any]:
    import redis.asyncio as aioredis
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from app.services.catalog_service import run_tick

    settings = get_settings()
    # A client of its own: every tick runs in a fresh event loop, and the
    # shared pool in app.integrations.redis is bound to the loop it met first.
    redis = aioredis.from_url(str(settings.redis_url), decode_responses=True)
    lock_ttl = settings.catalog_tick_seconds + 420
    if not await redis.set(TICK_LOCK_KEY, "1", nx=True, ex=lock_ttl):
        await redis.aclose()
        return {"skipped": "another tick is running"}
    engine = create_async_engine(str(settings.database_url))
    try:
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        result = await run_tick(session_factory, settings)
    finally:
        await engine.dispose()
        try:
            await redis.delete(TICK_LOCK_KEY)
        finally:
            await redis.aclose()
    if result["runs"] or result["feeds"]:
        logger.info("Catalog tick: %s", result)
    return result
