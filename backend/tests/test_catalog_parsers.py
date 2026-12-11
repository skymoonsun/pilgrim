"""Store catalog parsers: the page shapes each store serves (trimmed copies)."""

import json
from decimal import Decimal

import pytest

from app.crawlers.catalog.discovery import LinkDiscovery, page_links, sitemap_locs
from app.crawlers.catalog.profiles import PROFILES, base_product, drm_from_text, read_page
from app.crawlers.catalog.regions import (
    codes_to_region,
    country_names_to_codes,
    region_word,
)
from app.crawlers.catalog.structured import ld_offers, nuxt_data, parse_price


def ld(obj: dict) -> str:
    return f'<script type="application/ld+json">{json.dumps(obj)}</script>'


def crumbs(*names: str) -> str:
    return ld(
        {
            "@type": "BreadcrumbList",
            "itemListElement": [
                {"@type": "ListItem", "position": i + 1, "name": n} for i, n in enumerate(names)
            ],
        }
    )


def parse(slug: str, html: str, url: str = "https://store.test/p/1"):
    rows = PROFILES[slug].parse_page(url, html)
    assert len(rows) == 1
    return rows[0]


# ── generic readers ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1.810,69 TL", Decimal("1810.69")),
        ("€36.99", Decimal("36.99")),
        ("2,114.44", Decimal("2114.44")),
        ("₺2.114,44", Decimal("2114.44")),
        ("175", Decimal("175.00")),
        (68.99, Decimal("68.99")),
        ("1.234.567", Decimal("1234567.00")),
        ("abc", None),
        (None, None),
    ],
)
def test_parse_price(text, expected):
    assert parse_price(text) == expected


def test_offer_currency_from_price_specification_list():
    offers = ld_offers(
        {
            "offers": [
                {
                    "@type": "Offer",
                    "priceSpecification": [{"price": "420.00", "priceCurrency": "TRY"}],
                    "availability": "https://schema.org/InStock",
                }
            ]
        }
    )
    assert (offers[0].price, offers[0].currency, offers[0].in_stock) == (Decimal("420.00"), "TRY", True)


def test_sitemap_index_and_urlset():
    index = '<?xml version="1.0"?><sitemapindex><sitemap><loc>https://s.test/a.xml</loc></sitemap></sitemapindex>'
    assert sitemap_locs(index) == (True, ["https://s.test/a.xml"])
    urlset = "<urlset><url><loc>https://s.test/p?a=1&amp;b=2</loc></url></urlset>"
    assert sitemap_locs(urlset) == (False, ["https://s.test/p?a=1&b=2"])


def test_page_links_normalise_and_dedupe():
    spec = LinkDiscovery(
        start_urls=(),
        product_pattern=r"^https://www\.instant-gaming\.com/en/\d+-[a-z0-9-]+/$",
        normalise=(r"^(https://www\.instant-gaming\.com/en/\d+-[a-z0-9-]+/?)[?#].*$", r"\1"),
    )
    html = (
        '<a href="/en/123-buy-game-pc/">x</a><a href="/en/123-buy-game-pc/?ref=x">y</a>'
        '<a href="/en/search/">s</a>'
    )
    assert page_links(spec, "https://www.instant-gaming.com/en/", html) == [
        "https://www.instant-gaming.com/en/123-buy-game-pc/"
    ]


def test_regions_follow_keytickr_rules():
    eu = ["Austria", "Belgium", "Bulgaria", "Croatia", "Cyprus", "Czech Republic", "Denmark",
          "Estonia", "Finland", "France", "Germany", "Greece", "Hungary", "Ireland", "Italy",
          "Latvia", "Lithuania", "Luxembourg", "Malta", "Netherlands", "Poland", "Portugal",
          "Romania", "Slovakia", "Slovenia", "Spain", "Sweden"]
    assert codes_to_region(country_names_to_codes(eu)) == "EU"
    assert codes_to_region(country_names_to_codes([*eu, "Turkey", "United States"])) == "GLOBAL"
    assert codes_to_region(country_names_to_codes(eu[:-1])) is None
    assert codes_to_region(country_names_to_codes(["Türkiye"])) == "TR"
    assert region_word("(Europe)") == "EU"
    assert region_word("Rest of World") is None


def test_drm_from_text_prefers_launchers():
    assert drm_from_text("Grand Theft Auto V Steam Key") == "steam"
    assert drm_from_text("Xbox One | Xbox Series X/S") == "xbox"
    assert drm_from_text("PlayStation Store") == "psn"
    assert drm_from_text("Nintendo Switch") == "nintendo"
    assert drm_from_text("DRM-free") is None


def test_nuxt_data_unflattens_devalue_payload():
    flat = [{"pinia": 1}, {"detail": 2}, {"product": 3}, {"name": 4, "countries": 5}, "Game", [6, 7], "de", "tr"]
    html = f'<script type="application/json" id="__NUXT_DATA__">{json.dumps(flat)}</script>'
    assert nuxt_data(html) == {"pinia": {"detail": {"product": {"name": "Game", "countries": ["de", "tr"]}}}}


# ── Turkish stores ─────────────────────────────────────────────────────


