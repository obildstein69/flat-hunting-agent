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
    "rightmove_com": "rightmove.com",  # Rightmove mails from rightmove.com as well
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


def _listing_ids(node: Tag) -> set[str]:
    ids = set()
    for a in node.find_all("a", href=True):
        ident = _identify(a["href"])
        if ident:
            ids.add(ident[1])
    return ids


def _block_node(link: Tag, max_chars: int = 900) -> Tag:
    """The listing card around `link`: the largest ancestor that links to this
    listing only. Falls back to the old rule (an ancestor with exactly one price)
    for emails whose cards cannot be told apart by their links."""
    ident = _identify(link.get("href", ""))
    node: Tag | None = link
    best: Tag = link
    if ident:
        for _ in range(12):
            node = node.parent if node is not None else None
            if node is None or node.name in ("body", "html", "[document]"):
                break
            if _listing_ids(node) - {ident[1]}:
                break  # this level already holds another listing
            if len(node.get_text(" ", strip=True)) > max_chars:
                break  # a one-listing email: stop before the footer
            best = node
        if "£" in best.get_text(" ", strip=True) and len(best.get_text(" ", strip=True)) <= max_chars * 2:
            return best
    node, best = link, link
    for _ in range(8):
        node = node.parent if node is not None else None
        if node is None or node.name in ("body", "html", "[document]"):
            break
        text = node.get_text(" ", strip=True)
        if len(text) > max_chars:
            break
        best = node
        if "£" in text and len(_PRICE_RX.findall(text)) == 1:
            return node
    return best


def _card_node(block: Tag, max_chars: int = 2500) -> Tag:
    """Widen the listing card to include the agent strip (logo, phone) that often
    sits in a sibling row, without swallowing the next listing."""
    node = block
    for _ in range(4):
        parent = node.parent
        if parent is None or parent.name in ("body", "html", "[document]"):
            break
        text = parent.get_text(" ", strip=True)
        if len(text) > max_chars or len(_PRICE_RX.findall(text)) > 1:
            break
        node = parent
    return node


def _block_for(link: Tag, max_chars: int = 900) -> str:
    return _block_node(link, max_chars).get_text(" ", strip=True)


def _address_from_alt(alt: str) -> str:
    # OnTheMarket/Rightmove photos: "1 bedroom flat to rent - Jenner House, Hunter Street, London, WC1N"
    if " - " not in alt:
        return ""
    tail = alt.split(" - ", 1)[1].strip()
    if "," in tail and (n.DISTRICT_RE.search(tail.upper()) or n.find_postcode(tail)):
        return tail
    return ""


def _agent_from_card(card: Tag) -> str:
    for img in card.find_all("img"):
        src = (img.get("src") or "").lower()
        alt = (img.get("alt") or "").strip()
        if alt and ("/agents/" in src or "/branch" in src or "logo" in src or "logo" in alt.lower()):
            return re.sub(r"\s*logo$", "", alt, flags=re.I).strip()
    return ""


def _phones_from_card(card: Tag) -> list[str]:
    out: list[str] = []
    for a in card.find_all("a", href=True):
        h = a["href"]
        if h.lower().startswith("tel:"):
            num = re.sub(r"[^\d+]", "", h[4:])
            if len(num) >= 10 and num not in out:
                out.append(num)
    return out


_PRICE_RX = re.compile(r"£\s?\d[\d,]*")


_TO_RENT_ADDR = re.compile(r"to (?:rent|let)\s+(.{3,90}?\b(?:WC|EC|SW|NW|SE|W|N|E)\d{1,2}[A-Z]?)\b")
_ROOM_PREFIX = re.compile(r"^(?:\d+\s+(?:receptions?|baths?|bathrooms?|beds?|bedrooms?)\s+)+", re.I)


def _address_from_block(text: str) -> str:
    # Zoopla/OnTheMarket cards: "1 bed flat to rent [1 reception] Grosvenor Hill, Mayfair, London W1K"
    m = _TO_RENT_ADDR.search(text)
    if m and "£" not in m.group(1):
        return _ROOM_PREFIX.sub("", m.group(1).strip())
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
        node = _block_node(a)
        block = node.get_text(" ", strip=True)
        card = _card_node(node)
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
        img = a.find("img")
        if not c.address and img is not None:
            c.set("address", _address_from_alt(img.get("alt") or ""), INFERRED)
        if not c.address:
            c.set("address", _ROOM_PREFIX.sub("", _address_from_block(block)), INFERRED)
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
        if not c.agent_name:
            c.set("agent_name", _agent_from_card(card))
        phones = _phones_from_card(card)
        if phones:
            c.raw.setdefault("agent_phones", phones)
        if not c.title:
            c.set("title", block[:160])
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
            if not cands and any(meta["sender"].endswith(d) for d in PORTAL_SENDERS.values()):
                # Some alerts hide listing links behind opaque click-tracking URLs: follow them once
                cands = parse_alert_html(resolve_tracking_links(_html_body(email.message_from_bytes(raw))),
                                         meta["sender"], meta["subject"])
            meta["listings_found"] = len(cands)
            self.messages.append(meta)
            res.candidates.extend(cands)
            if not cands and not any(meta["sender"].endswith(d) for d in PORTAL_SENDERS.values()):
                links = agency_links_in(raw, settings.sources)
                self.agency_links.extend(links)
                if not links:
                    self.agency_notes.append(f"Agency email from {meta['sender']}: {meta['subject']}")
        return res


