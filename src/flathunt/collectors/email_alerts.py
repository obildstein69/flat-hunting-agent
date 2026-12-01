"""Portal alert emails (Rightmove, Zoopla, OnTheMarket, PrimeLocation, OpenRent).

The portals forbid scraping, so the agent never fetches their pages. It reads
the instant-alert emails they send to the search inbox, over IMAP, and takes
what the email itself shows: link, price, bedrooms, address and agent.

The parser is deliberately layout-agnostic: it finds every portal listing link
in the email, then reads the smallest surrounding block of the email that
contains a price. Run `flathunt parse-email <file.eml>` on a real alert to
check it after a portal changes its template.
"""

from __future__ import annotations

import email
import imaplib
import logging
import re
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from typing import Iterable
from urllib.parse import unquote

from bs4 import BeautifulSoup, Tag

from .. import normalise as n
from ..models import INFERRED, ListingCandidate
from .base import CollectContext, CollectResult, Collector, register

log = logging.getLogger(__name__)

PORTALS = {
    "rightmove": re.compile(r"rightmove\.co\.uk/(?:properties|property-to-rent/property)[-/](\d{6,})"),
    "zoopla": re.compile(r"zoopla\.co\.uk/(?:to-rent/)?details/(\d{6,})"),
    "onthemarket": re.compile(r"onthemarket\.com/details/(\d{5,})"),
    "primelocation": re.compile(r"primelocation\.com/(?:to-rent/)?details/(\d{6,})"),
    "openrent": re.compile(r"openrent\.co\.uk/(?:property-to-rent/[^/?\s]+/)?(\d{6,})"),
}

PORTAL_SENDERS = {
    "rightmove": "rightmove.co.uk",
    "zoopla": "zoopla.co.uk",
    "onthemarket": "onthemarket.com",
    "primelocation": "primelocation.com",
    "openrent": "openrent.co.uk",
}


def _decode_href(href: str) -> str:
    """Tracking links often wrap the real URL, URL-encoded, sometimes twice."""
    out = href
    for _ in range(3):
        dec = unquote(out)
        if dec == out:
            break
        out = dec
    return out


def _identify(href: str) -> tuple[str, str] | None:
    dec = _decode_href(href)
    for portal, rx in PORTALS.items():
        m = rx.search(dec)
        if m:
            return portal, m.group(1)
    return None


def canonical_url(portal: str, listing_id: str) -> str:
    return {
        "rightmove": f"https://www.rightmove.co.uk/properties/{listing_id}",
        "zoopla": f"https://www.zoopla.co.uk/to-rent/details/{listing_id}/",
        "onthemarket": f"https://www.onthemarket.com/details/{listing_id}/",
        "primelocation": f"https://www.primelocation.com/to-rent/details/{listing_id}/",
        "openrent": f"https://www.openrent.co.uk/{listing_id}",
    }[portal]


def _block_for(link: Tag, max_chars: int = 900) -> str:
    """Text of the smallest ancestor of `link` that mentions a price."""
    node: Tag | None = link
    best = link.get_text(" ", strip=True)
    for _ in range(8):
        node = node.parent if node is not None else None
        if node is None or node.name in ("body", "html", "[document]"):
            break
        text = node.get_text(" ", strip=True)
        if len(text) > max_chars:
            break
        best = text
        if "£" in text and len(_PRICE_RX.findall(text)) == 1:
            return text
    return best


_PRICE_RX = re.compile(r"£\s?\d[\d,]*")


def _address_from_block(text: str) -> str:
    # Typical: "Wimpole Street, Marylebone, London W1G" - take the segment with a district
    for seg in re.split(r"\s{2,}|\|| - | · ", text):
        if n.DISTRICT_RE.search(seg.upper()) and "," in seg and "£" not in seg:
            return seg.strip()
    m = re.search(r"([A-Z][\w' .-]+(?:Street|Road|Square|Place|Lane|Row|Mews|Gardens|Court|Terrace|Crescent|Way)[^£]{0,60}?(?:(?:WC|EC|SW|NW|SE|W|N|E)\d{1,2}[A-Z]?))", text)
    return m.group(1).strip() if m else ""


def parse_alert_html(html: str, sender: str = "", subject: str = "") -> list[ListingCandidate]:
    soup = BeautifulSoup(html, "lxml")
    found: dict[tuple[str, str], ListingCandidate] = {}
    for a in soup.find_all("a", href=True):
        ident = _identify(a["href"])
        if not ident:
            continue
        portal, lid = ident
        key = (portal, lid)
        block = _block_for(a)
        c = found.get(key)
        if c is None:
            c = ListingCandidate(
                source_id=f"{portal}_email", external_id=lid,
                url=canonical_url(portal, lid), channel="portal_email",
            )
            found[key] = c
        if c.rent_pcm is None:
            pcm, pw = n.parse_price(block)
            c.set("rent_pcm", pcm)
            c.set("rent_pw", pw)
        if c.bedrooms is None:
            c.set("bedrooms", n.parse_bedrooms(block))
        if not c.address:
            c.set("address", _address_from_block(block), INFERRED)
        if not c.postcode:
            c.set("postcode", n.find_postcode(block))
        if c.size_sqm is None:
            sqm, sqft = n.parse_size(block)
            c.set("size_sqm", sqm)
            c.set("size_sqft", sqft)
        if not c.agent_name:
            m = re.search(r"(?:Marketed by|Added by|Listed by|Agent:)\s*([A-Z][^£\n|]{2,60}?)(?:\s{2,}|,|$| - )", block)
            if m:
                c.set("agent_name", m.group(1).strip())
        if not c.title:
            c.set("title", block[:160])
        img = a.find("img")
        if img and img.get("src") and not c.image_urls:
            c.set("image_urls", [img["src"]])
        if c.status == "unknown":
            t = (block + " " + subject).lower()
            if "reduced" in t:
                c.raw["price_reduced"] = True
            c.status = "available"
            c.evidence["status"] = INFERRED
        c.raw.setdefault("email_sender", sender)
        c.raw.setdefault("email_subject", subject)
    return list(found.values())


