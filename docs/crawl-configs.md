# Crawl Configurations Guide

Crawl Configurations are the core concept in Pilgrim. A configuration defines **how** to scrape a page — which fetcher to use, what data to extract, and how to behave (rate limiting, headers, proxy). The **target URL** is provided separately at runtime.

## Table of Contents

- [Core Concepts](#core-concepts)
- [Creating a Configuration](#creating-a-configuration)
- [Extraction Spec Reference](#extraction-spec-reference)
- [Scraper Profiles](#scraper-profiles)
- [Fetch Options](#fetch-options)
- [Using a Configuration](#using-a-configuration)
- [Advanced Patterns](#advanced-patterns)
- [Examples](#examples)

---

## Core Concepts

```
CrawlConfiguration (stored in DB)
├── name                  → unique identifier
├── scraper_profile       → which Scrapling fetcher to use
├── extraction_spec       → CSS/XPath selectors for data extraction
├── fetch_options         → timeouts, impersonation, etc.
├── use_proxy             → whether to use proxy rotation
├── rotate_user_agent     → randomize User-Agent header
├── custom_headers        → additional HTTP headers
├── custom_delay          → delay between requests (seconds)
└── max_concurrent        → max parallel requests
```

A configuration is **URL-agnostic** — you define it once and reuse it with different URLs. For example, one config can scrape any listing page from the same site, because the HTML structure is consistent.

---

## Creating a Configuration

### Via API

```bash
curl -X POST http://localhost:8000/api/v1/crawl-configs/ \
  -H "Content-Type: application/json" \
  -d '{
    "name": "my-config",
    "scraper_profile": "fetcher",
    "extraction_spec": {
      "fields": {
        "title": {"selector": "h1::text", "type": "css"}
      }
    }
  }'
```

### Via Swagger UI

Open `http://localhost:8000/docs` and use the `POST /api/v1/crawl-configs/` endpoint.

### Via Seeds

Create a Python file in `backend/seeds/` with a version prefix:

```python
# backend/seeds/0002_my_new_config.py

async def run(session):
    from app.models.crawl_config import CrawlConfiguration
    from app.models.enums import ScraperProfile

    config = CrawlConfiguration(
        name="my-new-config",
        scraper_profile=ScraperProfile.FETCHER,
        extraction_spec={
            "fields": {
                "title": {"selector": "h1::text", "type": "css"}
            }
        },
    )
    session.add(config)
    await session.flush()
```

Then run: `make seed`

---

## Extraction Spec Reference

The `extraction_spec` field is a JSON object that tells the extraction engine what data to pull from the HTML response.

### Basic Structure

```json
{
  "fields": {
    "field_name": {
      "selector": "CSS or XPath expression",
      "type": "css" | "xpath",
      "multiple": false
    }
  }
}
```

### Field Options

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `selector` | string | — | CSS or XPath selector expression |
| `type` | string | `"css"` | Selector type: `"css"` or `"xpath"` |
| `multiple` | bool | `false` | If `true`, returns a list of all matches; if `false`, returns the first match |
| `children` | object | — | Nested fields for structured extraction (see [Nested Extraction](#nested-extraction)) |

### CSS Selector Syntax

Pilgrim uses Scrapling's CSS selector extensions:

```
h1::text                     → Text content of <h1>
a::attr(href)                → href attribute of <a>
p.price::text                → Text of <p class="price">
div#main h2::text            → Text of <h2> inside <div id="main">
ul > li::text                → Direct child <li> text
span.rate::attr(class)       → class attribute value
table tr:nth-child(2) td     → Second row cells
```

### XPath Selector Syntax

```
//h1/text()                  → Text of <h1>
//a/@href                    → href attribute
//div[@class='price']/text() → Text of <div class="price">
//table/tr[2]/td/text()      → Second row cell text
```

### Nested Extraction

For repeating elements (product cards, reviews, forum threads), use `children`.
One dict is built per matched element, so the values of a row stay together
even when a row lacks a field; parallel `multiple` lists would shift.

```json
{
  "fields": {
    "products": {
      "selector": "div.product-card",
      "multiple": true,
      "limit": 50,
      "children": {
        "id": {"selector": "./@data-id", "type": "xpath"},
        "name": {"selector": "h3::text"},
        "price": {"selector": ".price::text"},
        "url": {"selector": "a::attr(href)"}
      }
    }
  }
}
```

```json
{"products": [{"id": "42", "name": "Example", "price": "$5", "url": "/p/42"}]}
```

- The row selector (CSS or XPath) must match elements, so no `::text`.
- Child selectors run inside the row. XPath must be relative: `.//a/@href`, or `./@data-id` for the row's own attribute.
- `limit` caps the rows (default 200). Without `multiple` the result is the first row's dict, or `null`.
- One level only; `json_path` is not available inside `children`.

---

## Scraper Profiles

Each profile maps to a different Scrapling fetcher class:

| Profile | Class | Use Case | Requires Browser? |
|---------|-------|----------|-------------------|
| `fetcher` | `Fetcher` | Static HTML pages, APIs | No |
| `http_session` | `FetcherSession` | Session-based scraping (cookies persist) | No |
| `stealth` | `StealthyFetcher` | Anti-bot protected sites | Yes |
| `dynamic` | `StealthyFetcher` | JavaScript-rendered pages (SPA) | Yes |
| `spider` | Spider classes | Multi-page crawls | Depends |

> **scrapling >= 0.5 note:** the plain Playwright browser backend was removed
> upstream, so `stealth` and `dynamic` both run on the Patchright-based
> `StealthyFetcher` (scrapling's [migration guide](https://scrapling.readthedocs.io/en/latest/migrating-to-v0.5.html)).
> `dynamic` only remains as an alias so existing configs keep working.
> `fetch_options` are validated against the profile's request API — unknown
> keys are dropped with a warning instead of crashing the fetch, and
> `timeout` is documented in seconds (converted to milliseconds for browser
> profiles).

### When to Choose Which

- **`fetcher`** (default) — Start here. Works for most static sites. Fastest and lightest.
- **`http_session`** — When you need cookies to persist across requests (login flows, pagination with session state).
- **`stealth`** — When the target site uses Cloudflare, Imperva, or similar bot protection. Uses real browser fingerprints.
- **`dynamic`** — When critical content is loaded via JavaScript (React/Vue/Angular SPAs). Same Patchright engine as `stealth` (scrapling >= 0.5).
- **`spider`** — For multi-page crawls with link following. Define spider classes in `app/crawlers/spiders/`.

> **Important:** `stealth` and `dynamic` profiles only work in the **worker** container (which includes browser dependencies). The slim **API** container does not have these libraries.

---

## Fetch Options

The `fetch_options` field is a JSON object validated against the profile's
request API and forwarded to the Scrapling fetcher on every request
(scrapling >= 0.5 moved options out of fetcher constructors; Pilgrim's
factory applies them as request-level kwargs):

```json
{
  "timeout": 30,
  "stealthy_headers": true,
  "follow_redirects": true,
  "proxy_retries": 3
}
```

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `timeout` | int | 30 | Request timeout in seconds (for browser profiles Pilgrim converts it to scrapling's milliseconds) |
| `stealthy_headers` | bool | `true` | Use realistic browser headers |
| `follow_redirects` | bool | `true` | Follow HTTP redirects |
| `proxy_retries` | int | 3 | With `use_proxy: true` — max distinct proxies tried per fetch before falling back to a direct request (clamped to 1–5). **App-owned:** consumed by the worker (proxy rotation) and never forwarded to the Scrapling fetcher. See [Proxy Management Guide](proxy-management.md#proxy-rotation). |
| `respect_robots_txt` | bool | `false` | Read the site's `robots.txt` first (cached for an hour) and fail the job with `Blocked by robots.txt` when the URL is disallowed for `PILGRIM_ROBOTS_USER_AGENT` (default `Pilgrim`). A missing file allows everything; an unreachable one (5xx, network error) blocks. The file is requested with this config's own `impersonate`, `stealthy_headers` and `User-Agent` header, so a crawler that names itself (`{"impersonate": null, "stealthy_headers": false, "headers": {"User-Agent": "ExampleBot/1.0 (+https://example.com/bot)"}}`) does so here too. **App-owned.** |

Unknown keys for the chosen profile (e.g. `impersonate` on `stealth`,
`headless` on `fetcher`) are logged as warnings and ignored by the fetcher
factory instead of raising a `TypeError` mid-crawl.

---

## Using a Configuration

### Synchronous Scrape (Quick Test)

```bash
curl -X POST http://localhost:8000/api/v1/scrape/ \
  -H "Content-Type: application/json" \
  -d '{
    "config_id": "uuid-of-config",
    "url": "https://books.toscrape.com/"
  }'
```

Response:
```json
{
  "config_id": "uuid-of-config",
  "url": "https://books.toscrape.com/",
  "http_status": 200,
  "data": {
    "titles": ["A Light in the Attic", "Tipping the Velvet", ...],
    "prices": ["£51.77", "£53.74", ...]
  },
  "duration_ms": 342.5
}
```

> **Note:** Sync scraping runs in the API process. It's suitable for quick tests but blocks the request. For production workloads, use async jobs.

### Asynchronous Crawl Job (Production)

```bash
# 1. Enqueue a job
curl -X POST http://localhost:8000/api/v1/crawl/jobs \
  -H "Content-Type: application/json" \
  -d '{
    "config_id": "uuid-of-config",
    "url": "https://books.toscrape.com/",
    "queue": "crawl_default",
    "priority": 5
  }'

# Response: {"crawl_job_id": "job-uuid", "status": "queued"}

# 2. Poll for completion
curl http://localhost:8000/api/v1/crawl/jobs/job-uuid
```

The job runs in a Celery worker and writes results to the `crawl_job_results` table.

---

## Advanced Patterns

### Rate Limiting

```json
{
  "custom_delay": 2.0,
  "max_concurrent": 3
}
```

This adds a 2-second delay between requests and limits to 3 concurrent requests.

### Custom Headers

```json
{
  "custom_headers": {
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.google.com/"
  }
}
```

### Config Versioning

Updating a config via `PATCH` changes it in place. For auditable changes, consider:
1. Creating new configs with versioned names (`my-config-v2`)
2. Deactivating old configs (`is_active: false`)

---

## Examples

### E-commerce Product Listing

```json
{
  "name": "shop-product-listing",
  "scraper_profile": "fetcher",
  "extraction_spec": {
    "fields": {
      "product_names": {
        "selector": "h2.product-title a::text",
        "type": "css",
        "multiple": true
      },
      "prices": {
        "selector": "span.price::text",
        "type": "css",
        "multiple": true
      },
      "image_urls": {
        "selector": "img.product-image::attr(src)",
        "type": "css",
        "multiple": true
      },
      "next_page": {
        "selector": "a.pagination-next::attr(href)",
        "type": "css"
      }
    }
  },
  "custom_delay": 1.5,
  "rotate_user_agent": true
}
```

### News Headlines

```json
{
  "name": "news-headlines",
  "scraper_profile": "fetcher",
  "extraction_spec": {
    "fields": {
      "headlines": {
        "selector": "//h2[contains(@class,'headline')]/a/text()",
        "type": "xpath",
        "multiple": true
      },
      "urls": {
        "selector": "//h2[contains(@class,'headline')]/a/@href",
        "type": "xpath",
        "multiple": true
      },
      "timestamps": {
        "selector": "time::attr(datetime)",
        "type": "css",
        "multiple": true
      }
    }
  }
}
```

### JavaScript-Rendered SPA

```json
{
  "name": "spa-dashboard",
  "scraper_profile": "dynamic",
  "extraction_spec": {
    "fields": {
      "chart_data": {
        "selector": "div.chart-container::attr(data-values)",
        "type": "css"
      },
      "table_rows": {
        "selector": "table.data-table tbody tr td::text",
        "type": "css",
        "multiple": true
      }
    }
  },
  "fetch_options": {
    "timeout": 60
  }
}
```

> Remember: `dynamic` profile requires the **worker** container with browser dependencies.

### Trustpilot seller trust score (domain → score JSON)

Seed `0003_trustpilot_trust_score` registers the `trustpilot-trust-score` config. The
target URL is `https://www.trustpilot.com/review/<domain>`
(`app.services.trust_scores.trustpilot_review_url`). The page sits behind an AWS WAF bot
challenge — a plain `fetcher` gets a 403 interstitial — so the config uses the `stealth`
profile (needs the **worker** image with browser dependencies). The spec reads scores
from three tiers in precedence order — JSON-LD first (`ld_match` picks the `Product`
block and its `aggregateRating`), then the embedded `__NEXT_DATA__` `businessUnit`
(`*_nd` fallback fields), then DOM data-attributes (`*_css`, tolerant last resort) —
and `app.services.trust_scores.build_trust_scores()` turns the per-domain results into the
document c4game-core consumes (see `docs/examples/trustpilot-trust-scores.json`, captured
from real pages; unusable pages are listed under `failed`, never invented).

The only real-network test is double-gated:
`PILGRIM_RUN_INTEGRATION=1 PILGRIM_TRUSTPILOT_LIVE=1 pytest tests/test_trust_scores.py -k live`
(optional `PILGRIM_TRUSTPILOT_CHROME=/path/to/chrome`, `PILGRIM_TRUSTPILOT_DOMAIN=...`).

#### Weekly schedule & callback delivery (seed 0004)

`0004_trustpilot_trust_weekly` creates the `trustpilot-trust-scores-weekly` schedule
(`cron 0 4 * * 1`, UTC — Monday 04:00, a 7-day cadence) linked to the 0003 config, with
one URL target per domain from `PILGRIM_TRUSTPILOT_DOMAINS` (comma-separated, default
`kinguin.net`). The schedule rows inactive by default — and crawling is gated again at
trigger time: while `PILGRIM_RUN_TRUSTPILOT` is not `1`, both the Celery Beat poller and
the manual `POST /schedules/{id}/trigger` return zero jobs and leave the schedule's
tracking fields untouched (`trustpilot crawl gated — set PILGRIM_RUN_TRUSTPILOT=1 to
enable`). Delivery waits on a `CallbackConfig` with `field_mapping = {"transform":
"trust_scores"}` (mutually exclusive with the per-row field mapping), `batch_results =
False`, `POST` and exactly one header `X-Webhook-Secret: {{WEBHOOK_SECRET}}` — the
double-brace placeholder is stored literally in the DB and resolved from the environment
at dispatch time; unset/empty env drops the header (with a warning, the secret is never
logged). `PILGRIM_TRUST_CALLBACK_URL` empty (default) parks the callback as inactive.
`PILGRIM_TRUSTPILOT_STAGGER_SECONDS` (default 30) jitters each Trustpilot job 0-30 s
before its fetcher starts. The delivered payload is the trust document itself:
`source`, `scale`, `crawled_at` (ISO), `scores` keyed by domain (each with
`score`/`reviews`/`stars`/`name`/`url`), and the `failed` list.

#### ToS discipline & the degrade path

Trustpilot's terms allow limited automated reading — the collection is built to stay
inside it: **one request per merchant review page per run**, runs spaced **≥ 6 hours
apart** (a daily cadence is the safe default), `robots.txt`-respecting `stealth` fetch
with a real browser user-agent, and real scraping stays behind a feature gate
(`PILGRIM_RUN_TRUSTPILOT=1`-style env gating on the schedule that submits these jobs).
If Trustpilot refuses the traffic (WAF escalation, 403 walls, takedown), nothing breaks:
c4game-core's admin API keeps a **manual-entry fallback**
(`POST /api/admin/sellers/{id}/trust {score, count, url}`) so trust badges can be
maintained by hand until collection resumes — see the trust section in c4game-core's
README.
