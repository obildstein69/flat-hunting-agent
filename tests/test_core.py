from pathlib import Path

import pytest

from flathunt import db as dbm
from flathunt import normalise as n
from flathunt.collectors import hdwe
from flathunt.collectors.email_alerts import parse_alert_html
from flathunt.collectors.html_extract import parse_detail
from flathunt.geo.boundary import Boundary
from flathunt.pipeline import IngestStats, ingest, mark_removed

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"


@pytest.fixture
def boundary():
    return Boundary(ROOT / "config" / "boundary.geojson", 100, 40)


@pytest.fixture
def criteria():
    import yaml
    return yaml.safe_load((ROOT / "config" / "criteria.yaml").read_text())


@pytest.fixture
def conn():
    c = dbm.connect(":memory:")
    dbm.init_db(c)
    dbm.sync_sources(c, [{"id": "hdwe", "name": "HDWE", "kind": "hdwe_json", "url": "https://www.hdwe.co.uk/x"},
                         {"id": "glp", "name": "GLP", "kind": "generic_html", "index_urls": ["https://x"]}])
    return c


def test_price():
    assert n.parse_price("£925 per week") == (pytest.approx(4008.33, 0.01), 925)
    assert n.parse_price("£4,242 pcm")[0] == 4242
    assert n.parse_price("Rent £3,800 a month")[0] == 3800


def test_size():
    assert n.parse_size("893 sq ft / 83 sq m") == (83, 893)
    sqm, sqft = n.parse_size("approx 1,076 sq ft")
    assert round(sqm) == 100 and sqft == 1076


def test_floor_and_status():
    assert n.parse_floor("a bright third floor flat with lift") == "3"
    assert n.parse_floor("Lower ground floor apartment") == "lower_ground"
    assert n.parse_floor("2nd floor") == "2"
    assert n.parse_status("Apartment in Fitzrovia Let Agreed") == "let_agreed"
    assert n.parse_furnishing("Furnished/Unfurnished") == "flexible"


def test_postcode():
    assert n.find_postcode("12 Wimpole Street, London W1G 9SX") == "W1G 9SX"
    assert n.find_district("Goodge Street, Fitzrovia, W1T") == "W1T"


def test_boundary(boundary):
    assert boundary.check(51.5165, -0.1445).status == "inside"          # Cavendish Square
    assert boundary.check(51.5250, -0.1290).status in ("inside", "near_edge")  # Tavistock Square
    assert boundary.check(51.5153, -0.1323).status == "outside"         # Soho Square
    assert boundary.check(51.5245, -0.1185).status == "outside"         # Mecklenburgh Square
    assert boundary.check(51.5170, -0.1630).status == "edgware_buffer"  # 60 m from Edgware Road
    assert boundary.check(51.5199, -0.1679).status == "edgware_buffer"  # on Edgware Road
    cg = boundary.check(51.5117, -0.1229)
    assert cg.zone == "covent_garden" and "extended_area" in cg.flags


def test_hdwe_parse():
    cands = hdwe.parse_index((FIX / "hdwe_residential.html").read_text(), "https://www.hdwe.co.uk/our-properties/residential-homes")
    assert len(cands) == 3
    c = cands[0]
    assert c.bedrooms == 2 and c.size_sqm == 82.96 and round(c.rent_pcm) == 4008
    assert c.status == "available" and cands[1].status == "under_offer"
    assert c.url.startswith("https://www.hdwe.co.uk/our-properties/residential-homes/item/2661")


