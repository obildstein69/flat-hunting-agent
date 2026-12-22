"""Scoring, alerts, Telegram flows, emails, viewings and learning (no network)."""

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from flathunt import bot, correspond, learn, notify, scoring, viewings
from flathunt import db as dbm
from flathunt.config import Settings
from flathunt.geo.boundary import Boundary
from flathunt.geo.transport import Transport
from flathunt.models import ListingCandidate
from flathunt.pipeline import IngestStats, ingest
from flathunt.scoring import rescore_changed, score_property

ROOT = Path(__file__).resolve().parents[1]


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.configured = True
        self.chat_id = "1"

    def send(self, text, buttons=None, disable_preview=True):
        self.sent.append((text, buttons))
        return len(self.sent)

    def send_photo(self, url, caption, buttons=None):
        return self.send(caption, buttons)

    def send_card(self, text, photos, buttons=None):
        self.photos = photos
        return self.send(text, buttons)

    def answer_callback(self, *a, **k):
        pass

    def is_allowed(self, user, chat):
        return str(chat) == self.chat_id


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=tmp_path / "t.db", config_dir=ROOT / "config", raw_dir=tmp_path / "raw")


@pytest.fixture
def env(settings):
    conn = dbm.connect(":memory:")
    dbm.init_db(conn)
    dbm.sync_sources(conn, settings.sources)
    crit = settings.criteria
    b = Boundary(ROOT / "config" / "boundary.geojson", 100, 40)
    return conn, crit, b


def good_flat(**kw):
    c = ListingCandidate(
        source_id="hdwe", external_id=kw.pop("ext", "9001"), url="https://www.hdwe.co.uk/x/9001",
        title="2 bedroom flat to rent in Marylebone", address="Weymouth Street, Marylebone W1G",
        lat=51.5205, lng=-0.1480, rent_pcm=3650, bedrooms=2, size_sqm=92, floor="3",
        features=["porter", "lift"], status="available", landlord_name="Howard de Walden Estate",
        agent_name="Howard de Walden Estate", description="Newly refurbished, bright lateral flat with wooden floors.",
        image_urls=["https://example.com/a.jpg"],
    )
    c.evidence.update({k: "stated" for k in ("rent_pcm", "bedrooms", "size_sqm", "lat", "lng")})
    c.evidence["floor"] = "inferred"
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def test_score_good_flat(env):
    conn, crit, b = env
    dbm.upsert_organisation(conn, "Howard de Walden Estate", "estate", 1)
    ingest(conn, good_flat(), b, crit, IngestStats())
    p = conn.execute("SELECT * FROM properties").fetchone()
    s = score_property(conn, p, crit, Transport(None))
    assert not s.hard_fail
    assert s.sub_scores["landlord"] == 9.5
    assert s.total >= 7.0 and s.confidence == "High"
    assert s.show


def test_score_hard_fail_and_tube_flag(env):
    conn, crit, b = env
    # Over budget
    ingest(conn, good_flat(ext="1", rent_pcm=4500), b, crit, IngestStats())
    # On top of the Central line under Oxford Street (still inside boundary, just north of Oxford St)
    ingest(conn, good_flat(ext="2", lat=51.5149, lng=-0.1440, address="Oxford Street W1C", size_sqm=75), b, crit, IngestStats())
    rows = conn.execute("SELECT * FROM properties ORDER BY id").fetchall()
    s1 = score_property(conn, rows[0], crit, Transport(None))
    assert s1.total == 0 and "over" in s1.hard_fail[0]
    s2 = score_property(conn, rows[1], crit, Transport(None))
    assert not s2.hard_fail  # Tube never excludes
    assert any("Tube line" in f for f in s2.flags)
    assert s2.sub_scores["quietness"] < 5


