#!/usr/bin/env python3
"""Download a Mapillary street photo of each building in metro_manila/buildings.csv.

Photos go to metro_manila/<city>/<rank>_<name>.jpg, with a manifest.csv per city
holding the link, date, photographer and licence of each photo. For every
building it picks the nearby photo whose camera points most directly at it.
Mapillary images are CC BY-SA 4.0: credit "<photographer> / Mapillary".

Usage:
  pip install requests
  export MAPILLARY_TOKEN='MLY|...'
  python metro_photos.py                  # everything
  python metro_photos.py --city Pasig     # one city
  python metro_photos.py --limit 2        # first 2 buildings of each city
Re-running skips finished buildings and retries failed ones.
"""
import argparse
import csv
import math
import os
import re
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent / "metro_manila"
FIELDS = ["rank", "name", "height_m", "floors", "osm", "status", "file",
          "mapillary_url", "captured", "photographer", "distance_m",
          "off_centre_deg", "license"]
MAX_ANGLE = 35
local = threading.local()
lock = threading.Lock()


class Failed(Exception):
    pass


def slug(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "building"


def get(url, api=False, **kw):
    if not hasattr(local, "s"):
        local.s = requests.Session()
        local.s.headers["User-Agent"] = "metro-manila-building-photos/1.0"
    # the token goes to Mapillary's API only, never to the image servers
    headers = {"Authorization": "OAuth " + os.environ["MAPILLARY_TOKEN"]} if api else {}
    err = ""
    for wait in (3, 10, 30, 0):
        try:
            r = local.s.get(url, headers=headers, timeout=60, **kw)
            if r.status_code == 200:
                return r
            err = f"HTTP {r.status_code}"
            if r.status_code in (400, 401, 403):
                break
        except requests.RequestException as e:
            err = type(e).__name__
        time.sleep(wait)
    raise Failed(f"{url.split('/')[2]}: {err}")


def dist_bearing(lat1, lon1, lat2, lon2):
    y = (lat2 - lat1) * 111320
    x = (lon2 - lon1) * 111320 * math.cos(math.radians(lat1))
    return math.hypot(x, y), math.degrees(math.atan2(x, y)) % 360


def best_photo(lat, lon, radius):
    """radius: rough size of the building, so big malls aren't shot from inside."""
    d = (radius + 150) / 111320
    data = get("https://graph.mapillary.com/images", api=True, params={
        "fields": "id,thumb_2048_url,computed_geometry,geometry,"
                  "computed_compass_angle,compass_angle,captured_at,is_pano,creator",
        "bbox": f"{lon - d},{lat - d},{lon + d},{lat + d}", "limit": 500,
    }).json().get("data", [])
    best = None
    for img in data:
        geo = img.get("computed_geometry") or img.get("geometry")
        angle = img.get("computed_compass_angle", img.get("compass_angle"))
        if not geo or angle is None or img.get("is_pano") or not img.get("thumb_2048_url"):
            continue
        ilon, ilat = geo["coordinates"]
        dist, bearing = dist_bearing(ilat, ilon, lat, lon)
        off = abs((angle - bearing + 180) % 360 - 180)
        edge = dist - radius
        if off > MAX_ANGLE or dist < 15 or not -radius / 4 <= edge <= 150:
            continue
        age = (time.time() * 1000 - img.get("captured_at", 0)) / 3.15e10
        score = off + abs(edge - 45) / 4 + min(age, 10) * 2
        if best is None or score < best[0]:
            best = (score, img, dist, off)
    return best


def do(b, folder):
    row = {k: b.get(k, "") for k in FIELDS}
    try:
        best = best_photo(float(b["lat"]), float(b["lon"]),
                          math.sqrt(float(b["footprint_m2"]) / math.pi))
        if not best:
            row["status"] = "no photo found"
            return row
        _, img, dist, off = best
        name = f"{int(b['rank']):03d}_{slug(b['name'])}.jpg"
        data = get(img["thumb_2048_url"]).content
        if data[:2] != b"\xff\xd8":
            raise Failed("not a JPEG")
        (folder / name).write_bytes(data)
    except Failed as e:
        row["status"] = f"failed: {e}"
        return row
    row.update(status="ok", file=name,
               mapillary_url=f"https://www.mapillary.com/app/?pKey={img['id']}",
               captured=time.strftime("%Y-%m-%d", time.gmtime(img.get("captured_at", 0) / 1000)),
               photographer=(img.get("creator") or {}).get("username", ""),
               distance_m=round(dist), off_centre_deg=round(off), license="CC BY-SA 4.0")
    return row


def save(folder, rows):
    tmp = folder / "manifest.tmp"
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        w.writerows(rows[k] for k in sorted(rows))
    tmp.replace(folder / "manifest.csv")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--city")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    cities = defaultdict(list)
    with (ROOT / "buildings.csv").open(encoding="utf-8") as f:
        for b in csv.DictReader(f):
            if (not a.city or slug(a.city) == slug(b["city"])) and \
                    (not a.limit or int(b["rank"]) <= a.limit):
                cities[b["city"]].append(b)
    total = Counter()
    with ThreadPoolExecutor(a.workers) as pool:
        for city, todo in cities.items():
            folder = ROOT / slug(city)
            folder.mkdir(exist_ok=True)
            rows = {}
            if (folder / "manifest.csv").exists():
                with (folder / "manifest.csv").open(encoding="utf-8") as f:
                    rows = {int(r["rank"]): r for r in csv.DictReader(f)
                            if not r["status"].startswith("failed")}
            todo = [b for b in todo if int(b["rank"]) not in rows]
            for i, row in enumerate(pool.map(lambda b: do(b, folder), todo), 1):
                rows[int(row["rank"])] = row
                if row["status"].startswith("failed"):
                    print(f"  ! {city} {row['name']}: {row['status']}", flush=True)
                if i % 20 == 0:
                    save(folder, rows)
            save(folder, rows)
            n = Counter(r["status"].split(":")[0] for r in rows.values())
            total += n
            print(f"{city:14} {dict(n)}", flush=True)
    print("Done:", dict(total))


if __name__ == "__main__":
    main()
