"""Distance from a flat to Underground tunnels and main roads.

Preferred data: config/geodata/tube_tunnels.geojson and main_roads.geojson,
built from OpenStreetMap by `flathunt fetch-geodata` on the server.
Fallback (always available): straight lines between neighbouring stations and
coarse main-road polylines below. The fallback is approximate (tunnels curve
between stations), so its results carry evidence "estimated".

Tube proximity never excludes a flat: it lowers the quietness score and adds
a flag (decision 2026-11-30).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from shapely.geometry import LineString, Point, shape

from .boundary import _project, to_metres

# (lat, lng)
ST = {
    "marble_arch": (51.5136, -0.1586), "bond_street": (51.5142, -0.1494), "oxford_circus": (51.5152, -0.1415),
    "tottenham_court_road": (51.5165, -0.1310), "holborn": (51.5174, -0.1201), "chancery_lane": (51.5185, -0.1111),
    "lancaster_gate": (51.5119, -0.1756), "baker_street": (51.5226, -0.1571), "green_park": (51.5067, -0.1428),
    "westminster": (51.5010, -0.1254), "st_johns_wood": (51.5347, -0.1740), "marylebone": (51.5225, -0.1631),
    "regents_park": (51.5234, -0.1466), "piccadilly_circus": (51.5098, -0.1342), "charing_cross": (51.5080, -0.1247),
    "edgware_road_bakerloo": (51.5199, -0.1679), "warren_street": (51.5247, -0.1384), "victoria": (51.4965, -0.1447),
    "euston": (51.5282, -0.1337), "hyde_park_corner": (51.5027, -0.1527), "leicester_square": (51.5113, -0.1281),
    "covent_garden": (51.5129, -0.1243), "russell_square": (51.5230, -0.1244), "kings_cross": (51.5308, -0.1238),
    "goodge_street": (51.5205, -0.1347), "paddington": (51.5154, -0.1755), "farringdon": (51.5203, -0.1053),
    "edgware_road_circle": (51.5203, -0.1678), "great_portland_street": (51.5238, -0.1439),
    "euston_square": (51.5257, -0.1359), "mornington_crescent": (51.5343, -0.1387), "embankment": (51.5074, -0.1223),
}

DEEP_LINES = {
    "Central": ["lancaster_gate", "marble_arch", "bond_street", "oxford_circus", "tottenham_court_road", "holborn", "chancery_lane"],
    "Jubilee": ["st_johns_wood", "baker_street", "bond_street", "green_park", "westminster"],
    "Bakerloo": ["paddington", "edgware_road_bakerloo", "marylebone", "baker_street", "regents_park", "oxford_circus",
                 "piccadilly_circus", "charing_cross", "embankment"],
    "Victoria": ["euston", "warren_street", "oxford_circus", "green_park", "victoria"],
    "Piccadilly": ["hyde_park_corner", "green_park", "piccadilly_circus", "leicester_square", "covent_garden", "holborn",
                   "russell_square", "kings_cross"],
    "Northern": ["euston", "warren_street", "goodge_street", "tottenham_court_road", "leicester_square", "charing_cross", "embankment"],
    "Northern (Bank branch link)": ["mornington_crescent", "euston"],
    "Elizabeth": ["paddington", "bond_street", "tottenham_court_road", "farringdon"],
}
# Shallow cut-and-cover lines under Marylebone Road / Euston Road: more vibration
SHALLOW_LINES = {
    "Circle/H&C/Metropolitan": ["edgware_road_circle", "baker_street", "great_portland_street", "euston_square", "kings_cross"],
}

# Coarse main-road centrelines (lat, lng). Used only without OSM data.
MAIN_ROADS = {
    "Marylebone Road / Euston Road": [(51.5207, -0.1689), (51.5228, -0.1575), (51.5238, -0.1465), (51.5248, -0.1390),
                                      (51.5258, -0.1355), (51.5270, -0.1300), (51.5305, -0.1225)],
    "Edgware Road": [(51.5131, -0.1589), (51.5169, -0.1640), (51.5207, -0.1689)],
    "Oxford Street": [(51.5131, -0.1589), (51.5142, -0.1494), (51.5153, -0.1417), (51.5163, -0.1303)],
    "Park Lane": [(51.5131, -0.1589), (51.5075, -0.1545), (51.5029, -0.1527)],
    "Piccadilly": [(51.5029, -0.1527), (51.5068, -0.1425), (51.5100, -0.1345)],
    "Regent Street": [(51.5153, -0.1417), (51.5115, -0.1390), (51.5100, -0.1345)],
    "Baker Street": [(51.5226, -0.1571), (51.5150, -0.1560)],
    "Gloucester Place": [(51.5222, -0.1605), (51.5148, -0.1597)],
    "Tottenham Court Road": [(51.5250, -0.1365), (51.5163, -0.1310)],
    "Gower Street": [(51.5245, -0.1335), (51.5175, -0.1300)],
    "Great Portland Street": [(51.5238, -0.1439), (51.5175, -0.1415)],
    "Southampton Row / Kingsway": [(51.5269, -0.1300), (51.5222, -0.1246), (51.5175, -0.1205), (51.5112, -0.1170)],
    "New Oxford Street / High Holborn": [(51.5163, -0.1303), (51.5175, -0.1205), (51.5183, -0.1112)],
    "Charing Cross Road": [(51.5163, -0.1303), (51.5131, -0.1291), (51.5080, -0.1275)],
    "Shaftesbury Avenue": [(51.5100, -0.1345), (51.5131, -0.1291), (51.5165, -0.1255)],
    "Strand": [(51.5112, -0.1170), (51.5098, -0.1220), (51.5078, -0.1280)],
    "Hyde Park Corner / Grosvenor Place": [(51.5029, -0.1527), (51.4990, -0.1475)],
}


@dataclass
class TransportCheck:
    tunnel_m: float | None
    tunnel_line: str | None
    shallow_line: bool
    main_road_m: float | None
    main_road: str | None
    evidence: str  # inferred (OSM data) or estimated (fallback)


def _line(points: list[tuple[float, float]]) -> LineString:
    return _project(LineString([(lng, lat) for lat, lng in points]))


class Transport:
    def __init__(self, geodata_dir: Path | None = None):
        self.lines: list[tuple[str, bool, object]] = []
        self.roads: list[tuple[str, object]] = []
        self.evidence = "estimated"
        tube = geodata_dir / "tube_tunnels.geojson" if geodata_dir else None
        roads = geodata_dir / "main_roads.geojson" if geodata_dir else None
        if tube and tube.exists():
            self.evidence = "inferred"
            for f in json.loads(tube.read_text())["features"]:
                p = f.get("properties", {})
                self.lines.append((p.get("name") or p.get("line") or "Underground", bool(p.get("shallow")), _project(shape(f["geometry"]))))
        else:
            for name, stations in DEEP_LINES.items():
                self.lines.append((name, False, _line([ST[s] for s in stations])))
            for name, stations in SHALLOW_LINES.items():
                self.lines.append((name, True, _line([ST[s] for s in stations])))
        if roads and roads.exists():
            for f in json.loads(roads.read_text())["features"]:
                self.roads.append((f.get("properties", {}).get("name") or "main road", _project(shape(f["geometry"]))))
        else:
            for name, pts in MAIN_ROADS.items():
                self.roads.append((name, _line(pts)))

    def check(self, lat: float, lng: float) -> TransportCheck:
        p = Point(*to_metres(lng, lat))
        best = (None, None, False)
        for name, shallow, geom in self.lines:
            d = p.distance(geom)
            if best[0] is None or d < best[0]:
                best = (d, name, shallow)
        road = (None, None)
        for name, geom in self.roads:
            d = p.distance(geom)
            if road[0] is None or d < road[0]:
                road = (d, name)
        return TransportCheck(
            tunnel_m=round(best[0]) if best[0] is not None else None, tunnel_line=best[1], shallow_line=best[2],
            main_road_m=round(road[0]) if road[0] is not None else None, main_road=road[1], evidence=self.evidence,
        )


@lru_cache(maxsize=2)
def load_transport(geodata_dir: str | None) -> Transport:
    return Transport(Path(geodata_dir) if geodata_dir else None)


def overpass_queries() -> dict[str, str]:
    """Overpass QL used by `flathunt fetch-geodata` (bbox covers the search area)."""
    bbox = "51.495,-0.185,51.535,-0.10"
    return {
        "tube_tunnels": f'[out:json][timeout:90];(way["railway"="subway"]({bbox});way["railway"="rail"]["tunnel"="yes"]({bbox}););out geom;',
        "main_roads": f'[out:json][timeout:90];way["highway"~"^(trunk|primary|secondary)$"]({bbox});out geom;',
    }
