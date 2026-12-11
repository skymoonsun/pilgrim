"""Store catalog crawl service: runs, page queue, blocks and feed files."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.crawlers.catalog.discovery import (
    DiscoveryError,
    FetchResult,
    ShopifyDiscovery,
    SitemapDiscovery,
)
from app.crawlers.catalog.product import LISTING_SUFFIX, CatalogProduct
from app.crawlers.catalog.profiles import StoreProfile
from app.models.catalog import CatalogItem, CatalogPage, CatalogRun, CatalogSource
from app.models.enums import CatalogRunStatus
from app.services import catalog_service
from app.services.catalog_service import feed_due, looks_blocked, run_tick

BASE = "https://shop.test"
T0 = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)


def sitemap(*urls: str) -> bytes:
    body = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    return f'<?xml version="1.0"?><urlset>{body}</urlset>'.encode()


def product_page(name: str, price: str, *, region: str = "GLOBAL") -> bytes:
    return json.dumps({"name": name, "price": price, "region": region}).encode()


def parse_test_page(url: str, html: str) -> list[CatalogProduct]:
    data = json.loads(html)
    row = CatalogProduct(
        url=url,
        title=data["name"],
        name=data["name"],
        price=Decimal(data["price"]),
        currency="EUR",
        in_stock=True,
        drm="steam",
        region=data["region"],
        offer_type="key",
        product_type="game",
    )
    if data["region"] not in ("GLOBAL", "EU", "TR", "US"):
        row.rejected("region unknown or not sold here")
    return [row]


@dataclass
class FakeStore:
    """Answers the crawler's requests from a dict; records every URL."""

    pages: dict[str, tuple[int, bytes]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def factory(self, profile: StoreProfile, delay: float):  # FetchFactory
        async def fetch(url: str) -> FetchResult:
            self.calls.append(url)
            status, body = self.pages.get(url, (404, b"not found"))
            return FetchResult(url=url, status=status, body=body, blocked=looks_blocked(status, body))

        return fetch


@dataclass
class Clock:
    now: datetime = T0

    def __call__(self) -> datetime:
        return self.now


SITEMAP_PROFILE = StoreProfile(
    slug="teststore",
    name="Test Store",
    base_url=BASE,
    currency="EUR",
    discovery=SitemapDiscovery(urls=(f"{BASE}/sitemap.xml",), include=(r"/p/",)),
    parse_page=parse_test_page,
    delay_seconds=0,
)


@pytest.fixture
def settings(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        catalog_feed_dir=str(tmp_path / "feeds"),
        catalog_feed_keep=2,
        catalog_feed_refresh_minutes=60,
        catalog_tick_seconds=240,
    )


@pytest.fixture
def factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
def profiles(monkeypatch: pytest.MonkeyPatch) -> dict[str, StoreProfile]:
    table = {"teststore": SITEMAP_PROFILE}
    monkeypatch.setattr(catalog_service, "PROFILES", table)
    return table


async def activate(factory, slug: str = "teststore") -> None:
    async with factory() as session:
        await catalog_service.ensure_sources(session)
        source = (await session.execute(select(CatalogSource).where(CatalogSource.slug == slug))).scalar_one()
        source.active = True
        await session.commit()


async def items(factory) -> dict[str, CatalogItem]:
    async with factory() as session:
        rows = (await session.execute(select(CatalogItem))).scalars().all()
        return {row.key: row for row in rows}


async def last_run(factory) -> CatalogRun:
    async with factory() as session:
        return (
            await session.execute(select(CatalogRun).order_by(CatalogRun.started_at.desc()).limit(1))
        ).scalar_one()


def feed(settings, slug: str = "teststore") -> dict:
    files = sorted((Path(settings.catalog_feed_dir) / slug).glob(f"{slug}-*.json"))
    assert files, "no feed file"
    return json.loads(files[-1].read_text(encoding="utf-8"))


async def test_new_sources_are_inactive_and_never_crawled(factory, profiles, settings):
    store = FakeStore()
    result = await run_tick(factory, settings, fetch_factory=store.factory, clock=Clock())
    assert result == {"runs": {}, "feeds": []}
    assert store.calls == []
    async with factory() as session:
        source = (await session.execute(select(CatalogSource))).scalar_one()
        assert (source.slug, source.active) == ("teststore", False)


async def test_full_run_lists_offers_and_writes_feed(factory, profiles, settings):
    store = FakeStore(
        pages={
            f"{BASE}/sitemap.xml": (200, sitemap(f"{BASE}/p/1", f"{BASE}/p/2", f"{BASE}/blog/x", f"{BASE}/p/3")),
            f"{BASE}/p/1": (200, product_page("Game One", "9.99")),
            f"{BASE}/p/2": (200, product_page("Game Two", "19.50", region="LATAM")),
            f"{BASE}/p/3": (200, product_page("Game Three", "4.00", region="EU")),
        }
    )
    await activate(factory)
    clock = Clock()
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)

    run = await last_run(factory)
    assert run.status == CatalogRunStatus.SUCCEEDED
    assert (run.pages_listed, run.pages_done, run.items_ok, run.items_skipped) == (3, 3, 2, 1)
    assert f"{BASE}/blog/x" not in store.calls
    data = feed(settings)
    assert data["source"] == "teststore"
    assert [(i["id"], i["name"], i["price"], i["region"]) for i in data["items"]] == [
        (f"{BASE}/p/1", "Game One", "9.99", "GLOBAL"),
        (f"{BASE}/p/3", "Game Three", "4.00", "EU"),
    ]
    async with factory() as session:
        source = (await session.execute(select(CatalogSource))).scalar_one()
        assert source.last_feed_items == 2
        assert source.next_run_at.replace(tzinfo=UTC) == T0 + timedelta(hours=24)

    # Nothing is due an hour later: no request, no new run.
    store.calls.clear()
    clock.now = T0 + timedelta(hours=1)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    assert store.calls == []