def test_rent_limit_excludes_bills(env):
    conn, crit, b = env
    # Bloomsbury (Camden council tax): £4,000 rent passes even though bills take it
    # well over £4,200; £4,050 is over the £4,001 limit
    ingest(conn, good_flat(ext="3", lat=51.5190, lng=-0.1290, address="Bedford Square WC1B", rent_pcm=4000, size_sqm=110), b, crit, IngestStats())
    s = score_property(conn, conn.execute("SELECT * FROM properties").fetchone(), crit, Transport(None))
    assert s.bills["council"] == "camden" and s.all_in_pcm > 4200
    assert not any("rent" in h or "all-in" in h for h in s.hard_fail)
    conn.execute("UPDATE properties SET current_rent_pcm = 4050, facts = json_set(facts, '$.rent_pcm', 4050)")
    s = score_property(conn, conn.execute("SELECT * FROM properties").fetchone(), crit, Transport(None))
    assert any("over £4,001" in h for h in s.hard_fail)


def _first_run_done(conn, source_id="hdwe"):
    conn.execute("INSERT INTO source_runs(source_id, started_at, finished_at, ok) VALUES (?, ?, ?, 1)",
                 (source_id, "2026-11-30T00:00:00+00:00", "2026-11-30T00:05:00+00:00"))


def test_backlog_is_not_alerted(env, settings):
    conn, crit, b = env
    ingest(conn, good_flat(), b, crit, IngestStats())  # seen on the source's first run
    conn.execute("INSERT INTO source_runs(source_id, started_at, finished_at, ok) VALUES ('hdwe', ?, ?, 1)",
                 (dbm.utcnow(), "2999-01-01T00:00:00+00:00"))
    rescore_changed(conn, crit, Transport(None))
    assert notify.eligible(conn) == [] and notify.eligible(conn, fresh_only=False)


def test_instant_alert_card_layout(env, settings):
    conn, crit, b = env
    dbm.upsert_organisation(conn, "Howard de Walden Estate", "estate", 1)
    _first_run_done(conn)
    ingest(conn, good_flat(), b, crit, IngestStats())
    rescore_changed(conn, crit, Transport(None))
    tg = FakeTelegram()
    conn.execute("UPDATE scores SET total = 8.8")
    assert notify.send_instant(conn, tg) == 1
    assert notify.send_instant(conn, tg) == 0  # never twice
    text, buttons = tg.sent[0]
    lines = text.split("\n")
    assert lines[1] == "<b>8.8/10 - Weymouth Street, Marylebone W1G</b>"
    assert lines[2].startswith("About £") and lines[2].endswith("a month including bills")
    assert lines[3] == "92 sqm - 2 bedrooms"
    assert lines[4] == "Howard de Walden Estate"
    assert "View listing on" in lines[5]
    assert tg.photos == ["https://example.com/a.jpg"]
    assert buttons[0][0][0] == "Enquire on the listing" and buttons[0][0][1].startswith("https://")
    assert [t for t, _ in buttons[1]] == ["Not for us", "Tell me more"]


def test_digest_header_and_not_for_us_learns(env, settings):
    conn, crit, b = env
    ingest(conn, good_flat(), b, crit, IngestStats())
    rescore_changed(conn, crit, Transport(None))
    tg = FakeTelegram()
    pid = conn.execute("SELECT id FROM properties").fetchone()[0]
    before = scoring.load_weights(conn)["size"]
    bot._handle_callback(conn, settings, tg, f"nfu:{pid}", "42")
    text, buttons = tg.sent[-1]
    assert "What put you off" in text and buttons[0][1][1] == f"why:{pid}:size"
    bot._handle_callback(conn, settings, tg, f"why:{pid}:size", "42")
    assert scoring.load_weights(conn)["size"] > before
    assert "Size now counts for" in tg.sent[-1][0]
    assert notify.send_digest(conn, tg, "18:00") == 0
    head = tg.sent[-1][0]
    assert "pm update: 0 flats with potential out of" in head and "reviewed since last update" in head
    assert "Nothing new" in head


