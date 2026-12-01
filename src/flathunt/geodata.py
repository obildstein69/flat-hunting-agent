"""OpenStreetMap geometry for Tube tunnels and main roads, and a boundary map."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from .geo.transport import overpass_queries

OVERPASS = "https://overpass-api.de/api/interpreter"
SHALLOW_HINTS = ("circle", "metropolitan", "hammersmith", "district")


def _features(data: dict, kind: str) -> list[dict]:
    feats = []
    for el in data.get("elements", []):
        geom = el.get("geometry")
        if el.get("type") != "way" or not geom or len(geom) < 2:
            continue
        tags = el.get("tags", {})
        name = tags.get("name") or tags.get("ref") or kind
        props = {"name": name, "osm_id": el["id"]}
        if kind == "tube_tunnels":
            props["shallow"] = any(h in name.lower() for h in SHALLOW_HINTS)
        feats.append({"type": "Feature", "properties": props,
                      "geometry": {"type": "LineString", "coordinates": [[p["lon"], p["lat"]] for p in geom]}})
    return feats


def fetch_geodata(out_dir: Path, user_agent: str) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    counts = {}
    with httpx.Client(timeout=120, headers={"User-Agent": user_agent}) as client:
        for name, query in overpass_queries().items():
            r = client.post(OVERPASS, data={"data": query})
            r.raise_for_status()
            feats = _features(r.json(), name)
            (out_dir / f"{name}.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
            counts[name] = len(feats)
    return counts


def boundary_map(boundary_path: Path) -> str:
    gj = boundary_path.read_text()
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Search boundary</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>html,body,#m{{height:100%;margin:0}}</style></head><body><div id="m"></div><script>
const gj = {gj};
const m = L.map('m').setView([51.515, -0.142], 14);
L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png', {{maxZoom: 19, attribution: '&copy; OpenStreetMap'}}).addTo(m);
L.geoJSON(gj, {{style: f => f.properties.role === 'buffer_line' ? {{color: '#c0392b', weight: 3}} :
  f.properties.flag ? {{color: '#e67e22', fillOpacity: 0.15}} : {{color: '#2c7be5', fillOpacity: 0.12}},
  onEachFeature: (f, l) => l.bindPopup(f.properties.label || f.properties.name)}}).addTo(m);
</script></body></html>"""