def _html_body(msg: Message) -> str:
    html, text = "", ""
    for part in msg.walk() if msg.is_multipart() else [msg]:
        ctype = part.get_content_type()
        if part.get_content_disposition() == "attachment":
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        charset = part.get_content_charset() or "utf-8"
        body = payload.decode(charset, errors="replace")
        if ctype == "text/html" and not html:
            html = body
        elif ctype == "text/plain" and not text:
            text = body
    if html:
        return html
    # Plain-text alert: wrap URLs as links so the same parser applies
    return "<html><body>" + re.sub(r"(https?://\S+)", r'<a href="\1">\1</a>', text.replace("\n", "<br>")) + "</body></html>"


def parse_message(raw: bytes) -> tuple[dict, list[ListingCandidate]]:
    msg = email.message_from_bytes(raw)
    sender = parseaddr(msg.get("From", ""))[1].lower()
    subject = str(email.header.make_header(email.header.decode_header(msg.get("Subject", ""))))
    try:
        received = parsedate_to_datetime(msg.get("Date")).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        received = None
    meta = {
        "message_id": (msg.get("Message-ID") or "").strip() or f"nomid-{hash(raw)}",
        "sender": sender, "subject": subject, "received_at": received,
    }
    return meta, parse_alert_html(_html_body(msg), sender, subject)


def sender_allowed(sender: str, allowed: Iterable[str]) -> bool:
    domain = sender.rsplit("@", 1)[-1]
    return any(domain == d or domain.endswith("." + d) for d in allowed)


@register
class ImapAlertCollector(Collector):
    """Reads portal alerts from the search inbox. Never deletes or moves mail."""

    kind = "imap_alerts"

    def __init__(self, source):
        super().__init__(source)
        self.processed: set[str] = set()  # filled by the pipeline from processed_emails
        self.messages: list[dict] = []    # meta of processed messages, saved by the pipeline
        # Agency mailing-list emails: (source id, url) for links to sources we know,
        # and short notes for emails without such links (possible off-market news)
        self.agency_links: list[tuple[str, str]] = []
        self.agency_notes: list[str] = []

    def fetch_raw(self, settings, since_days: int = 3) -> list[bytes]:
        if not (settings.imap_host and settings.imap_user and settings.imap_password):
            raise RuntimeError("IMAP_HOST, IMAP_USER and IMAP_PASSWORD must be set in .env")
        since = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%d-%b-%Y")
        out = []
        with imaplib.IMAP4_SSL(settings.imap_host) as imap:
            imap.login(settings.imap_user, settings.imap_password)
            imap.select(settings.imap_folder, readonly=True)
            senders = settings.imap_allowed_senders or list(PORTAL_SENDERS.values())
            ids: set[bytes] = set()
            for dom in senders:
                typ, data = imap.search(None, "SINCE", since, "FROM", f'"{dom}"')
                if typ == "OK" and data and data[0]:
                    ids.update(data[0].split())
            for mid in sorted(ids, key=int):
                typ, data = imap.fetch(mid, "(BODY.PEEK[])")
                if typ == "OK" and data and isinstance(data[0], tuple):
                    out.append(data[0][1])
        return out

    def collect(self, ctx: CollectContext) -> CollectResult:
        from ..config import get_settings

        settings = get_settings()
        res = CollectResult()
        allowed = settings.imap_allowed_senders or list(PORTAL_SENDERS.values())
        for raw in self.fetch_raw(settings, int(self.source.get("since_days", 3))):
            meta, cands = parse_message(raw)
            if meta["message_id"] in self.processed:
                continue
            if not sender_allowed(meta["sender"], allowed):
                continue
            meta["listings_found"] = len(cands)
            self.messages.append(meta)
            res.candidates.extend(cands)
            if not cands and not any(meta["sender"].endswith(d) for d in PORTAL_SENDERS.values()):
                links = agency_links_in(raw, settings.sources)
                self.agency_links.extend(links)
                if not links:
                    self.agency_notes.append(f"Agency email from {meta['sender']}: {meta['subject']}")
        return res


def agency_links_in(raw: bytes, sources: list[dict]) -> list[tuple[str, str]]:
    """Links in an agency email that point to listings on a configured website source."""
    msg = email.message_from_bytes(raw)
    soup = BeautifulSoup(_html_body(msg), "lxml")
    out: list[tuple[str, str]] = []
    for a in soup.find_all("a", href=True):
        href = _decode_href(a["href"])
        for m in re.finditer(r"https?://[^\s\"'<>]+", href):
            url = m.group(0).split("#")[0]
            for s in sources:
                if s.get("kind") == "generic_html" and s.get("enabled", True) and re.search(s["link_pattern"], url):
                    if (s["id"], url) not in out:
                        out.append((s["id"], url))
    return out[:20]