async def test_next_run_tracks_price_changes_and_removed_pages(factory, profiles, settings):
    store = FakeStore(
        pages={
            f"{BASE}/sitemap.xml": (200, sitemap(f"{BASE}/p/1", f"{BASE}/p/2", f"{BASE}/p/3")),
            f"{BASE}/p/1": (200, product_page("Game One", "9.99")),
            f"{BASE}/p/2": (200, product_page("Game Two", "5.00")),
            f"{BASE}/p/3": (200, product_page("Game Three", "4.00")),
        }
    )
    await activate(factory)
    clock = Clock()
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)

    # Next day: p/1 is cheaper, p/2 left the sitemap, p/3 answers 404.
    store.pages[f"{BASE}/sitemap.xml"] = (200, sitemap(f"{BASE}/p/1", f"{BASE}/p/3"))
    store.pages[f"{BASE}/p/1"] = (200, product_page("Game One", "7.49"))
    del store.pages[f"{BASE}/p/3"]
    clock.now = T0 + timedelta(hours=25)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)

    rows = await items(factory)
    assert rows[f"{BASE}/p/1"].price == Decimal("7.49")
    assert rows[f"{BASE}/p/1"].price_changed_at.replace(tzinfo=UTC) == clock.now
    assert rows[f"{BASE}/p/2"].gone is True
    assert rows[f"{BASE}/p/3"].gone is True
    assert [i["id"] for i in feed(settings)["items"]] == [f"{BASE}/p/1"]


