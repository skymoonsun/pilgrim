"""The catalog fetch: one store's polite requests, and a form gate answered once.

The fetcher is a fake; nothing goes to the network.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

import app.crawlers.factory as factory
import app.services.catalog_service as service
from app.crawlers.catalog.discovery import SitemapDiscovery
from app.crawlers.catalog.gate import FormGate
from app.crawlers.catalog.profiles import PROFILES, StoreProfile

BASE = "https://shop.test"
GATED = (
    b'<html><meta name="csrf-token" content="tok123"><form id="age-form"></form></html>'
)
OPEN = b"<html><h1>Game</h1><span>9.99</span></html>"

GATE = FormGate(
    marker=re.compile(rb'id="age-form"'),
    action=f"{BASE}/checkage/",
    fields=(("age_year", "1990"), ("type", "check")),
    csrf_meta="csrf-token",
)


def profile(gate: FormGate | None = GATE) -> StoreProfile:
    return StoreProfile(
        slug="gated",
        name="Gated",
        base_url=BASE,
        currency="EUR",
        discovery=SitemapDiscovery(urls=(f"{BASE}/sitemap.xml",)),
        gate=gate,
    )


@dataclass
class FakeFetcher:
    """Answers like a store that keeps the answer in a session cookie."""

    post_status: int = 200
    calls: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def get(self, url: str, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(("get", url, kwargs))
        cookies = kwargs.get("cookies") or {}
        body = OPEN if cookies.get("sessionid") == "s1" else GATED
        return SimpleNamespace(
            body=body, status=200, cookies={"csrftoken": "c1"}, encoding="utf-8"
        )

    def post(self, url: str, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(("post", url, kwargs))
        cookies = {"sessionid": "s1"} if self.post_status == 200 else {}
        return SimpleNamespace(
            body=b'{"full_years": 36}',
            status=self.post_status,
            cookies=cookies,
            encoding="utf-8",
        )


@pytest.fixture
def fetcher(monkeypatch) -> FakeFetcher:
    fake = FakeFetcher()
    monkeypatch.setattr(factory, "create_fetcher", lambda _profile, _options: fake)
    service._VISITS.clear()
    yield fake
    service._VISITS.clear()


async def test_gated_page_is_answered_once_and_read_again(fetcher):
    fetch = service.scrapling_fetch(profile(), 0)
    result = await fetch(f"{BASE}/p/1")
    assert result.body == OPEN
    assert [(method, url) for method, url, _ in fetcher.calls] == [
        ("get", f"{BASE}/p/1"),
        ("post", f"{BASE}/checkage/"),
        ("get", f"{BASE}/p/1"),
    ]
    post = fetcher.calls[1][2]
    assert post["data"] == {"age_year": "1990", "type": "check"}
    assert post["headers"]["X-CSRFToken"] == "tok123"
    assert post["headers"]["Referer"] == f"{BASE}/p/1"
    assert post["cookies"] == {"csrftoken": "c1"}
    assert fetcher.calls[2][2]["cookies"] == {"csrftoken": "c1", "sessionid": "s1"}


async def test_the_answer_lasts_into_the_next_tick(fetcher):
    await service.scrapling_fetch(profile(), 0)(f"{BASE}/p/1")
    fetcher.calls.clear()
    result = await service.scrapling_fetch(profile(), 0)(f"{BASE}/p/2")
    assert result.body == OPEN
    assert [(method, url) for method, url, _ in fetcher.calls] == [
        ("get", f"{BASE}/p/2")
    ]
    assert fetcher.calls[0][2]["cookies"]["sessionid"] == "s1"


async def test_a_refused_answer_is_not_repeated_on_every_page(fetcher):
    fetcher.post_status = 403
    fetch = service.scrapling_fetch(profile(), 0)
    first = await fetch(f"{BASE}/p/1")
    second = await fetch(f"{BASE}/p/2")
    assert first.body == GATED and second.body == GATED
    assert [method for method, _, _ in fetcher.calls] == ["get", "post", "get"]


async def test_cookies_stay_on_the_gate_host(fetcher):
    fetch = service.scrapling_fetch(profile(), 0)
    await fetch(f"{BASE}/p/1")
    fetcher.calls.clear()
    await fetch("https://cdn.example/feed.xml")
    assert "cookies" not in fetcher.calls[0][2]


async def test_a_store_without_a_gate_keeps_no_cookies(fetcher):
    fetch = service.scrapling_fetch(profile(gate=None), 0)
    first = await fetch(f"{BASE}/p/1")
    await fetch(f"{BASE}/p/2")
    assert first.body == GATED
    assert [method for method, _, _ in fetcher.calls] == ["get", "get"]
    assert all("cookies" not in kwargs for _, _, kwargs in fetcher.calls)


def test_gamersgate_answers_its_birth_date_form():
    gate = PROFILES["gamersgate"].gate
    assert gate is not None
    assert gate.action == "https://www.gamersgate.com/checkage/"
    assert dict(gate.fields) == {
        "age_year": "1990",
        "age_month": "1",
        "age_day": "1",
        "type": "check",
    }
    page = (
        b'<meta name="csrf-token" content="abc">'
        b'<form action="/checkage/" id="check-age-form" data-popup="">'
    )
    popup = b'<form action="/checkage/" id="check-age-form" data-popup="1">'
    assert gate.shows(page) and not gate.shows(popup)
    assert gate.csrf_token(page) == "abc"
