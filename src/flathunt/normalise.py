"""Text parsing helpers: prices, sizes, postcodes, floors, status and features.

Every helper is pure and tested, so collectors stay thin.
"""

from __future__ import annotations

import re
from datetime import date, datetime

from dateutil import parser as dateparser

WEEKS_PER_MONTH = 52 / 12
SQFT_PER_SQM = 10.7639

_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"

POSTCODE_RE = re.compile(
    r"\b((?:[A-Z]{1,2}\d[A-Z\d]?|[A-Z]{1,2}\d{1,2})) ?(\d[A-Z]{2})\b", re.I
)
DISTRICT_RE = re.compile(r"\b((?:WC|EC|SW|NW|SE|W|N|E)\d{1,2}[A-Z]?)\b")


def to_number(text: str | float | int | None) -> float | None:
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    m = re.search(_NUM, text.replace(" ", " "))
    return float(m.group(1).replace(",", "")) if m else None


_MONTHLY = r"pcm|p\.c\.m|per calendar month|per month|a month|monthly|p/m|/\s*month|/\s*mth|/\s*m\b|pm\b"
_WEEKLY = r"pw|p\.w|p/w|per week|a week|weekly|per wk|/\s*week|/\s*wk|/\s*w\b"
_PRICE_RX = re.compile(r"£\s*" + _NUM + r"\s*(?:\+\s*\w+\s*)?(" + _MONTHLY + "|" + _WEEKLY + r")?")


def parse_price(text: str) -> tuple[float | None, float | None]:
    """Return (rent_pcm, rent_pw) from a price string like '£925 per week'.

    When only one period is stated, the other is derived with pw x 52 / 12.
    The period can follow the price ('£925 pw') or come just before it
    ('Weekly rent: £925'). With no period at all, figures under £1,500 are
    taken as weekly (central London lets above that are quoted monthly).
    """
    if not text:
        return None, None
    t = text.replace("\u00a0", " ").lower()
    matches = list(_PRICE_RX.finditer(t))
    if not matches:
        return None, None
    # Prefer the first price that states its period
    m = next((x for x in matches if x.group(2)), matches[0])
    value = float(m.group(1).replace(",", ""))
    period = re.sub(r"\s+", " ", m.group(2) or "")
    if period:
        weekly = re.fullmatch(_WEEKLY, period) is not None
    else:
        before = t[max(0, m.start() - 30):m.start()]
        if re.search(r"week|\bpw\b", before) and "month" not in before:
            weekly = True
        elif re.search(r"month|\bpcm\b", before):
            weekly = False
        else:
            weekly = value < 1500
    if weekly:
        return round(value * WEEKS_PER_MONTH, 2), value
    return value, round(value / WEEKS_PER_MONTH, 2)


def parse_size(text: str) -> tuple[float | None, float | None]:
    """Return (sqm, sqft) from text such as '893 sq ft / 83 sq m'."""
    if not text:
        return None, None
    t = text.replace(" ", " ").lower()
    sqm = sqft = None
    m = re.search(_NUM + r"\s*(?:sq\.?\s*ft|sqft|ft2|ft²|square feet|sq\. ?feet)", t)
    if m:
        sqft = float(m.group(1).replace(",", ""))
    m = re.search(_NUM + r"\s*(?:sq\.?\s*m\b|sqm|m2\b|m²|square met(?:re|er)s?|sq\. ?met)", t)
    if m:
        sqm = float(m.group(1).replace(",", ""))
    # Ignore implausible values (room sizes, plot sizes)
    if sqft is not None and not (250 <= sqft <= 10000):
        sqft = None
    if sqm is not None and not (20 <= sqm <= 1000):
        sqm = None
    if sqm is None and sqft is not None:
        sqm = round(sqft / SQFT_PER_SQM, 1)
    if sqft is None and sqm is not None:
        sqft = round(sqm * SQFT_PER_SQM)
    return sqm, sqft


def parse_bedrooms(text: str) -> int | None:
    if not text:
        return None
    t = text.lower()
    if re.search(r"\bstudio\b", t):
        return 0
    m = re.search(r"\b(\d{1,2})\s*(?:-|\s)?(?:double\s+)?(?:bed(?:room)?s?|br)\b", t)
    if m:
        return int(m.group(1))
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
    m = re.search(r"\b(one|two|three|four|five)\s+(?:double\s+)?bed(?:room)?s?\b", t)
    return words[m.group(1)] if m else None


def parse_bathrooms(text: str) -> int | None:
    if not text:
        return None
    m = re.search(r"\b(\d)\s*(?:bath(?:room)?s?)\b", text.lower())
    return int(m.group(1)) if m else None


def find_postcode(text: str) -> str:
    """Return a full postcode ('W1G 6AA') if present, else ''."""
    if not text:
        return ""
    m = POSTCODE_RE.search(text.upper())
    return f"{m.group(1)} {m.group(2)}".upper() if m else ""


def find_district(text: str) -> str:
    """Return the postcode district ('W1G') if present, else ''."""
    if not text:
        return ""
    pc = find_postcode(text)
    if pc:
        return pc.split()[0]
    m = DISTRICT_RE.search(text.upper())
    return m.group(1) if m else ""


_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
    "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
}


def parse_floor(text: str) -> str | None:
    """Return a floor code: basement, lower_ground, ground, raised_ground, top, or '1'..'n'."""
    if not text:
        return None
    t = text.lower()
    if re.search(r"\blower[\s-]ground\b", t):
        return "lower_ground"
    if re.search(r"\bbasement (?:flat|apartment|floor)\b", t):
        return "basement"
    if re.search(r"\braised[\s-]ground\b", t):
        return "raised_ground"
    if re.search(r"\b(?:penthouse|top[\s-]floor)\b", t):
        return "top"
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)[\s-]floor\b", t)
    if m:
        return m.group(1)
    m = re.search(r"\b(" + "|".join(_ORDINALS) + r")[\s-]floor\b", t)
    if m:
        return str(_ORDINALS[m.group(1)])
    if re.search(r"\bground[\s-]floor (?:flat|apartment|maisonette)\b", t):
        return "ground"
    return None


