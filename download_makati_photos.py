#!/usr/bin/env python3
"""Download freely licensed photos for the buildings listed in makati.md.

Sources, tried in order for each building:
  1. The building's own OpenStreetMap tags (image / wikimedia_commons / wikidata),
     fetched for all OSM ways in one Overpass query.
  2. Wikidata's "image" (P18) for the building's Wikidata item.
  3. A Wikimedia Commons file search for "<name> Makati" (only accepted when the
     file name shares a distinctive word with the building name).

Output:
  photos/<rank>_<slug>.<ext>   the images (max ~1600 px wide)
  photos/manifest.csv          building, source, file page, author, licence
  Re-running skips buildings already in the manifest.

Usage:
  pip install requests
  python download_makati_photos.py makati.md            # tables only (309 buildings)
  python download_makati_photos.py makati.md --all      # also the 616 "other" names
  python download_makati_photos.py makati.md --limit 10 # quick test
  add --commons-search for a last-resort Commons search by name
  add --no-osm to skip OpenStreetMap if its servers are down

All photos come from Wikimedia Commons: they are free to reuse, but most
licences (CC BY / CC BY-SA) require crediting the author. manifest.csv holds
what you need for that.
"""
import argparse
import csv
import html
import re
import sys
import time
from pathlib import Path

import requests
from urllib.parse import urlparse

import os
# Wikimedia asks scripts to identify themselves; set WIKI_CONTACT to an email
# or URL of yours to get friendlier rate limits.
UA = "makati-building-photos/1.0 (%s) python-requests" % os.environ.get(
    "WIKI_CONTACT", "personal research script")
OVERPASS_SERVERS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
COMMONS = "https://commons.wikimedia.org/w/api.php"
WIKIDATA = "https://www.wikidata.org/w/api.php"
THUMB_WIDTH = 1280
PAUSE = 3.0  # seconds between API calls, be polite

USE_COMMONS_SEARCH = False
S = requests.Session()
S.headers["User-Agent"] = UA

STOPWORDS = {
    "the", "of", "at", "and", "makati", "building", "bldg", "tower", "towers",
    "center", "centre", "plaza", "residences", "residence", "condominium",
    "corporate", "hotel", "suites", "city", "place", "house", "one", "two",
    "i", "ii", "iii", "iv", "1", "2", "3", "philippines", "manila", "inc",
}


# ---------------------------------------------------------------- parsing
def parse_md(path: Path, include_other: bool):
    """Return a list of dicts: rank, name, category, osm_way (or None)."""
    rows, category = [], None
    other_names = []
    in_other = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            category = line[3:].split("(")[0].split(":")[0].strip()
            in_other = line.lower().startswith("## other named")
            continue
        m = re.match(r"\|\s*(\d+)\s*\|\s*(.+?)\s*\|.*way/(\d+)\]", line)
        if m:
            rows.append({"name": m.group(2), "category": category,
                         "osm_way": m.group(3)})
        elif in_other and line.strip() and not line.startswith("_"):
            other_names += [n.strip() for n in line.split(", ") if n.strip()]
    if include_other:
        for n in other_names:
            # bare numbers and very short labels can't be searched usefully
            if re.fullmatch(r"[\d\s/]+", n) or len(n) < 4:
                continue
            rows.append({"name": n, "category": "Other", "osm_way": None})
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows


# ---------------------------------------------------------------- helpers
class LookupFailed(Exception):
    """The API kept failing (usually rate limiting); retry on a later run."""


BACKOFF = [30, 60, 120, 240, 300]  # seconds to wait after each refusal


