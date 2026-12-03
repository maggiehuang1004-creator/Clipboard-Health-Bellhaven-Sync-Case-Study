"""Normalisation helpers. Everything here is a pure function so it is easy to test.

The CRM and the website write the same facts differently ("1250 NW Franklin
Street" vs "1250 Northwest Franklin St", "Health Care Center" vs "Healthcare
Centre"). Matching compares the normalised forms, never the raw strings.
"""

from __future__ import annotations

import re

_SUFFIXES = {
    "street": "st", "st": "st", "str": "st",
    "avenue": "ave", "ave": "ave", "av": "ave",
    "road": "rd", "rd": "rd",
    "drive": "dr", "dr": "dr",
    "lane": "ln", "ln": "ln",
    "boulevard": "blvd", "blvd": "blvd",
    "pike": "pike", "pk": "pike",
    "court": "ct", "ct": "ct",
    "place": "pl", "pl": "pl",
    "parkway": "pkwy", "pkwy": "pkwy",
    "highway": "hwy", "hwy": "hwy",
    "circle": "cir", "cir": "cir",
    "terrace": "ter", "ter": "ter",
    "trail": "trl", "trl": "trl",
    "square": "sq", "sq": "sq",
    "suite": "ste", "ste": "ste",
}
_DIRECTIONS = {
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northwest": "nw", "northeast": "ne", "southwest": "sw", "southeast": "se",
}
_CITY_WORDS = {"st": "saint", "mt": "mount", "ft": "fort"}

STOPWORDS = frozenset({"the", "of", "at", "and", "a", "an", "in", "by"})

# Words that describe what a facility is rather than which one it is. They are
# ignored when asking "do these two names point at the same place?".
GENERIC_NAME_WORDS = frozenset({
    "senior", "living", "care", "center", "health", "nursing", "rehabilitation",
    "home", "community", "communities", "assisted", "memory", "retirement",
    "skilled", "facility", "services",
})

_NAME_SYNONYMS = {
    "rehab": ("rehabilitation",),
    "centre": ("center",),
    "ctr": ("center",),
    "healthcare": ("health", "care"),
}

# Website "care offering" -> CRM care_type vocabulary (the CRM field is free text,
# so new accounts must reuse the values that are already in use).
_CARE_TYPES = {
    "assisted living": "Assisted Living",
    "memory support": "Memory Care",
    "memory care": "Memory Care",
    "short term rehabilitation and nursing": "Skilled Nursing",
    "rehabilitation and nursing": "Skilled Nursing",
    "skilled nursing": "Skilled Nursing",
    "independent living": "Independent Living",
}


def words(text: str | None) -> list[str]:
    """Lower-case alphanumeric words; '&' becomes 'and', apostrophes/periods vanish."""
    text = (text or "").lower().replace("&", " and ")
    text = re.sub(r"[.'’]", "", text)
    return re.findall(r"[a-z0-9]+", text)


def street_key(street: str | None) -> str:
    """'1250 Northwest Franklin St.' -> '1250 nw franklin st'."""
    out = []
    for token in words(street):
        token = _DIRECTIONS.get(token, token)
        out.append(_SUFFIXES.get(token, token))
    return " ".join(out)


def is_po_box(street: str | None) -> bool:
    return bool(re.match(r"\s*(p\.?\s*o\.?\s*box|post\s+office\s+box)\b", street or "", re.I))


def city_key(city: str | None) -> str:
    return " ".join(_CITY_WORDS.get(t, t) for t in words(city))


def state_key(state: str | None) -> str:
    return (state or "").strip().upper()


def zip5(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")[:5]


def phone_key(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


def person_key(name: str | None) -> str:
    return " ".join(words(name))


def name_tokens(name: str | None) -> list[str]:
    """Name words with spelling variants folded and stopwords dropped."""
    out: list[str] = []
    for token in words(name):
        for part in _NAME_SYNONYMS.get(token, (token,)):
            if part not in STOPWORDS:
                out.append(part)
    return out


def name_key(name: str | None) -> str:
    """Order-insensitive identity of a name: equal keys mean 'same name, different spelling'."""
    return " ".join(sorted(name_tokens(name)))


def distinctive_tokens(name: str | None, brand: frozenset[str], place_tokens: set[str]) -> frozenset[str]:
    """What is left of a name once the operator brand, the town and generic facility words are removed.

    'Bellhaven at Union Square' -> {'union', 'square'}; 'Bellhaven of Maplewood'
    (in Maplewood) -> {} because the name carries no information beyond the town.
    """
    return frozenset(
        t for t in name_tokens(name)
        if t not in brand and t not in place_tokens and t not in GENERIC_NAME_WORDS
    )


def jaccard(a, b) -> float:
    a, b = set(a), set(b)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def zip_typo(a: str | None, b: str | None) -> bool:
    """True when two different zips look like one mistyped: one wrong digit or two swapped."""
    a, b = zip5(a), zip5(b)
    if len(a) != 5 or len(b) != 5 or a == b:
        return False
    diff = [i for i in range(5) if a[i] != b[i]]
    if len(diff) == 1:
        return True
    return len(diff) == 2 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]


def care_types_for(offerings: list[str] | None) -> list[str]:
    """Map website care offerings to CRM care_type values, in listed order, skipping unknowns."""
    out: list[str] = []
    for offering in offerings or []:
        mapped = _CARE_TYPES.get(" ".join(words(offering)))
        if mapped and mapped not in out:
            out.append(mapped)
    return out


def money(value) -> str:
    try:
        return "${:,.0f}".format(float(value or 0))
    except (TypeError, ValueError):
        return str(value)
