"""Opt-in ``robots.txt`` check for config-driven fetches.

A crawl configuration opts in with ``fetch_options.respect_robots_txt:
true``.  Before the page is fetched, the host's ``robots.txt`` is read
(cached per process for an hour) and matched against the
``PILGRIM_ROBOTS_USER_AGENT`` product token; a disallowed URL raises
:class:`~app.core.exceptions.RobotsDisallowedError` and is never requested.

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

#: origin → (expires_at, rules); ``None`` rules = unreachable, disallow all.
_cache: dict[str, tuple[float, Protego | None]] = {}


def clear_robots_cache() -> None:
    """Forget every cached ``robots.txt`` (test hook)."""
    _cache.clear()


def _body_text(response: Any) -> str:
    body = getattr(response, "body", b"") or b""
    return body if isinstance(body, str) else bytes(body).decode("utf-8", "replace")


async def _load_rules(origin: str) -> Protego | None:
    fetcher = create_fetcher(ScraperProfile.FETCHER, dict(_FETCH_OPTIONS))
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
    if not (fetch_options or {}).get(ROBOTS_OPTION):
        return
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    cached = _cache.get(origin)
    if cached is None or cached[0] <= clock():
        rules = await _load_rules(origin)
        ttl = UNREACHABLE_TTL_SECONDS if rules is None else CACHE_TTL_SECONDS
        if len(_cache) >= _MAX_CACHED_HOSTS:
            _cache.pop(next(iter(_cache)))
        _cache[origin] = (clock() + ttl, rules)
    else:
        rules = cached[1]
    if rules is None:
        raise RobotsDisallowedError(url, "robots.txt is unreachable")
    if not rules.can_fetch(url, user_agent):
        raise RobotsDisallowedError(url, f"disallowed for {user_agent}")
