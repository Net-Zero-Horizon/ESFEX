"""Check 3 of the database: cable lengths by kind, blind answers against the stored facts.

usage: python3 -I compare_cable.py VERIFY_DIR
Reads VERIFY_DIR/stage_snapshot, VERIFY_DIR/cable/pairs.json and
VERIFY_DIR/cable/result_*.jsonl; writes VERIFY_DIR/out/cable_compare.jsonl
and prints a summary.

The extraction stored lengths of kind `cable` without saying whether the cable
is in the sea or on land, sometimes one fact per section. A blind reader gives
each source's length by kind (overhead, submarine_cable, underground_cable,
total). A kind's value is verified when it equals one stored fact of the same
source, or the sum of several stored `cable` facts of that source (sections).
"""
import glob
import itertools
import json
import os
import sys
from collections import Counter

V = sys.argv[1]
KINDS = ("overhead", "submarine_cable", "underground_cable", "total")

facts = {}
for fn in os.listdir(os.path.join(V, "stage_snapshot")):
    for line in open(os.path.join(V, "stage_snapshot", fn), encoding="utf-8"):
        r = json.loads(line) if line.strip() else {}
        for i, f in enumerate(r.get("facts", [])):
            facts[f"{fn[:-6]}:{r['key']}:{i}"] = f
pairs = json.load(open(os.path.join(V, "cable", "pairs.json"), encoding="utf-8"))
blind = {}
for p in sorted(glob.glob(os.path.join(V, "cable", "result_*.jsonl"))):
    for line in open(p, encoding="utf-8"):
        try:
            b = json.loads(line)
        except ValueError:
            continue
        if b.get("id") in pairs:
            blind[b["id"]] = b  # the last line for an id wins


# Stored values that both readings took from the source, but that are not a
# length of the link: a reviewer read them in the source.
REJECTED = {
    "europe:no-troll-a:7": "67 km is how far the platform lies offshore, not a cable length",
    "europe:gb-sofia:2": "220 km is the distance to landfall, not a cable length",
    "europe:gb-sofia:3": "220 km is the distance to landfall, not a cable length",
}


def close(a, b):
    return abs(a - b) <= max(0.01 * abs(a), 0.5)


def kind_of(fid):
    return (facts[fid].get("qualifier") or {}).get("kind")


def match(value, k, ids):
    """Stored facts that give this kind's value: one fact, or a sum of cable sections."""
    # the stored kind a blind kind may come from: cable for both cable kinds;
    # an all-cable link's route may have been stored as cable too
    allowed = {"overhead": {"overhead"}, "total": {"total", "cable"},
               "submarine_cable": {"cable"}, "underground_cable": {"cable"}}[k]
    cand = [i for i in ids if kind_of(i) in allowed and i not in REJECTED]
    for i in cand:
        if close(value, facts[i]["value"]):
            return "single", [i]
    cables = [i for i in cand if kind_of(i) == "cable"]
    for n in range(2, min(len(cables), 5) + 1):
        for combo in itertools.combinations(cables, n):
            if close(value, sum(facts[i]["value"] for i in combo)):
                return "sum", list(combo)
    return None, []


out, kind_verdicts, stored_use = [], Counter(), Counter()
for tid, ids in pairs.items():
    b = blind.get(tid)
    row = {"id": tid, "link": tid.split("@")[0], "url": facts[ids[0]]["source"]["url"],
           "blind_status": (b or {}).get("status", "no_answer"), "kinds": {},
           "note": (b or {}).get("note")}
    used = set()
    lengths = (b or {}).get("lengths") or {}
    for k in KINDS:
        bk = lengths.get(k)
        if not bk or bk.get("value") is None:
            continue
        if k == "total" and bk.get("method") == "sum":
            # a total is taken only as the source states it, never added up
            kind_verdicts[(k, "summed_by_reader")] += 1
            continue
        try:
            value = float(bk["value"])
        except (TypeError, ValueError):
            row["kinds"][k] = {"verdict": "bad_answer", "blind": bk}
            kind_verdicts[(k, "bad_answer")] += 1
            continue
        # a route that is all one kind gives the same figure for that kind and the total
        method, hit = match(value, k, ids if k == "total" else [i for i in ids if i not in used])
        verdict = f"agree_{method}" if method else "blind_only"
        used.update(hit)
        row["kinds"][k] = {"verdict": verdict, "value": value, "stored_ids": hit,
                           "blind_method": bk.get("method"), "as_written": bk.get("as_written"),
                           "blind_quote": bk.get("quote"), "blind_locator": bk.get("locator"),
                           "sections": bk.get("sections") or []}
        kind_verdicts[(k, verdict)] += 1
    unspec = lengths.get("cable_unspecified")
    if unspec and unspec.get("value") is not None:
        # the value is confirmed, but the source does not say sea or land
        try:
            method, hit = match(float(unspec["value"]), "submarine_cable", [i for i in ids if i not in used])
        except (TypeError, ValueError):
            method, hit = None, []
        used.update(hit)
        row["cable_unspecified"] = dict(unspec, verdict=f"agree_{method}" if method else "blind_only",
                                        stored_ids=hit)
        kind_verdicts[("cable_unspecified", row["cable_unspecified"]["verdict"])] += 1
    row["stored_cable_unused"] = [i for i in ids if kind_of(i) == "cable" and i not in used]
    row["rejected"] = {i: REJECTED[i] for i in ids if i in REJECTED}
    for i in ids:
        if kind_of(i) == "cable":
            stored_use["used" if i in used else "unused"] += 1
    out.append(row)

with open(os.path.join(V, "out", "cable_compare.jsonl"), "w", encoding="utf-8") as fo:
    for r in out:
        fo.write(json.dumps(r, ensure_ascii=False) + "\n")

print(f"tasks {len(pairs)}, answered {len(blind)}:", dict(Counter(r["blind_status"] for r in out)))
for k in KINDS + ("cable_unspecified",):
    print(f"  {k:18}", {v: n for (kk, v), n in sorted(kind_verdicts.items()) if kk == k})
print("stored cable facts:", dict(stored_use))
links = {r["link"] for r in out}
ok = {r["link"] for r in out if any(v["verdict"].startswith("agree") and k.endswith("cable")
                                     for k, v in r["kinds"].items())}
print(f"links {len(links)}, with at least one verified cable kind {len(ok)}")