def test_klasgame_steam_key_is_tr():
    html = ld(
        {
            "@type": "Product",
            "name": "Shape Of The World Steam CD Key",
            "sku": "133344",
            "category": "Steam CD Key / Oyun Kodu",
            "offers": {"@type": "Offer", "price": "53.25", "priceCurrency": "TRY",
                       "availability": "https://schema.org/InStock"},
        }
    ) + "<p>Bu ürün Epin kodu olarak otomatik teslim edilmektedir. Steam Türkiye hesaplarında aktive edilebilir.</p>"
    p = parse("klasgame", html)
    assert p.skip is None
    assert (p.name, p.price, p.currency, p.drm, p.region) == ("Shape Of The World", Decimal("53.25"), "TRY", "steam", "TR")


def test_klasgame_xbox_sg_is_skipped():
    html = ld({"@type": "Product", "name": "Dead Rising 2 (Xbox Games SG)", "category": "Xbox Games SG",
               "offers": {"price": "148", "priceCurrency": "TRY"}})
    assert parse("klasgame", html).skip.startswith("category")


def test_epinsultan_game_key_uses_english_brand_and_region():
    html = crumbs("Anasayfa", "Steam", "Steam Oyunları", "Cities", "Cities: Skylines Deluxe Sürüm (Global)") + ld(
        {
            "@type": "Product",
            "name": "Cities: Skylines Deluxe Sürüm (Global)",
            "brand": {"@type": "Brand", "name": "Cities: Skylines Deluxe Edition"},
            "sku": "2081",
            "offers": {"@type": "Offer", "price": "1810.69", "priceCurrency": "TRY",
                       "availability": "https://schema.org/InStock"},
        }
    )
    p = parse("epinsultan", html)
    assert p.skip is None
    assert (p.name, p.drm, p.region) == ("Cities: Skylines Deluxe Edition", "steam", "GLOBAL")


@pytest.mark.parametrize(("title", "brand", "name", "kind"), [
    # The brand stops at " - ": the add-on's own part must stay.
    ("Cities: Skylines - African Vibes DLC (Global)", "Cities: Skylines",
     "Cities: Skylines - African Vibes DLC", "dlc"),
    ("Empyrion - Galactic Survival (Global)", "Empyrion", "Empyrion - Galactic Survival", "game"),
    ("Frostpunk - Season Pass DLC (Global)", "Frostpunk", "Frostpunk - Season Pass DLC", "dlc"),
    # The brand still gives the English words where it covers the name.
    ("Drift Streets Japonya (Global)", "Drift Streets Japan", "Drift Streets Japan", "game"),
    ("Horizon Forbidden West Komple Sürüm (Türkiye)", "Horizon Forbidden West Complete Edition",
     "Horizon Forbidden West Complete Edition", "game"),
])
def test_epinsultan_brand_never_cuts_the_name(title, brand, name, kind):
    html = crumbs("Anasayfa", "Steam", "Steam Oyunları", title) + ld(
        {"@type": "Product", "name": title, "brand": {"@type": "Brand", "name": brand},
         "offers": {"@type": "Offer", "price": "10.19", "priceCurrency": "TRY",
                    "availability": "https://schema.org/InStock"}}
    )
    p = parse("epinsultan", html)
    assert (p.skip, p.name, p.product_type) == (None, name, kind)


@pytest.mark.parametrize(("title", "name", "region"), [
    ("REVEIL (Orta Doğu-Türkiye)", "REVEIL", "TR"),
    ("Gotham Knights Türkiye (MEA-Türkiye)", "Gotham Knights", "TR"),
    ("Remnant II (RU+CIS+Çin+Latin Amerika+Türkiye)", "Remnant II", "TR"),
    ("Turmoil (IN-Türkiye)", "Turmoil", "TR"),
    ("The Witness (Global)", "The Witness", "GLOBAL"),
    ("Mr. Prepper (Türkiye)", "Mr. Prepper", "TR"),
    # Another market's key is still left out.
    ("Balatro (RU+CIS)", None, None),
])
def test_epinsultan_market_lists_with_turkiye_are_tr(title, name, region):
    html = crumbs("Anasayfa", "Steam", "Steam Oyunları", title) + ld(
        {"@type": "Product", "name": title,
         "offers": {"@type": "Offer", "price": "99.90", "priceCurrency": "TRY",
                    "availability": "https://schema.org/InStock"}}
    )
    p = parse("epinsultan", html)
    if region is None:
        assert p.skip == "region unknown or not sold here"
    else:
        assert (p.skip, p.name, p.region) == (None, name, region)


def test_klasgame_dlc_by_name():
    html = crumbs("Anasayfa", "CD KEY", "Steam CD Key / Oyun Kodu", "Inertial Drift - Twilight Rivals DLC Steam CD Key") + ld(
        {"@type": "Product", "name": "Inertial Drift - Twilight Rivals DLC Steam CD Key",
         "category": "Steam CD Key / Oyun Kodu",
         "offers": {"@type": "Offer", "price": "13.45", "priceCurrency": "TRY",
                    "availability": "https://schema.org/InStock"}}
    ) + "<p>Steam Türkiye hesaplarında aktive edilebilir</p>"
    p = parse("klasgame", html)
    assert (p.skip, p.name, p.product_type) == (None, "Inertial Drift - Twilight Rivals DLC", "dlc")


def test_epinsultan_top_up_is_skipped():
    html = crumbs("Anasayfa", "Mobile Legends", "Elmas", "Mobile Legends 8791 Elmas Türkiye") + ld(
        {"@type": "Product", "name": "Mobile Legends 8791 Elmas Türkiye", "brand": {"name": "Moonton"},
         "offers": {"price": "5669.99", "priceCurrency": "TRY"}}
    )
    assert parse("epinsultan", html).skip.startswith("category")


