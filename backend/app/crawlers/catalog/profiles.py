"""Per-store knowledge for catalog crawls.

A :class:`StoreProfile` says how a store's catalogue is found
(:mod:`.discovery`) and how one page (or one Shopify product) becomes
:class:`~.product.CatalogProduct` rows: which offers are keys, which
platform (``drm``) and which site region they are for.

Rules of thumb used throughout:

- Only keys and gifts are listed; accounts, top-ups, gift cards and
  subscriptions are marked ``skip`` (kept for the run stats, never fed).
- A region is set only from what the store says.  Turkish stores sell for
  Turkish accounts (``TR`` only when the page says so).  An EUR store read
  from Germany that names no region gets ``EU`` — the narrowest region the
  key surely works in for its buyers there; a key for another market is
  dropped.
"""

from __future__ import annotations

import html as html_lib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.crawlers.catalog.discovery import (
    Discovery,
    DiscoveryError,
    Fetch,
    LinkDiscovery,
    ShopifyDiscovery,
    SitemapDiscovery,
)
from app.crawlers.catalog.gate import FormGate
from app.crawlers.catalog.product import (
    LISTING_SUFFIX,
    CatalogProduct,
    strip_patterns,
    tidy,
)
from app.crawlers.catalog.regions import (
    codes_to_region,
    country_names_to_codes,
    region_word,
)
from app.crawlers.catalog.structured import (
    canonical_url,
    first_image,
    json_ld_nodes,
    ld_breadcrumbs,
    ld_offers,
    ld_products,
    meta_content,
    microdata,
    nuxt_data,
    page_text,
    parse_availability,
    parse_price,
    text_field,
)

PageParser = Callable[[str, str], list[CatalogProduct]]
ShopifyParser = Callable[[dict[str, Any], str], list[CatalogProduct]]
#: Every listing page URL of a store (may fetch the first pages to count).
ListingUrls = Callable[[Fetch], Awaitable[list[str]]]

#: Scrapling static-fetch options shared by every store.
DEFAULT_FETCH_OPTIONS: dict[str, Any] = {
    "impersonate": "chrome",
    "stealthy_headers": True,
    "timeout": 40,
    "follow_redirects": True,
}


@dataclass(frozen=True)
class StoreProfile:
    slug: str
    name: str
    base_url: str
    currency: str
    discovery: Discovery
    parse_page: PageParser | None = None
    parse_shopify: ShopifyParser | None = None
    #: Seconds between two requests to the store.
    delay_seconds: float = 1.0
    #: A new full crawl starts this long after the previous one started.
    interval_hours: int = 24
    #: Hard cap of product pages per run (guards a runaway sitemap).
    max_urls: int = 30000
    fetch_options: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_FETCH_OPTIONS))
    #: The store's own listing pages (read at discovery, crawled like
    #: product pages). ``parse_page`` reads them too; their products carry
    #: :data:`LISTING_SUFFIX` and stand in for a product page skipped for a
    #: reason in ``listing_fills`` (or never read).
    listing_urls: ListingUrls | None = None
    listing_pattern: str | None = None
    listing_fills: tuple[str, ...] = ()
    #: A content form the fetch answers once (GamersGate's age check).
    gate: FormGate | None = None

    def is_listing(self, url: str) -> bool:
        pattern = self.listing_pattern
        return pattern is not None and re.search(pattern, url) is not None


# ── shared helpers ─────────────────────────────────────────────────────

_DRM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("steam", re.compile(r"\bsteam\b", re.I)),
    ("ea", re.compile(r"\b(?:ea app|ea play app|origin)\b", re.I)),
    ("ubisoft", re.compile(r"\b(?:ubisoft connect|uplay|ubisoft)\b", re.I)),
    ("epic", re.compile(r"\bepic(?: games)?(?: store)?\b", re.I)),
    ("gog", re.compile(r"\bgog(?:\.com)?\b", re.I)),
    ("rockstar", re.compile(r"\brockstar\b", re.I)),
    ("battlenet", re.compile(r"\bbattle\.?net\b", re.I)),
    ("xbox", re.compile(r"\bxbox\b", re.I)),
    ("microsoft", re.compile(r"\b(?:microsoft store|windows store|windows 1[01])\b", re.I)),
    ("psn", re.compile(r"\b(?:playstation|psn|ps5|ps4)\b", re.I)),
    ("nintendo", re.compile(r"\b(?:nintendo|switch|eshop)\b", re.I)),
]


def drm_from_text(text: str | None) -> str | None:
    """First platform named in ``text`` (store order: PC launchers first)."""
    if not text:
        return None
    for key, pattern in _DRM_PATTERNS:
        if pattern.search(text):
            return key
    return None


def console_drm(text: str | None) -> str | None:
    """A console storefront named in ``text`` (Xbox, PlayStation, Nintendo)."""
    drm = drm_from_text(text)
    return drm if drm in {"xbox", "psn", "nintendo"} else None


#: Titles that are not a game key: top-ups, cards, subscriptions, accounts.
NON_GAME = re.compile(
    r"\b(?:gift ?cards?|hediye kart\w*|wallet|c[üu]zdan|top[- ]?up|y[üu]kleme|"
    r"e-?pin|points?|puan\w*|coins?|elmas|diamonds?|uc|vp|robux|v-?bucks|"
    r"subscription|abonelik|membership|[üu]yelik|game ?pass|ps ?plus|"
    r"playstation plus|nintendo switch online|ea play|ubisoft\+|"
    r"accounts?|hesab?\w*|prepaid|guthaben)\b",
    re.I,
)


@dataclass
class Page:
    """One fetched product page with its structured data parsed once."""

    url: str
    html: str
    nodes: list[dict[str, Any]]
    product: dict[str, Any] | None
    crumbs: list[str]
    _text: str | None = None

    @property
    def text(self) -> str:
        if self._text is None:
            self._text = page_text(self.html)
        return self._text


_HOME_CRUMBS = {"anasayfa", "ana sayfa", "home", "homepage", "start"}


