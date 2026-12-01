"""Generic agency or estate website collector, configured in sources.yaml.

    - id: glp
      kind: generic_html
      index_urls: [https://www.example.co.uk/to-rent/]
      link_pattern: '/property/to-let/[^/]+/$'
      id_pattern: '-(\\d+)/?$'          # optional: external id from the URL
      next_page_pattern: '/page/\\d+/'  # optional: follow pagination links
      max_pages: 5
      refresh_hours: 12                 # re-read known detail pages this often
      sitemap_urls: [https://www.example.co.uk/properties.xml]  # optional, instead of or as well as index_urls
      sitemap_filter: '/properties-to-rent/.*-(?:wc1[a-z]|w1[a-z])/'
      render: false                     # true = load index pages in headless Chromium (JS sites)

New detail pages are always read; known ones only when `refresh_hours` has passed.
"""

from __future__ import annotations

import logging
import re

from ..http import RobotsDisallowed
from .base import CollectContext, CollectResult, Collector, register
from .html_extract import find_links, parse_detail

log = logging.getLogger(__name__)


def render_page(ctx: CollectContext, url: str) -> str:
    """Load a JavaScript-built page in headless Chromium (Playwright) and return its HTML."""
    if not ctx.client.allowed(url):
        raise RobotsDisallowed(url)
    from playwright.sync_api import sync_playwright  # optional dependency

    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page(user_agent=ctx.client.user_agent)
            page.goto(url, wait_until="networkidle", timeout=45000)
            return page.content()
        finally:
            browser.close()


@register
class GenericHtmlCollector(Collector):
    kind = "generic_html"

    def external_id(self, url: str) -> str:
        pat = self.source.get("id_pattern")
        if pat:
            m = re.search(pat, url)
            if m:
                return m.group(1)
        return re.sub(r"^https?://[^/]+", "", url).rstrip("/")

    def collect(self, ctx: CollectContext) -> CollectResult:
        res = CollectResult()
        links: list[str] = []
        pages_ok = 0
        for sm in self.source.get("sitemap_urls", []):
            try:
                r = ctx.client.get(sm)
            except RobotsDisallowed:
                res.notes.append(f"robots.txt disallows {sm}")
                continue
            pages_ok += 1
            rx = re.compile(self.source.get("sitemap_filter") or self.source["link_pattern"])
            for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", r.text):
                if rx.search(loc) and loc not in links:
                    links.append(loc)
        for index_url in self.source.get("index_urls", []):
            queue, visited = [index_url], set()
            while queue and len(visited) < int(self.source.get("max_pages", 5)):
                page = queue.pop(0)
                if page in visited:
                    continue
                visited.add(page)
                try:
                    html = render_page(ctx, page) if self.source.get("render") else ctx.client.get(page).text
                except RobotsDisallowed:
                    res.notes.append(f"robots.txt disallows {page}")
                    continue
                pages_ok += 1
                for link in find_links(html, page, self.source["link_pattern"]):
                    if link not in links:
                        links.append(link)
                if self.source.get("next_page_pattern"):
                    for nxt in find_links(html, page, self.source["next_page_pattern"]):
                        if nxt not in visited and nxt not in queue:
                            queue.append(nxt)
        refresh = float(self.source.get("refresh_hours", 12))
        max_details = int(self.source.get("max_detail_pages", 60))
        fetched = 0
        for link in links:
            ext = self.external_id(link)
            res.seen_external_ids.add(ext)
            age = ctx.hours_since_fetch(self.source_id, ext)
            if age is not None and age < refresh:
                continue
            if fetched >= max_details:
                res.notes.append(f"detail page cap {max_details} reached")
                break
            try:
                r = ctx.client.get(link)
            except RobotsDisallowed:
                res.notes.append(f"robots.txt disallows {link}")
                continue
            except Exception as exc:  # one bad page must not stop the run
                log.warning("%s: failed %s: %s", self.source_id, link, exc)
                continue
            fetched += 1
            c = parse_detail(r.text, str(r.url), self.source_id, ext)
            if self.source.get("organisation"):
                c.agent_name = c.agent_name or self.source["organisation"]
            if self.source.get("landlord"):
                c.landlord_name = self.source["landlord"]
            res.candidates.append(c)
        res.complete = pages_ok > 0 and bool(links)
        return res
