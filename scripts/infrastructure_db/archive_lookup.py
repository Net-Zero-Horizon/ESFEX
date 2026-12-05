"""Find an existing Wayback Machine copy of each source, for `archived_url`.

usage: python3 -I archive_lookup.py STAGE_DIR OUT.jsonl

Read-only: asks the Wayback Machine which copies of a page it already holds
(the availability API, then the CDX index when that returns none) and takes
the copy with HTTP status 200 closest to the date the source was checked. It
never asks for a new copy. One request per second, a generic user agent.
Writes one JSON line per source URL; a URL already in OUT.jsonl is skipped,
so an interrupted run resumes.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; esfex-datacheck/0.1)"
SKIP = {"operator", "manufacturer"}  # not in the first release


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8") or "null")
        except Exception as exc:  # network errors and bad JSON alike: retry, then give up
            err = exc
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(str(err))


def lookup(url, day):
    q = urllib.parse.quote(url, safe="")
    a = get(f"https://archive.org/wayback/available?url={q}&timestamp={day}")
    snap = ((a or {}).get("archived_snapshots") or {}).get("closest") or {}
    if snap.get("available") and str(snap.get("status")) == "200":
        return snap["url"].replace("http://", "https://", 1), snap["timestamp"], "availability"
    time.sleep(1)
    rows = get("https://web.archive.org/cdx/search/cdx?" + urllib.parse.urlencode(
        {"url": url, "output": "json", "fl": "timestamp,original",
         "filter": "statuscode:200", "closest": day, "sort": "closest", "limit": "1"}))
    if rows and len(rows) > 1:
        ts, original = rows[1]
        return f"https://web.archive.org/web/{ts}/{original}", ts, "cdx"
    return None, None, "none"


def main(stage, out):
    days = {}
    for fn in sorted(os.listdir(stage)):
        for line in open(os.path.join(stage, fn), encoding="utf-8"):
            r = json.loads(line) if line.strip() else {}
            for f in r.get("facts", []):
                if f["parameter"] in SKIP:
                    continue
                d = (f.get("checked_on") or "").replace("-", "")
                days.setdefault(f["source"]["url"], set()).update([d] if d else [])
    day_of = {u: min(ds) if ds else "" for u, ds in days.items()}
    done = set()
    if os.path.exists(out):
        done = {json.loads(line)["url"] for line in open(out, encoding="utf-8") if line.strip()}
    with open(out, "a", encoding="utf-8") as fo:
        for u in sorted(set(day_of) - done):
            if "web.archive.org/web/" in u:
                rec = {"url": u, "archived_url": u, "timestamp": None, "via": "cited"}
            else:
                try:
                    a, ts, via = lookup(u, day_of[u] or "20261205")
                    rec = {"url": u, "archived_url": a, "timestamp": ts, "via": via}
                except RuntimeError as exc:
                    rec = {"url": u, "archived_url": None, "timestamp": None, "via": "error", "error": str(exc)}
                time.sleep(1)
            fo.write(json.dumps(rec) + "\n")
            fo.flush()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