def read_page(url: str, html: str) -> Page:
    """Parse a page once; breadcrumbs come without the leading home link."""
    nodes = json_ld_nodes(html)
    products = ld_products(nodes)
    crumbs = ld_breadcrumbs(nodes)
    while crumbs and crumbs[0].strip().lower() in _HOME_CRUMBS:
        crumbs = crumbs[1:]
    return Page(
        url=url,
        html=html,
        nodes=nodes,
        product=products[0] if products else None,
        crumbs=crumbs,
    )


#: No game key costs this much in a hard currency: a store parks an
#: unreleased game at it (DLGamer: "Blind Descent", pre-order, 999.00 EUR).
#: TRY prices of 999 are real, so lira stores have no ceiling here.
PLACEHOLDER_PRICE = {
    "EUR": Decimal("999"),
    "USD": Decimal("999"),
    "GBP": Decimal("999"),
}


def base_product(page: Page, *, currency: str) -> CatalogProduct:
    """Title, id, price, currency, stock and image from JSON-LD/microdata."""
    out = CatalogProduct(url=page.url)
    product = page.product
    if product is not None:
        out.title = tidy(text_field(product, "name"))
        out.external_id = text_field(product, "sku") or text_field(product, "productID")
        out.gtin = text_field(product, "gtin13") or text_field(product, "gtin")
        out.image = first_image(product)
        offers = [o for o in ld_offers(product) if o.price is not None]
        if offers:
            in_stock = [o for o in offers if o.in_stock is not False]
            offer = min(in_stock or offers, key=lambda o: o.price or Decimal(0))
            out.price = offer.price
            out.original_price = offer.original_price
            out.currency = offer.currency
            out.in_stock = offer.in_stock
    if out.price is None:
        price = microdata(page.html, "price") or microdata(page.html, "lowPrice")
        out.price = parse_price(price)
        out.currency = out.currency or microdata(page.html, "priceCurrency")
        if out.in_stock is None:
            out.in_stock = parse_availability(microdata(page.html, "availability"))
        out.title = out.title or tidy(microdata(page.html, "name"))
        out.external_id = out.external_id or microdata(page.html, "sku")
    out.title = out.title or tidy(meta_content(page.html, "og:title"))
    out.image = out.image or meta_content(page.html, "og:image")
    out.currency = (out.currency or currency).upper()
    if out.title is None:
        return out.rejected("no product data")
    if out.price is None:
        return out.rejected("no price")
    if out.price <= 0:
        return out.rejected("zero price")
    if out.currency != currency:
        return out.rejected(f"currency {out.currency}")
    ceiling = PLACEHOLDER_PRICE.get(out.currency)
    if ceiling is not None and out.price >= ceiling:
        return out.rejected(f"placeholder price ({out.price} {out.currency})")
    if out.original_price is not None and out.original_price <= out.price:
        out.original_price = None
    return out


def _label(text: str, label: str) -> str | None:
    """Value after ``| label |`` in :func:`page_text` output."""
    match = re.search(r"\|\s*" + re.escape(label) + r"\s*:?\s*\|\s*([^|]+?)\s*\|", text)
    return match.group(1).strip() if match else None


_DLC_WORDS = re.compile(r"\b(?:DLC|Season Pass)\b", re.I)


def _finish(out: CatalogProduct, *, drm: str | None, region: str | None) -> CatalogProduct:
    out.drm = out.drm or drm
    out.region = out.region or region
    out.offer_type = out.offer_type or "key"
    named = f"{out.title or ''} {out.name or ''}"
    if out.product_type is None and _DLC_WORDS.search(named):
        # An add-on named as one ("… - Twilight Rivals DLC") is never the game.
        out.product_type = "dlc"
    out.product_type = out.product_type or "game"
    if out.skip:
        return out
    if out.drm is None:
        return out.rejected("platform unknown")
    if out.region is None:
        return out.rejected("region unknown or not sold here")
    if NON_GAME.search(out.title or ""):
        return out.rejected("not a game key")
    out.name = out.name or out.title
    return out


# ── Turkish stores (TRY) ───────────────────────────────────────────────


def parse_klasgame(url: str, html: str) -> list[CatalogProduct]:
    page = read_page(url, html)
    out = base_product(page, currency="TRY")
    category = (text_field(page.product, "category") if page.product else None) or (
        page.crumbs[1] if len(page.crumbs) > 1 else ""
    )
    drm = None
    if re.search(r"steam cd key", category, re.I):
        drm = "steam"
    else:
        out.rejected(f"category {category or '?'}")
    out.name = strip_patterns(out.title, [re.compile(r"\s+(?:Steam\s+)?CD\s*Key$", re.I)])
    # Klasgame's Steam keys are sold for Turkish accounts ("Steam Türkiye
    # hesaplarında aktive edilebilir" on every key page).
    region = "TR" if re.search(r"T[üu]rkiye hesaplar", page.text) else None
    return [_finish(out, drm=drm, region=region)]


#: The activation markets closing an EpinSultan title: "(Global)", or a list
#: such as "(Orta Doğu-Türkiye)" or "(RU+CIS+Çin+Latin Amerika+Türkiye)".
_EPIN_REGION = re.compile(r"\s*\(([^()]*)\)\s*$")
_EPIN_TURKEY = re.compile(r"^(?:T[üu]rkiye|TR)$", re.I)


def _epin_region(markets: str) -> str | None:
    """Site region of an EpinSultan market list; a list that names Türkiye
    is a key that works here ("TR"), any other list is another market's."""
    parts = [p.strip() for p in re.split(r"[-+,/]", markets) if p.strip()]
    if any(_EPIN_TURKEY.match(p) for p in parts):
        return "TR"
    return region_word(parts[0]) if len(parts) == 1 else None


