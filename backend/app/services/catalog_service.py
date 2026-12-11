"""Store catalog crawls: start runs, crawl their pages, write price feeds.

``pilgrim.catalog.tick`` calls :func:`run_tick` once a minute.  A tick
starts the runs that are due, then advances every running run for at most
``PILGRIM_CATALOG_TICK_SECONDS`` (stores in parallel, each store's pages
one after another with its delay), and writes the feed files that are due.
All progress is in PostgreSQL, so a tick that dies loses at most the page
in flight.

The store is never pushed: one request at a time per store, a pause after
repeated "blocked" answers (403/429/503 or a challenge page) and a failed
run after several pauses — the crawler does not try to get around a block.
A page the store failed to serve (5xx, timeout) gets one more try
``RETRY_AFTER`` later, before its run ends.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.crawlers.catalog.discovery import (
    DiscoveryError,
    Fetch,
    FetchResult,
    LinkDiscovery,
    ShopifyDiscovery,
    SitemapDiscovery,
    discover_shopify,
    discover_sitemap,
    page_links,
)
from app.crawlers.catalog.product import LISTING_SUFFIX, CatalogProduct
from app.crawlers.catalog.profiles import PROFILES, StoreProfile
from app.models.catalog import CatalogItem, CatalogPage, CatalogRun, CatalogSource
from app.models.enums import CatalogRunStatus

logger = logging.getLogger(__name__)

RUNNING = (CatalogRunStatus.DISCOVERING, CatalogRunStatus.CRAWLING)
#: Blocked answers in a row before a run pauses.
BLOCK_STREAK_LIMIT = 5
#: Pauses before a run gives up ("the store blocks the crawler").
BLOCK_PAUSE_LIMIT = 4
BLOCK_PAUSE = timedelta(minutes=30)
#: A failed discovery is retried after this long.
DISCOVERY_RETRY = timedelta(hours=2)
#: Without a run, a source's feed is rewritten this often (keeps it fresh
#: for readers that refuse old files).
FEED_MAX_AGE = timedelta(hours=12)
#: A page the store failed to serve (5xx, timeout) gets one more try this
#: long after the failure, before its run ends.
RETRY_AFTER = timedelta(minutes=10)
#: ``last_error`` prefix of a page our parser failed on (not retried: the
#: same page would fail the same way).
PARSE_ERROR = "parse error: "
#: Discovery needs this much of the tick left (sitemaps can be large).
DISCOVERY_MIN_SECONDS = 120.0
PAGE_BATCH = 40
CHUNK = 500

Clock = Callable[[], datetime]
FetchFactory = Callable[[StoreProfile, float], Fetch]


def utcnow() -> datetime:
    return datetime.now(UTC)


def _monotonic() -> float:
    """Tick budget clock (a seam for tests; asyncio keeps the real one)."""
    return time.monotonic()


def aware(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; treat them as UTC."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


# ── fetching ───────────────────────────────────────────────────────────

_CHALLENGE_MARKERS = (
    b"Just a moment...",
    b"cf-chl-",
    b"Attention Required! | Cloudflare",
    b"/cdn-cgi/challenge-platform/h/",
)


def looks_blocked(status: int, body: bytes) -> bool:
    """A refusal or a bot challenge (never solved, only counted)."""
    if status in (403, 429, 503):
        return True
    if status == 200 and len(body) < 60_000:
        head = body[:60_000]
        return any(marker in head for marker in _CHALLENGE_MARKERS)
    return False


#: A gate answer the store did not take is tried again this long after.
GATE_RETRY_SECONDS = 900.0


@dataclass
class _Visit:
    """A gated store's cookies, kept for this process (ticks reuse them)."""

    cookies: dict[str, str] = field(default_factory=dict)
    next_answer: float = 0.0


_VISITS: dict[str, _Visit] = {}


def _response_cookies(response: Any) -> dict[str, str]:
    cookies = getattr(response, "cookies", None) or {}
    if isinstance(cookies, dict):
        return {str(k): str(v) for k, v in cookies.items()}
    pairs = (c for c in cookies if "name" in c and "value" in c)
    return {str(c["name"]): str(c["value"]) for c in pairs}


def _fetch_result(url: str, response: Any) -> FetchResult:
    body = response.body
    if isinstance(body, str):
        body = body.encode("utf-8")
    body = bytes(body or b"")
    status = int(getattr(response, "status", 0) or 0)
    return FetchResult(
        url=url,
        status=status,
        body=body,
        blocked=looks_blocked(status, body),
        encoding=getattr(response, "encoding", None) or None,
    )