def test_enquire_opens_whatsapp_or_gmail(env, settings):
    conn, crit, b = env
    c = good_flat()
    c.raw["agent_emails"] = ["lettings@example-agent.co.uk"]
    ingest(conn, c, b, crit, IngestStats())
    pid = conn.execute("SELECT id FROM properties").fetchone()[0]
    label, url = correspond.enquiry_button(conn, settings, pid)
    assert label == "Enquire by email" and url.startswith("https://mail.google.com/") and "lettings%40example-agent.co.uk" in url
    assert "viewing" in url
    c2 = good_flat(ext="9002", address="Wimpole Street, Marylebone W1G", lat=51.5195, lng=-0.1490)
    c2.raw["agent_phones"] = ["+442071234567", "07700 900123"]
    ingest(conn, c2, b, crit, IngestStats())
    pid2 = conn.execute("SELECT MAX(id) FROM properties").fetchone()[0]
    label, url = correspond.enquiry_button(conn, settings, pid2)
    assert label == "Enquire on WhatsApp" and url.startswith("https://wa.me/447700900123?text=")
    subject, body = correspond.pitch(conn, settings, pid2)
    assert "viewing" in body and "2-bedroom flat on Wimpole Street" in body


def test_tell_me_more_is_plain(env, settings):
    conn, crit, b = env
    dbm.upsert_organisation(conn, "Howard de Walden Estate", "estate", 1)
    ingest(conn, good_flat(), b, crit, IngestStats())
    rescore_changed(conn, crit, Transport(None))
    pid = conn.execute("SELECT id FROM properties").fetchone()[0]
    text = bot.details_text(conn, pid)
    assert "Landlord: 9.5/10 (counts for 10%), Howard de Walden Estate, one of the big London estates" in text
    assert "Size: " in text and "92 sqm" in text
    assert "council tax" not in text.lower() and "evidence" not in text


def test_size_gate(env):
    conn, crit, b = env
    ingest(conn, good_flat(size_sqm=None, bedrooms=1), b, crit, IngestStats())
    p = conn.execute("SELECT * FROM properties").fetchone()
    s = score_property(conn, p, crit, Transport(None))
    assert any("usually under 70" in h for h in s.hard_fail)
    ingest(conn, good_flat(ext="9003", size_sqm=None, bedrooms=2, address="Devonshire Place, Marylebone W1G",
                           lat=51.5215, lng=-0.1500), b, crit, IngestStats())
    p = conn.execute("SELECT * FROM properties ORDER BY id DESC").fetchone()
    s = score_property(conn, p, crit, Transport(None))
    assert not s.hard_fail and s.size_evidence == "estimated" and "size estimated, check the floor plan" in s.flags


def test_weekly_prices_and_floorplan_text():
    from flathunt import normalise as n
    from flathunt.floorplan import size_from_text

    assert n.parse_price("£1,525.00 pw")[0] == 6608.33
    assert n.parse_price("£1,800 weekly")[0] == 7800.0
    assert n.parse_price("Weekly rent: £1,900")[0] > 8000
    assert n.parse_price("£1,731 Pw / £7,500 Pcm")[1] == 1731.0
    assert n.parse_price("£4,000 per calendar month")[0] == 4000.0
    assert size_from_text("Bedroom 4.20 x 3.10m\nApprox. Gross Internal Area 893 sq ft / 83.0 sq m") == 83.0
    assert size_from_text("TOTAL APPROX. FLOOR AREA 1,012 SQ.FT. (94.0 SQ.M.)") == 94.0


