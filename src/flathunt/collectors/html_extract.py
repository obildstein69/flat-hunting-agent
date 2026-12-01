"""Field extraction from a property detail page, without AI.

Order of trust: schema.org JSON-LD, then meta tags and data attributes,
then text patterns near the page heading. Every field records whether it
was stated by the page or inferred from text. Phase 2 adds Claude Haiku
for pages these rules cannot read.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .. import normalise as n
from ..models import INFERRED, ListingCandidate

LAT_RANGE = (51.3, 51.7)
LNG_RANGE = (-0.6, 0.3)


def _valid_coord(lat: float, lng: float) -> bool:
    return LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LNG_RANGE[0] <= lng <= LNG_RANGE[1]


def find_coordinates(html: str) -> tuple[float, float] | None:
    patterns = [
        r'\\?"latitude\\?"\s*:\s*\\?"?(-?\d+\.\d+)\\?"?\s*,\s*\\?"longitude\\?"\s*:\s*\\?"?(-?\d+\.\d+)',
        r'data-lat(?:itude)?=["\'](-?\d+\.\d+)["\'][^>]*?data-(?:lng|lon|long|longitude)=["\'](-?\d+\.\d+)',
        r'\blat(?:itude)?["\']?\s*[:=]\s*["\']?(51\.\d{3,})["\']?\s*,\s*["\']?(?:lng|lon|long|lang|longitude)["\']?\s*[:=]\s*["\']?(-?0\.\d{3,})',
        r'[?&](?:q|ll|center|query|destination)=(51\.\d{3,})(?:,|%2C)\s*(-?0\.\d{3,})',
        r'@(51\.\d{3,}),(-?0\.\d{3,})',
        r'LatLng\(\s*(51\.\d{3,})\s*,\s*(-?0\.\d{3,})\s*\)',
    ]
    for pat in patterns:
        for m in re.finditer(pat, html, re.I):
            lat, lng = float(m.group(1)), float(m.group(2))
            if _valid_coord(lat, lng):
                return lat, lng
    return None


def _iter_jsonld(soup: BeautifulSoup):
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except (json.JSONDecodeError, TypeError):
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                yield item
                for key in ("@graph", "mainEntity", "itemOffered", "offers", "about"):
                    if key in item:
                        stack.append(item[key])


def _apply_jsonld(c: ListingCandidate, soup: BeautifulSoup) -> None:
    for item in _iter_jsonld(soup):
        types = item.get("@type")
        types = types if isinstance(types, list) else [types]
        types = {str(t).lower() for t in types if t}
        if types & {"offer", "aggregateoffer"}:
            price = item.get("price") or item.get("lowPrice")
            if price and c.rent_pcm is None:
                spec = json.dumps(item).lower()
                text = f"£{price} {'pw' if 'week' in spec else 'pcm'}"
                pcm, pw = n.parse_price(text)
                c.set("rent_pcm", pcm)
                c.set("rent_pw", pw)
        if types & {"residence", "apartment", "singlefamilyresidence", "house", "accommodation",
                    "place", "product", "realestatelisting", "offer"}:
            geo = item.get("geo") or {}
            if isinstance(geo, dict) and geo.get("latitude") and c.lat is None:
                try:
                    lat, lng = float(geo["latitude"]), float(geo["longitude"])
                    if _valid_coord(lat, lng):
                        c.set("lat", lat)
                        c.set("lng", lng)
                except (TypeError, ValueError):
                    pass
            addr = item.get("address")
            if isinstance(addr, dict) and not c.address:
                parts = [addr.get("streetAddress"), addr.get("addressLocality")]
                c.set("address", ", ".join(p for p in parts if p))
                c.set("postcode", n.find_postcode(addr.get("postalCode") or ""))
            rooms = item.get("numberOfBedrooms") or item.get("numberOfRooms")
            if rooms and c.bedrooms is None:
                try:
                    c.set("bedrooms", int(float(str(rooms))))
                except ValueError:
                    pass
            size = item.get("floorSize")
            if isinstance(size, dict) and size.get("value") and c.size_sqm is None:
                unit = str(size.get("unitCode") or size.get("unitText") or "").upper()
                val = n.to_number(str(size["value"]))
                if val:
                    sqm, sqft = n.parse_size(f"{val} {'sq ft' if unit in ('FTK', 'SQFT', 'FT2', 'SQ FT') else 'sq m'}")
                    c.set("size_sqm", sqm)
                    c.set("size_sqft", sqft)


def clean_text(soup: BeautifulSoup) -> str:
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "form", "iframe"]):
        tag.decompose()
    # Drop the site banner but keep property headers (which often hold the h1 and price)
    for tag in soup.find_all("header"):
        if not tag.find("h1"):
            tag.decompose()
    text = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text)


def _crm_record(html: str, external_id: str) -> dict[str, str]:
    """Agency sites built on Starberry/Nurtur embed each property as (escaped) JSON, with
    similar properties alongside. Read this property's record: floor plan and negotiator."""
    if not external_id:
        return {}
    h = html.replace('\\"', '"').replace("\\/", "/")
    i = h.find(f'"crm_id":"{external_id.upper()}"')
    if i < 0:
        i = h.find(f'"crm_id":"{external_id}"')
    if i < 0:
        return {}
    nxt = h.find('"crm_id":"', i + 10)
    rec = h[i: nxt if nxt > 0 else i + 40000]
    out: dict[str, str] = {}
    m = re.search(r'"floorplan":\[\{[^\]]*?"url":"(https?://[^"]+)"', rec)
    if m:
        out["floorplan"] = m.group(1)
    m = re.search(r'"crm_negotiator_details":\{([^}]*)\}', rec)
    if m:
        for key, field in (("email", "email"), ("mobile_phone", "mobile"), ("work_phone", "work_phone")):
            v = re.search(rf'"{key}":"([^"]+)"', m.group(1))
            if v:
                out[field] = v.group(1)
    return out