def test_foxngame_keeps_keys_and_skips_accounts():
    def product(pid: int, name: str, desc: str) -> str:
        data = {"Id": pid, "Name": name, "PriceValue": 199.9, "OldPriceValue": 0, "InStock": True,
                "ShortDescription": desc}
        escaped = json.dumps(data).replace('"', "&#34;")
        return f'<div data-ng-init="product{pid} = {escaped};"></div>'

    html = product(1, "Game X PC Steam Account", "Steam hesabı") + product(
        2, "Game X Steam CD Key", "Türkiye hesaplarında etkinleştirilebilir"
    )
    rows = PROFILES["foxngame"].parse_page("https://www.foxngame.com/game-x", html)
    by_id = {r.external_id: r for r in rows}
    assert by_id["1"].skip == "not a key (account or service)"
    assert by_id["2"].skip is None
    assert (by_id["2"].name, by_id["2"].region, by_id["2"].url) == (
        "Game X", "TR", "https://www.foxngame.com/game-x#p2",
    )


@pytest.mark.parametrize(("title", "name", "drm", "region"), [
    ("A Way Out EA App PC CD Key", "A Way Out", "ea", "GLOBAL"),
    ("Battlefield 3 PC EA App PC CD Key", "Battlefield 3", "ea", "GLOBAL"),
    ("Devil May Cry 4 Special Edition Steam PC CD Key", "Devil May Cry 4 Special Edition", "steam", "GLOBAL"),
    ("Back4Blood Deluxe Edition TR MEA PC Steam CD Key", "Back4Blood Deluxe Edition", "steam", "TR"),
    ("Ravenswatch TR MEA Steam CD Key", "Ravenswatch", "steam", "TR"),
    ("SteamWorld Dig TR PC Steam CD Key", "SteamWorld Dig", "steam", "TR"),
    ("Red Dead Redemption 2 PC Rockstar Digital Download PC CD Key", "Red Dead Redemption 2", "rockstar", "GLOBAL"),
    ("Minecraft: Java & Bedrock Edition for PC TR Windows 10 CD Key",
     "Minecraft: Java & Bedrock Edition for PC", None, "TR"),
    ("Age of Empires IV Anniversary Edition PC Windows 10 CD Key",
     "Age of Empires IV Anniversary Edition", None, "GLOBAL"),
    ("Age of Empires II: Definitive Edition XBOX One / Xbox Series X|S CD Key",
     "Age of Empires II: Definitive Edition", "xbox", "GLOBAL"),
    ("Sea of Thieves: 2024 Edition XBOX One / Xbox Series X|S / Windows 10 CD Key",
     "Sea of Thieves: 2024 Edition", "xbox", "GLOBAL"),
    ("Forza Horizon 5 XBOX One / Series X|S / Windows 10 PC CD Key",
     "Forza Horizon 5", "xbox", "GLOBAL"),
    ("Halo Infinite XBOX One / XBOX Series X|S / Windows 10 PC CD Key",
     "Halo Infinite", "xbox", "GLOBAL"),
    # A Cyrillic "С" in "СD".
    ("HELLDIVERS Digital Deluxe Edition PC Steam СD Key",
     "HELLDIVERS Digital Deluxe Edition", "steam", "GLOBAL"),
])
def test_foxngame_name_drops_store_and_region_words(title, name, drm, region):
    data = {"Id": 7, "Name": title, "PriceValue": 99.9, "InStock": True,
            "ShortDescription": "Tüm bölgelerde (Global) etkinleştirilebilir" if region == "GLOBAL"
            else "Türkiye hesaplarında etkinleştirilebilir"}
    escaped = json.dumps(data).replace('"', "&#34;")
    [p] = PROFILES["foxngame"].parse_page(
        "https://www.foxngame.com/x", f'<div data-ng-init="product7 = {escaped};"></div>'
    )
    assert (p.name, p.region) == (name, region)
    if drm:
        assert p.drm == drm


def test_tiriniti_tr_key():
    html = crumbs("Ana Sayfa", "Tüm Oyunlar", "V-Rally 4 Steam Key") + ld(
        {"@type": "Product", "name": "V-Rally 4 Steam Key", "sku": "TIR-35196",
         "offers": [{"@type": "Offer", "priceSpecification": [{"price": "420.00", "priceCurrency": "TRY"}],
                     "availability": "https://schema.org/InStock"}]}
    ) + "<p>oyunu kendi Steam hesabınıza kalıcı olarak ekleyin. Türkiye'de etkinleştirilebilir.</p>"
    p = parse("tiriniti", html)
    assert (p.skip, p.name, p.price, p.region) == (None, "V-Rally 4", Decimal("420.00"), "TR")


# ── foreign stores ─────────────────────────────────────────────────────

EU_LIST = ("Austria, Belgium, Bulgaria, Croatia, Cyprus, Czech Republic, Denmark, Estonia, Finland, "
           "France, Germany, Greece, Hungary, Ireland, Italy, Latvia, Lithuania, Luxembourg, Malta, "
           "Netherlands, Poland, Portugal, Romania, Slovakia, Slovenia, Spain, Sweden")


def test_gamersgate_region_from_country_list():
    html = ld({"@type": "Product", "name": "Solar Ash", "sku": "18345558",
               "offers": {"price": "36.99", "priceCurrency": "EUR", "availability": "InStock"}}) + (
        f"<dl><dt>DRM</dt><dd>Steam</dd><dt>Platform</dt><dd>PC</dd></dl>"
        f"<p>Activates in Germany</p><dt>Regions</dt><dd>{EU_LIST}, Turkey, United States</dd><p>end</p>"
    )
    p = parse("gamersgate", html)
    assert (p.skip, p.drm, p.region, p.price) == (None, "steam", "GLOBAL", Decimal("36.99"))