async def test_repeated_blocks_pause_then_fail_the_run(factory, profiles, settings):
    urls = [f"{BASE}/p/{n}" for n in range(30)]
    store = FakeStore(pages={f"{BASE}/sitemap.xml": (200, sitemap(*urls))})
    for url in urls:
        store.pages[url] = (429, b"slow down")
    await activate(factory)
    clock = Clock()

    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    run = await last_run(factory)
    assert run.status == CatalogRunStatus.CRAWLING
    assert run.pages_blocked == catalog_service.BLOCK_STREAK_LIMIT
    assert run.paused_until.replace(tzinfo=UTC) == T0 + catalog_service.BLOCK_PAUSE

    # Still paused ten minutes later: the store is left alone.
    store.calls.clear()
    clock.now = T0 + timedelta(minutes=10)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    assert store.calls == []

    for _ in range(catalog_service.BLOCK_PAUSE_LIMIT):
        clock.now += timedelta(hours=3)
        await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    run = await last_run(factory)
    assert run.status == CatalogRunStatus.FAILED
    assert "refusing" in run.error
    assert run.pages_blocked == catalog_service.BLOCK_STREAK_LIMIT * catalog_service.BLOCK_PAUSE_LIMIT


async def test_failed_page_is_retried_before_the_run_ends(factory, profiles, settings):
    store = FakeStore(
        pages={
            f"{BASE}/sitemap.xml": (200, sitemap(f"{BASE}/p/1", f"{BASE}/p/2")),
            f"{BASE}/p/1": (521, b"origin down"),
            f"{BASE}/p/2": (200, product_page("Game Two", "5.00")),
        }
    )
    await activate(factory)
    clock = Clock()
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)

    # The store's own error: the run waits instead of finishing without p/1.
    run = await last_run(factory)
    assert run.status == CatalogRunStatus.CRAWLING
    assert run.pages_failed == 1

    # Too early for the retry: the store is left alone.
    store.calls.clear()
    clock.now = T0 + catalog_service.RETRY_AFTER - timedelta(minutes=1)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    assert store.calls == []

    # The store is back: p/1 is read and the run ends with both offers.
    store.pages[f"{BASE}/p/1"] = (200, product_page("Game One", "9.99"))
    clock.now = T0 + catalog_service.RETRY_AFTER
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    run = await last_run(factory)
    assert run.status == CatalogRunStatus.SUCCEEDED
    assert (run.pages_listed, run.pages_done, run.pages_failed) == (2, 2, 0)
    assert [i["id"] for i in feed(settings)["items"]] == [f"{BASE}/p/1", f"{BASE}/p/2"]


async def test_a_page_is_retried_only_once_per_run(factory, profiles, settings):
    store = FakeStore(
        pages={
            f"{BASE}/sitemap.xml": (200, sitemap(f"{BASE}/p/1", f"{BASE}/p/2")),
            f"{BASE}/p/1": (500, b"oops"),
            f"{BASE}/p/2": (200, product_page("Game Two", "5.00")),
        }
    )
    await activate(factory)
    clock = Clock()
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    clock.now = T0 + catalog_service.RETRY_AFTER
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)

    run = await last_run(factory)
    assert run.status == CatalogRunStatus.SUCCEEDED
    assert (run.pages_done, run.pages_failed) == (1, 1)
    assert store.calls.count(f"{BASE}/p/1") == 2

    # Next day the page still fails: it is not retried again in that run
    # (a store that keeps failing a page is not hammered).
    store.calls.clear()
    clock.now = T0 + timedelta(hours=25)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    run = await last_run(factory)
    assert run.status == CatalogRunStatus.SUCCEEDED
    assert store.calls.count(f"{BASE}/p/1") == 1


async def test_a_parse_error_is_not_retried(factory, profiles, settings):
    store = FakeStore(
        pages={
            f"{BASE}/sitemap.xml": (200, sitemap(f"{BASE}/p/1", f"{BASE}/p/2")),
            f"{BASE}/p/1": (200, b"not json"),
            f"{BASE}/p/2": (200, product_page("Game Two", "5.00")),
        }
    )
    await activate(factory)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=Clock())
    run = await last_run(factory)
    assert run.status == CatalogRunStatus.SUCCEEDED
    assert (run.pages_done, run.pages_failed) == (1, 1)


LIST = f"{BASE}/api/list?page="