def scrapling_fetch(profile: StoreProfile, delay_seconds: float, *, timeout: float | None = None) -> Fetch:
    """A polite fetch for one store: Scrapling static fetcher + delay.

    A store with a :class:`~app.crawlers.catalog.gate.FormGate` gets its
    cookies kept and sent back (to the gate's host only); a gated page is
    answered once, then read again. An answer the store refuses is not
    repeated for ``GATE_RETRY_SECONDS``.
    """
    from app.crawlers import factory
    from app.models.enums import ScraperProfile

    options = {**profile.fetch_options, "retries": 1}
    if timeout is not None:
        options["timeout"] = timeout
    fetcher = factory.create_fetcher(ScraperProfile.FETCHER, options)
    last_call = [0.0]
    gate = profile.gate
    visit = _VISITS.setdefault(profile.slug, _Visit()) if gate else None
    gate_host = urlsplit(gate.action).hostname if gate else None

    async def call(method: str, url: str, **kwargs: Any) -> Any:
        wait = last_call[0] + delay_seconds - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        last_call[0] = time.monotonic()
        keep = visit is not None and urlsplit(url).hostname == gate_host
        if keep and visit.cookies:
            kwargs["cookies"] = dict(visit.cookies)
        request = functools.partial(getattr(fetcher, method), url, **kwargs)
        try:
            response = await asyncio.get_running_loop().run_in_executor(None, request)
        finally:
            last_call[0] = time.monotonic()
        if keep:
            visit.cookies.update(_response_cookies(response))
        return response

    async def get(url: str) -> FetchResult:
        try:
            return _fetch_result(url, await call("get", url))
        except Exception as exc:  # network errors, timeouts
            error = f"{type(exc).__name__}: {exc}"[:300]
            return FetchResult(url=url, status=0, body=b"", error=error)

    async def answer(url: str, page: bytes) -> bool:
        assert gate is not None
        parts = urlsplit(url)
        headers = {"Referer": url, "Origin": f"{parts.scheme}://{parts.netloc}"}
        token = gate.csrf_token(page)
        if token:
            headers["X-CSRFToken"] = token
        try:
            fields = dict(gate.fields)
            response = await call("post", gate.action, data=fields, headers=headers)
        except Exception as exc:
            kind = type(exc).__name__
            logger.warning("%s: gate answer failed: %s: %s", profile.slug, kind, exc)
            return False
        status = int(getattr(response, "status", 0) or 0)
        logger.info("%s: answered the gate form (HTTP %s)", profile.slug, status)
        return 200 <= status < 300

    async def fetch(url: str) -> FetchResult:
        result = await get(url)
        if gate is None or visit is None or result.status != 200:
            return result
        if not gate.shows(result.body):
            return result
        now = time.monotonic()
        if now < visit.next_answer:
            return result
        visit.next_answer = now + GATE_RETRY_SECONDS
        if not await answer(url, result.body):
            return result
        again = await get(url)
        return again if again.status == 200 else result

    return fetch


# ── sources ────────────────────────────────────────────────────────────


async def ensure_sources(session: AsyncSession) -> dict[str, CatalogSource]:
    """A ``catalog_sources`` row for every profile (new ones inactive)."""
    rows = {s.slug: s for s in (await session.execute(select(CatalogSource))).scalars()}
    for slug, profile in PROFILES.items():
        if slug in rows:
            continue
        source = CatalogSource(
            slug=slug,
            name=profile.name,
            active=False,
            interval_hours=profile.interval_hours,
            delay_seconds=profile.delay_seconds,
        )
        session.add(source)
        rows[slug] = source
    await session.commit()
    return rows


