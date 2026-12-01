"""Watch an estate page that has no structured listings (e.g. 'contact our agents').

Emits a source change when the page's visible text changes, so a new
"apartments available" note or a new agent link is never missed.
"""

from __future__ import annotations

import hashlib

from bs4 import BeautifulSoup

from .base import CollectContext, CollectResult, Collector, register
from .html_extract import clean_text


@register
class PageWatchCollector(Collector):
    kind = "page_watch"

    def collect(self, ctx: CollectContext) -> CollectResult:
        r = ctx.client.get(self.source["url"])
        text = clean_text(BeautifulSoup(r.text, "lxml"))
        res = CollectResult()
        res.notes.append("page_hash:" + hashlib.sha256(text.encode()).hexdigest()[:16])
        res.notes.append("page_text:" + text[:3000])
        return res