def parse_detail(html: str, url: str, source_id: str, external_id: str) -> ListingCandidate:
    soup = BeautifulSoup(html, "lxml")
    c = ListingCandidate(source_id=source_id, external_id=external_id, url=url)

    og = {m.get("property"): m.get("content") for m in soup.find_all("meta") if m.get("property", "").startswith("og:")}
    h1 = soup.find("h1")
    title = (h1.get_text(" ", strip=True) if h1 else "") or og.get("og:title") or (soup.title.string if soup.title else "")
    c.set("title", (title or "").strip())

    _apply_jsonld(c, soup)

    coords = find_coordinates(html)
    if coords and c.lat is None:
        c.set("lat", coords[0])
        c.set("lng", coords[1])

    images = []
    if og.get("og:image"):
        images.append(urljoin(url, og["og:image"]))
    floorplans = []
    brochures = []
    for img in soup.find_all(["img", "a"]):
        src = img.get("src") or img.get("data-src") or img.get("href") or ""
        label = " ".join([src, img.get("alt") or "", img.get("title") or "", img.get_text(" ") if img.name == "a" else ""]).lower()
        if not src or src.startswith("data:"):
            continue
        # Floor plans often sit in a modal or gallery tab whose class/id says so
        context = " ".join(" ".join(p.get("class") or []) + " " + (p.get("id") or "") for p in list(img.parents)[:5]).lower()
        if (re.search(r"floor[\s_-]?plan|/flp_|_flp\b", label) or re.search(r"floor[\s_-]?plan", context)) and \
                re.search(r"\.(jpe?g|png|gif|webp|pdf)(\?|$)", src, re.I):
            floorplans.append(urljoin(url, src))
        elif img.name == "a" and re.search(r"brochure|particulars", label) and re.search(r"\.pdf(\?|$)", src, re.I):
            brochures.append(urljoin(url, src))  # agents' brochures usually print the floor area
        elif img.name == "img" and re.search(r"\.(jpe?g|webp|png)(\?|$)", src, re.I) and not re.search(r"logo|icon|sprite|avatar|badge", label):
            images.append(urljoin(url, src))
    for bg in re.findall(r"background-image:\s*url\(['\"]?([^'\")]+\.(?:jpe?g|webp|png))", html, re.I):
        if not re.search(r"logo|icon|sprite|banner|header", bg, re.I):
            images.append(urljoin(url, bg))
    crm = _crm_record(html, external_id)
    if crm.get("floorplan"):
        floorplans.insert(0, crm["floorplan"])
    c.set("image_urls", [u for u in dict.fromkeys(images) if u not in floorplans][:20])
    c.set("floorplan_urls", list(dict.fromkeys(floorplans + brochures))[:5])
    c.raw["detail_fetched"] = True
    for a in soup.find_all("a", href=True):
        m = re.search(r"(?:wa\.me/|whatsapp\.com/send/?\?phone=)(\+?\d{10,13})", a["href"])
        if m:
            c.raw["agent_whatsapp"] = m.group(1)
            break

    emails = []
    for a in soup.find_all("a", href=True):
        if a["href"].lower().startswith("mailto:"):
            addr = a["href"][7:].split("?")[0].strip()
            if re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[a-z]{2,}", addr, re.I) and addr.lower() not in emails:
                emails.append(addr.lower())
    if crm.get("email") and crm["email"].lower() not in emails:
        emails.insert(0, crm["email"].lower())  # the negotiator handling this flat
    if emails:
        c.raw["agent_emails"] = emails[:3]
    phones = []
    for a in soup.find_all("a", href=True):
        if a["href"].lower().startswith("tel:"):
            num = re.sub(r"[^\d+]", "", a["href"][4:])
            if 10 <= len(num.lstrip("+")) <= 13 and num not in phones:
                phones.append(num)
    for k in ("mobile", "work_phone"):
        if crm.get(k):
            phones.insert(0, re.sub(r"[^\d+]", "", crm[k]))
    if phones:
        c.raw["agent_phones"] = list(dict.fromkeys(phones))[:3]

    text = clean_text(soup)
    # Focus on the text from the heading onwards; listing pages often show
    # other properties (with other prices) further down.
    start = text.find(c.title[:40]) if c.title else -1
    focus = text[start:] if start >= 0 else text
    # Cut "similar properties" carousels, which carry other flats' prices
    cut = re.search(r"\b(?:may also (?:interest|like)|similar properties|you might also|other properties|recently viewed|nearby properties)\b", focus, re.I)
    if cut:
        focus = focus[:cut.start()]
    head = focus[:1500]
    # Prices and status badges often sit just above the heading
    pre = text[max(0, start - 300):start] if start > 0 else ""

    if c.rent_pcm is None:
        window = pre[-120:] + " " + head
        pcm, pw = n.parse_price(window) if "£" in window else n.parse_price(focus)
        c.set("rent_pcm", pcm)
        c.set("rent_pw", pw)
    if c.bedrooms is None:
        c.set("bedrooms", n.parse_bedrooms(c.title) if n.parse_bedrooms(c.title) is not None else n.parse_bedrooms(head))
    c.set("bathrooms", n.parse_bathrooms(head))
    if c.size_sqm is None:
        sqm, sqft = n.parse_size(focus[:6000])
        c.set("size_sqm", sqm)
        c.set("size_sqft", sqft)
    if not c.postcode:
        c.set("postcode", n.find_postcode(c.title) or n.find_postcode(head))
    if not c.address:
        c.set("address", c.title)
    floor = n.parse_floor(focus[:5000])
    c.set("floor", floor, INFERRED)
    c.set("furnishing", n.parse_furnishing(focus[:5000]))
    c.status = n.parse_status(pre + " " + head)
    c.evidence["status"] = INFERRED
    c.set("available_from", n.parse_available_from(focus[:5000]))
    c.set("features", n.parse_features(focus[:6000]), INFERRED)
    c.set("description", focus[:4000])
    return c


def find_links(html: str, base_url: str, pattern: str) -> list[str]:
    """Absolute URLs in the page whose href matches `pattern`, in page order."""
    soup = BeautifulSoup(html, "lxml")
    rx = re.compile(pattern)
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        href = href.split("#")[0]
        if rx.search(href) and href not in out:
            out.append(href)
    return out


def jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))