def gamersgate_sale_page(full: str, shown: str, price: str = "2.36") -> str:
    # live: Doomies after the age check, 2026-12-11
    return ld({"@type": "Product", "name": "Doomies", "sku": "23459870",
               "offers": {"price": price, "priceCurrency": "EUR", "availability": "InStock"}}) + (
        '<div class="catalog-item--price"> <div class="catalog-item--full-price">'
        f"&#8364;{full}</div> <span>&#8364;{shown}</span> </div>"
        "<dt>DRM</dt><dd>Steam</dd><p>Activates in Germany</p>"
    )


def test_gamersgate_page_reads_the_full_price_next_to_the_sale_price():
    p = parse("gamersgate", gamersgate_sale_page("5.89", "2.36"))
    assert (p.price, p.original_price) == (Decimal("2.36"), Decimal("5.89"))


def test_gamersgate_full_price_of_another_box_is_not_taken():
    # A price box whose sale price is not the product's own (another card).
    assert parse("gamersgate", gamersgate_sale_page("19.99", "9.99")).original_price is None


def test_gamersgate_not_activating_in_germany_is_skipped():
    html = ld({"@type": "Product", "name": "X", "offers": {"price": "9.99", "priceCurrency": "EUR"}}) + (
        "<dt>DRM</dt><dd>Steam</dd><p>Does not activate in Germany</p>"
    )
    assert parse("gamersgate", html).skip == "does not activate in Germany"


def test_indiegala_region_locked_dlc():
    html = ld({"@type": "Product", "name": "The Evil Within: Season Pass", "sku": "store_268050",
               "offers": {"price": "5.79", "priceCurrency": "EUR", "availability": "InStock"}}) + (
        "<span>Steam Key</span><span>DLC</span><p>Region locked product</p>"
        "<p>The Evil Within: Season Pass</p><p>is provided via</p><p>Steam Key</p><p>.</p>"
    )
    p = parse("indiegala", html)
    assert (p.skip, p.drm, p.region, p.product_type) == (None, "steam", "EU", "dlc")


def test_indiegala_drm_free_is_skipped():
    html = ld({"@type": "Product", "name": "Magical Girl", "offers": {"price": "16.96", "priceCurrency": "EUR"}}) + (
        "<p>is provided via</p><p>DRM-Free Download</p><p>x</p>"
    )
    assert parse("indiegala", html).skip == "DRM-free download (no key)"


def test_dlgamer_worldwide_out_of_stock():
    html = ld({"@type": "Product", "name": "New Arc Line", "sku": "DL1078",
               "offers": {"price": "24.99", "priceCurrency": "EUR", "availability": "https://schema.org/OutOfStock"}}) + (
        "<p>Can be activated worldwide</p><span>Activation:</span><span>Steam</span><span>Availability</span>"
    )
    p = parse("dlgamer", html)
    assert (p.skip, p.region, p.drm, p.in_stock) == (None, "GLOBAL", "steam", False)


def test_instant_gaming_region_from_name():
    html = (
        '<h1>Grand Theft Auto VI - PS5</h1>'
        '<meta itemprop="name" content="Grand Theft Auto VI - Europe" />'
        '<meta itemprop="sku" content="15506" />'
        '<meta itemprop="gamePlatform" content="PlayStation Store" />'
        '<meta itemprop="availability" content="http://schema.org/InStock" />'
        '<meta itemprop="priceCurrency" content="EUR" />'
        '<meta itemprop="price" content="68.99" data-price-eur="68.99" />'
    )
    p = parse("instant-gaming", html)
    assert (p.skip, p.name, p.drm, p.region, p.price) == (None, "Grand Theft Auto VI", "psn", "EU", Decimal("68.99"))


@pytest.mark.parametrize(("listed", "name", "region"), [
    ("ARC Raiders - Europe & USA & Canada", "ARC Raiders", "EU"),
    ("Commandos: Origins - Europe & USA & Canada", "Commandos: Origins", "EU"),
    ("Game - USA & Canada", "Game", "US"),
    ("Dead by Daylight - Chucky - Europe", "Dead by Daylight - Chucky", "EU"),
    ("Atomic Heart - Ultimate Edition", "Atomic Heart - Ultimate Edition", "EU"),
])
def test_instant_gaming_region_list_in_name(listed, name, region):
    html = (
        f'<h1>{listed} - PC - Steam</h1><meta itemprop="name" content="{listed}" />'
        '<meta itemprop="gamePlatform" content="Steam" /><meta itemprop="price" content="5.00" />'
        '<meta itemprop="priceCurrency" content="EUR" />'
    )
    p = parse("instant-gaming", html)
    assert (p.skip, p.name, p.region) == (None, name, region)


def test_instant_gaming_other_market_is_skipped():
    html = (
        '<h1>Game - PC - Steam</h1><meta itemprop="name" content="Game - Latin America" />'
        '<meta itemprop="gamePlatform" content="Steam" /><meta itemprop="price" content="5.00" />'
        '<meta itemprop="priceCurrency" content="EUR" />'
    )
    assert parse("instant-gaming", html).skip == "region unknown or not sold here"