def test_slot_extraction_and_windows():
    today = datetime(2026, 12, 1, 9, 0)  # a Tuesday
    slots = correspond.find_slots_without_ai("Could you do Thursday at 6.30pm or Saturday 10am? Otherwise 8th December 7pm.", today)
    assert "2026-12-03T18:30" in slots and "2026-12-05T10:00" in slots and "2026-12-08T19:00" in slots
    prof = yaml.safe_load((ROOT / "config" / "profile.yaml").read_text())
    lon = ZoneInfo("Europe/London")
    assert viewings.in_windows(datetime(2026, 12, 3, 18, 30, tzinfo=lon), prof["viewing_windows"], 30)
    assert not viewings.in_windows(datetime(2026, 12, 3, 14, 0, tzinfo=lon), prof["viewing_windows"], 30)


def test_busy_from_ics():
    ics = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART:20261203T180000Z\nDTEND:20261203T190000Z\nSUMMARY:x\nEND:VEVENT\nEND:VCALENDAR\n"
    lon = ZoneInfo("Europe/London")
    busy = viewings.busy_intervals(ics, datetime(2026, 12, 1, tzinfo=lon), datetime(2026, 12, 10, tzinfo=lon))
    assert len(busy) == 1
    assert viewings.is_free(datetime(2026, 12, 3, 18, 30, tzinfo=lon), busy, 30, 20) is False
    assert viewings.is_free(datetime(2026, 12, 5, 10, 0, tzinfo=lon), busy, 30, 20) is True
    ics_out = viewings.invite_ics(datetime(2026, 12, 5, 10, 0, tzinfo=lon), 30, "Viewing", "Weymouth St", "d", "a@b.c", "me@x.y")
    assert "METHOD:REQUEST" in ics_out and "DTSTART:20261205T100000Z" in ics_out


def test_learning_moves_weights(env):
    conn, crit, b = env
    for i in range(6):
        ingest(conn, good_flat(ext=f"L{i}", lat=51.5205 + i * 0.001), b, crit, IngestStats())
    rescore_changed(conn, crit, Transport(None))
    ids = [r[0] for r in conn.execute("SELECT id FROM properties")]
    for i, pid in enumerate(ids):
        # liked flats have high landlord scores, rejected ones low
        conn.execute("UPDATE scores SET sub_scores = ? WHERE property_id = ?",
                     (json.dumps({"landlord": 9.5 if i % 2 == 0 else 3, "quality": 6, "location": 6, "value": 5,
                                  "size": 7, "quietness": 6, "extras": 5}), pid))
        learn.record_feedback(conn, pid, "interested" if i % 2 == 0 else "not_for_us")
    w = learn.retrain(conn)
    assert w and w["landlord"] > 0.10 and abs(sum(w.values()) - 1) < 1e-3


def test_telegram_rejects_strangers(env, settings):
    conn, crit, b = env
    tg = FakeTelegram()
    bot.handle_update(conn, settings, tg, {"message": {"from": {"id": 7}, "chat": {"id": 999}, "text": "/status"}})
    assert tg.sent == []
    bot.handle_update(conn, settings, tg, {"message": {"from": {"id": 7}, "chat": {"id": 1}, "text": "/status"}})
    assert "Sources" in tg.sent[0][0]


class FakeResponse:
    def __init__(self, text, url):
        self.text, self.url, self.content = text, url, text.encode()


class FakeClient:
    user_agent = "test"

    def __init__(self, pages):
        self.pages = pages

    def get(self, url, retries=2):
        if url not in self.pages:
            raise RuntimeError(f"unexpected fetch {url}")
        return FakeResponse(self.pages[url], url)

    def allowed(self, url):
        return True

    def close(self):
        pass