def parse_with_listing(url: str, html: str) -> list[CatalogProduct]:
    """Listing pages hold JSON entries; a ``gate`` page shows no product."""
    if url.startswith(LIST):
        return [
            CatalogProduct(
                url=entry["url"] + LISTING_SUFFIX, title=entry["name"], name=entry["name"],
                price=Decimal(entry["price"]), currency="EUR", in_stock=True, drm="steam",
                region="EU", offer_type="key", product_type="game",
            )
            for entry in json.loads(html)
        ]
    if json.loads(html).get("gate"):
        return [CatalogProduct(url=url).rejected("age gate")]
    return parse_test_page(url, html)


async def count_listing(fetch) -> list[str]:
    result = await fetch(f"{BASE}/api/list?count")
    if not result.ok:
        raise DiscoveryError("listing count failed")
    return [f"{LIST}{n}" for n in range(1, int(result.text()) + 1)]


LISTING_PROFILE = StoreProfile(
    slug="teststore",
    name="Test Store",
    base_url=BASE,
    currency="EUR",
    discovery=SitemapDiscovery(urls=(f"{BASE}/sitemap.xml",), include=(r"/p/",)),
    parse_page=parse_with_listing,
    delay_seconds=0,
    listing_urls=count_listing,
    listing_pattern=r"/api/list\?page=",
    listing_fills=("age gate",),
)


def listing(*entries: tuple[str, str]) -> bytes:
    return json.dumps([{"url": f"{BASE}/p/{n}", "name": f"Game {n}", "price": p} for n, p in entries]).encode()


def gated() -> bytes:
    return json.dumps({"gate": True}).encode()


async def test_listing_entry_stands_in_only_for_a_gated_or_unread_page(factory, profiles, settings):
    profiles["teststore"] = LISTING_PROFILE
    store = FakeStore(
        pages={
            f"{BASE}/sitemap.xml": (200, sitemap(f"{BASE}/p/1", f"{BASE}/p/2", f"{BASE}/p/3")),
            f"{BASE}/p/1": (200, gated()),
            f"{BASE}/p/2": (200, product_page("Game Two", "5.00")),
            f"{BASE}/p/3": (200, product_page("Game Three", "4.00", region="LATAM")),
            f"{BASE}/api/list?count": (200, b"2"),
            f"{LIST}1": (200, listing(("1", "7.00"), ("2", "4.50"))),
            f"{LIST}2": (200, listing(("3", "3.00"), ("4", "6.00"))),
        }
    )
    await activate(factory)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=Clock())

    run = await last_run(factory)
    assert run.status == CatalogRunStatus.SUCCEEDED
    # p/1: gated page, its listing entry; p/2: the page wins; p/3: the page
    # was read and refused (region), so the listing may not bring it back;
    # p/4: only in the listing.
    assert [(i["id"], i["url"], i["price"]) for i in feed(settings)["items"]] == [
        (f"{BASE}/p/1{LISTING_SUFFIX}", f"{BASE}/p/1", "7.00"),
        (f"{BASE}/p/2", f"{BASE}/p/2", "5.00"),
        (f"{BASE}/p/4{LISTING_SUFFIX}", f"{BASE}/p/4", "6.00"),
    ]
    assert run.items_ok == 1  # listing entries are counted apart