_LISTING_ANCHOR = re.compile(r"£|to rent|to let|bedroom|\bbed\b|studio|apartment|flat|house", re.I)


def _follow(client, url: str, hops: int = 5) -> str:
    """Follow redirects by hand, stopping as soon as a portal listing URL appears
    (so the portal page itself is never downloaded)."""
    for _ in range(hops):
        if _identify(url):
            return url
        try:
            r = client.get(url)
        except Exception:
            return url
        if _identify(str(r.url)):
            return str(r.url)
        loc = r.headers.get("location")
        if not (300 <= r.status_code < 400 and loc):
            # Some trackers answer 200 with a meta refresh or script redirect
            m = re.search(r"""(?:url=|location(?:\.href)?\s*=\s*['"])(https?://[^'" >]+)""", r.text[:5000], re.I)
            return m.group(1) if m else url
        url = str(r.url.join(loc))
    return url


# Bump when a parser fix means past portal alert emails should be read again
PARSER_VERSION = "2026-12-22"
REREAD_DAYS = 35


def rebuild_portal_email_flats(conn) -> int:
    """Forget what was read from portal alert emails so they are read again with the
    fixed parser. Flats you reacted to, were told about or contacted are kept."""
    keep = """EXISTS (SELECT 1 FROM feedback f WHERE f.property_id = p.id)
              OR EXISTS (SELECT 1 FROM notifications n WHERE n.property_id = p.id)
              OR EXISTS (SELECT 1 FROM conversations c WHERE c.property_id = p.id)
              OR EXISTS (SELECT 1 FROM viewings v WHERE v.property_id = p.id)"""
    ids = [r[0] for r in conn.execute("SELECT id FROM listings WHERE channel = 'portal_email'")]
    if ids:
        q = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM listing_snapshots WHERE listing_id IN ({q})", ids)
        conn.execute(f"UPDATE media SET listing_id = NULL WHERE listing_id IN ({q})", ids)
        conn.execute(f"UPDATE events SET listing_id = NULL WHERE listing_id IN ({q})", ids)
        conn.execute(f"DELETE FROM listings WHERE id IN ({q})", ids)
    orphans = [r[0] for r in conn.execute(
        f"SELECT p.id FROM properties p WHERE NOT EXISTS (SELECT 1 FROM listings l WHERE l.property_id = p.id) AND NOT ({keep})")]
    if orphans:
        q = ",".join("?" * len(orphans))
        for table in ("media", "assessments", "scores", "events"):
            conn.execute(f"DELETE FROM {table} WHERE property_id IN ({q})", orphans)
        conn.execute(f"DELETE FROM properties WHERE id IN ({q})", orphans)
    conn.execute("UPDATE properties SET current_status = 'removed' WHERE NOT EXISTS "
                 "(SELECT 1 FROM listings l WHERE l.property_id = properties.id)")
    conn.execute("DELETE FROM processed_emails WHERE sender LIKE '%rightmove%' OR sender LIKE '%zoopla%' OR sender LIKE '%onthemarket%'")
    conn.commit()
    return len(ids)


def resolve_tracking_links(html: str, limit: int = 80) -> str:
    """Replace click-tracking links on listing photos and titles with the listing URL they lead to."""
    import httpx

    soup = BeautifulSoup(html, "lxml")
    cache: dict[str, str] = {}
    with httpx.Client(timeout=10, follow_redirects=False, headers={"User-Agent": "Mozilla/5.0"}) as client:
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not href.startswith("http") or _identify(href):
                continue
            if not (a.find("img") or _LISTING_ANCHOR.search(a.get_text(" ", strip=True))):
                continue
            if href not in cache:
                if len(cache) >= limit:
                    continue
                cache[href] = _follow(client, href)
            a["href"] = cache[href]
    if cache:
        found = sum(1 for v in cache.values() if _identify(v))
        log.info("tracking links: %d followed, %d led to listings", len(cache), found)
        if not found:
            log.warning("alert email: %d tracking links followed but none led to a listing", len(cache))
    return str(soup)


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