def parse_status(text: str) -> str:
    t = (text or "").lower()
    if re.search(r"\blet agreed\b|\blet stc\b|\bletagreed\b|\bno longer available\b|\b(?:has been|now) let\b", t):
        return "let_agreed"
    if re.search(r"\bunder offer\b|\bholding deposit\b|\breserved\b", t):
        return "under_offer"
    if re.search(r"\bavailable\b|\bto let\b|\bto rent\b|\bnew instruction\b", t):
        return "available"
    return "unknown"


def parse_furnishing(text: str) -> str | None:
    t = (text or "").lower()
    if re.search(r"furnished\s*(?:/|or)\s*unfurnished|furnished or unfurnished|flexible furnishing", t):
        return "flexible"
    if re.search(r"\bpart[\s-]furnished\b", t):
        return "part_furnished"
    if re.search(r"\bunfurnished\b", t):
        return "unfurnished"
    if re.search(r"\bfurnished\b", t):
        return "furnished"
    return None


FEATURE_PATTERNS = {
    "porter": r"\b(?:porter(?:age|ed)?|concierge|doorman)\b",
    "lift": r"\blifts?\b|\belevator\b",
    "south_facing": r"\bsouth[\s-](?:west |east )?facing\b",
    "parking": r"\b(?:parking|garage|car space)\b",
    "motorcycle_parking": r"\bmotor ?(?:cycle|bike) (?:parking|space|bay)\b",
    "balcony": r"\bbalcon(?:y|ies)\b",
    "terrace": r"\b(?:roof )?terrace\b",
    "garden": r"\b(?:private |communal )?garden\b",
    "air_conditioning": r"\bair[\s-]con(?:ditioning)?\b|\ba/c\b",
    "pets_considered": r"\bpets? (?:considered|allowed|friendly|welcome)\b",
    "period_building": r"\b(?:period|georgian|victorian|edwardian|mansion block)\b",
    "short_let": r"\bshort[\s-](?:let|term)\b|\bserviced apartment\b|\bholiday let\b",
}


def parse_features(text: str) -> list[str]:
    t = (text or "").lower()
    return [name for name, pat in FEATURE_PATTERNS.items() if re.search(pat, t)]


def parse_available_from(text: str, today: date | None = None) -> str | None:
    """Return ISO date or 'now' from text such as 'Available from 15th January 2027'."""
    if not text:
        return None
    t = text.lower()
    if re.search(r"available (?:now|immediately)", t):
        return "now"
    m = re.search(
        r"available(?: from| on)?[:\s]+(\d{1,2}(?:st|nd|rd|th)?\s+[a-z]{3,9}(?:\s+\d{4})?|\d{1,2}/\d{1,2}/\d{2,4}|[a-z]{3,9}\s+\d{4})",
        t,
    )
    if not m:
        return None
    raw = re.sub(r"(\d)(st|nd|rd|th)", r"\1", m.group(1))
    today = today or date.today()
    try:
        d = dateparser.parse(raw, dayfirst=True, default=datetime(today.year, today.month, 1))
    except (ValueError, OverflowError):
        return None
    if d.date() < today and not re.search(r"\d{4}", raw):
        d = d.replace(year=d.year + 1)
    return d.date().isoformat()


def address_key(address: str, postcode: str = "") -> str:
    """Normalised key for exact address matching: 'flat 3 12 wimpole street w1g'."""
    t = (address or "").lower()
    t = re.sub(r"\b(?:london|united kingdom|uk|england)\b", " ", t)
    t = POSTCODE_RE.sub(" ", t.upper()).lower()
    t = DISTRICT_RE.sub(" ", t.upper()).lower()
    repl = {
        r"\bst\b\.?": "street", r"\brd\b\.?": "road", r"\bsq\b\.?": "square",
        r"\bpl\b\.?": "place", r"\bapt\b\.?": "flat", r"\bapartment\b": "flat",
        r"\bmans\b\.?": "mansions", r"\bct\b\.?": "court", r"\bgdns\b\.?": "gardens",
    }
    for pat, rep in repl.items():
        t = re.sub(pat, rep, t)
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    district = (postcode or "").upper().split(" ")[0].lower()
    return f"{t} {district}".strip()


def street_name(address: str) -> str:
    """Best-effort street name: 'Wimpole Street' from 'Flat 3, 12 Wimpole Street, W1G'."""
    for part in re.split(r",", address or ""):
        m = re.search(
            r"([A-Za-z'\. ]+?\b(?:Street|St|Road|Rd|Square|Sq|Place|Pl|Lane|Row|Mews|Gardens|Terrace|Crescent|Court|Walk|Way|Avenue|Gate|Close|Yard|Hill))\b",
            part,
        )
        if m:
            name = re.sub(r"^\s*\d+[a-z]?\s+", "", m.group(1)).strip()
            name = re.sub(r"^(?:flat|apartment|apt)\s+\w+\s+", "", name, flags=re.I)
            return normalise_street(name)
    return ""


def normalise_street(name: str) -> str:
    t = name.lower().strip()
    t = re.sub(r"\bst\b\.?$", "street", t)
    t = re.sub(r"\brd\b\.?$", "road", t)
    t = re.sub(r"\bsq\b\.?$", "square", t)
    t = re.sub(r"\bpl\b\.?$", "place", t)
    return re.sub(r"\s+", " ", t)