def get_json(url, params, retries=len(BACKOFF)):
    for attempt in range(retries):
        wait = BACKOFF[attempt]
        try:
            r = S.get(url, params=params, timeout=60)
            if r.status_code == 429 or r.status_code >= 500:
                ra = r.headers.get("Retry-After", "")
                if ra.isdigit():  # the server says how long to wait
                    wait = max(wait, min(int(ra), 900))
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            print(f"   ! {e}; retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
    raise LookupFailed(f"{url.split('/')[2]} kept failing (rate limited?)")


def download(url):
    """Fetch an image, waiting out rate limits (standard thumbnail sizes only:
    Wikimedia refuses bulk downloads of full-size originals)."""
    for attempt, wait in enumerate(BACKOFF):
        try:
            r = S.get(url, timeout=120)
            if r.status_code == 429 or r.status_code >= 500:
                ra = r.headers.get("Retry-After", "")
                if ra.isdigit():
                    wait = max(wait, min(int(ra), 900))
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r.content
        except requests.RequestException as e:
            if attempt == len(BACKOFF) - 1:
                raise
            print(f"   ! {e}; retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "building"


def words(s):
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in STOPWORDS}


def strip_html(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


# ---------------------------------------------------------------- sources
def osm_tags(way_ids):
    """One Overpass query for all ways -> {way_id: tags}."""
    if not way_ids:
        return {}
    q = "[out:json][timeout:120];way(id:%s);out tags;" % ",".join(way_ids)
    print(f"Fetching OSM tags for {len(way_ids)} buildings from Overpass...")
    for server in OVERPASS_SERVERS:
        try:
            r = S.post(server, data={"data": q}, timeout=180)
            r.raise_for_status()
            tags = {str(e["id"]): e.get("tags", {}) for e in r.json()["elements"]}
            print(f"   got tags from {server.split('/')[2]}")
            return tags
        except (requests.RequestException, ValueError) as e:
            print(f"   ! {server.split('/')[2]} failed ({e}); trying next",
                  file=sys.stderr)
            time.sleep(5)
    print("   ! No Overpass server answered: continuing with Wikidata search only",
          file=sys.stderr)
    return {}


def wikidata_image(qid):
    d = get_json(WIKIDATA, {"action": "wbgetclaims", "entity": qid,
                            "property": "P18", "format": "json"})
    try:
        return d["claims"]["P18"][0]["mainsnak"]["datavalue"]["value"]
    except (TypeError, KeyError, IndexError):
        return None


PLACE_WORDS = ("philippines", "makati", "manila", "metro manila")


def wikidata_search(name):
    """Find a Wikidata item for a Makati building by its name."""
    want = words(name)
    for q in (name, f"{name} Makati"):
        d = get_json(WIKIDATA, {"action": "wbsearchentities", "search": q,
                                "language": "en", "type": "item",
                                "limit": 7, "format": "json"})
        time.sleep(PAUSE)
        for hit in (d or {}).get("search", []):
            desc = (hit.get("description") or "").lower()
            label = hit.get("label") or ""
            if not any(p in desc for p in PLACE_WORDS):
                continue
            if want and not (want & words(label)):
                continue
            return hit["id"]
    return None


def commons_search(name):
    want = words(name)
    if not want:
        return None
    d = get_json(COMMONS, {"action": "query", "list": "search", "format": "json",
                           "srsearch": f'"{name}" Makati filetype:bitmap',
                           "srnamespace": 6, "srlimit": 10})
    if not d:
        return None
    for hit in d.get("query", {}).get("search", []):
        title = hit["title"]  # "File:Something.jpg"
        if want & words(title):
            return title.removeprefix("File:")
    return None


def commons_file_info(filename):
    d = get_json(COMMONS, {"action": "query", "format": "json",
                           "titles": "File:" + filename, "prop": "imageinfo",
                           "iiprop": "url|extmetadata|mime",
                           "iiurlwidth": THUMB_WIDTH})
    if not d:
        return None
    page = next(iter(d["query"]["pages"].values()))
    if "imageinfo" not in page:
        return None
    ii = page["imageinfo"][0]
    meta = ii.get("extmetadata", {})
    return {
        "url": ii.get("thumburl") or ii["url"],
        "original": ii["url"],
        "page": ii.get("descriptionurl", ""),
        "author": strip_html(meta.get("Artist", {}).get("value")),
        "license": strip_html(meta.get("LicenseShortName", {}).get("value")),
        "mime": ii.get("mime", ""),
    }


def find_photo(b, tags):
    """Return (commons filename, source label) or (None, None)."""
    t = tags.get(b["osm_way"], {}) if b["osm_way"] else {}
    wc = t.get("wikimedia_commons", "")
    if wc.startswith("File:"):
        return wc[5:], "OSM wikimedia_commons tag"
    img = t.get("image", "")
    m = re.search(r"commons\.wikimedia\.org/wiki/File:([^?#]+)", img)
    if m:
        return requests.utils.unquote(m.group(1)).replace("_", " "), "OSM image tag"
    if img.startswith("File:"):
        return img[5:], "OSM image tag"
    qid = t.get("wikidata") or t.get("building:wikidata")
    how = "OSM wikidata tag"
    if not qid:
        qid, how = wikidata_search(b["name"]), "Wikidata search"
    if qid:
        f = wikidata_image(qid)
        time.sleep(PAUSE)
        if f:
            return f, f"{how} ({qid})"
    f = commons_search(b["name"]) if USE_COMMONS_SEARCH else None
    if f:
        return f, "Commons search"
    return None, None


# ---------------------------------------------------------------- main
def main():
    for p in range(1, 4):
        failed = run_once()
        if not failed:
            return
        if p < 3:
            print(f"\n{failed} buildings failed; waiting 10 minutes, then "
                  f"retrying them (pass {p + 1} of 3)...\n")
            time.sleep(600)
    print("Some buildings still failed. Run the same command again later "
          "to retry just those.")


def run_once():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("markdown", type=Path)
    ap.add_argument("--out", type=Path, default=Path("photos"))
    ap.add_argument("--all", action="store_true",
                    help="also search the 'Other named buildings' list")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-osm", action="store_true",
                    help="skip the OpenStreetMap (Overpass) step")
    ap.add_argument("--commons-search", action="store_true",
                    help="last-resort Commons full-text search (often rate-limited)")
    a = ap.parse_args()
    global USE_COMMONS_SEARCH
    USE_COMMONS_SEARCH = a.commons_search

    buildings = parse_md(a.markdown, a.all)
    if a.limit:
        buildings = buildings[: a.limit]
    a.out.mkdir(parents=True, exist_ok=True)
    manifest = a.out / "manifest.csv"
    fields = ["rank", "name", "category", "osm_way", "status", "source",
              "file", "commons_page", "author", "license"]
    # Keep finished buildings ("ok" or a real "no photo found"); anything
    # that failed is dropped from the manifest so it is tried again.
    kept = {}
    if manifest.exists():
        with manifest.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                kept[r["name"]] = r
        kept = {n: r for n, r in kept.items()
                if r.get("status") in ("ok", "no photo found")}
    done = set(kept)
    todo = [b for b in buildings if b["name"] not in done]
    print(f"{len(buildings)} buildings, {len(buildings) - len(todo)} already done, "
          f"{len(todo)} to look up")
    if not todo:
        print("Nothing to do. Delete photos/manifest.csv to start over.")
        return 0

    tags = {} if a.no_osm else osm_tags([b["osm_way"] for b in todo if b["osm_way"]])
    found = failed = 0
    with manifest.open("w", newline="", encoding="utf-8") as mf:
        w = csv.DictWriter(mf, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in kept.values():
            w.writerow(r)
        for b in buildings:
            if b["name"] in done:
                continue
            print(f"[{b['rank']}/{len(buildings)}] {b['name']}")
            row = {k: b.get(k, "") for k in ("rank", "name", "category", "osm_way")}
            try:
                fname, source = find_photo(b, tags)
                time.sleep(PAUSE)
                info = commons_file_info(fname) if fname else None
            except LookupFailed as e:
                failed += 1
                print(f"   ! skipped, will retry next run: {e}")
                row["status"] = "lookup failed"
                w.writerow(row); mf.flush()
                time.sleep(30)  # back off before the next building
                continue
            if not info:
                row["status"] = "no photo found"
                print("   - no photo")
                w.writerow(row); mf.flush()
                continue
            ext = Path(urlparse(info["url"]).path).suffix.lower() or ".jpg"
            out = a.out / f"{b['rank']:03d}_{slug(b['name'])}{ext}"
            try:
                out.write_bytes(download(info["url"]))
            except requests.RequestException as e:
                failed += 1
                print(f"   ! download failed, will retry: {str(e)[:80]}")
                row.update(status="download failed", source=source)
                w.writerow(row); mf.flush()
                continue
            found += 1
            row.update(status="ok", source=source, file=out.name,
                       commons_page=info["page"], author=info["author"],
                       license=info["license"])
            print(f"   + {out.name}  ({source}, {info['license']})")
            w.writerow(row); mf.flush()
            time.sleep(PAUSE)
    print(f"\nDone: {found} new photos, {failed} lookups failed. See {manifest}")
    return failed


if __name__ == "__main__":
    main()