def test_ingest_dedup_and_removal(conn, boundary, criteria):
    html = (FIX / "hdwe_residential.html").read_text()
    stats = IngestStats()
    for c in hdwe.parse_index(html, "https://www.hdwe.co.uk/"):
        ingest(conn, c, boundary, criteria, stats)
    assert stats.new_properties == 3
    # Same flat advertised by an agency 10 m away, same beds and size -> merged
    from flathunt.models import ListingCandidate
    dup = ListingCandidate(source_id="glp", external_id="a1", url="https://glp/a1", address="Marylebone High Street, W1U",
                           lat=51.51960, lng=-0.151900, bedrooms=2, size_sqm=83.5, rent_pcm=3990)
    pid = ingest(conn, dup, boundary, criteria, stats)
    assert stats.new_properties == 3
    assert conn.execute("SELECT COUNT(*) FROM listings WHERE property_id = ?", (pid,)).fetchone()[0] == 2
    # Price drop on re-ingest is recorded as an event
    cands = hdwe.parse_index(html, "https://www.hdwe.co.uk/")
    cands[0].rent_pcm = 3700
    ingest(conn, cands[0], boundary, criteria, stats)
    assert ("price_change", pid) in stats.events
    # Listing gone from source -> removed
    assert mark_removed(conn, "hdwe", {"2661", "1710"}, stats) == 1


def test_verdicts(conn, boundary, criteria):
    stats = IngestStats()
    for c in hdwe.parse_index((FIX / "hdwe_residential.html").read_text(), "https://www.hdwe.co.uk/"):
        ingest(conn, c, boundary, criteria, stats)
    rows = {r["bedrooms"]: (r["phase1_verdict"], r["phase1_reasons"]) for r in conn.execute("SELECT * FROM properties")}
    assert rows[2][0] == "rejected" and "above" in rows[2][1]   # £4,008 pcm > £3,900
    assert rows[1][0] == "rejected"                              # 48 sqm


def test_alert_email():
    html = (FIX / "alert_rightmove.html").read_text()
    cands = parse_alert_html(html, "alerts@rightmove.co.uk")
    assert len(cands) == 2
    a = cands[0]
    assert a.external_id == "158123456" and a.rent_pcm == 3750 and a.bedrooms == 2
    assert "W1G" in a.address
    assert cands[1].source_id == "rightmove_email" and cands[1].rent_pcm == pytest.approx(3466.67, 0.01)


def test_generic_detail():
    html = (FIX / "glp_detail.html").read_text()
    c = parse_detail(html, "https://www.greaterlondonproperties.co.uk/property/to-let/x/", "glp", "x")
    assert c.rent_pcm == 4242 and c.bedrooms == 2 and c.status == "let_agreed"
    assert c.floor == "top" and c.furnishing == "flexible"


def test_dexters_detail():
    html = (FIX / "dexters_detail.html").read_text()
    c = parse_detail(html, "https://www.dexters.co.uk/property-for-rent/x/288741", "dexters_marylebone", "288741")
    assert c.rent_pcm == 7500
    assert c.bedrooms == 2
    assert (c.lat, c.lng) == (51.5186, -0.154247)
    assert c.floor == "lower_ground"
    assert c.postcode == "W1U 7LS" or n.find_district(c.title) == "W1U"


def test_portico_detail():
    html = (FIX / "portico_detail.html").read_text()
    c = parse_detail(html, "https://www.portico.com/properties-to-rent/x-w1t/pbl250086/", "portico", "pbl250086")
    assert c.rent_pcm == 3098 and c.bedrooms == 2
    assert (c.lat, c.lng) == (51.5186, -0.13449)
    assert c.floor == "3" and c.furnishing == "unfurnished"
    assert c.available_from == "2027-01-16"
    assert "lift" in c.features and "balcony" in c.features
    assert n.find_district(c.title) == "W1T"


def test_exact_address_dedup(conn, boundary, criteria):
    from flathunt.models import ListingCandidate
    stats = IngestStats()
    a = ListingCandidate(source_id="hdwe", external_id="x1", url="u1", address="Flat 4, 12 Wimpole Street, W1G 8AB",
                         postcode="W1G 8AB", bedrooms=2, rent_pcm=3800)
    b = ListingCandidate(source_id="glp", external_id="y1", url="u2", address="Flat 4 12 Wimpole St, London W1G 8AB",
                         postcode="W1G 8AB", bedrooms=2, rent_pcm=3850)
    ingest(conn, a, boundary, criteria, stats)
    ingest(conn, b, boundary, criteria, stats)
    assert stats.new_properties == 1
    assert conn.execute("SELECT match_method FROM listings WHERE external_id = 'y1'").fetchone()[0] == "address"
