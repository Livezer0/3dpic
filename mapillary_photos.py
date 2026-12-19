#!/usr/bin/env python3
"""Download a street-level Mapillary photo of each building listed in makati.md.

For every building in the tables (the ones with an OpenStreetMap way id):
  1. Get the building's centre point from OpenStreetMap (Overpass API),
     cached in mapillary/osm_centers.json.
  2. Ask Mapillary for photos taken within ~170 m.
  3. Pick the photo whose camera points most directly at the building,
     taken 15-150 m away (close enough to see it, far enough to fit it in).
  4. Save it as mapillary/<rank>_<slug>.jpg (2048 px) and log it in
     mapillary/manifest.csv with a link, the date and the photographer.

Mapillary imagery is licensed CC BY-SA 4.0: credit "<photographer> /
Mapillary" when you publish a photo.

Usage:
  pip install requests
  export MAPILLARY_TOKEN='MLY|...'   # client token from mapillary.com/dashboard/developers
  python mapillary_photos.py makati.md              # all 309 buildings
  python mapillary_photos.py makati.md --limit 10   # quick test
Re-running skips buildings already done and retries ones that failed.
"""
import argparse
import csv
import json
import math
import os
import re
import sys
import time
from pathlib import Path

import requests

UA = "makati-building-photos/1.0 (personal research script) python-requests"
OVERPASS = "https://overpass-api.de/api/interpreter"
MAPILLARY = "https://graph.mapillary.com/images"
SEARCH_RADIUS_DEG = 0.0015          # ~170 m box around the building
MIN_DIST, MAX_DIST = 15, 150        # metres from the camera to the building
MAX_ANGLE = 35                      # degrees off-centre the building may be
PAUSE = 0.5
BACKOFF = [10, 30, 60, 120]

S = requests.Session()
S.headers["User-Agent"] = UA
# In a Claude Code cloud session the token is a network secret that the proxy
# adds; the placeholder below is replaced there. Elsewhere set MAPILLARY_TOKEN.
S.headers["Authorization"] = "OAuth " + os.environ.get(
    "MAPILLARY_TOKEN", "MLY|placeholder-replaced-by-proxy")


class Failed(Exception):
    pass


def parse_md(path):
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        m = re.match(r"\|\s*(\d+)\s*\|\s*(.+?)\s*\|.*way/(\d+)\]", line)
        if m:
            rows.append({"rank": len(rows) + 1, "name": m.group(2),
                         "osm_way": m.group(3)})
    return rows


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "building"