def test_etail_discount_from_aggregate_offer():
    html = (
        '<meta property="og:title" content="Buy Outbreak Island PC Steam Game Code - Best Price | eTail" />'
        '<meta itemprop="name" content="Outbreak Island" />'
        '<div itemprop="offers" itemscope><del class="discount">€14.99</del><span>€12.53</span>'
        '<meta itemprop="lowPrice" content="12.53" /><meta itemprop="priceCurrency" content="EUR" />'
        '<meta itemprop="availability" content="https://schema.org/InStock"></div>'
        "<h3>Activation on Steam</h3><p>1)</p>"
    )
    p = parse("etail", html)
    assert (p.skip, p.price, p.original_price, p.drm, p.region) == (
        None, Decimal("12.53"), Decimal("14.99"), "steam", "EU",
    )


def test_playerland_uses_page_state_for_countries_price_and_steam_id():
    eu = ["at", "be", "bg", "hr", "cy", "cz", "dk", "ee", "fi", "fr", "de", "gr", "hu", "ie", "it",
          "lv", "lt", "lu", "mt", "nl", "pl", "pt", "ro", "sk", "si", "es", "se"]
    product = {"name": 4, "countries": 5, "price_eu": 6, "price_recommended_eu": 7, "qty_eu": 8,
               "unsellable_eu": 9, "steam_id": 10, "product_type": 11}
    # devalue: arrays hold indices into the flat list, like objects do.
    flat = [{"pinia": 1}, {"detail": 2}, {"product": 3}, product, "Bionic Commando",
            list(range(12, 12 + len(eu))), 899, 999, 299, False, 21680, "Port", *eu]
    html = ld(
        {"@type": "Product", "name": "Bionic Commando: Re-Armed - Steam",
         "additionalProperty": [{"name": "Platform", "value": "PC"}, {"name": "Store", "value": "Steam"}],
         "offers": {"price": "8.99", "priceCurrency": "EUR", "availability": "InStock"}}
    ) + f'<script type="application/json" id="__NUXT_DATA__">{json.dumps(flat)}</script>'
    p = parse("playerland", html)
    assert (p.skip, p.name, p.price, p.original_price, p.region, p.app_id, p.in_stock) == (
        None, "Bionic Commando: Re-Armed", Decimal("8.99"), Decimal("9.99"), "EU", "21680", True,
    )


def test_playerland_without_page_state_is_skipped():
    html = ld({"@type": "Product", "name": "X - Steam", "offers": {"price": "8.99", "priceCurrency": "EUR"}})
    assert parse("playerland", html).skip == "no page state (countries unknown)"


# ── Shopify stores ─────────────────────────────────────────────────────


def shopify(title: str, *, kind: str = "Games", price: str = "3.61", tags=()) -> dict:
    return {"id": 1, "title": title, "handle": "h", "product_type": kind, "tags": list(tags),
            "variants": [{"price": price, "compare_at_price": None, "available": True}], "images": []}


@pytest.mark.parametrize(
    ("slug", "title", "kind", "name", "region", "drm", "skip"),
    [
        ("royalcdkeys", "Pikuniku EU PC Steam CD Key", "Games", "Pikuniku", "EU", "steam", None),
        ("royalcdkeys", "Miraculous: Rise of the Sphinx EU Nintendo Switch CD Key", "Games",
         "Miraculous: Rise of the Sphinx", "EU", "nintendo", None),
        ("royalcdkeys", "Among Us PC Steam CD Key", "Games", "Among Us", None, "steam",
         "region unknown or not sold here"),
        ("royalcdkeys", "Homeworld Remastered Collection ASIA Steam Gift", "Games",
         "Homeworld Remastered Collection", None, "steam", "region unknown or not sold here"),
        ("royalcdkeys", "THE GAME OF LIFE 2 EU PC Steam Altergift", "Games",
         "THE GAME OF LIFE 2", "EU", "steam", None),
        ("royalcdkeys", "Spelunky 2 Steam Account", "Games", None, None, None,
         "not a key (account or service)"),
        ("premiumcdkeys", "PEAK Steam (PC) - Steam CD Key - GLOBAL", "Steam Games", "PEAK", "GLOBAL", "steam", None),
        ("premiumcdkeys", "Tales of Berseria Steam (PC) - Steam CD Key - EUROPE", "Steam Games",
         "Tales of Berseria", "EU", "steam", None),
        ("premiumcdkeys", "MS Office Professional Plus 2024 PC LTSC Key", "Microsoft Office", None, None, None,
         "product type microsoft office"),
    ],
)
def test_shopify_titles(slug, title, kind, name, region, drm, skip):
    profile = PROFILES[slug]
    [p] = profile.parse_shopify(shopify(title, kind=kind), profile.base_url)
    assert p.skip == skip
    if skip is None:
        assert (p.name, p.region, p.drm, p.currency) == (name, region, drm, "USD")
    assert p.url == f"{profile.base_url}/products/h"


def test_fetch_result_text_handles_declared_charset_and_gzip():
    import gzip

    from app.crawlers.catalog.discovery import FetchResult

    assert FetchResult("u", 200, "Oyun Ürünü ™".encode()).text() == "Oyun Ürünü ™"
    assert FetchResult("u", 200, "Öğrenci".encode("cp1254"), encoding="windows-1254").text() == "Öğrenci"
    assert FetchResult("u", 200, gzip.compress(b"<urlset/>")).text() == "<urlset/>"
    assert FetchResult("u", 200, b"\xff", encoding="no-such-charset").text() == "�"


