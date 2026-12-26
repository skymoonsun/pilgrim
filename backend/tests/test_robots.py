"""``fetch_options.respect_robots_txt`` (no network: the fetch is faked)."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.exceptions import RobotsDisallowedError
from app.crawlers import robots
from app.crawlers.factory import prepare_fetch_options
from app.models.enums import ScraperProfile

_ON = {"respect_robots_txt": True}
_RULES = (
    b"User-agent: *\nDisallow: /private\n\nUser-agent: Pilgrim\nDisallow: /search\n"
)


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    robots.clear_robots_cache()
    yield
    robots.clear_robots_cache()


def _serve(monkeypatch: pytest.MonkeyPatch, answer: Any) -> list[str]:
    """Fake the robots.txt fetch; returns the list of requested URLs."""
    requested: list[str] = []

    async def fake_fetch(_fetcher: Any, url: str, **_kw: Any) -> Any:
        requested.append(url)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(robots, "create_fetcher", lambda *_a, **_k: object())
    monkeypatch.setattr(robots, "fetch_off_loop", fake_fetch)
    return requested


async def _check(url: str, options: dict[str, Any] | None = None, **kw: Any) -> None:
    await robots.ensure_robots_allowed(
        url, _ON if options is None else options, user_agent="Pilgrim", **kw
    )


async def test_the_check_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    requested = _serve(
        monkeypatch, SimpleNamespace(status=200, body=b"User-agent: *\nDisallow: /")
    )
    await _check("https://example.com/a", {})
    await _check("https://example.com/a", {"respect_robots_txt": False})
    assert requested == []


async def test_own_group_wins_and_the_file_is_read_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = _serve(monkeypatch, SimpleNamespace(status=200, body=_RULES))
    await _check("https://example.com/news")
    await _check("https://example.com/private")
    with pytest.raises(RobotsDisallowedError, match="disallowed for Pilgrim"):
        await _check("https://example.com/search?q=x")
    assert requested == ["https://example.com/robots.txt"]


async def test_a_missing_file_allows_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, SimpleNamespace(status=404, body=b"Disallow: /"))
    await _check("https://example.com/search")


@pytest.mark.parametrize(
    "answer", [SimpleNamespace(status=503, body=b""), ConnectionError("down")]
)
async def test_an_unreachable_file_blocks_and_is_retried_soon(
    monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    requested = _serve(monkeypatch, answer)
    now = 1000.0
    with pytest.raises(RobotsDisallowedError, match="unreachable"):
        await _check("https://example.com/a", clock=lambda: now)
    now += robots.UNREACHABLE_TTL_SECONDS + 1
    with pytest.raises(RobotsDisallowedError):
        await _check("https://example.com/a", clock=lambda: now)
    assert len(requested) == 2


async def test_the_file_is_requested_with_the_configs_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = _serve(monkeypatch, SimpleNamespace(status=200, body=b""))
    used: list[dict[str, Any]] = []
    monkeypatch.setattr(
        robots, "create_fetcher", lambda _profile, options: used.append(options)
    )
    named = {
        **_ON,
        "impersonate": None,
        "stealthy_headers": False,
        "headers": {"user-agent": "ExampleBot/1.0", "Authorization": "secret"},
        "timeout": 60,
    }
    await _check("https://example.com/a", named)
    await _check("https://example.com/b", named)
    await _check("https://example.com/a")

    assert len(requested) == 2  # one per identity
    assert used[0]["headers"] == {"user-agent": "ExampleBot/1.0"}
    assert used[0]["impersonate"] is None
    assert used[0]["stealthy_headers"] is False
    assert used[0]["timeout"] == 10
    assert "headers" not in used[1]


def test_the_option_never_reaches_scrapling() -> None:
    clean, dropped = prepare_fetch_options(
        ScraperProfile.FETCHER, {"respect_robots_txt": True, "timeout": 5}
    )
    assert clean == {"timeout": 5}
    assert dropped == []
