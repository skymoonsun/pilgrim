"""Opt-in ``robots.txt`` check for config-driven fetches.

A crawl configuration opts in with ``fetch_options.respect_robots_txt:
true``.  Before the page is fetched, the host's ``robots.txt`` is read
(cached per process for an hour) and matched against the
``PILGRIM_ROBOTS_USER_AGENT`` product token; a disallowed URL raises
:class:`~app.core.exceptions.RobotsDisallowedError` and is never requested.

The file is requested with the configuration's own client identity (its
``User-Agent`` header, ``impersonate`` and ``stealthy_headers``), so a
crawler that names itself does so for ``robots.txt`` too.  Other headers are
not sent: they may carry credentials.

Unavailable files follow RFC 9309 (section 2.3.1): a 4xx answer means the
site sets no rules, while a 5xx answer or a network error means "assume
everything is disallowed" for now, which is cached only briefly.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from protego import Protego

from app.core.exceptions import RobotsDisallowedError
from app.crawlers.factory import create_fetcher, fetch_off_loop
from app.models.enums import ScraperProfile

logger = logging.getLogger(__name__)

ROBOTS_OPTION = "respect_robots_txt"
CACHE_TTL_SECONDS = 3600.0
UNREACHABLE_TTL_SECONDS = 300.0
_MAX_CACHED_HOSTS = 1024
_FETCH_OPTIONS = {"timeout": 10, "retries": 1, "follow_redirects": True}

_IDENTITY_KEYS = ("impersonate", "stealthy_headers")

#: (origin, client identity) → (expires_at, rules); ``None`` rules =
#: unreachable, disallow all.
_cache: dict[tuple[str, str], tuple[float, Protego | None]] = {}


def clear_robots_cache() -> None:
    """Forget every cached ``robots.txt`` (test hook)."""
    _cache.clear()


def _body_text(response: Any) -> str:
    body = getattr(response, "body", b"") or b""
    return body if isinstance(body, str) else bytes(body).decode("utf-8", "replace")


def _client_identity(fetch_options: dict[str, Any]) -> dict[str, Any]:
    """The part of *fetch_options* that decides who the site sees."""
    identity = {
        key: fetch_options[key] for key in _IDENTITY_KEYS if key in fetch_options
    }
    headers = fetch_options.get("headers")
    if isinstance(headers, dict):
        agent = {k: v for k, v in headers.items() if str(k).lower() == "user-agent"}
        if agent:
            identity["headers"] = agent
    return identity


async def _load_rules(origin: str, identity: dict[str, Any]) -> Protego | None:
    fetcher = create_fetcher(ScraperProfile.FETCHER, {**_FETCH_OPTIONS, **identity})
    try:
        response = await fetch_off_loop(fetcher, f"{origin}/robots.txt")
    except Exception as exc:
        logger.warning("robots.txt of %s is unreachable: %s", origin, exc)
        return None
    status = int(getattr(response, "status", 0) or 0)
    if 200 <= status < 300:
        return Protego.parse(_body_text(response))
    if 400 <= status < 500:
        return Protego.parse("")
    logger.warning("robots.txt of %s answered HTTP %s", origin, status)
    return None


async def ensure_robots_allowed(
    url: str,
    fetch_options: dict[str, Any] | None,
    *,
    user_agent: str,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Raise ``RobotsDisallowedError`` when an opted-in *url* is off limits."""
    if not fetch_options or not fetch_options.get(ROBOTS_OPTION):
        return
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    identity = _client_identity(fetch_options)
    cache_key = (origin, repr(sorted(identity.items())))
    cached = _cache.get(cache_key)
    if cached is None or cached[0] <= clock():
        rules = await _load_rules(origin, identity)
        ttl = UNREACHABLE_TTL_SECONDS if rules is None else CACHE_TTL_SECONDS
        if len(_cache) >= _MAX_CACHED_HOSTS:
            _cache.pop(next(iter(_cache)))
        _cache[cache_key] = (clock() + ttl, rules)
    else:
        rules = cached[1]
    if rules is None:
        raise RobotsDisallowedError(url, "robots.txt is unreachable")
    if not rules.can_fetch(url, user_agent):
        raise RobotsDisallowedError(url, f"disallowed for {user_agent}")