def request(method, url, **kw):
    for attempt, wait in enumerate(BACKOFF + [None]):
        try:
            r = S.request(method, url, timeout=120, **kw)
            if r.status_code in (401, 403):
                sys.exit(f"Mapillary refused the token (HTTP {r.status_code}): "
                         f"{r.text[:200]}")
            if r.status_code == 429 or r.status_code >= 500:
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            if wait is None:
                raise Failed(f"{url.split('/')[2]}: {e}")
            print(f"   ! {e}; retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)


def building_centers(ways, cache_path):
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    missing = [w for w in ways if w not in cache]
    for i in range(0, len(missing), 100):
        chunk = missing[i:i + 100]
        print(f"Getting locations of {len(chunk)} buildings from OpenStreetMap...")
        q = "[out:json][timeout:120];way(id:%s);out center;" % ",".join(chunk)
        r = request("POST", OVERPASS, data={"data": q})
        for e in r.json()["elements"]:
            if "center" in e:
                cache[str(e["id"])] = [e["center"]["lat"], e["center"]["lon"]]
        cache_path.write_text(json.dumps(cache))
    return cache


def dist_bearing(lat1, lon1, lat2, lon2):
    """Metres and compass bearing from point 1 to point 2."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    bearing = (math.degrees(math.atan2(x, y)) + 360) % 360
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2)
    return 6371000 * 2 * math.asin(math.sqrt(a)), bearing


def best_photo(lat, lon):
    d = SEARCH_RADIUS_DEG
    r = request("GET", MAPILLARY, params={
        "fields": "id,thumb_2048_url,computed_geometry,geometry,"
                  "computed_compass_angle,compass_angle,captured_at,is_pano,"
                  "creator",
        "bbox": f"{lon - d},{lat - d},{lon + d},{lat + d}",
        "limit": 500,
    })
    best, best_score = None, None
    for img in r.json().get("data", []):
        geo = img.get("computed_geometry") or img.get("geometry")
        angle = img.get("computed_compass_angle", img.get("compass_angle"))
        if not geo or angle is None or img.get("is_pano") or not img.get("thumb_2048_url"):
            continue
        ilon, ilat = geo["coordinates"]
        dist, bearing = dist_bearing(ilat, ilon, lat, lon)
        off = abs((angle - bearing + 180) % 360 - 180)
        if not (MIN_DIST <= dist <= MAX_DIST) or off > MAX_ANGLE:
            continue
        # lower is better: off-centre angle matters most, then distance
        # (~60 m is ideal), then age (newer photos preferred)
        age_years = (time.time() * 1000 - img.get("captured_at", 0)) / 3.15e10
        score = off + abs(dist - 60) / 4 + min(age_years, 10) * 2
        if best_score is None or score < best_score:
            best, best_score = img, score
            best["_dist"], best["_off"] = dist, off
    return best


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("markdown")
    ap.add_argument("--out", type=Path, default=Path("mapillary"))
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    buildings = parse_md(a.markdown)
    if a.limit:
        buildings = buildings[: a.limit]
    a.out.mkdir(parents=True, exist_ok=True)
    manifest = a.out / "manifest.csv"
    fields = ["rank", "name", "osm_way", "status", "file", "mapillary_url",
              "captured", "photographer", "distance_m", "off_centre_deg",
              "license"]
    kept = {}
    if manifest.exists():
        with manifest.open(encoding="utf-8") as f:
            kept = {r["name"]: r for r in csv.DictReader(f)
                    if r["status"] in ("ok", "no photo found", "no location")}
    todo = [b for b in buildings if b["name"] not in kept]
    print(f"{len(buildings)} buildings, {len(kept)} already done, "
          f"{len(todo)} to look up")
    if not todo:
        return

    centers = building_centers([b["osm_way"] for b in todo],
                               a.out / "osm_centers.json")
    found = failed = 0
    with manifest.open("w", newline="", encoding="utf-8") as mf:
        w = csv.DictWriter(mf, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in kept.values():
            w.writerow(r)
        for b in todo:
            print(f"[{b['rank']}/{len(buildings)}] {b['name']}")
            row = {k: b[k] for k in ("rank", "name", "osm_way")}
            c = centers.get(b["osm_way"])
            if not c:
                row["status"] = "no location"
                print("   - no location in OpenStreetMap")
                w.writerow(row); mf.flush()
                continue
            try:
                img = best_photo(*c)
                if not img:
                    row["status"] = "no photo found"
                    print("   - no street photo facing it")
                    w.writerow(row); mf.flush()
                    continue
                out = a.out / f"{b['rank']:03d}_{slug(b['name'])}.jpg"
                out.write_bytes(request("GET", img["thumb_2048_url"]).content)
            except Failed as e:
                failed += 1
                row["status"] = "failed"
                print(f"   ! failed, will retry next run: {e}")
                w.writerow(row); mf.flush()
                continue
            found += 1
            when = time.strftime("%Y-%m-%d",
                                 time.gmtime(img.get("captured_at", 0) / 1000))
            row.update(status="ok", file=out.name,
                       mapillary_url=f"https://www.mapillary.com/app/?pKey={img['id']}",
                       captured=when,
                       photographer=(img.get("creator") or {}).get("username", ""),
                       distance_m=round(img["_dist"]),
                       off_centre_deg=round(img["_off"]),
                       license="CC BY-SA 4.0")
            print(f"   + {out.name}  ({row['distance_m']} m away, {when})")
            w.writerow(row); mf.flush()
            time.sleep(PAUSE)
    print(f"\nDone: {found} photos, {failed} failed. See {manifest}")
    if failed:
        print("Run the same command again to retry the failed ones.")


if __name__ == "__main__":
    main()