async def test_listing_entries_survive_moving_pages_and_drop_when_unlisted(factory, profiles, settings):
    profiles["teststore"] = LISTING_PROFILE
    store = FakeStore(
        pages={
            f"{BASE}/sitemap.xml": (200, sitemap(f"{BASE}/p/1")),
            f"{BASE}/p/1": (200, gated()),
            f"{BASE}/api/list?count": (200, b"2"),
            f"{LIST}1": (200, listing(("1", "7.00"), ("5", "2.00"))),
            f"{LIST}2": (200, listing(("6", "8.00"))),
        }
    )
    await activate(factory)
    clock = Clock()
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)

    # Next day a new entry pushes p/1 to the second page; p/5 left the store.
    store.pages[f"{LIST}1"] = (200, listing(("0", "1.00"), ("6", "8.00")))
    store.pages[f"{LIST}2"] = (200, listing(("1", "6.50")))
    clock.now = T0 + timedelta(hours=25)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    assert [(i["id"], i["price"]) for i in feed(settings)["items"]] == [
        (f"{BASE}/p/0{LISTING_SUFFIX}", "1.00"),
        (f"{BASE}/p/1{LISTING_SUFFIX}", "6.50"),
        (f"{BASE}/p/6{LISTING_SUFFIX}", "8.00"),
    ]

    # The day after, the listing cannot be counted: the known listing pages
    # are read again and nothing is lost.
    store.pages[f"{BASE}/api/list?count"] = (500, b"oops")
    clock.now = T0 + timedelta(hours=49)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    run = await last_run(factory)
    assert run.status == CatalogRunStatus.SUCCEEDED
    assert run.started_at.replace(tzinfo=UTC) == clock.now
    live = sorted(k for k, row in (await items(factory)).items() if k.endswith(LISTING_SUFFIX) and not row.gone)
    assert live == [f"{BASE}/p/{n}{LISTING_SUFFIX}" for n in ("0", "1", "6")]


async def test_challenge_page_counts_as_blocked():
    assert looks_blocked(200, b"<html><title>Just a moment...</title></html>")
    assert looks_blocked(403, b"")
    assert not looks_blocked(200, b"<html>" + b"x" * 70_000 + b"Just a moment...</html>")
    assert not looks_blocked(404, b"")


async def test_failed_discovery_retries_later_and_keeps_old_feed(factory, profiles, settings):
    store = FakeStore(
        pages={
            f"{BASE}/sitemap.xml": (200, sitemap(f"{BASE}/p/1")),
            f"{BASE}/p/1": (200, product_page("Game One", "9.99")),
        }
    )
    await activate(factory)
    clock = Clock()
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    first_feed = feed(settings)

    store.pages[f"{BASE}/sitemap.xml"] = (500, b"oops")
    clock.now = T0 + timedelta(hours=25)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    run = await last_run(factory)
    assert run.status == CatalogRunStatus.FAILED
    assert run.error.startswith("discovery:")
    async with factory() as session:
        source = (await session.execute(select(CatalogSource))).scalar_one()
        assert source.next_run_at.replace(tzinfo=UTC) == clock.now + catalog_service.DISCOVERY_RETRY
    # The offers from the last good run stay listed (inside their TTL).
    assert (await items(factory))[f"{BASE}/p/1"].gone is False
    assert feed(settings)["items"] == first_feed["items"]


async def test_feed_due_rules(settings):
    source = CatalogSource(slug="s", name="S", last_feed_at=None)
    assert feed_due(source, running=True, now=T0, settings=settings)
    assert not feed_due(source, running=False, now=T0, settings=settings)
    source.last_feed_at = T0
    assert not feed_due(source, running=True, now=T0 + timedelta(minutes=30), settings=settings)
    assert feed_due(source, running=True, now=T0 + timedelta(minutes=61), settings=settings)
    assert feed_due(source, running=False, now=T0 + timedelta(hours=13), settings=settings)


async def test_feed_keeps_newest_files_and_skips_empty(factory, profiles, settings):
    store = FakeStore(pages={f"{BASE}/sitemap.xml": (200, sitemap(f"{BASE}/p/1"))})
    store.pages[f"{BASE}/p/1"] = (200, product_page("Game One", "9.99", region="LATAM"))
    await activate(factory)
    clock = Clock()
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    assert not (Path(settings.catalog_feed_dir) / "teststore").exists()

    store.pages[f"{BASE}/p/1"] = (200, product_page("Game One", "9.99"))
    for day in range(1, 5):
        clock.now = T0 + timedelta(days=day, hours=1)
        await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    files = sorted((Path(settings.catalog_feed_dir) / "teststore").glob("teststore-*.json"))
    assert len(files) == settings.catalog_feed_keep
    assert files[-1].name == f"teststore-{clock.now:%Y%m%dT%H%M%SZ}.json"