def test_end_to_end_run(settings, monkeypatch):
    """HDWE run -> ingest -> score -> instant alert, offline."""
    from flathunt.app import score_and_alert
    from flathunt.runner import run_source

    conn = dbm.connect(":memory:")
    dbm.init_db(conn)
    dbm.sync_sources(conn, settings.sources)
    src = next(s for s in settings.sources if s["id"] == "hdwe")
    client = FakeClient({src["url"]: (ROOT / "tests" / "fixtures" / "hdwe_residential.html").read_text()})
    monkeypatch.setattr("flathunt.runner.geocode_postcode", lambda *a, **k: None)
    rep = run_source(conn, settings, src, client)
    assert rep.ok and rep.stats.new_properties == 3
    tg = FakeTelegram()
    score_and_alert(conn, settings, tg)
    assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 3
    # all three HDWE flats fail a hard limit (rent or size), so nothing is sent
    assert tg.sent == []
    # second run: nothing new, nothing changed
    rep2 = run_source(conn, settings, src, client)
    assert rep2.stats.new_properties == 0 and rep2.stats.changed == 0
    assert conn.execute("SELECT consecutive_errors FROM sources WHERE id = 'hdwe'").fetchone()[0] == 0


def test_digest_due_catches_up_after_delays(tmp_path):
    from datetime import datetime

    from flathunt.app import digest_due
    from flathunt.db import connect, init_db

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    assert digest_due(conn, datetime(2026, 12, 2, 11, 50)) is None
    assert digest_due(conn, datetime(2026, 12, 2, 12, 31)) == "12:00"
    conn.execute("INSERT INTO meta(key, value) VALUES ('digest_12:00', '2026-12-02')")
    assert digest_due(conn, datetime(2026, 12, 2, 13, 7)) is None
    assert digest_due(conn, datetime(2026, 12, 2, 18, 40)) == "18:00"
    assert digest_due(conn, datetime(2026, 12, 3, 12, 7)) == "12:00"


def test_spend_notices(env, monkeypatch):
    from flathunt import ai

    conn, _, _ = env
    monkeypatch.setenv("AI_ENABLED", "true")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("AI_MONTHLY_CAP_USD", "10")
    assert ai.spend_notice(conn) is None
    conn.execute("INSERT INTO ai_usage(created_at, model, purpose, input_tokens, output_tokens, cost_usd) VALUES (?,?,?,?,?,?)",
                 (dbm.utcnow(), ai.SONNET, "t", 1, 1, 8.5))
    assert "Heads-up" in ai.spend_notice(conn)
    assert ai.spend_notice(conn) is None  # once a month
    conn.execute("UPDATE ai_usage SET cost_usd = 9.99")
    with pytest.raises(ai.SpendCapReached):
        ai._call(conn, ai.SONNET, "t", [], {}, 800, 9000)
    assert "reached this month's $10 limit" in ai.spend_notice(conn)


