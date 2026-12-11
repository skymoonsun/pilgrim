"""A store page that shows only a form until the visitor answers it once.

From a German address GamersGate shows a mature game's page as a
birth-date form (Germany treats unrated games as 18+). A visitor answers it
once; the store keeps the answer in the session cookie and shows the page.
The catalog fetch (:func:`app.services.catalog_service.scrapling_fetch`)
answers such a form with :attr:`FormGate.fields`, keeps the store's
cookies, and reads the page again. Only plain content forms belong here,
never a login, a sign-up or a bot check.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class FormGate:
    #: Found in the body of a gated page (and not in an open one).
    marker: re.Pattern[bytes]
    #: Absolute URL the form posts to.
    action: str
    #: The form's fields, as a visitor fills them in.
    fields: tuple[tuple[str, str], ...]
    #: ``<meta name=…>`` holding the CSRF token sent as ``X-CSRFToken``.
    csrf_meta: str | None = None

    def shows(self, body: bytes) -> bool:
        return self.marker.search(body) is not None

    def csrf_token(self, body: bytes) -> str | None:
        if self.csrf_meta is None:
            return None
        name = re.escape(self.csrf_meta.encode())
        match = re.search(rb'<meta\s+name="' + name + rb'"\s+content="([^"]*)"', body)
        if match is None:
            return None
        return html.unescape(match.group(1).decode("utf-8", "replace"))