def parse_epinsultan(url: str, html: str) -> list[CatalogProduct]:
    page = read_page(url, html)
    out = base_product(page, currency="TRY")
    # Game keys sit under "<Platform> Oyunları" (e.g. Steam › Steam Oyunları).
    games = [c for c in page.crumbs[:-1] if re.search(r"\boyunlar", c, re.I)]
    drm = drm_from_text(games[0]) if games else None
    if drm is None:
        out.rejected(f"category {' › '.join(page.crumbs[:2]) or '?'}")
    title = out.title or ""
    match = _EPIN_REGION.search(title)
    region = _epin_region(match.group(1)) if match else None
    name = _EPIN_REGION.sub("", title) if region else title
    if region == "TR":  # "Gotham Knights Türkiye (MEA-Türkiye)"
        name = re.sub(r"\s+(?:T[üu]rkiye|TR)$", "", name, flags=re.I)
    name = re.sub(r"\bS[üu]r[üu]m[üu]?\b", "Edition", name)
    brand = text_field(page.product, "brand") if page.product else None
    # The brand is the English game name for game keys ("Cities: Skylines
    # Deluxe Edition" for "… Deluxe Sürüm (Global)"), but it stops at " - ":
    # "Cities: Skylines" for "Cities: Skylines - African Vibes DLC", whose
    # own part must stay or the add-on is priced as the game.
    if brand and brand.split()[0].lower() == (name.split() or [""])[0].lower():
        rest = name.split(" - ", 1)[1] if " - " in name and " - " not in brand else None
        name = f"{brand} - {rest}" if rest else brand
    out.name = tidy(name)
    return [_finish(out, drm=drm, region=region)]


_FOX_PRODUCT = re.compile(r'data-ng-init="(product\d+) = ([^"]*)"')
_KEY_WORDS = re.compile(r"\b(?:cd[- ]?key|key|kod|code)\b", re.I)
#: One trailing word of a Foxngame title that is not the game's name
#: ("Battlefield 3 PC EA App PC CD Key", "Back4Blood TR MEA PC Steam CD Key",
#: "… XBOX One / Xbox Series X|S CD Key"); stripped one at a time.
_FOX_TAIL = re.compile(
    # Not after "for": "Minecraft: Java & Bedrock Edition for PC" is the name.
    r"(?<!\bfor)\s+(?:PC|Steam|EA App|Origin|Epic Games|Ubisoft Connect|Uplay|Rockstar|"
    r"Battle\.net|GOG|Microsoft Store|Windows(?:\s+1[01])?|"
    r"XBOX One(?:\s*/\s*(?:Xbox )?(?:Series(?: X\|S| X/S)?|S))?|Xbox Series(?: X\|S| X/S)?|Xbox|"
    r"PSN|Nintendo|(?:Rockstar )?Digital Download|TR MEA|MEA|TR|Global|[CС]D|Key|Kod|Code)$",
    re.I,
)


def _fox_name(title: str) -> str | None:
    name = title
    while True:
        shorter = _FOX_TAIL.sub("", name).rstrip(" -–|,/")
        if shorter == name or not shorter:
            return tidy(name)
        name = shorter


def parse_foxngame(url: str, html: str) -> list[CatalogProduct]:
    """A Foxngame game page lists its offers as embedded JSON objects."""
    decoder = json.JSONDecoder()
    seen: dict[str, dict[str, Any]] = {}
    for match in _FOX_PRODUCT.finditer(html):
        if match.group(1) in seen:
            continue
        try:
            data, _ = decoder.raw_decode(html_lib.unescape(match.group(2)))
        except ValueError:
            continue
        if isinstance(data, dict):
            seen[match.group(1)] = data
    image = meta_content(html, "og:image")
    if not seen:
        return [CatalogProduct(url=url).rejected("no offer on the page")]
    rows: list[CatalogProduct] = []
    for data in seen.values():
        title = tidy(data.get("Name")) or ""
        out = CatalogProduct(
            url=f"{url}#p{data.get('Id')}",
            title=title,
            external_id=str(data.get("Id")) if data.get("Id") is not None else None,
            price=parse_price(data.get("PriceValue")),
            original_price=parse_price(data.get("OldPriceValue")) or None,
            currency="TRY",
            in_stock=bool(data.get("InStock")) if data.get("InStock") is not None else None,
            image=image,
        )
        if out.price is None or out.price <= 0:
            out.rejected("no price")
        if not _KEY_WORDS.search(title) or re.search(r"\b(?:account|hesap)\b", title, re.I):
            out.rejected("not a key (account or service)")
        about = " ".join(
            str(data.get(k) or "") for k in ("ShortDescription", "Description", "Name")
        )
        region = None
        if re.search(r"\bglobal\b|t[üu]m b[öo]lgeler", about, re.I):
            region = "GLOBAL"
        elif re.search(r"t[üu]rkiye", about, re.I):
            region = "TR"
        out.name = _fox_name(title)
        if out.original_price is not None and out.price is not None and out.original_price <= out.price:
            out.original_price = None
        rows.append(_finish(out, drm=drm_from_text(title), region=region))
    return rows


#: Tiriniti sells mostly shared Steam accounts; their pages say so in the
#: description or the delivery notes ("Steam hesabı olarak teslim edilir",
#: "Hesap içerisinde ek olarak birden fazla oyun bulunabilir"). Key pages
#: carry none of these.
_TIRINITI_ACCOUNT = re.compile(
    r"giri[şs] bilgileri|hesab[ıi] sat[ıi]n alma|hesab[ıi] olarak teslim|"
    r"hesap teslim edilir|hesap i[çc]erisinde|[çc]evrimd[ıi][şs][ıi] mod|"
    # The category of shared Xbox accounts (install: "log in to the profile").
    r"xbox oyun hesaplar[ıi]",
    re.I,
)
#: "Türkiye'de etkinleştirilebilir", "Türkiye hesaplarıyla uyumlu" (gifts),
#: "… dışında her bölgede etkinleşir; Türkiye hesabında çalışır".
_TIRINITI_TR = re.compile(
    r"T[üu]rkiye'de etkinle[şs]tirilebilir|"
    r"T[üu]rkiye hesa[bp]\w*\s+(?:uyumlu|[çc]al[ıi][şs][ıi]r)",
    re.I,
)


#: "V-Rally 4 Steam Key", "The Sims 4 Cottage Living EA App Key (Global)".
_TIRINITI_KEY_SUFFIX = re.compile(
    r"\s+(?:Steam|Epic Games|EA App|Ubisoft Connect|GOG)?\s*(?:CD\s*)?(?:Key|Gift)"
    r"(?:\s*\((?:Global|T[üu]rkiye|TR|EU)\))?$",
    re.I,
)