def shopify_product(pid: int, title: str, price: str) -> dict:
    return {
        "id": pid,
        "title": title,
        "handle": f"h{pid}",
        "product_type": "Games",
        "tags": [],
        "variants": [{"price": price, "compare_at_price": None, "available": True}],
        "images": [],
    }


async def test_shopify_catalogue_in_one_step(factory, monkeypatch, settings):
    from app.crawlers.catalog.profiles import PROFILES

    royal = PROFILES["royalcdkeys"]
    shop = StoreProfile(
        slug="royalcdkeys",
        name=royal.name,
        base_url=BASE,
        currency="USD",
        discovery=ShopifyDiscovery(base_url=BASE),
        parse_shopify=royal.parse_shopify,
        delay_seconds=0,
    )
    monkeypatch.setattr(catalog_service, "PROFILES", {"royalcdkeys": shop})
    store = FakeStore(
        pages={
            f"{BASE}/products.json?limit=250&page=1": (
                200,
                json.dumps(
                    {"products": [
                        shopify_product(1, "Pikuniku EU PC Steam CD Key", "3.61"),
                        shopify_product(2, "Among Us PC Steam CD Key", "2.00"),
                    ]}
                ).encode(),
            ),
            f"{BASE}/products.json?limit=250&page=2": (200, b'{"products": []}'),
        }
    )
    await activate(factory, "royalcdkeys")
    clock = Clock()
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    run = await last_run(factory)
    assert (run.status, run.items_ok, run.items_skipped) == (CatalogRunStatus.SUCCEEDED, 1, 1)
    data = feed(settings, "royalcdkeys")
    assert [(i["name"], i["price"], i["currency"], i["region"]) for i in data["items"]] == [
        ("Pikuniku", "3.61", "USD", "EU")
    ]

    # Pikuniku leaves the shop: the next run marks it gone.
    store.pages[f"{BASE}/products.json?limit=250&page=1"] = (
        200,
        json.dumps({"products": [shopify_product(2, "Among Us PC Steam CD Key", "2.00")]}).encode(),
    )
    clock.now = T0 + timedelta(hours=25)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    rows = await items(factory)
    assert rows[f"{BASE}/products/h1"].gone is True
    assert rows[f"{BASE}/products/h2"].gone is False

    # An empty catalogue is a failed discovery, never "everything removed".
    store.pages[f"{BASE}/products.json?limit=250&page=1"] = (200, b'{"products": []}')
    clock.now = T0 + timedelta(hours=50)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    assert (await last_run(factory)).status == CatalogRunStatus.FAILED
    assert (await items(factory))[f"{BASE}/products/h2"].gone is False


async def test_page_queue_survives_a_short_tick(factory, profiles, settings, monkeypatch):
    urls = [f"{BASE}/p/{n}" for n in range(5)]
    store = FakeStore(pages={f"{BASE}/sitemap.xml": (200, sitemap(*urls))})
    for n, url in enumerate(urls):
        store.pages[url] = (200, product_page(f"Game {n}", "1.00"))
    await activate(factory)
    clock = Clock()

    # Every request "takes" 100 s of the 240 s tick budget.
    monkeypatch.setattr(catalog_service, "_monotonic", lambda: 100.0 * len(store.calls))
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    run = await last_run(factory)
    assert run.status == CatalogRunStatus.CRAWLING
    assert 0 < run.pages_done < 5

    monkeypatch.setattr(catalog_service, "_monotonic", lambda: 0.0)
    clock.now = T0 + timedelta(minutes=1)
    await run_tick(factory, settings, fetch_factory=store.factory, clock=clock)
    run = await last_run(factory)
    assert (run.status, run.pages_done, run.items_ok) == (CatalogRunStatus.SUCCEEDED, 5, 5)
    async with factory() as session:
        attempts = (await session.execute(select(CatalogPage.url))).scalars().all()
    assert sorted(attempts) == sorted(urls)
    assert sorted(u for u in store.calls if "/p/" in u) == sorted(urls)
