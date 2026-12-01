"""Search-area boundary checks.

The boundary lives in config/boundary.geojson: polygons with include=true
(the core area, plus any extended zones that carry a flag) and a LineString
for Edgware Road whose buffer is excluded. Distances are computed in a local
metric projection, which is accurate to well under a metre at this scale.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from shapely.geometry import LineString, Point, Polygon, shape
import shapely
from shapely.ops import unary_union

# Local equirectangular projection centred on Marylebone
_LAT0 = 51.515
_M_PER_DEG_LAT = 111_320.0
_M_PER_DEG_LNG = 111_320.0 * math.cos(math.radians(_LAT0))


def to_metres(lng: float, lat: float) -> tuple[float, float]:
    return (lng * _M_PER_DEG_LNG, lat * _M_PER_DEG_LAT)


def _project(geom):
    return shapely.transform(geom, lambda xy: xy * [_M_PER_DEG_LNG, _M_PER_DEG_LAT])


INSIDE = "inside"
NEAR_EDGE = "near_edge"
OUTSIDE = "outside"
EDGWARE_BUFFER = "edgware_buffer"
UNKNOWN = "unknown"
POSSIBLE = "possible"  # only the postcode district is known and it is partly inside


@dataclass
class BoundaryResult:
    status: str
    zone: str | None = None
    distance_to_edge_m: float | None = None
    distance_to_edgware_m: float | None = None
    flags: list[str] = field(default_factory=list)


class Boundary:
    def __init__(self, geojson_path: Path, edgware_buffer_m: float = 100, edge_tolerance_m: float = 40):
        data = json.loads(Path(geojson_path).read_text())
        self.zones: list[tuple[str, Polygon, str | None]] = []
        lines: list[LineString] = []
        for feat in data["features"]:
            props = feat.get("properties", {})
            geom = _project(shape(feat["geometry"]))
            if geom.geom_type in ("Polygon", "MultiPolygon") and props.get("include", True):
                self.zones.append((props.get("name", "zone"), geom, props.get("flag")))
            elif props.get("role") == "buffer_line":
                lines.append(geom)
        if not self.zones:
            raise ValueError("boundary file has no included polygons")
        self.area = unary_union([z[1] for z in self.zones])
        self.edgware = unary_union(lines) if lines else None
        self.edgware_buffer_m = edgware_buffer_m
        self.edge_tolerance_m = edge_tolerance_m

    def check(self, lat: float, lng: float) -> BoundaryResult:
        p = Point(*to_metres(lng, lat))
        d_edgware = p.distance(self.edgware) if self.edgware is not None else None
        d_edge = p.distance(self.area.boundary)
        inside = self.area.contains(p)
        zone, zone_flag = None, None
        for name, poly, flag in self.zones:
            if poly.contains(p):
                zone, zone_flag = name, flag
                break
        flags = [zone_flag] if zone_flag else []
        if (inside or d_edge < self.edge_tolerance_m) and d_edgware is not None and d_edgware < self.edgware_buffer_m:
            return BoundaryResult(EDGWARE_BUFFER, zone, round(d_edge), round(d_edgware), flags + ["near_edgware_road"])
        if inside:
            status = NEAR_EDGE if d_edge < self.edge_tolerance_m else INSIDE
            if status == NEAR_EDGE:
                flags.append("near_boundary_edge")
            return BoundaryResult(status, zone, round(d_edge), round(d_edgware) if d_edgware is not None else None, flags)
        if d_edge < self.edge_tolerance_m:
            return BoundaryResult(NEAR_EDGE, None, round(d_edge), round(d_edgware) if d_edgware is not None else None, ["just_outside_boundary"])
        return BoundaryResult(OUTSIDE, None, round(d_edge), round(d_edgware) if d_edgware is not None else None)

    def check_district(self, district: str, criteria_location: dict) -> BoundaryResult:
        d = (district or "").upper()
        if not d:
            return BoundaryResult(UNKNOWN)
        if d in criteria_location.get("districts_inside", []):
            return BoundaryResult(POSSIBLE, flags=["location_district_only"])
        if d in criteria_location.get("districts_partial", []):
            return BoundaryResult(POSSIBLE, flags=["location_district_only", "district_partly_outside"])
        return BoundaryResult(OUTSIDE, flags=["location_district_only"])


@lru_cache(maxsize=4)
def load_boundary(path: str, edgware_buffer_m: float, edge_tolerance_m: float) -> Boundary:
    return Boundary(Path(path), edgware_buffer_m, edge_tolerance_m)


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