def _tiriniti_product_text(page: Page) -> str:
    """Text of the product itself: from the summary to the related products.

    The related-products strip below carries other products' blurbs (an
    Xbox Game Pass account: "giriş bilgileri hesabınızda görünür"), which
    must not make a key page an account or set its region.
    """
    html = page.html
    start = html.find('class="summary entry-summary"')
    end = html.find('<section class="related products"')
    if end < 0:
        end = len(html)
    if start < 0 or start > end:
        start = 0
    return page_text(html[start:end])


def parse_tiriniti(url: str, html: str) -> list[CatalogProduct]:
    page = read_page(url, html)
    out = base_product(page, currency="TRY")
    title = out.title or ""
    description = str((page.product or {}).get("description") or "")
    text = _tiriniti_product_text(page)
    if _TIRINITI_ACCOUNT.search(description) or _TIRINITI_ACCOUNT.search(text):
        out.rejected("not a key (account or service)")
    drm = drm_from_text(title)
    region = None
    if _TIRINITI_TR.search(text):
        region = "TR"
    elif re.search(r"\b(?:global|t[üu]m d[üu]nya)\b", text, re.I):
        region = "GLOBAL"
    out.name = strip_patterns(title, [_TIRINITI_KEY_SUFFIX])
    return [_finish(out, drm=drm, region=region)]


# ── foreign stores (EUR / USD) ─────────────────────────────────────────


#: The birth-date form as the page itself; product pages carry the same form
#: only as a hidden popup (``data-popup="1"``).
_GAMERSGATE_AGE_PAGE = re.compile(r'id="check-age-form"\s+data-popup=""')
#: The owner agreed (2026-12-11) that the crawler answers the form as an
#: adult visitor would; the page then shows the product, its price and its
#: activation countries. The store keeps the answer in the session cookie.
GAMERSGATE_AGE_GATE = FormGate(
    marker=re.compile(_GAMERSGATE_AGE_PAGE.pattern.encode()),
    action="https://www.gamersgate.com/checkage/",
    fields=(
        ("age_year", "1990"),
        ("age_month", "1"),
        ("age_day", "1"),
        ("type", "check"),
    ),
    csrf_meta="csrf-token",
)


GAMERSGATE_AGE_SKIP = "age check page (no price shown)"
#: The product's price box on sale: full price, then the sale price.
_GAMERSGATE_PRICE_BOX = re.compile(
    r'catalog-item--full-price">([^<]+)</div>\s*<span>([^<]+)</span>'
)
#: GamersGate's catalogue as its own listing serves it (``/games/`` reads
#: the same JSON), one launcher filter at a time: ``activations`` id → DRM.
#: From a German address a mature game's page is only the birth-date form,
#: but the listing still shows its price.
GAMERSGATE_LISTING = "https://www.gamersgate.com/api/games/"
GAMERSGATE_ACTIVATIONS: dict[str, str] = {
    "1": "steam",
    "17": "gog",
    "44": "epic",
    "19": "rockstar",
    "48": "ubisoft",
}
GAMERSGATE_PER_PAGE = 90


def _gamersgate_listing_url(activation: str, page: int) -> str:
    return (
        f"{GAMERSGATE_LISTING}?activations={activation}&sort=alphabetically"
        f"&per_page={GAMERSGATE_PER_PAGE}&page={page}"
    )


async def gamersgate_listing_urls(fetch: Fetch) -> list[str]:
    """Every listing page of every launcher filter (first pages say how many)."""
    urls: list[str] = []
    for activation in GAMERSGATE_ACTIVATIONS:
        first = _gamersgate_listing_url(activation, 1)
        result = await fetch(first)
        if not result.ok:
            reason = result.error or result.status
            raise DiscoveryError(f"listing {activation}: {reason}")
        try:
            pages = int(json.loads(result.text()).get("number_of_pages") or 0)
        except (ValueError, TypeError, AttributeError) as exc:
            raise DiscoveryError(f"listing {activation}: not JSON ({exc})") from exc
        pages = min(pages, 400)
        urls.extend(_gamersgate_listing_url(activation, n) for n in range(1, pages + 1))
    return urls


def parse_gamersgate_listing(url: str, body: str) -> list[CatalogProduct]:
    """One listing page: its products, priced as the listing shows them.

    No regions here: a product the German storefront sells activates in
    Germany, so it is listed as EU (the product page, when it shows, has
    the full list and wins).
    """
    activation = (parse_qs(urlsplit(url).query).get("activations") or [""])[0]
    drm = GAMERSGATE_ACTIVATIONS.get(activation)
    data = json.loads(body)
    rows: list[CatalogProduct] = []
    for entry in data.get("catalog") or []:
        if not isinstance(entry, dict) or not entry.get("link"):
            continue
        name = tidy(html_lib.unescape(str(entry.get("name") or ""))) or None
        labels = entry.get("labels") or {}
        dlc = isinstance(labels, dict) and bool(labels.get("dlc"))
        available = entry.get("is_available")
        baseprice = html_lib.unescape(str(entry.get("baseprice") or ""))
        out = CatalogProduct(
            url=f"https://www.gamersgate.com{entry['link']}{LISTING_SUFFIX}",
            title=name,
            name=name,
            external_id=str(entry["id"]) if entry.get("id") is not None else None,
            price=parse_price(entry.get("raw_price")),
            original_price=parse_price(baseprice),
            currency=str(entry.get("currency_code") or "").upper() or None,
            in_stock=bool(available) if available is not None else None,
            image=entry.get("image") or None,
            product_type="dlc" if dlc else None,
        )
        if out.currency != "EUR":
            out.rejected(f"currency {out.currency or '?'}")
        if out.price is None or out.price <= 0:
            out.rejected("no price")
        elif out.price >= PLACEHOLDER_PRICE["EUR"]:
            out.rejected(f"placeholder price ({out.price} EUR)")
        full = out.original_price
        if full is not None and out.price is not None and full <= out.price:
            out.original_price = None
        rows.append(_finish(out, drm=drm, region="EU"))
    return rows


