"""Generic readers for product pages: JSON-LD, microdata, prices, availability.

Store profiles call these and add what only they know (platform, region,
which offer of several is the key...).  Everything here is pure (no I/O),
so it is tested on saved pages.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

logger = logging.getLogger(__name__)

_LD_BLOCK = re.compile(
    r"<script[^>]*type\s*=\s*[\"']?application/ld\+json[\"']?[^>]*>(.*?)</script>",
    re.S | re.I,
)
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _loads(block: str) -> Any:
    text = block.strip()
    if text.startswith("<!--"):
        text = text.removeprefix("<!--").removesuffix("-->").strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        # Raw newlines/tabs inside strings are common in hand-built JSON-LD.
        return json.loads(_CTRL.sub(" ", text), strict=False)
    except ValueError:
        return None


def json_ld_nodes(page_html: str) -> list[dict[str, Any]]:
    """Every object of every JSON-LD block, ``@graph`` members included."""
    nodes: list[dict[str, Any]] = []
    for block in _LD_BLOCK.findall(page_html):
        data = _loads(block)
        if data is None:
            continue
        stack: list[Any] = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(reversed(node))
            elif isinstance(node, dict):
                nodes.append(node)
                for value in node.values():
                    if isinstance(value, (dict, list)):
                        stack.append(value)
    return nodes


def _types(node: dict[str, Any]) -> set[str]:
    kind = node.get("@type")
    if isinstance(kind, str):
        return {kind}
    if isinstance(kind, list):
        return {k for k in kind if isinstance(k, str)}
    return set()


def ld_products(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Product-like nodes (Product, ProductGroup, VideoGame with offers)."""
    out = []
    for node in nodes:
        kinds = _types(node)
        if kinds & {"Product", "ProductGroup"} or (
            kinds & {"VideoGame", "SoftwareApplication"} and node.get("offers")
        ):
            out.append(node)
    return out


def ld_breadcrumbs(nodes: list[dict[str, Any]]) -> list[str]:
    """Names of the first BreadcrumbList, in order."""
    for node in nodes:
        if "BreadcrumbList" not in _types(node):
            continue
        items = node.get("itemListElement") or []
        if isinstance(items, dict):
            items = [items]
        ordered = sorted(
            (i for i in items if isinstance(i, dict)),
            key=lambda i: _int(i.get("position"), 0),
        )
        names = []
        for item in ordered:
            name = item.get("name")
            if name is None and isinstance(item.get("item"), dict):
                name = item["item"].get("name")
            if isinstance(name, str) and name.strip():
                names.append(html_lib.unescape(name.strip()))
        return names
    return []


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass
class Offer:
    price: Decimal | None
    currency: str | None
    in_stock: bool | None
    original_price: Decimal | None = None
    name: str | None = None
    url: str | None = None
    sku: str | None = None


def ld_offers(product: dict[str, Any]) -> list[Offer]:
    """The product's offers; an AggregateOffer gives one offer at ``lowPrice``."""
    raw = product.get("offers")
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    out: list[Offer] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kinds = _types(item)
        if "AggregateOffer" in kinds and item.get("offers"):
            nested = item["offers"]
            out.extend(ld_offers({"offers": nested}))
            continue
        spec = item.get("priceSpecification")
        if isinstance(spec, list):
            spec = spec[0] if spec else None
        if not isinstance(spec, dict):
            spec = {}
        price = parse_price(item.get("price"))
        if price is None and "AggregateOffer" in kinds:
            price = parse_price(item.get("lowPrice"))
        if price is None:
            price = parse_price(spec.get("price"))
        currency = item.get("priceCurrency")
        if not isinstance(currency, str):
            currency = spec.get("priceCurrency")
        out.append(
            Offer(
                price=price,
                currency=currency.strip().upper() if isinstance(currency, str) else None,
                in_stock=parse_availability(item.get("availability")),
                original_price=parse_price(item.get("highPrice"))
                if "AggregateOffer" in kinds
                else None,
                name=item.get("name") if isinstance(item.get("name"), str) else None,
                url=item.get("url") if isinstance(item.get("url"), str) else None,
                sku=str(item["sku"]) if item.get("sku") not in (None, "") else None,
            )
        )
    return out


_NUMBER = re.compile(r"\d[\d.,\s  ']*")


