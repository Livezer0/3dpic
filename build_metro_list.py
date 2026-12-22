#!/usr/bin/env python3
"""Build metro_manila/buildings.csv: the buildings to photograph, per city.

Input: two extracts of Overture Maps (release 2026-12-16.0) as Parquet files:
named buildings and division areas around Metro Manila. Overture's building
names, heights and ids used here come from OpenStreetMap.

Rule: named buildings of 24 m or more (height tag, else floors x 3.13 m).
A city with fewer than MIN_PER_CITY of those is topped up with its largest
named buildings by footprint (reason = "largest").

Usage: python build_metro_list.py buildings.parquet divisions.parquet
"""
import csv
import math
import sys

import pyarrow.parquet as pq
import shapely

CITIES = ["Caloocan", "Las Piñas", "Makati", "Malabon", "Mandaluyong", "Manila",
          "Marikina", "Muntinlupa", "Navotas", "Parañaque", "Pasay", "Pasig",
          "Pateros", "Quezon City", "San Juan", "Taguig", "Valenzuela"]
MIN_PER_CITY = 30
MIN_HEIGHT = 23.5  # rounds to 24

div = pq.read_table(sys.argv[2]).to_pylist()
geoms = [(d["names"]["primary"], d["subtype"], d["class"],
          shapely.from_wkb(d["geometry"])) for d in div]
region = shapely.union_all([g for n, s, c, g in geoms
                            if n == "Metro Manila" and s == "region" and c == "land"])
city = {}
for c in CITIES:
    # part of some cities (Manila most of all) is water, so a low overlap is fine
    g = [g for n, s, _, g in geoms if n == c and s == "locality"
         and g.intersection(region).area > 0.1 * g.area]
    city[c] = max(g, key=lambda x: x.area)
    shapely.prepare(city[c])

rows = {c: [] for c in CITIES}
for r in pq.read_table(sys.argv[1]).to_pylist():
    g = shapely.from_wkb(r["geometry"])
    p = g.representative_point()
    c = next((c for c in CITIES if city[c].contains(p)), None)
    if not c:
        continue
    osm = next((s["record_id"] for s in r["sources"]
                if s["dataset"] == "OpenStreetMap" and s["record_id"]), "")
    kind = {"w": "way", "r": "relation", "n": "node"}.get(osm[:1])
    height, floors = r["height"], r["num_floors"]
    h = height or (floors * 3.13 if floors else 0)
    m2 = g.area * 111320 ** 2 * math.cos(math.radians(p.y))
    rows[c].append({
        "city": c, "name": r["names"]["primary"],
        "type": r["class"] or r["subtype"] or "",
        "height_m": round(h) if h else "", "floors": floors or "",
        "height_from": "height" if height else "floors" if floors else "",
        "footprint_m2": round(m2), "lat": round(p.y, 6), "lon": round(p.x, 6),
        "osm": f"{kind}/{osm[1:].split('@')[0]}" if kind else "", "_h": h})

fields = ["city", "rank", "name", "type", "height_m", "floors", "height_from",
          "footprint_m2", "reason", "lat", "lon", "osm"]
with open("metro_manila/buildings.csv", "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fields, extrasaction="ignore")
    w.writeheader()
    for c in CITIES:
        tall = sorted((r for r in rows[c] if r["_h"] >= MIN_HEIGHT),
                      key=lambda r: (-r["_h"], r["name"]))
        rest = sorted((r for r in rows[c] if r["_h"] < MIN_HEIGHT),
                      key=lambda r: -r["footprint_m2"])
        extra = rest[:max(0, MIN_PER_CITY - len(tall))]
        for i, r in enumerate(tall + extra, 1):
            w.writerow({**r, "rank": i, "reason": "tall" if i <= len(tall) else "largest"})
        print(f"{c:14}{len(tall):5} tall {len(extra):4} largest")