def parse_gamersgate(url: str, html: str) -> list[CatalogProduct]:
    if url.startswith(GAMERSGATE_LISTING):
        return parse_gamersgate_listing(url, html)
    page = read_page(url, html)
    out = base_product(page, currency="EUR")
    if _GAMERSGATE_AGE_PAGE.search(html):
        # Mature games show a birth-date form instead of the product. The
        # fetch answers it (GAMERSGATE_AGE_GATE); when it could not, the
        # listing's entry stands in.
        out.skip = None
        out.rejected(GAMERSGATE_AGE_SKIP)
    box = _GAMERSGATE_PRICE_BOX.search(html)
    if box and out.price is not None:
        full = parse_price(html_lib.unescape(box.group(1)))
        shown = parse_price(html_lib.unescape(box.group(2)))
        if shown == out.price and full is not None and full > out.price:
            out.original_price = full
    text = page.text
    drm = drm_from_text(_label(text, "DRM"))
    platform = _label(text, "Platform") or ""
    if console_drm(platform):
        drm = console_drm(platform)
    regions = _label(text, "Regions")
    region = None
    if regions:
        region = codes_to_region(country_names_to_codes(regions.split(",")))
    elif re.search(r"\bActivates in Germany\b", text):
        region = "EU"
    if not re.search(r"\bActivates in Germany\b", text):
        out.rejected("does not activate in Germany")
    return [_finish(out, drm=drm, region=region)]


def parse_indiegala(url: str, html: str) -> list[CatalogProduct]:
    page = read_page(url, html)
    out = base_product(page, currency="EUR")
    text = page.text
    via = re.search(r"is provided via \|\s*([^|]+?)\s*\|", text)
    delivery = via.group(1) if via else (out.title or "")
    if re.search(r"DRM[- ]Free", delivery + " " + (out.title or ""), re.I):
        out.rejected("DRM-free download (no key)")
    drm = drm_from_text(delivery)
    if re.search(r"Region locked product", text):
        region = "EU"  # works only in the buyer's region; read from Germany
    elif re.search(r"\b(?:worldwide|no region restrictions?)\b", text, re.I):
        region = "GLOBAL"
    else:
        region = "EU"
    if re.search(r"\|\s*DLC\s*\|", text):
        out.product_type = "dlc"
    return [_finish(out, drm=drm, region=region)]


def parse_dlgamer(url: str, html: str) -> list[CatalogProduct]:
    page = read_page(url, html)
    out = base_product(page, currency="EUR")
    text = page.text
    drm = drm_from_text(_label(text, "Activation"))
    region = None
    if re.search(r"Can be activated worldwide", text):
        region = "GLOBAL"
    else:
        where = re.search(r"Can be activated (?:only )?in ([^|]+?)\s*\|", text)
        if where:
            words = [w.strip() for w in re.split(r",| and ", where.group(1))]
            region = region_word(where.group(1)) or codes_to_region(
                country_names_to_codes(words)
            )
    if (_label(text, "Downloadable content") or "").lower() == "yes":
        out.product_type = "dlc"
    return [_finish(out, drm=drm, region=region)]


_IG_OTHER_MARKET = re.compile(
    r"^(?:uk|united kingdom|latam|latin america|asia|rest of (?:the )?world|row|"
    r"argentina|brazil|india|russia|cis|japan|china|korea|middle east|mena|"
    r"australia|canada|mexico|south africa|ukraine|poland|germany|france|"
    r"spain|italy|netherlands|switzerland|austria|belgium)\b",
    re.I,
)


def _ig_region_list(tail: str) -> str | None:
    """Region of a list like "Europe & USA & Canada" (EU if listed, else US).

    ``None`` when the part is not a list of regions or markets at all.
    """
    words = [w for w in re.split(r"\s*(?:&|,|/|\band\b)\s*", tail, flags=re.I) if w]
    if len(words) < 2:
        return None
    found = [region_word(w) for w in words]
    if not all(f or _IG_OTHER_MARKET.search(w) for f, w in zip(found, words)):
        return None
    if "EU" in found:
        return "EU"
    if "US" in found:
        return "US"
    return "other"


def parse_instant_gaming(url: str, html: str) -> list[CatalogProduct]:
    page = read_page(url, html)
    out = base_product(page, currency="EUR")
    name = microdata(html, "name") or out.title or ""
    heading = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S)
    h1 = tidy(re.sub(r"<[^>]+>", " ", heading.group(1))) if heading else ""
    platform = microdata(html, "gamePlatform") or ""
    drm = console_drm(h1 or "") or drm_from_text(platform) or drm_from_text(h1)
    parts = [p.strip() for p in name.split(" - ")]
    region: str | None = "EU"  # no region named: a key sold to German buyers
    if len(parts) > 1:
        tail = parts[-1]
        listed = _ig_region_list(tail)
        if region_word(tail):
            region = region_word(tail)
            parts = parts[:-1]
        elif listed:
            region = None if listed == "other" else listed
            parts = parts[:-1]
        elif _IG_OTHER_MARKET.search(tail):
            region = None
    out.title = name or out.title
    out.name = tidy(" - ".join(parts))
    if re.search(r"\bout of stock\b", h1, re.I):
        out.in_stock = False
    return [_finish(out, drm=drm, region=region)]


def parse_etail(url: str, html: str) -> list[CatalogProduct]:
    page = read_page(url, html)
    out = base_product(page, currency="EUR")
    old = re.search(r'<del class="discount">([^<]+)</del>', html)
    if old:
        original = parse_price(html_lib.unescape(old.group(1)))
        if original and out.price and original > out.price:
            out.original_price = original
    text = page.text
    activation = re.search(r"\|\s*Activation on ([^|]+?)\s*\|", text)
    drm = drm_from_text(activation.group(1)) if activation else None
    title = meta_content(html, "og:title") or ""
    drm = drm or drm_from_text(title)
    # No region on the page: an EUR shop selling to EU buyers → EU.
    return [_finish(out, drm=drm, region="EU")]


_PLAYERLAND_SUFFIX = re.compile(
    r"\s+-\s+(?:Steam|Epic Games|EA App|Origin|Ubisoft Connect|Rockstar|GOG|Battle\.net|"
    r"Microsoft Store|Xbox[^|]*(?:\|[^|]*)?|PlayStation \d|PS[45]|Nintendo Switch(?: 2)?)$",
    re.I,
)