def test_royal_altergift_is_a_gift():
    profile = PROFILES["royalcdkeys"]
    [p] = profile.parse_shopify(shopify("THE GAME OF LIFE 2 EU PC Steam Altergift"), profile.base_url)
    assert (p.offer_type, p.region) == ("gift", "EU")


def test_gamersgate_age_check_page_is_told_apart_from_its_popup():
    product = ld({"@type": "Product", "name": "Solar Ash",
                  "offers": {"price": "36.99", "priceCurrency": "EUR", "availability": "InStock"}})
    popup = '<form action="/checkage/" method="POST" class="check-age-form" id="check-age-form" data-popup="1">'
    page = product + popup + (
        "<dt>DRM</dt><dd>Steam</dd><p>Activates in Germany</p>"
        f"<dt>Regions</dt><dd>{EU_LIST}</dd><p>end</p>"
    )
    assert parse("gamersgate", page).skip is None
    gate = '<h1>Planet Assault</h1><form action="/checkage/" method="POST" class="check-age-form" id="check-age-form" data-popup="">'
    assert parse("gamersgate", gate).skip == "age check page (no price shown)"


GG_LISTING = "https://www.gamersgate.com/api/games/?activations={}&sort=alphabetically&per_page=90&page=1"


def test_gamersgate_listing_page_reads_every_entry():
    # From a German address a mature game's page is the birth-date form;
    # the listing still prices it (live: Doomies, 2026-12-11).
    body = json.dumps({"number_of_pages": 1, "catalog": [
        {"id": 23459997, "name": "Doomies", "link": "/product/doomies/", "raw_price": "8.49",
         "baseprice": "&#8364; 9.99", "currency_code": "EUR", "labels": {"discount": "-15%"},
         "is_available": True, "required_age": 18},
        {"id": 26406069, "name": "Cronos: Lazarus", "link": "/product/cronos-lazarus/", "raw_price": "9.99",
         "baseprice": "&#8364; 9.99", "currency_code": "EUR", "labels": {"dlc": "DLC"}, "is_available": True},
        {"id": 3, "name": "Blind Descent", "link": "/product/blind-descent/", "raw_price": "999.00",
         "baseprice": "&#8364; 999.00", "currency_code": "EUR", "labels": {}, "is_available": True},
    ]})
    rows = PROFILES["gamersgate"].parse_page(GG_LISTING.format(1), body)
    assert [(r.url, r.name, r.price, r.original_price, r.drm, r.region, r.product_type, r.skip) for r in rows] == [
        ("https://www.gamersgate.com/product/doomies/#listing", "Doomies", Decimal("8.49"), Decimal("9.99"),
         "steam", "EU", "game", None),
        ("https://www.gamersgate.com/product/cronos-lazarus/#listing", "Cronos: Lazarus", Decimal("9.99"), None,
         "steam", "EU", "dlc", None),
        ("https://www.gamersgate.com/product/blind-descent/#listing", "Blind Descent", Decimal("999.00"), None,
         "steam", "EU", "game", "placeholder price (999.00 EUR)"),
    ]
    gog = PROFILES["gamersgate"].parse_page(GG_LISTING.format(17), body)
    assert {r.drm for r in gog} == {"gog"}


def test_gamersgate_listing_fills_only_the_age_check():
    profile = PROFILES["gamersgate"]
    assert profile.is_listing(GG_LISTING.format(1))
    assert not profile.is_listing("https://www.gamersgate.com/product/doomies/")
    assert profile.listing_fills == ("age check page (no price shown)",)


def test_tiriniti_offline_account_is_not_a_key():
    html = crumbs("Ana Sayfa", "Tüm Oyunlar", "Home Sweet Home") + ld(
        {"@type": "Product", "name": "Home Sweet Home",
         "description": "Home Sweet Home anında teslim. Ödeme onaylanınca giriş bilgileri hesabınızda görünür.",
         "offers": [{"@type": "Offer", "priceSpecification": [{"price": "149.00", "priceCurrency": "TRY"}]}]}
    )
    assert parse("tiriniti", html).skip == "not a key (account or service)"


def test_dlgamer_downloadable_content_is_dlc():
    html = ld({"@type": "Product", "name": "New Cycle - Supporter Pack",
               "offers": {"price": "9.99", "priceCurrency": "EUR", "availability": "InStock"}}) + (
        "<p>Can be activated worldwide</p><span>Activation:</span><span>Steam</span>"
        "<dt>Downloadable content</dt><dd>Yes</dd><dt>Release date</dt>"
    )
    p = parse("dlgamer", html)
    assert (p.skip, p.product_type) == (None, "dlc")


@pytest.mark.parametrize(
    ("price", "skip"),
    [("999.00", "placeholder price (999.00 EUR)"), ("9999", "placeholder price (9999.00 EUR)"), ("249.99", None)],
)
def test_dlgamer_placeholder_price_of_an_unreleased_game(price, skip):
    """DLGamer lists "Blind Descent" (coming soon) as a pre-order at 999.00 EUR."""
    html = ld({"@type": "Product", "name": "Blind Descent",
               "offers": {"price": price, "priceCurrency": "EUR", "availability": "https://schema.org/PreOrder"}}) + (
        "<p>Can be activated worldwide</p><span>Activation:</span><span>Steam</span>"
    )
    assert parse("dlgamer", html).skip == skip


def test_try_price_of_999_is_a_real_price():
    html = ld({"@type": "Product", "name": "EA SPORTS FC 26 Steam Key",
               "offers": {"price": "999.00", "priceCurrency": "TRY", "availability": "InStock"}})
    assert base_product(read_page("https://x.test/p", html), currency="TRY").skip is None


