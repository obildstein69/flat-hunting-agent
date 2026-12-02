"""Howard de Walden Estate: the residential page embeds all listings as JSON."""

from __future__ import annotations

import json
import logging
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .. import normalise as n
from ..models import INFERRED, STATED, STATUS_AVAILABLE, STATUS_UNDER_OFFER, ListingCandidate
from .html_extract import parse_detail
from .base import CollectContext, CollectResult, Collector, register

# Status codes seen on the site (2026-11-30): 0 = Available, 2 = Under offer
log = logging.getLogger(__name__)

STATUS_CODES = {"0": STATUS_AVAILABLE, "1": STATUS_UNDER_OFFER, "2": STATUS_UNDER_OFFER}


def parse_index(html: str, base_url: str, source_id: str = "hdwe") -> list[ListingCandidate]:
    soup = BeautifulSoup(html, "lxml")
    node = soup.select_one(".property-blocks-json")
    if node is None:
        raise ValueError("HDWE page layout changed: .property-blocks-json not found")
    items = json.loads(node.get_text())
    out = []
    for it in items:
        if it.get("catalias") not in (None, "residential-homes"):
            continue
        url = urljoin(base_url, it["link"])
        c = ListingCandidate(source_id=source_id, external_id=str(it["itemid"]), url=url)
        c.set("title", it.get("desc") or "")
        c.set("address", f"{it.get('itemtitle', '')}, {it.get('area', '')}".strip(", "))
        c.set("lat", it.get("lat"))
        c.set("lng", it.get("lon"))
        price_text = f"£{it.get('priceper')} {'pw' if it.get('priceperlabel') == 'week' else 'pcm'}"
        pcm, pw = n.parse_price(price_text)
        c.set("rent_pcm", pcm)
        c.set("rent_pw", pw)
        c.set("bedrooms", int(it["bedrooms"]) if str(it.get("bedrooms", "")).isdigit() else None)
        c.set("bathrooms", int(it["bathrooms"]) if str(it.get("bathrooms", "")).isdigit() else None)
        if it.get("sqm"):
            c.set("size_sqm", float(it["sqm"]))
        if it.get("sqft"):
            c.set("size_sqft", float(it["sqft"]))
        feats = []
        if it.get("parking"):
            feats.append("parking")
        if it.get("outsidespace"):
            feats.append("outside_space")
        if it.get("pets"):
            feats.append("pets_considered")
        c.set("features", feats)
        c.status = STATUS_CODES.get(str(it.get("status")), "unknown")
        c.evidence["status"] = STATED
        if it.get("image"):
            c.set("image_urls", [urljoin(base_url, it["image"])])
        c.set("landlord_name", "Howard de Walden Estate", STATED)
        c.set("agent_name", "Howard de Walden Estate", STATED)
        c.raw = {k: it.get(k) for k in ("itemid", "price", "priceper", "priceperlabel", "status", "state", "tags", "d365")}
        out.append(c)
    return out


@register
class HdweCollector(Collector):
    kind = "hdwe_json"

    def collect(self, ctx: CollectContext) -> CollectResult:
        url = self.source["url"]
        r = ctx.client.get(url)
        cands = parse_index(r.text, url, self.source_id)
        # The index has price, size and bedrooms; the flat's own page adds the description
        # (condition, floor), all photos and the floor plan. Read it once per flat.
        budget = int(self.source.get("max_detail_pages", 15))
        for c in cands:
            if budget <= 0 or not ctx.needs_detail(self.source_id, c.external_id):
                continue
            budget -= 1
            try:
                merge_detail(c, parse_detail(ctx.client.get(c.url).text, c.url, self.source_id, c.external_id))
            except Exception as exc:  # the index data is still good
                log.warning("hdwe detail %s: %s", c.external_id, type(exc).__name__)
        return CollectResult(candidates=cands, seen_external_ids={c.external_id for c in cands}, complete=True)


def merge_detail(c: ListingCandidate, d: ListingCandidate) -> None:
    """Fill what the index lacks from the detail page, without overriding stated index facts."""
    c.description = d.description or c.description
    for k in ("floor", "available_from", "furnishing"):
        if getattr(d, k) and not getattr(c, k):
            c.set(k, getattr(d, k), d.evidence.get(k, INFERRED))
    c.features = sorted(set(c.features or []) | set(d.features or []))
    c.image_urls = list(dict.fromkeys((c.image_urls or []) + (d.image_urls or [])))[:20]
    c.floorplan_urls = d.floorplan_urls or c.floorplan_urls
    c.raw.update({k: v for k, v in d.raw.items() if k.startswith("agent_") or k == "detail_fetched"})