def test_detail_extras_floorplans_negotiator_whatsapp():
    from flathunt.collectors.html_extract import parse_detail

    portico = ('<html><h1>4 bedroom apartment, Maddox Street W1S</h1><p>£15,000 pcm</p><script>var d="{\\"crm_id\\":\\"PBL250030\\",'
               '\\"floorplan\\":[{\\"id\\":1,\\"url\\":\\"https://cdn.x/FLP_a_original.jpg\\"}],\\"crm_negotiator_details\\":'
               '{\\"email\\":\\"h.garside@portico.com\\",\\"mobile_phone\\":\\"07917668328\\"}}'
               ',{\\"crm_id\\":\\"PBL999\\",\\"floorplan\\":[{\\"url\\":\\"https://cdn.x/FLP_other.jpg\\"}]}";</script></html>')
    c = parse_detail(portico, "https://www.portico.com/x/pbl250030/", "portico", "pbl250030")
    assert c.floorplan_urls == ["https://cdn.x/FLP_a_original.jpg"]
    assert c.raw["agent_emails"][0] == "h.garside@portico.com" and "07917668328" in c.raw["agent_phones"]
    dexters = ('<html><h1>Flat to rent, Great Cumberland Place W1H</h1><span>£1,731 Pw / £7,500 Pcm</span>'
               '<div id="floorplan-modal"><div class="floorplan-image"><img src="https://cdn.x/property_image.940x/fp1.jpg"></div></div>'
               '<a class="btn" href="http://images.portalimages.com/b/brochure.pdf">Brochure</a></html>')
    c = parse_detail(dexters, "https://www.dexters.co.uk/x/288359", "dexters_central", "288359")
    assert c.floorplan_urls == ["https://cdn.x/property_image.940x/fp1.jpg", "http://images.portalimages.com/b/brochure.pdf"]
    hdwe = ('<html><h1>Marylebone High Street</h1><p>A second floor flat with wooden flooring throughout.</p>'
            '<div style="background-image: url(\'/images/mfiles/262445-3.jpg\');"></div><a href="/images/mfiles/262444-1.pdf">Floorplan</a>'
            '<a href="/images/mfiles/620615-2.pdf">EPC</a></html>')
    c = parse_detail(hdwe, "https://www.hdwe.co.uk/item/2661", "hdwe", "2661")
    assert c.floorplan_urls == ["https://www.hdwe.co.uk/images/mfiles/262444-1.pdf"]
    assert "https://www.hdwe.co.uk/images/mfiles/262445-3.jpg" in c.image_urls and c.floor == "2"
    glp = ('<html><h1>3 Bedroom Mews, Bingham Place, Marylebone, W1U</h1><p>£5,750 pw £24,917 pcm</p>'
           '<script>{"lat":"51.5215709","lang":"-0.1534976"}</script>'
           '<a href="https://api.whatsapp.com/send/?phone=442077344062&text&type=phone_number">WhatsApp</a></html>')
    c = parse_detail(glp, "https://www.greaterlondonproperties.co.uk/x-560240/", "glp", "560240")
    assert round(c.lat, 3) == 51.522 and c.raw["agent_whatsapp"] == "442077344062"


def test_onthemarket_alert_email():
    from flathunt.collectors.email_alerts import parse_alert_html

    html = (ROOT / "tests" / "fixtures" / "alert_onthemarket.html").read_text()
    [c] = parse_alert_html(html)
    assert c.url == "https://www.onthemarket.com/details/20852633/"
    assert c.rent_pcm == 2800 and c.bedrooms == 1
    assert c.address == "Jenner House, Hunter Street, London, WC1N"
    assert c.agent_name == "Chestertons - Covent Garden"
    assert c.raw["agent_phones"] == ["02080227382"]


def test_only_above_six_is_shared():
    assert not scoring.worth_sharing(5.4, "High")
    assert scoring.worth_sharing(5.5, "Medium")
    assert not scoring.worth_sharing(5.9, "Low")
    assert scoring.worth_sharing(6.0, "Low")
    assert not scoring.worth_sharing(None, "High")


def test_group_with_two_people(env, settings, monkeypatch):
    from flathunt.telegram import Telegram

    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "111, 222")
    tg = Telegram(token="x", chat_id="-100500")
    assert tg.is_allowed(111, -100500) and tg.is_allowed(222, "-100500")
    assert not tg.is_allowed(333, -100500)
    assert not tg.is_allowed(111, 111)  # a private chat with the bot is not the group


def test_shortlist_teaches_and_retrains(env, settings):
    conn, crit, b = env
    for i in range(6):
        ingest(conn, good_flat(ext=str(9100 + i), size_sqm=75 + i * 10), b, crit, IngestStats())
    rescore_changed(conn, crit, Transport(None))
    pids = [r[0] for r in conn.execute("SELECT id FROM properties ORDER BY id")]
    tg = FakeTelegram()
    bot._handle_callback(conn, settings, tg, f"more:{pids[5]}", "42")
    text, buttons = tg.sent[-1]
    assert buttons[-1] == [("Shortlist it", f"like:{pids[5]}"), ("Not for us", f"nfu:{pids[5]}")]
    for pid in pids[3:]:
        bot._handle_callback(conn, settings, tg, f"like:{pid}", "42")
    for pid in pids[:2]:
        bot._handle_callback(conn, settings, tg, f"nfu:{pid}", "42")
    assert "Shortlisted" in tg.sent[1][0]
    assert any("fine-tuned the rating" in t for t, _ in tg.sent)
    tg.sent.clear()
    bot._handle_command(conn, settings, tg, "/shortlist")
    assert len(tg.sent) == 3