def test_shopify_dlc_marker_segment():
    profile = PROFILES["premiumcdkeys"]
    [p] = profile.parse_shopify(
        shopify("Lies of P: Overture Steam - (DLC) - (PC) - Steam CD Key - GLOBAL"), profile.base_url
    )
    assert (p.name, p.product_type, p.region, p.skip) == ("Lies of P: Overture", "dlc", "GLOBAL", None)


def test_royal_rest_of_world_beats_a_global_tag():
    profile = PROFILES["royalcdkeys"]
    [p] = profile.parse_shopify(
        shopify("Age of Empires II: Definitive Edition RoW Steam CD Key", tags=["Global"]), profile.base_url
    )
    assert (p.name, p.region, p.skip) == (
        "Age of Empires II: Definitive Edition", None, "region unknown or not sold here",
    )


def test_royal_xbox_one_series_platform():
    profile = PROFILES["royalcdkeys"]
    [p] = profile.parse_shopify(shopify("Red Dead Redemption 2 EU Xbox One/Series CD Key"), profile.base_url)
    assert (p.name, p.region, p.drm) == ("Red Dead Redemption 2", "EU", "xbox")


@pytest.mark.parametrize(("price", "skip"), [("99.99", None), ("100.00", None),
                                             ("1627.20", "parked price (over 100 USD)")])
def test_shopify_parked_price_is_kept_out(price, skip):
    profile = PROFILES["premiumcdkeys"]
    [p] = profile.parse_shopify(
        shopify("Blast-off (PC) CD Key for STEAM - GLOBAL", price=price), profile.base_url
    )
    assert p.skip == skip


@pytest.mark.parametrize(
    ("title", "skip", "product_type", "drm"),
    [
        ("Almost There The Platformer Steam (PC) - Steam CD Key - Europe", None, "game", "steam"),
        ("Fall Guys - Coconut Milk Costume DLC (Xbox One, Xbox Series X/S) - Xbox Live Key GLOBAL",
         None, "dlc", "xbox"),
        ("Windows 10 Pro OEM Key GLOBAL", "product type ?", "game", "microsoft"),
        ("Fortnite - 1000 V-Bucks (Xbox) Xbox Live Key GLOBAL", "not a game key", "game", "xbox"),
    ],
)
def test_premium_empty_product_type_reads_the_title(title, skip, product_type, drm):
    profile = PROFILES["premiumcdkeys"]
    [p] = profile.parse_shopify(shopify(title, kind=""), profile.base_url)
    assert (p.skip, p.product_type, p.drm) == (skip, product_type, drm)


TIRINITI_RELATED = (
    '<section class="related products"><ul><li class="product">'
    '<div class="product-short-description">Xbox Game Pass for PC — Xbox anında teslim. '
    "Ödeme onaylanınca giriş bilgileri hesabınızda görünür. (Global)</div></li></ul></section>"
)


def test_tiriniti_key_is_not_judged_by_the_related_products():
    # The related-products strip lists accounts ("giriş bilgileri"); the key
    # page itself says nothing of the kind (live: Sims 4 Cottage Living).
    html = (
        crumbs("Ana Sayfa", "Tüm Oyunlar", "Behind the Frame Steam Key")
        + ld({"@type": "Product", "name": "Behind the Frame: The Finest Scenery Steam Key",
              "description": "Behind the Frame Steam Key Tiriniti güvencesiyle.",
              "offers": [{"@type": "Offer", "priceSpecification": [{"price": "89.00", "priceCurrency": "TRY"}]}]})
        + '<div class="summary entry-summary"><h1>Behind the Frame Steam Key</h1>'
        + "<p>Türkiye'de etkinleştirilebilir.</p></div>"
        + TIRINITI_RELATED
    )
    p = parse("tiriniti", html)
    assert (p.skip, p.region) == (None, "TR")


def test_tiriniti_name_drops_the_key_and_region_suffix():
    html = (
        crumbs("Ana Sayfa", "Tüm Oyunlar", "The Sims 4 Cottage Living")
        + ld({"@type": "Product", "name": "The Sims 4 Cottage Living EA App Key (Global)",
              "offers": [{"@type": "Offer", "priceSpecification": [{"price": "1870.00", "priceCurrency": "TRY"}]}]})
        + '<div class="summary entry-summary"><h1>The Sims 4 Cottage Living EA App Key (Global)</h1></div>'
        + TIRINITI_RELATED
    )
    p = parse("tiriniti", html)
    assert (p.skip, p.name, p.drm, p.region) == (None, "The Sims 4 Cottage Living", "ea", "GLOBAL")


def tiriniti_page(name: str, summary: str, price: str = "130.00") -> str:
    return (
        crumbs("Ana Sayfa", "Tüm Oyunlar", name)
        + ld({"@type": "Product", "name": name,
              "offers": [{"@type": "Offer", "priceSpecification": [{"price": price, "priceCurrency": "TRY"}]}]})
        + f'<div class="summary entry-summary"><h1>{name}</h1>{summary}</div>'
        + TIRINITI_RELATED
    )