def parse_price(value: Any, *, decimal_comma: bool | None = None) -> Decimal | None:
    """A price from a number or a text such as ``"1.810,69 TL"`` / ``"€36.99"``.

    ``decimal_comma`` forces the separator reading (Turkish text prices);
    ``None`` guesses: the last of ``.``/``,`` is the decimal separator when
    both appear, a lone ``,`` with 1-2 digits after it is decimal, a lone
    ``.`` followed by exactly three digits more than once is thousands.
    Zero and negative values are returned as is (callers decide).
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value)).quantize(Decimal("0.01"))
        except InvalidOperation:
            return None
    if not isinstance(value, str):
        return None
    match = _NUMBER.search(value)
    if match is None:
        return None
    text = re.sub(r"[\s  ']", "", match.group(0)).rstrip(".,")
    if not text:
        return None
    if decimal_comma is True:
        text = text.replace(".", "").replace(",", ".")
    elif decimal_comma is False:
        text = text.replace(",", "")
    elif "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        head, _, tail = text.rpartition(",")
        if len(tail) in (1, 2) and text.count(",") == 1:
            text = f"{head.replace(',', '')}.{tail}"
        else:
            text = text.replace(",", "")
    elif text.count(".") > 1:
        head, _, tail = text.rpartition(".")
        text = head.replace(".", "") + ("." + tail if len(tail) != 3 else tail)
    try:
        return Decimal(text).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


_IN_STOCK = {"instock", "in_stock", "in stock", "preorder", "presale", "limitedavailability", "onlineonly", "backorder", "true", "1"}
_OUT_STOCK = {"outofstock", "out_of_stock", "out of stock", "soldout", "discontinued", "false", "0"}


def parse_availability(value: Any) -> bool | None:
    """schema.org availability (URL or bare word) → in stock?"""
    if isinstance(value, bool):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    word = value.strip().rsplit("/", 1)[-1].lower()
    if word in _IN_STOCK:
        return True
    if word in _OUT_STOCK:
        return False
    return None


_ITEMPROP_CONTENT = r'itemprop\s*=\s*"{prop}"[^>]*?content\s*=\s*"([^"]*)"|content\s*=\s*"([^"]*)"[^>]*?itemprop\s*=\s*"{prop}"'


def microdata(page_html: str, prop: str) -> str | None:
    """First ``content`` of an element with ``itemprop=prop``."""
    pattern = re.compile(_ITEMPROP_CONTENT.format(prop=re.escape(prop)), re.I)
    match = pattern.search(page_html)
    if match is None:
        return None
    value = match.group(1) if match.group(1) is not None else match.group(2)
    return html_lib.unescape(value).strip() or None


def meta_content(page_html: str, key: str) -> str | None:
    """``<meta property|name="key" content="...">`` (either attribute order)."""
    pattern = re.compile(
        r'<meta[^>]+(?:property|name)\s*=\s*"'
        + re.escape(key)
        + r'"[^>]*content\s*=\s*"([^"]*)"|<meta[^>]+content\s*=\s*"([^"]*)"[^>]*(?:property|name)\s*=\s*"'
        + re.escape(key)
        + r'"',
        re.I,
    )
    match = pattern.search(page_html)
    if match is None:
        return None
    value = match.group(1) if match.group(1) is not None else match.group(2)
    return html_lib.unescape(value).strip() or None


def canonical_url(page_html: str) -> str | None:
    match = re.search(
        r'<link[^>]+rel\s*=\s*"canonical"[^>]*href\s*=\s*"([^"]+)"', page_html, re.I
    )
    return html_lib.unescape(match.group(1)) if match else None


_TAGS = re.compile(r"<[^>]+>")
_SCRIPTS = re.compile(r"<(script|style|svg|noscript)\b.*?</\1>", re.S | re.I)


def page_text(page_html: str) -> str:
    """Visible text with ``|`` between elements (for label/value lookups)."""
    text = _SCRIPTS.sub(" ", page_html)
    text = _TAGS.sub(" | ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"(\s*\|\s*)+", " | ", text)
    return re.sub(r"\s+", " ", text)


_NUXT_WRAPPERS = {
    "Ref",
    "Reactive",
    "ShallowReactive",
    "ShallowRef",
    "NuxtError",
    "Error",
    "Object",
}
_NUXT_SCALARS = {"Date", "RegExp", "BigInt", "EmptyRef", "EmptyShallowRef"}


def nuxt_data(page_html: str) -> Any:
    """The state a Nuxt 3 page ships in ``__NUXT_DATA__`` (devalue format).

    The payload is one flat JSON array: containers hold indices into it,
    ``["Ref", i]``-style pairs wrap a value. Returns ``None`` when the page
    has no such payload or it does not parse.
    """
    match = re.search(
        r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>', page_html, re.S
    )
    if match is None:
        return None
    try:
        flat = json.loads(match.group(1))
    except ValueError:
        return None
    if not isinstance(flat, list) or not flat:
        return None
    cache: dict[int, Any] = {}

    def hydrate(index: Any) -> Any:
        if not isinstance(index, int) or isinstance(index, bool):
            return None
        if index < 0 or index >= len(flat):
            return None  # devalue's negative codes: undefined, NaN...
        if index in cache:
            return cache[index]
        value = flat[index]
        if isinstance(value, list):
            if value and isinstance(value[0], str) and (
                value[0] in _NUXT_WRAPPERS or value[0] in _NUXT_SCALARS
                or value[0] in {"Set", "Map"}
            ):
                tag = value[0]
                if tag in _NUXT_SCALARS:
                    cache[index] = value[1] if len(value) > 1 else None
                    return cache[index]
                if tag == "Set":
                    items: list[Any] = []
                    cache[index] = items
                    items.extend(hydrate(i) for i in value[1:])
                    return items
                if tag == "Map":
                    mapping: dict[str, Any] = {}
                    cache[index] = mapping
                    for k in range(1, len(value) - 1, 2):
                        mapping[str(hydrate(value[k]))] = hydrate(value[k + 1])
                    return mapping
                cache[index] = None  # cycle guard
                cache[index] = hydrate(value[1]) if len(value) > 1 else None
                return cache[index]
            out_list: list[Any] = []
            cache[index] = out_list
            out_list.extend(hydrate(i) for i in value)
            return out_list
        if isinstance(value, dict):
            out_dict: dict[str, Any] = {}
            cache[index] = out_dict
            for key, i in value.items():
                out_dict[key] = hydrate(i)
            return out_dict
        cache[index] = value
        return value

    try:
        return hydrate(0)
    except RecursionError:
        return None


def first_image(product: dict[str, Any]) -> str | None:
    image = product.get("image")
    if isinstance(image, list):
        image = image[0] if image else None
    if isinstance(image, dict):
        image = image.get("url") or image.get("contentUrl")
    return image if isinstance(image, str) and image.startswith("http") else None


def text_field(node: dict[str, Any], key: str) -> str | None:
    value = node.get(key)
    if isinstance(value, dict):
        value = value.get("name")
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return None
    value = html_lib.unescape(value).strip()
    return value or None