def _cents(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return (Decimal(str(value)) / 100).quantize(Decimal("0.01"))


def parse_playerland(url: str, html: str) -> list[CatalogProduct]:
    """Playerland (Nuxt): the page state carries countries, stock and Steam id."""
    page = read_page(url, html)
    out = base_product(page, currency="EUR")
    props: dict[str, str] = {}
    if page.product:
        for item in page.product.get("additionalProperty") or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                props[item["name"].lower()] = str(item.get("value") or "")
    platform = props.get("platform", "")
    drm = console_drm(platform) or drm_from_text(props.get("store")) or drm_from_text(out.title)
    out.name = strip_patterns(out.title, [_PLAYERLAND_SUFFIX])

    state = nuxt_data(html)
    detail = None
    if isinstance(state, dict):
        pinia = state.get("pinia") or {}
        detail = ((pinia.get("detail") or {}) if isinstance(pinia, dict) else {}).get("product")
    region = None
    if isinstance(detail, dict):
        # The countries the key activates in (ISO codes, either case).
        codes = {str(c).upper() for c in detail.get("countries") or [] if isinstance(c, str)}
        region = codes_to_region(codes)
        price = _cents(detail.get("price_eu"))
        if price is not None:
            out.price = price
            if price > 0 and out.skip in ("zero price", "no price"):
                out.skip = None
            elif price <= 0:
                out.rejected("zero price")
        out.original_price = _cents(detail.get("price_recommended_eu"))
        if out.original_price is not None and out.price is not None and out.original_price <= out.price:
            out.original_price = None
        qty = detail.get("qty_eu")
        if isinstance(qty, int) and not isinstance(qty, bool):
            out.in_stock = qty > 0
        if detail.get("unsellable_eu") is True:
            out.rejected("not sold in the EU")
        if str(detail.get("product_type") or "").lower() == "dlc":
            out.product_type = "dlc"
        steam_id = detail.get("steam_id")
        if drm == "steam" and isinstance(steam_id, int) and steam_id > 0:
            out.app_id = str(steam_id)
    else:
        out.rejected("no page state (countries unknown)")
    return [_finish(out, drm=drm, region=region)]


# ── Shopify stores (USD) ───────────────────────────────────────────────

_STORE_WORDS = (
    r"Steam|Epic Games|Epic|EA App|Origin|Ubisoft Connect|Uplay|GOG|Rockstar|"
    r"Battle\.net|Microsoft Store|Xbox Live|Xbox|PSN|PlayStation Network|Nintendo eShop"
)
#: Royal's tail: "… EU PC Steam CD Key" / "… ASIA Steam Gift" /
#: "… EU PC Steam Altergift" / "… Steam Account".
_SHOPIFY_KEY_TAIL = re.compile(
    r"\s+(?:(?:" + _STORE_WORDS + r")\s+)?(?:CD\s*)?(?:Key|Gift|Altergift|Code|Account)\b.*$",
    re.I,
)
#: Premium's head: "PEAK Steam (PC)".
_SHOPIFY_PAREN_PLATFORM = re.compile(
    r"\s+(?:(?:" + _STORE_WORDS + r")\s*)?\((?:PC|Mac|PS4|PS5|Xbox[^)]*|(?:Nintendo )?Switch[^)]*)\)\s*$",
    re.I,
)
_SHOPIFY_PLATFORM = re.compile(
    r"\s+(?:PC|Mac|PS4|PS5|PlayStation \d|"
    r"Xbox(?: One/Series(?: X\|S| X/S)?| One| Series X\|S| Series X/S| Series)?|"
    r"(?:Nintendo )?Switch(?: 2)?)\s*$",
    re.I,
)
# Two-letter codes only in capitals ("Among Us" is not a US key).
_SHOPIFY_REGION = re.compile(
    r"\s+((?:EU|US|NA|UK|RU|CIS)(?:/(?:EU|US|NA|UK|RU|CIS))+|"
    r"EU(?:\s*&\s*UK)?|US|USA|UK|NA|WW|ROW|RoW|RU|CIS|TR|DE|FR|PL|AU|LATAM|ASIA|"
    r"(?i:global|worldwide|europe|north america|asia|turkey|argentina|brazil|india|japan|"
    r"rest of world))\s*$"
)
#: " - " parts that only mark the edition: "Lies of P: Overture Steam -
#: (DLC) - (PC) - Steam CD Key - GLOBAL", "Metro Awakening Steam (PC) - (VR)".
_SHOPIFY_MARKER_SEGMENT = re.compile(r"^(?:\([^()]*\)|PC|Mac|VR|DLC)$", re.I)
_SHOPIFY_TRAILING_STORE = re.compile(r"\s+(?:" + _STORE_WORDS + r")\s*$", re.I)
_OTHER_MARKET_WORD = re.compile(
    r"^(?:uk|latam|latin america|asia|row|rest of (?:the )?world|ru|cis|argentina|brazil|"
    r"india|japan|china|korea|middle east|mena|au|australia|de|fr|pl|germany|poland|france)$",
    re.I,
)
_SHOPIFY_KEY_SEGMENT = re.compile(
    r"^(?:(?:" + _STORE_WORDS + r")\s*)?(?:\((?:PC|Mac)\)\s*)?(?:CD\s*)?"
    r"(?:Key|Gift|Altergift|Code|Account)\b|^(?:" + _STORE_WORDS + r")$",
    re.I,
)
#: The words after the last key word: "Steam CD Key GLOBAL", "Xbox Live
#: Key EUROPE" ("Code Vein Steam Key EUROPE": the last one, not "Code").
_SHOPIFY_AFTER_KEY = re.compile(
    r"^.*\b(?:Key|Gift|Altergift|Code)\s+(?:for\s+\S+\s*)?[-(]?\s*([A-Za-z][A-Za-z &/]*?)\s*\)?$",
    re.I,
)


def _shopify_tail_segment(segment: str) -> bool:
    """A " - " part of the title that describes the key, not the game."""
    bare = segment.strip("() ")
    return bool(
        region_word(bare) or _OTHER_MARKET_WORD.match(bare) or _SHOPIFY_KEY_SEGMENT.match(bare)
    )


def _shopify_region_word(word: str) -> str | None:
    """Region of one word or list, ``"other"`` for another market."""
    word = word.strip("() ")
    if region_word(word):
        return region_word(word)
    if _OTHER_MARKET_WORD.match(word):
        return "other"
    if "/" in word:
        # "EU/NA", "US/EU", "RU/CIS/EU": activates in each listed market;
        # the EU one is the market these shops sell to.
        found = {region_word(part.strip()) for part in word.split("/")}
        if "EU" in found:
            return "EU"
        if "US" in found:
            return "US"
        return "other"
    return None


def _shopify_segment_region(segment: str, *, after_key_only: bool = False) -> str | None:
    """The region a title part names, ``"other"`` for another market."""
    bare = segment.strip("() ")
    after = _SHOPIFY_AFTER_KEY.search(bare)
    # "Steam Key EU/NA": the words after the key first, then the whole part.
    words = [after.group(1)] if after else []
    if not after_key_only:
        words.append(bare)
    for word in words:
        found = _shopify_region_word(word)
        if found:
            return found
    return None


#: A title that names a store key, for products with no product type.
_SHOPIFY_KEY_TITLE = re.compile(
    r"\b(?:" + _STORE_WORDS + r")\b.*\b(?:CD\s*)?(?:Key|Gift)\b", re.I
)
_NOT_GAME_TYPES = re.compile(r"gift ?card|software|office|windows|antivirus|vpn|subscription", re.I)


#: Royal and Premium are marketplaces: a seller with no stock parks the
#: product at an absurd price (Blast-off 1,627 USD, Call of Duty 2 360 USD)
#: instead of taking it down. Listed, such a price later "drops" to the
#: real one and shows up as a 99 % deal, so it is kept out of the feed.
SHOPIFY_PARKED_PRICE = Decimal("100")


def shopify_products(product: dict[str, Any], base_url: str, *, currency: str) -> list[CatalogProduct]:
    title = tidy(product.get("title")) or ""
    handle = product.get("handle") or ""
    variants = [v for v in product.get("variants") or [] if isinstance(v, dict)]
    available = [v for v in variants if v.get("available")]
    variant = min(
        available or variants or [{}],
        key=lambda v: parse_price(v.get("price")) or Decimal("999999"),
    )
    images = product.get("images") or []
    image = images[0].get("src") if images and isinstance(images[0], dict) else None
    out = CatalogProduct(
        url=f"{base_url.rstrip('/')}/products/{handle}",
        title=title,
        external_id=str(product.get("id")) if product.get("id") is not None else None,
        price=parse_price(variant.get("price")),
        original_price=parse_price(variant.get("compare_at_price")),
        currency=currency,
        in_stock=bool(variant.get("available")) if variant else None,
        image=image,
    )
    kind = str(product.get("product_type") or "").strip().lower()
    if not kind and _SHOPIFY_KEY_TITLE.search(title):
        # Premium leaves the type empty on many keys: "Almost There The
        # Platformer Steam (PC) - Steam CD Key - Europe", "Gears of War -
        # Ultimate Edition (Xbox One, ...) - Xbox Live Key GLOBAL".
        kind = "dlc" if re.search(r"\bDLC\b", title) else "game"
    if _NOT_GAME_TYPES.search(kind) or not ("game" in kind or "dlc" in kind):
        out.rejected(f"product type {kind or '?'}")
    elif "dlc" in kind:
        out.product_type = "dlc"
    if out.price is None or out.price <= 0:
        out.rejected("no price")
    elif out.price > SHOPIFY_PARKED_PRICE:
        out.rejected(f"parked price (over {SHOPIFY_PARKED_PRICE} {currency})")
    if out.original_price is not None and out.price is not None and out.original_price <= out.price:
        out.original_price = None
    if re.search(r"\b(?:alter)?gift\b", title, re.I):
        out.offer_type = "gift"
    if re.search(r"\baccount\b", title, re.I):
        out.offer_type = "account"
        out.rejected("not a key (account or service)")

    # "PEAK Steam (PC) - Steam CD Key - GLOBAL" (Premium) or
    # "Pikuniku EU PC Steam CD Key" (Royal).
    # The name runs up to the first " - " part that is about the key
    # ("Steam CD Key", "Xbox Live Key GLOBAL", "(Europe)"): "Cities:
    # Skylines - New Player Bundle (PC) CD Key for STEAM - GLOBAL" is the
    # bundle, not the base game.
    segments = [s.strip() for s in title.split(" - ")]
    cut = next(
        (i for i, s in enumerate(segments) if i > 0 and _shopify_tail_segment(s)),
        len(segments),
    )
    name_parts = [s for s in segments[:cut] if not _SHOPIFY_MARKER_SEGMENT.match(s)]
    if any(s.upper() == "(DLC)" for s in segments[:cut]) and not out.skip:
        out.product_type = "dlc"
    head = " - ".join(name_parts)
    region: str | None = None
    other_market = False
    for segment in reversed(segments[cut:]):
        found = _shopify_segment_region(segment)
        if found == "other":
            other_market = True
            break
        if found:
            region = found
            break
    if region is None and not other_market:
        found = _shopify_segment_region(head, after_key_only=True)
        if found == "other":
            other_market = True
        elif found:
            region = found
    head = _SHOPIFY_KEY_TAIL.sub("", head)
    head = _SHOPIFY_PAREN_PLATFORM.sub("", head)
    platform = _SHOPIFY_PLATFORM.search(head)
    if platform:
        head = head[: platform.start()]
    region_match = _SHOPIFY_REGION.search(head)
    if region_match:
        word = region_match.group(1)
        head = head[: region_match.start()]
        if region is None and not other_market:
            found = _shopify_region_word(word)
            other_market = found in (None, "other")
            region = None if other_market else found
    if region is None and not other_market:
        tags = {str(t).strip().lower() for t in product.get("tags") or []}
        if tags & {"global", "worldwide", "region free"}:
            region = "GLOBAL"
    # "Soul Wargame Steam PC - …", "Siege of Avalon: Anthology Steam EU PC …"
    head = _SHOPIFY_TRAILING_STORE.sub("", head)
    out.name = tidy(head)
    return [_finish(out, drm=drm_from_text(title), region=None if other_market else region)]


def parse_royal(product: dict[str, Any], base_url: str) -> list[CatalogProduct]:
    return shopify_products(product, base_url, currency="USD")


def parse_premium(product: dict[str, Any], base_url: str) -> list[CatalogProduct]:
    return shopify_products(product, base_url, currency="USD")


# ── the store table ────────────────────────────────────────────────────

PROFILES: dict[str, StoreProfile] = {
    p.slug: p
    for p in (
        StoreProfile(
            slug="klasgame",
            name="Klasgame",
            base_url="https://www.klasgame.com",
            currency="TRY",
            discovery=SitemapDiscovery(
                urls=tuple(f"https://www.klasgame.com/sitemaps/product-{i}.xml" for i in (1, 2, 3)),
                include=(r"/cd-key/steam-cd-key/",),
            ),
            parse_page=parse_klasgame,
            interval_hours=12,
        ),
        StoreProfile(
            slug="epinsultan",
            name="EpinSultan",
            base_url="https://epinsultan.com",
            currency="TRY",
            discovery=SitemapDiscovery(
                urls=("https://epinsultan.com/sitemap-tr-products.xml",),
                include=(r"/tr/product/.+-(?:global|tr|turkiye|europe|eu|us)/?$",),
            ),
            parse_page=parse_epinsultan,
            interval_hours=12,
        ),
        StoreProfile(
            slug="foxngame",
            name="Foxngame",
            base_url="https://www.foxngame.com",
            currency="TRY",
            discovery=SitemapDiscovery(urls=("https://www.foxngame.com/sitemap/categories.xml",)),
            parse_page=parse_foxngame,
            interval_hours=24,
        ),
        StoreProfile(
            slug="tiriniti",
            name="Tiriniti",
            base_url="https://www.tiriniti.com",
            currency="TRY",
            discovery=SitemapDiscovery(
                urls=tuple(
                    f"https://www.tiriniti.com/product-sitemap{n}.xml" for n in ("", "2", "3", "4", "5")
                ),
                include=(r"/urun/",),
            ),
            parse_page=parse_tiriniti,
            interval_hours=12,
        ),
        StoreProfile(
            slug="gamersgate",
            name="GamersGate",
            base_url="https://www.gamersgate.com",
            currency="EUR",
            discovery=SitemapDiscovery(
                urls=("https://www.gamersgate.com/sitemap/products-en.xml",),
                include=(r"/product/",),
            ),
            parse_page=parse_gamersgate,
            listing_urls=gamersgate_listing_urls,
            listing_pattern=r"^https://www\.gamersgate\.com/api/games/\?",
            listing_fills=(GAMERSGATE_AGE_SKIP,),
            gate=GAMERSGATE_AGE_GATE,
        ),
        StoreProfile(
            slug="indiegala",
            name="IndieGala",
            base_url="https://www.indiegala.com",
            currency="EUR",
            discovery=SitemapDiscovery(
                urls=("https://www.indiegala.com/sitemap.xml",),
                include=(r"/store/game/",),
            ),
            parse_page=parse_indiegala,
        ),
        StoreProfile(
            slug="dlgamer",
            name="DLGamer",
            base_url="https://www.dlgamer.com",
            currency="EUR",
            discovery=SitemapDiscovery(
                urls=("https://www.dlgamer.com/sitemap-products/en.xml",),
                include=(r"/en/product/",),
            ),
            parse_page=parse_dlgamer,
        ),
        StoreProfile(
            slug="instant-gaming",
            name="Instant Gaming",
            base_url="https://www.instant-gaming.com",
            currency="EUR",
            discovery=LinkDiscovery(
                start_urls=tuple(
                    "https://www.instant-gaming.com/en/" + path
                    for path in (
                        "",
                        "pc/",
                        "pc/steam/",
                        "pc/steam/pre-orders/",
                        "pc/ea-app/",
                        "pc/rockstar/",
                        "pc/epic-games/",
                        "pc/ubisoft-connect/",
                        "pc/battle-net/",
                        "pc/gog-com/",
                        "pc/pre-orders/",
                        "playstation/",
                        "xbox/",
                        "nintendo/",
                        "daily-deals/",
                        "trending/",
                        "bestsellers/",
                        "pre-orders/",
                        "upcoming/",
                    )
                ),
                product_pattern=r"^https://www\.instant-gaming\.com/en/\d+-[a-z0-9-]+/$",
                normalise=(r"^(https://www\.instant-gaming\.com/en/\d+-[a-z0-9-]+/?)[?#].*$", r"\1"),
            ),
            parse_page=parse_instant_gaming,
            max_urls=25000,
        ),
        StoreProfile(
            slug="etail",
            name="eTail.Market",
            base_url="https://etail.market",
            currency="EUR",
            discovery=SitemapDiscovery(
                urls=("https://etail.market/sitemap.xml",),
                exclude=(r"/blog/", r"index\.php", r"route=", r"^https://etail\.market/?$"),
            ),
            parse_page=parse_etail,
        ),
        StoreProfile(
            slug="playerland",
            name="Playerland",
            base_url="https://player.land",
            currency="EUR",
            discovery=SitemapDiscovery(
                urls=tuple(f"https://player.land/__sitemap__/en-products-{i}.xml" for i in range(10)),
                include=(r"/en/p-\d+/",),
            ),
            parse_page=parse_playerland,
        ),
        StoreProfile(
            slug="royalcdkeys",
            name="RoyalCDKeys",
            base_url="https://royalcdkeys.com",
            currency="USD",
            discovery=ShopifyDiscovery(base_url="https://royalcdkeys.com"),
            parse_shopify=parse_royal,
            delay_seconds=2.0,
            interval_hours=12,
        ),
        StoreProfile(
            slug="premiumcdkeys",
            name="PremiumCDKeys",
            base_url="https://www.premiumcdkeys.com",
            currency="USD",
            discovery=ShopifyDiscovery(base_url="https://www.premiumcdkeys.com"),
            parse_shopify=parse_premium,
            delay_seconds=2.0,
            interval_hours=12,
        ),
    )
}


def get_profile(slug: str) -> StoreProfile | None:
    return PROFILES.get(slug)


__all__ = ["PROFILES", "StoreProfile", "get_profile", "canonical_url"]
