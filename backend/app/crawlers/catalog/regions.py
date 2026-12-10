"""Region of a key: the site regions keytickr shows (GLOBAL, EU, TR, US).

The rules match keytickr-core's ``countries_to_region``: a key is
``GLOBAL`` when it works in Turkey, the United States and every EU member
state, ``EU`` when it works in every EU member state, otherwise ``TR`` or
``US`` when it works there; anything else has no region (dropped).
"""

from __future__ import annotations

import re
import unicodedata

SITE_REGIONS: frozenset[str] = frozenset({"GLOBAL", "EU", "TR", "US"})

#: EU member states by English name (plus the spellings stores use).
EU_COUNTRY_NAMES: dict[str, str] = {
    "austria": "AT",
    "belgium": "BE",
    "bulgaria": "BG",
    "croatia": "HR",
    "cyprus": "CY",
    "czechia": "CZ",
    "czech republic": "CZ",
    "denmark": "DK",
    "estonia": "EE",
    "finland": "FI",
    "france": "FR",
    "germany": "DE",
    "greece": "GR",
    "hungary": "HU",
    "ireland": "IE",
    "italy": "IT",
    "latvia": "LV",
    "lithuania": "LT",
    "luxembourg": "LU",
    "malta": "MT",
    "netherlands": "NL",
    "the netherlands": "NL",
    "poland": "PL",
    "portugal": "PT",
    "romania": "RO",
    "slovakia": "SK",
    "slovak republic": "SK",
    "slovenia": "SI",
    "spain": "ES",
    "sweden": "SE",
}
EU_CODES: frozenset[str] = frozenset(EU_COUNTRY_NAMES.values())
_OTHER_NAMES: dict[str, str] = {
    "turkey": "TR",
    "turkiye": "TR",
    "united states": "US",
    "united states of america": "US",
    "usa": "US",
}


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).lower().strip()


def country_names_to_codes(names: list[str]) -> set[str]:
    """Codes of the EU members, Turkey and the US among country names."""
    codes: set[str] = set()
    for name in names:
        key = _fold(name)
        code = EU_COUNTRY_NAMES.get(key) or _OTHER_NAMES.get(key)
        if code:
            codes.add(code)
    return codes


def codes_to_region(codes: set[str]) -> str | None:
    in_eu = EU_CODES <= codes
    if in_eu and {"TR", "US"} <= codes:
        return "GLOBAL"
    if in_eu:
        return "EU"
    if "TR" in codes:
        return "TR"
    if "US" in codes:
        return "US"
    return None


#: A region word or phrase as stores write it → site region.  Words for
#: other markets (UK only, LATAM, Asia, "Rest of World"...) map to ``None``.
REGION_WORDS: dict[str, str | None] = {
    "global": "GLOBAL",
    "worldwide": "GLOBAL",
    "world wide": "GLOBAL",
    "ww": "GLOBAL",
    "europe": "EU",
    "eu": "EU",
    "emea": "EU",
    "eu & uk": "EU",
    "eu/uk": "EU",
    "eu and uk": "EU",
    "europe & uk": "EU",
    "north america": "US",
    "united states": "US",
    "usa": "US",
    "us": "US",
    "na": "US",
    "turkey": "TR",
    "turkiye": "TR",
    "tr": "TR",
}


def region_word(text: str | None) -> str | None:
    """Site region of one region word/phrase (unknown or other → ``None``)."""
    if not text:
        return None
    key = re.sub(r"\s+", " ", _fold(text)).strip(" ()[]-")
    return REGION_WORDS.get(key)