@pytest.mark.parametrize(
    "summary",
    [
        # live: Bully: Scholarship Edition Steam Gift
        "<p>— oyun, Steam hediyesi olarak doğrudan sizin hesabınıza gönderilir. "
        "Türkiye hesaplarıyla uyumlu, Steam mağaza fiyatından uygun.</p>",
        # live: Fallout 3 Steam Key
        "<p>Anahtar Hindistan, BAE, Suudi Arabistan, Kuveyt, Bahreyn, Katar, Mısır ve Lübnan "
        "dışında her bölgede etkinleşir; Türkiye hesabında çalışır.</p>",
    ],
)
def test_tiriniti_works_on_turkish_accounts(summary):
    p = parse("tiriniti", tiriniti_page("Bully: Scholarship Edition Steam Gift", summary))
    assert (p.skip, p.region, p.name, p.drm) == (None, "TR", "Bully: Scholarship Edition", "steam")


def test_tiriniti_region_is_not_taken_from_the_related_products():
    # The product area names no region; the related strip says "(Global)"
    # (live: Call of Cthulhu Steam Key, 2026-12-11).
    summary = "<p>Steam platformu gerekir | Key olarak teslim edilir | Kodunuz hemen teslim edilir</p>"
    p = parse("tiriniti", tiriniti_page("Call of Cthulhu Steam Key", summary))
    assert p.skip == "region unknown or not sold here"


def test_tiriniti_xbox_game_accounts_are_not_keys():
    # live: Diablo 2 Resurrected Xbox, category "Xbox Oyun Hesapları"
    summary = (
        '<a href="/kategori/xbox-oyun-hesaplari/">Xbox Oyun Hesapları</a>'
        "<p>Platform : Xbox One, Xbox Series X, Xbox Series S</p>"
    )
    p = parse("tiriniti", tiriniti_page("Diablo 2 Resurrected Xbox One Series X|S", summary))
    assert p.skip == "not a key (account or service)"


def test_tiriniti_account_is_still_read_from_the_product_area():
    html = (
        crumbs("Ana Sayfa", "Tüm Oyunlar", "Serious Sam 3: BFE")
        + ld({"@type": "Product", "name": "Serious Sam 3: BFE",
              "offers": [{"@type": "Offer", "priceSpecification": [{"price": "99.00", "priceCurrency": "TRY"}]}]})
        + '<div class="summary entry-summary"><h1>Serious Sam 3: BFE</h1></div>'
        + "<div class=\"woocommerce-tabs\"><p>“Steam” hesabı olarak teslim edilir.</p></div>"
        + TIRINITI_RELATED
    )
    assert parse("tiriniti", html).skip == "not a key (account or service)"


def test_tiriniti_account_named_only_in_the_delivery_notes():
    html = crumbs("Ana Sayfa", "Tüm Oyunlar", "Apewar") + ld(
        {"@type": "Product", "name": "Apewar", "description": "Apewar bir strateji oyunudur.",
         "offers": [{"@type": "Offer", "priceSpecification": [{"price": "275.00", "priceCurrency": "TRY"}]}]}
    ) + "<p>“Steam” hesabı olarak teslim edilir. Bilgileri değişmez.</p>"
    assert parse("tiriniti", html).skip == "not a key (account or service)"


@pytest.mark.parametrize(
    ("title", "name", "region"),
    [
        ("Cities: Skylines - New Player Bundle (PC) CD Key for STEAM - GLOBAL",
         "Cities: Skylines - New Player Bundle", "GLOBAL"),
        ("Gears of War - Ultimate Edition (Xbox One, Xbox Series X/S) - Xbox Live Key GLOBAL",
         "Gears of War - Ultimate Edition", "GLOBAL"),
        ("Call of Duty 2 Steam CD Key GLOBAL", "Call of Duty 2", "GLOBAL"),
        ("The Adventure Pals Steam Key EUROPE", "The Adventure Pals", "EU"),
        ("2K Ball N’ Brawl Bundle Steam (PC) - Steam CD Key - (Europe)", "2K Ball N’ Brawl Bundle", "EU"),
        ("PEAK Steam (PC) - Steam CD Key - GLOBAL", "PEAK", "GLOBAL"),
        ("Blast-off (PC) CD Key for STEAM - GLOBAL", "Blast-off", "GLOBAL"),
        ("Homeworld Remastered Collection ASIA Steam Gift", "Homeworld Remastered Collection", None),
        ("Metro Exodus - Steam CD Key - RU", "Metro Exodus", None),
        ("Code Vein Steam Key EUROPE", "Code Vein", "EU"),
        ("Age of Empires II: Definitive Edition RoW Steam CD Key", "Age of Empires II: Definitive Edition", None),
        ("Mortal Kombat 1 (PC) - Steam Key EU/NA", "Mortal Kombat 1", "EU"),
        ("Motorsport Manager US/EU Steam CD Key", "Motorsport Manager", "EU"),
        ("Balatro Steam (PC) - Steam CD Key - RU/CIS", "Balatro", None),
        ("Metro Awakening Steam (PC) - (VR) - Steam CD Key - Global", "Metro Awakening", "GLOBAL"),
        ("Metaphor: ReFantazio Steam (PC) - (Base Game) - Steam CD Key - (Global)",
         "Metaphor: ReFantazio", "GLOBAL"),
        ("Soul Wargame Steam PC - Steam CD Key - GLOBAL", "Soul Wargame", "GLOBAL"),
        ("Tropico 4: Steam Special Edition Steam (PC) - Steam CD Key - GLOBAL",
         "Tropico 4: Steam Special Edition", "GLOBAL"),
    ],
)
def test_shopify_title_keeps_every_name_part(title, name, region):
    profile = PROFILES["premiumcdkeys"]
    [p] = profile.parse_shopify(shopify(title), profile.base_url)
    assert (p.name, p.region) == (name, region)