def test_tracking_links_are_followed(monkeypatch):
    import httpx

    from flathunt.collectors import email_alerts

    real = httpx.Client

    def handler(request):
        if "track.example" in str(request.url):
            return httpx.Response(302, headers={"location": "https://www.rightmove.co.uk/properties/171234567#/"})
        return httpx.Response(200)

    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), follow_redirects=kw.get("follow_redirects", False)))
    html = ('<div><a href="https://track.example/c/abc"><img src="x.jpg"></a><p>£3,500 pcm</p>'
            '<a href="https://track.example/c/def">2 bedroom flat to rent</a><p>Harley Street, London W1G</p>'
            '<a href="https://other.example/mail">Email Agent</a></div>')
    [c] = email_alerts.parse_alert_html(email_alerts.resolve_tracking_links(html))
    assert c.external_id == "171234567" and c.rent_pcm == 3500 and c.bedrooms == 2


def test_selection_of_the_day(env, settings):
    conn, crit, b = env
    ingest(conn, good_flat(), b, crit, IngestStats())
    rescore_changed(conn, crit, Transport(None))
    tg = FakeTelegram()
    assert notify.send_selection(conn, tg) == 1
    assert "Selection of the day: 1 flat of 5.5/10 or more" in tg.sent[0][0]
    assert tg.sent[1][1][-1][0][0] == "Not for us"


def test_today_command(env, settings):
    conn, crit, b = env
    ingest(conn, good_flat(), b, crit, IngestStats())
    rescore_changed(conn, crit, Transport(None))
    tg = FakeTelegram()
    bot._handle_command(conn, settings, tg, "/today@MyFlatBot")
    assert "Selection of the day: 1 flat" in tg.sent[0][0] and len(tg.sent) == 2


def test_audit_funnel(env):
    from flathunt import audit

    conn, crit, b = env
    ingest(conn, good_flat(), b, crit, IngestStats())
    ingest(conn, good_flat(ext="9200", rent_pcm=9000, address="Wimpole Street, Marylebone W1G", lat=51.5195, lng=-0.1490), b, crit, IngestStats())
    rescore_changed(conn, crit, Transport(None))
    text = audit.report(conn)
    assert "Live flats inside the area: 2" in text and "shared (above the bar): 1" in text and "ruled out - " in text


def test_zoopla_alert_cards_are_kept_apart():
    from flathunt.collectors.email_alerts import parse_alert_html

    html = (ROOT / "tests" / "fixtures" / "alert_zoopla.html").read_text()
    got = {c.external_id: (c.rent_pcm, c.bedrooms, c.address) for c in parse_alert_html(html)}
    assert got["75016989"] == (3683, 1, "St Martins Lane, Covent Garden WC2N")
    assert got["75016612"] == (3000, 1, "Devonshire Street, Marylebone, London W1W")
    assert got["75015414"] == (4000, 2, "Beaumont Street, Marylebone, London W1G")


def test_rebuild_portal_email_flats(env):
    from flathunt.collectors.email_alerts import rebuild_portal_email_flats

    conn, crit, b = env
    c = good_flat(ext="555")
    c.source_id, c.channel = "zoopla_email", "portal_email"
    ingest(conn, c, b, crit, IngestStats())
    ingest(conn, good_flat(), b, crit, IngestStats())
    rescore_changed(conn, crit, Transport(None))
    assert rebuild_portal_email_flats(conn) == 1
    assert conn.execute("SELECT COUNT(*) FROM listings WHERE channel = 'portal_email'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 1
