"""Check 3: the cable lengths by kind. Builds blind tasks, one per (link, source).

usage: python3 -I cable_batches.py VERIFY_DIR N_BATCHES
Writes VERIFY_DIR/cable/batch_N.json (what agents see) and
VERIFY_DIR/cable/pairs.json (task id -> stored fact ids; agents never read it).
"""
import json, os, re, sys
from collections import defaultdict

V, N = sys.argv[1], int(sys.argv[2])
os.makedirs(os.path.join(V, "cable"), exist_ok=True)
recs = {}
for fn in sorted(os.listdir(os.path.join(V, "stage_snapshot"))):
    for line in open(os.path.join(V, "stage_snapshot", fn), encoding="utf-8"):
        r = json.loads(line) if line.strip() else {}
        if "key" in r:
            recs[(fn[:-6], r["key"])] = r

links = sorted({k for k, r in recs.items() for f in r.get("facts", [])
                if f["parameter"] == "length" and (f.get("qualifier") or {}).get("kind") == "cable"})
pairs, tasks = {}, []
for reg, key in links:
    r = recs[(reg, key)]
    by_url = defaultdict(list)
    for i, f in enumerate(r["facts"]):
        if f["parameter"] == "length":
            by_url[f["source"]["url"]].append(i)
    urls = [u for u, ii in by_url.items()
            if any((r["facts"][i].get("qualifier") or {}).get("kind") == "cable" for i in ii)]
    for n, u in enumerate(urls):
        ii = by_url[u]
        vals = {r["facts"][i]["value"] for i in ii}
        locs = []
        for i in ii:
            loc = r["facts"][i].get("locator") or ""
            for v in vals:  # never let a locator show a stored value
                s = ("%g" % v)
                loc = re.sub(r"(?<![\d.])" + re.escape(s) + r"(?![\d.])", "[…]", loc)
            if loc not in locs:
                locs.append(loc)
        f0 = r["facts"][ii[0]]
        tid = f"{reg}:{key}@{n}"
        pairs[tid] = [f"{reg}:{key}:{i}" for i in ii]
        tasks.append({"id": tid,
                      "asset": {"name": r["name"], "name_local": r.get("name_local"),
                                "countries": r.get("countries")},
                      "url": u, "source_title": f0["source"].get("title"),
                      "source_date": f0["source"].get("date"),
                      "where_to_look": locs})
# keep a URL's tasks in one batch, balance by task count
by_u = defaultdict(list)
for t in tasks:
    by_u[t["url"]].append(t)
batches = [[] for _ in range(N)]
for u, ts in sorted(by_u.items(), key=lambda kv: -len(kv[1])):
    min(batches, key=len).extend(ts)
for b, ts in enumerate(batches, 1):
    json.dump(ts, open(os.path.join(V, "cable", f"batch_{b}.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
json.dump(pairs, open(os.path.join(V, "cable", "pairs.json"), "w", encoding="utf-8"), indent=1)
# leak check: no stored value may appear in what agents see, outside the asset name
leaks = 0
for t in tasks:
    seen = json.dumps(t["where_to_look"], ensure_ascii=False)
    for fid in pairs[t["id"]]:
        reg, key, i = fid.split(":")
        v = recs[(reg, key)]["facts"][int(i)]["value"]
        if re.search(r"(?<![\d.])" + re.escape("%g" % v) + r"(?![\d.])", seen):
            leaks += 1
print("tasks", len(tasks), "urls", len(by_u), "batches", [len(b) for b in batches],
      "urls per batch", [len({t['url'] for t in b}) for b in batches], "leaks", leaks)