async def running_run(session: AsyncSession, source_id: UUID) -> CatalogRun | None:
    return (
        await session.execute(
            select(CatalogRun)
            .where(CatalogRun.source_id == source_id, CatalogRun.status.in_(RUNNING))
            .order_by(CatalogRun.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def start_run(session: AsyncSession, source: CatalogSource, *, now: datetime) -> CatalogRun:
    run = CatalogRun(
        source_id=source.id,
        status=CatalogRunStatus.DISCOVERING,
        started_at=now,
        stats={},
    )
    session.add(run)
    source.next_run_at = now + timedelta(hours=source.interval_hours)
    await session.commit()
    logger.info("Catalog run %s started for %s", run.id, source.slug)
    return run


async def cancel_run(session: AsyncSession, run: CatalogRun, *, now: datetime, reason: str) -> None:
    run.status = CatalogRunStatus.CANCELLED
    run.finished_at = now
    run.error = reason
    await session.commit()


# ── one run ────────────────────────────────────────────────────────────


@dataclass
class RunContext:
    session: AsyncSession
    source: CatalogSource
    run: CatalogRun
    profile: StoreProfile
    fetch: Fetch
    clock: Clock
    stats: Counter = field(default_factory=Counter)

    def count(self, key: str, n: int = 1) -> None:
        self.stats[key] += n

    def flush_stats(self) -> None:
        merged = Counter(self.run.stats or {})
        merged.update(self.stats)
        self.run.stats = dict(merged.most_common(60))
        self.stats.clear()


async def _list_pages(ctx: RunContext, urls: list[str]) -> int:
    """Put ``urls`` in the run's queue (new pages are created)."""
    session, source, run = ctx.session, ctx.source, ctx.run
    urls = list(dict.fromkeys(u for u in urls if u))[: ctx.profile.max_urls]
    existing: dict[str, UUID] = {}
    for start in range(0, len(urls), CHUNK):
        chunk = urls[start : start + CHUNK]
        rows = await session.execute(
            select(CatalogPage.url, CatalogPage.id).where(
                CatalogPage.source_id == source.id, CatalogPage.url.in_(chunk)
            )
        )
        existing.update({url: page_id for url, page_id in rows.all()})
    known = list(existing.values())
    for start in range(0, len(known), CHUNK):
        await session.execute(
            update(CatalogPage)
            .where(CatalogPage.id.in_(known[start : start + CHUNK]))
            .values(listed_run_id=run.id, gone=False)
            .execution_options(synchronize_session=False)
        )
    new = [u for u in urls if u not in existing]
    for start in range(0, len(new), CHUNK):
        session.add_all(
            CatalogPage(source_id=source.id, url=u, listed_run_id=run.id, error_count=0, gone=False)
            for u in new[start : start + CHUNK]
        )
        await session.flush()
    run.pages_listed = (run.pages_listed or 0) + len(urls)
    return len(urls)


async def _list_listing_pages(ctx: RunContext) -> None:
    """Queue the store's listing pages (see ``StoreProfile.listing_urls``).

    When the listing cannot be counted, the listing pages of earlier runs
    are queued again, so their products are not dropped for a day.
    """
    profile = ctx.profile
    if profile.listing_urls is None:
        return
    try:
        urls = await profile.listing_urls(ctx.fetch)
    except DiscoveryError as exc:
        logger.warning("Catalog listing of %s not counted: %s", ctx.source.slug, exc)
        ctx.count("error: listing discovery")
        known = (
            await ctx.session.execute(
                select(CatalogPage.url).where(
                    CatalogPage.source_id == ctx.source.id, CatalogPage.gone.is_(False)
                )
            )
        ).scalars().all()
        urls = [u for u in known if profile.is_listing(u)]
    await _list_pages(ctx, urls)


async def _discover(ctx: RunContext) -> None:
    spec = ctx.profile.discovery
    run = ctx.run
    if isinstance(spec, ShopifyDiscovery):
        products = await discover_shopify(spec, ctx.fetch)
        now = ctx.clock()
        parsed: list[CatalogProduct] = []
        for product in products:
            try:
                parsed.extend(ctx.profile.parse_shopify(product, ctx.profile.base_url))  # type: ignore[misc]
            except Exception as exc:  # one bad entry must not stop the run
                ctx.count(f"error: parse {type(exc).__name__}")
        await _store_items(ctx, None, parsed, now=now)
        run.pages_listed = len(products)
        run.pages_done = len(products)
        await _finish(ctx)
        return
    if isinstance(spec, SitemapDiscovery):
        urls = await discover_sitemap(spec, ctx.fetch)
        await _list_pages(ctx, urls)
        await _list_listing_pages(ctx)
    elif isinstance(spec, LinkDiscovery):
        found: list[str] = []
        for start_url in spec.start_urls:
            result = await ctx.fetch(start_url)
            if result.ok:
                found.extend(page_links(spec, start_url, result.text()))
            else:
                ctx.count("error: start page")
        known = (
            await ctx.session.execute(
                select(CatalogPage.url).where(
                    CatalogPage.source_id == ctx.source.id, CatalogPage.gone.is_(False)
                )
            )
        ).scalars().all()
        if not found and not known:
            raise DiscoveryError("no product link on the start pages")
        await _list_pages(ctx, [*known, *found])
    run.status = CatalogRunStatus.CRAWLING
    ctx.flush_stats()
    await ctx.session.commit()


def _item_values(product: CatalogProduct) -> dict[str, Any]:
    def cut(value: str | None, n: int) -> str | None:
        return value[:n] if isinstance(value, str) else value

    return {
        "url": cut(product.url, 1000),
        "title": cut(product.title, 500),
        "name": cut(product.name, 500),
        "external_id": cut(product.external_id, 128),
        "price": product.price,
        "original_price": product.original_price,
        "currency": cut(product.currency, 3),
        "in_stock": product.in_stock,
        "image": cut(product.image, 1000),
        "drm": cut(product.drm, 32),
        "region": cut(product.region, 16),
        "product_type": cut(product.product_type, 32),
        "offer_type": cut(product.offer_type, 16),
        "app_id": cut(product.app_id, 32),
        "gtin": cut(product.gtin, 32),
        "skip": cut(product.skip, 200),
    }


async def _store_items(
    ctx: RunContext,
    page: CatalogPage | None,
    products: list[CatalogProduct],
    *,
    now: datetime,
    mark_stale: bool = True,
) -> None:
    """Upsert the page's offers; offers it no longer shows are gone.

    ``mark_stale=False`` for a listing page: its products move between
    listing pages, so :func:`_finish` drops the ones no page showed.
    """
    session, source = ctx.session, ctx.source
    by_key = {p.url[:1000]: p for p in products}
    keys = list(by_key)
    existing: dict[str, CatalogItem] = {}
    for start in range(0, len(keys), CHUNK):
        rows = await session.execute(
            select(CatalogItem).where(
                CatalogItem.source_id == source.id, CatalogItem.key.in_(keys[start : start + CHUNK])
            )
        )
        existing.update({item.key: item for item in rows.scalars()})
    for key, product in by_key.items():
        values = _item_values(product)
        item = existing.get(key)
        if item is None:
            item = CatalogItem(
                source_id=source.id,
                page_id=page.id if page else None,
                key=key,
                first_seen_at=now,
                last_seen_at=now,
                price_changed_at=now,
                gone=False,
                **values,
            )
            session.add(item)
        else:
            if item.price != values["price"]:
                item.price_changed_at = now
            for name, value in values.items():
                setattr(item, name, value)
            item.page_id = page.id if page else item.page_id
            item.gone = False
            item.last_seen_at = now
        if not mark_stale:
            # Listing entries are counted apart: most repeat a product page.
            skip = product.skip
            ctx.count(f"listing skip: {skip[:70]}" if skip else "listing")
        elif product.skip:
            ctx.count(f"skip: {product.skip[:80]}")
            ctx.run.items_skipped += 1
        else:
            ctx.count("listed")
            ctx.run.items_ok += 1
    if not mark_stale:
        return
    # Offers of this page (or, for a JSON catalogue, of the source) that
    # were not read this time are gone.
    stale = update(CatalogItem).where(
        CatalogItem.source_id == source.id,
        CatalogItem.gone.is_(False),
        CatalogItem.last_seen_at < now,
    )
    if page is not None:
        stale = stale.where(CatalogItem.page_id == page.id)
    else:
        stale = stale.where(CatalogItem.page_id.is_(None))
    if keys:
        stale = stale.where(CatalogItem.key.not_in(keys)) if len(keys) <= CHUNK else stale
    await session.execute(
        stale.values(gone=True).execution_options(synchronize_session=False)
    )


async def _mark_page_gone(ctx: RunContext, page: CatalogPage) -> None:
    page.gone = True
    await ctx.session.execute(
        update(CatalogItem)
        .where(CatalogItem.page_id == page.id, CatalogItem.gone.is_(False))
        .values(gone=True)
        .execution_options(synchronize_session=False)
    )


def _is_retry(run: CatalogRun, page: CatalogPage) -> bool:
    """Did this run already try the page (and fail)?"""
    tried = aware(page.last_attempt_at)
    return tried is not None and tried >= aware(run.started_at)


async def _crawl_page(ctx: RunContext, page: CatalogPage) -> None:
    run = ctx.run
    retry = _is_retry(run, page)
    result = await ctx.fetch(page.url)
    now = ctx.clock()
    page.last_status = result.status
    if result.blocked:
        run.pages_blocked += 1
        run.blocked_streak += 1
        page.last_error = f"blocked (HTTP {result.status})"
        ctx.count(f"blocked: HTTP {result.status}")
        if run.blocked_streak >= BLOCK_STREAK_LIMIT:
            run.block_pauses += 1
            run.blocked_streak = 0
            if run.block_pauses >= BLOCK_PAUSE_LIMIT:
                run.status = CatalogRunStatus.FAILED
                run.finished_at = now
                run.error = (
                    f"the store keeps refusing the crawler ({run.pages_blocked} blocked answers); "
                    "not retried until the next run"
                )
                logger.warning("Catalog run %s (%s) failed: %s", run.id, ctx.source.slug, run.error)
            else:
                run.paused_until = now + BLOCK_PAUSE * run.block_pauses
                logger.warning(
                    "Catalog run %s (%s) paused until %s after %d blocked answers",
                    run.id, ctx.source.slug, run.paused_until, BLOCK_STREAK_LIMIT,
                )
        # The page stays in the queue (no attempt recorded).
        return
    page.last_attempt_at = now
    # A retried page was counted as failed once already: an answer now
    # moves it to done, another failure leaves the count as it is.
    if retry:
        run.pages_failed = max(0, run.pages_failed - 1)
        ctx.count("retried")
    if result.status in (404, 410):
        await _mark_page_gone(ctx, page)
        run.pages_done += 1
        ctx.count(f"gone: HTTP {result.status}")
        return
    if not result.ok:
        page.error_count += 1
        page.last_error = (result.error or f"HTTP {result.status}")[:500]
        run.pages_failed += 1
        ctx.count(f"error: {(result.error or f'HTTP {result.status}').split(':')[0][:60]}")
        return
    text = result.text()
    try:
        products = ctx.profile.parse_page(page.url, text)  # type: ignore[misc]
    except Exception as exc:  # a parser bug must not stop the run
        logger.exception("Catalog parse failed for %s", page.url)
        page.error_count += 1
        page.last_error = f"{PARSE_ERROR}{type(exc).__name__}: {exc}"[:500]
        run.pages_failed += 1
        ctx.count(f"error: parse {type(exc).__name__}")
        return
    spec = ctx.profile.discovery
    listing = ctx.profile.is_listing(page.url)
    room = run.pages_listed < ctx.profile.max_urls
    if isinstance(spec, LinkDiscovery) and not listing and room:
        links = page_links(spec, page.url, text)
        if links:
            await _add_links(ctx, links)
    await _store_items(ctx, page, products, now=now, mark_stale=not listing)
    page.last_ok_at = now
    page.error_count = 0
    page.last_error = None
    run.pages_done += 1
    run.blocked_streak = 0


async def _add_links(ctx: RunContext, links: list[str]) -> None:
    """Product links found while crawling join the run (link discovery)."""
    rows = await ctx.session.execute(
        select(CatalogPage.url, CatalogPage.listed_run_id).where(
            CatalogPage.source_id == ctx.source.id, CatalogPage.url.in_(links)
        )
    )
    listed = {url for url, run_id in rows.all() if run_id == ctx.run.id}
    fresh = [u for u in links if u not in listed]
    room = ctx.profile.max_urls - ctx.run.pages_listed
    if fresh and room > 0:
        await _list_pages(ctx, fresh[:room])


async def _next_pages(ctx: RunContext) -> list[CatalogPage]:
    rows = await ctx.session.execute(
        select(CatalogPage)
        .where(
            CatalogPage.source_id == ctx.source.id,
            CatalogPage.listed_run_id == ctx.run.id,
            CatalogPage.gone.is_(False),
            or_(
                CatalogPage.last_attempt_at.is_(None),
                CatalogPage.last_attempt_at < ctx.run.started_at,
            ),
        )
        .order_by(CatalogPage.url)
        .limit(PAGE_BATCH)
    )
    return list(rows.scalars())


async def _retry_pages(ctx: RunContext) -> tuple[list[CatalogPage], bool]:
    """Pages this run failed on once, for their one retry.

    Returns the pages whose retry is due and whether others still wait for
    ``RETRY_AFTER``. Only a first failure qualifies (``error_count`` 1): a
    page that also failed in the last run, or failed its retry, is left for
    the next run. Parse errors are never retried.
    """
    run, now = ctx.run, ctx.clock()
    rows = await ctx.session.execute(
        select(CatalogPage)
        .where(
            CatalogPage.source_id == ctx.source.id,
            CatalogPage.listed_run_id == run.id,
            CatalogPage.gone.is_(False),
            CatalogPage.error_count == 1,
            CatalogPage.last_attempt_at >= run.started_at,
            or_(
                CatalogPage.last_ok_at.is_(None),
                CatalogPage.last_ok_at < run.started_at,
            ),
            # A failure always sets ``last_error``.
            CatalogPage.last_error.not_like(f"{PARSE_ERROR}%"),
        )
        .order_by(CatalogPage.last_attempt_at)
        .limit(PAGE_BATCH)
    )
    pages = list(rows.scalars())
    due = [p for p in pages if aware(p.last_attempt_at) <= now - RETRY_AFTER]
    return due, len(due) < len(pages)


async def _finish(ctx: RunContext) -> None:
    """Close a run: pages no longer listed are gone, feed is rewritten."""
    session, source, run = ctx.session, ctx.source, ctx.run
    now = ctx.clock()
    if not isinstance(ctx.profile.discovery, ShopifyDiscovery):
        unlisted = select(CatalogPage.id).where(
            CatalogPage.source_id == source.id,
            CatalogPage.gone.is_(False),
            or_(CatalogPage.listed_run_id.is_(None), CatalogPage.listed_run_id != run.id),
        )
        await session.execute(
            update(CatalogItem)
            .where(CatalogItem.page_id.in_(unlisted), CatalogItem.gone.is_(False))
            .values(gone=True)
            .execution_options(synchronize_session=False)
        )
        await session.execute(
            update(CatalogPage)
            .where(
                CatalogPage.source_id == source.id,
                CatalogPage.gone.is_(False),
                or_(CatalogPage.listed_run_id.is_(None), CatalogPage.listed_run_id != run.id),
            )
            .values(gone=True)
            .execution_options(synchronize_session=False)
        )
    if ctx.profile.listing_urls is not None:
        # Listing entries no listing page showed this run are gone (only
        # where their last listing page was read: a failed page keeps them).
        read_ok = select(CatalogPage.id).where(
            CatalogPage.source_id == source.id,
            CatalogPage.listed_run_id == run.id,
            CatalogPage.last_ok_at >= run.started_at,
        )
        await session.execute(
            update(CatalogItem)
            .where(
                CatalogItem.source_id == source.id,
                CatalogItem.gone.is_(False),
                CatalogItem.key.like(f"%{LISTING_SUFFIX}"),
                CatalogItem.last_seen_at < run.started_at,
                CatalogItem.page_id.in_(read_ok),
            )
            .values(gone=True)
            .execution_options(synchronize_session=False)
        )
    run.status = CatalogRunStatus.SUCCEEDED
    run.finished_at = now
    ctx.flush_stats()
    await session.commit()
    logger.info(
        "Catalog run %s (%s) done: %d pages, %d listed, %d skipped, %d failed, %d blocked",
        run.id, source.slug, run.pages_done, run.items_ok, run.items_skipped,
        run.pages_failed, run.pages_blocked,
    )


async def advance_run(
    session: AsyncSession,
    run_id: UUID,
    *,
    deadline: float,
    fetch_factory: FetchFactory,
    clock: Clock = utcnow,
    settings: Settings | None = None,
) -> CatalogRun | None:
    """Work on one run until ``deadline`` (``_monotonic()``) or its end."""
    run = await session.get(CatalogRun, run_id)
    if run is None or run.status not in RUNNING:
        return run
    source = await session.get(CatalogSource, run.source_id)
    profile = PROFILES.get(source.slug) if source else None
    if source is None or profile is None:
        run.status = CatalogRunStatus.FAILED
        run.error = "no store profile for this source"
        run.finished_at = clock()
        await session.commit()
        return run
    paused = aware(run.paused_until)
    if paused is not None and paused > clock():
        return run
    run.paused_until = None
    ctx = RunContext(
        session=session,
        source=source,
        run=run,
        profile=profile,
        fetch=fetch_factory(profile, source.delay_seconds),
        clock=clock,
    )
    try:
        if run.status == CatalogRunStatus.DISCOVERING:
            if deadline - _monotonic() < DISCOVERY_MIN_SECONDS:
                return run
            try:
                await _discover(ctx)
            except DiscoveryError as exc:
                await session.rollback()
                run = await session.get(CatalogRun, run_id)
                source = await session.get(CatalogSource, run.source_id)
                run.status = CatalogRunStatus.FAILED
                run.finished_at = clock()
                run.error = f"discovery: {exc}"[:2000]
                source.next_run_at = clock() + DISCOVERY_RETRY
                await session.commit()
                logger.warning("Catalog run %s (%s) failed: %s", run.id, source.slug, run.error)
                return run
            if run.status != CatalogRunStatus.CRAWLING:
                if settings is not None:
                    await write_feed(session, source, settings, clock=clock)
                return run
        while _monotonic() < deadline and run.status == CatalogRunStatus.CRAWLING:
            pages = await _next_pages(ctx)
            if not pages:
                pages, waiting = await _retry_pages(ctx)
                if not pages and waiting:
                    # Failed pages get their retry in a later tick.
                    return run
            if not pages:
                await _finish(ctx)
                if settings is not None:
                    await write_feed(session, source, settings, clock=clock)
                return run
            for page in pages:
                if _monotonic() >= deadline:
                    break
                await _crawl_page(ctx, page)
                ctx.flush_stats()
                await session.commit()
                if run.status != CatalogRunStatus.CRAWLING or run.paused_until is not None:
                    return run
        return run
    finally:
        if ctx.stats:
            ctx.flush_stats()
            await session.commit()


# ── feeds ──────────────────────────────────────────────────────────────

FEED_FIELDS = (
    "title",
    "name",
    "price",
    "original_price",
    "currency",
    "url",
    "image",
    "in_stock",
    "drm",
    "region",
    "product_type",
    "offer_type",
    "app_id",
    "gtin",
    "external_id",
)


async def _covered_by_pages(
    session: AsyncSession,
    source: CatalogSource,
    items: list[CatalogItem],
    *,
    since: datetime,
) -> set[str]:
    """Keys of listing entries whose product page speaks for the product.

    A listing entry stands in only for a page skipped for a reason in the
    profile's ``listing_fills`` (GamersGate's age check) or a page not read
    (yet); a page read otherwise, priced or skipped, wins.
    """
    listing = [i.key for i in items if i.key.endswith(LISTING_SUFFIX)]
    if not listing:
        return set()
    profile = PROFILES.get(source.slug)
    fills = profile.listing_fills if profile else ()
    page_keys = {key[: -len(LISTING_SUFFIX)]: key for key in listing}
    covered: set[str] = set()
    names = list(page_keys)
    for start in range(0, len(names), CHUNK):
        rows = await session.execute(
            select(CatalogItem.key, CatalogItem.skip).where(
                CatalogItem.source_id == source.id,
                CatalogItem.key.in_(names[start : start + CHUNK]),
                CatalogItem.gone.is_(False),
                CatalogItem.last_seen_at >= since,
            )
        )
        for key, skip in rows.all():
            if not (skip and skip.startswith(fills)):
                covered.add(page_keys[key])
    return covered


async def feed_items(session: AsyncSession, source: CatalogSource, *, now: datetime) -> list[dict[str, Any]]:
    """The source's sellable offers read within its TTL."""
    since = now - timedelta(hours=source.item_ttl_hours)
    rows = await session.execute(
        select(CatalogItem)
        .where(
            CatalogItem.source_id == source.id,
            CatalogItem.skip.is_(None),
            CatalogItem.gone.is_(False),
            CatalogItem.last_seen_at >= since,
            CatalogItem.price > 0,
            or_(CatalogItem.in_stock.is_(None), CatalogItem.in_stock.is_(True)),
        )
        .order_by(CatalogItem.key)
    )
    listed = list(rows.scalars())
    covered = await _covered_by_pages(session, source, listed, since=since)
    items: list[dict[str, Any]] = []
    for item in listed:
        if item.key in covered:
            continue
        row: dict[str, Any] = {"id": item.key}
        for name in FEED_FIELDS:
            value = getattr(item, name)
            if name in ("price", "original_price") and value is not None:
                value = f"{value:.2f}"
            elif name == "url" and str(value).endswith(LISTING_SUFFIX):
                # The shopper's link is the product page; the key keeps
                # the suffix apart from the page's own item.
                value = value[: -len(LISTING_SUFFIX)]
            if value is not None:
                row[name] = value
        items.append(row)
    return items


def _feed_dir(settings: Settings, slug: str) -> Path:
    return Path(settings.catalog_feed_dir) / slug


async def write_feed(
    session: AsyncSession,
    source: CatalogSource,
    settings: Settings,
    *,
    clock: Clock = utcnow,
) -> Path | None:
    """Write ``<dir>/<slug>/<slug>-<UTC stamp>.json`` atomically, keep N.

    Nothing is written while the source has no listed item.
    """
    now = clock()
    items = await feed_items(session, source, now=now)
    if not items:
        # An empty file would read as "every offer removed" downstream.
        logger.info("Catalog feed for %s not written: no listed item yet", source.slug)
        return None
    folder = _feed_dir(settings, source.slug)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    path = folder / f"{source.slug}-{stamp}.json"
    payload = {
        "source": source.slug,
        "store": source.name,
        "generated_at": now.isoformat(),
        "count": len(items),
        "items": items,
    }
    tmp = folder / f".{path.name}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)
    old = sorted(folder.glob(f"{source.slug}-*.json"))[: -settings.catalog_feed_keep]
    for stale in old:
        try:
            stale.unlink()
        except OSError:
            logger.warning("Could not delete old feed %s", stale)
    source.last_feed_at = now
    source.last_feed_path = str(path)
    source.last_feed_items = len(items)
    await session.commit()
    logger.info("Catalog feed %s written (%d items)", path, len(items))
    return path


def feed_due(source: CatalogSource, *, running: bool, now: datetime, settings: Settings) -> bool:
    last = aware(source.last_feed_at)
    if last is None:
        return running
    if running:
        return now - last >= timedelta(minutes=settings.catalog_feed_refresh_minutes)
    return now - last >= FEED_MAX_AGE


# ── the tick ───────────────────────────────────────────────────────────


async def run_tick(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    fetch_factory: FetchFactory = scrapling_fetch,
    clock: Clock = utcnow,
    budget_seconds: float | None = None,
) -> dict[str, Any]:
    """Start due runs, advance running ones, write due feeds."""
    budget = budget_seconds if budget_seconds is not None else settings.catalog_tick_seconds
    deadline = _monotonic() + budget
    now = clock()
    async with session_factory() as session:
        sources = await ensure_sources(session)
        run_ids: list[UUID] = []
        for source in sources.values():
            run = await running_run(session, source.id)
            if run is None and source.active:
                due = aware(source.next_run_at)
                if due is None or due <= now:
                    run = await start_run(session, source, now=now)
            if run is not None and source.active:
                run_ids.append(run.id)

    async def one(run_id: UUID) -> tuple[UUID, str]:
        async with session_factory() as session:
            try:
                run = await advance_run(
                    session,
                    run_id,
                    deadline=deadline,
                    fetch_factory=fetch_factory,
                    clock=clock,
                    settings=settings,
                )
                return run_id, run.status.value if run else "missing"
            except Exception as exc:  # keep the other stores going
                logger.exception("Catalog run %s crashed in this tick", run_id)
                return run_id, f"crashed: {type(exc).__name__}"

    results = dict(await asyncio.gather(*(one(r) for r in run_ids))) if run_ids else {}

    written: list[str] = []
    async with session_factory() as session:
        for source in (await session.execute(select(CatalogSource))).scalars():
            if not source.active and source.last_feed_at is None:
                continue
            running = await running_run(session, source.id) is not None
            if feed_due(source, running=running, now=clock(), settings=settings):
                if await write_feed(session, source, settings, clock=clock) is not None:
                    written.append(source.slug)
    return {"runs": {str(k): v for k, v in results.items()}, "feeds": written}


async def source_summary(session: AsyncSession) -> list[dict[str, Any]]:
    """Every source with its latest run and listed-item count."""
    sources = (await session.execute(select(CatalogSource).order_by(CatalogSource.slug))).scalars().all()
    listed = dict(
        (
            await session.execute(
                select(CatalogItem.source_id, func.count())
                .where(CatalogItem.skip.is_(None), CatalogItem.gone.is_(False))
                .group_by(CatalogItem.source_id)
            )
        ).all()
    )
    out = []
    for source in sources:
        last = (
            await session.execute(
                select(CatalogRun)
                .where(CatalogRun.source_id == source.id)
                .order_by(CatalogRun.started_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        out.append({"source": source, "last_run": last, "items_listed": int(listed.get(source.id, 0))})
    return out


__all__ = [
    "advance_run",
    "cancel_run",
    "ensure_sources",
    "feed_items",
    "looks_blocked",
    "run_tick",
    "running_run",
    "scrapling_fetch",
    "source_summary",
    "start_run",
    "write_feed",
]
