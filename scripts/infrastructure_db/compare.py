"""Step 2 of the database check: blind answers against the stored facts.

usage: python3 -I compare.py VERIFY_DIR
Reads VERIFY_DIR/stage_snapshot, VERIFY_DIR/out/facts.jsonl (step 1),
VERIFY_DIR/out/sample_ids.json and VERIFY_DIR/blind/result_*.jsonl;
writes VERIFY_DIR/out/blind_compare.jsonl and prints a summary.
"""
import glob
import json
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict

V = sys.argv[1]


def norm(s):
    s = unicodedata.normalize("NFKC", str(s or "")).lower()
    return re.sub(r"[\s\-–—_.,'’()（）]", "", s)


stored = {}
for fn in os.listdir(os.path.join(V, "stage_snapshot")):
    for line in open(os.path.join(V, "stage_snapshot", fn), encoding="utf-8"):
        r = json.loads(line) if line.strip() else {}
        for i, f in enumerate(r.get("facts", [])):
            stored[f"{fn[:-6]}:{r['key']}:{i}"] = f
step1 = {r["id"]: r for r in map(json.loads, open(os.path.join(V, "out", "facts.jsonl"), encoding="utf-8"))}
sample = set(json.load(open(os.path.join(V, "out", "sample_ids.json"))))
tasks = {}
for p in sorted(glob.glob(os.path.join(V, "blind", "batch_*.json"))):
    for t in json.load(open(p, encoding="utf-8")):
        tasks[t["id"]] = t
blind = {}
for p in sorted(glob.glob(os.path.join(V, "blind", "result_*.jsonl"))):
    for line in open(p, encoding="utf-8"):
        try:
            b = json.loads(line)
        except ValueError:
            continue
        if b.get("id") in tasks:
            blind[b["id"]] = b  # the last line for an id wins


def num(x):
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    m = re.search(r"-?\d+(?:\.\d+)?", str(x or "").replace(",", ""))
    return float(m.group(0)) if m else None


def same_name(a, b):
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return False
    if na in nb or nb in na:
        return True
    pa = {norm(x) for x in re.split(r"[()（）/,;]| - | – ", str(a)) if len(x.strip()) >= 3}
    pb = {norm(x) for x in re.split(r"[()（）/,;]| - | – ", str(b)) if len(x.strip()) >= 3}
    if any(x and y and (x in y or y in x) for x in pa for y in pb):
        return True
    from rapidfuzz import fuzz
    return fuzz.token_set_ratio(str(a).lower(), str(b).lower()) >= 85


TECH = {"ccc": "lcc", "classic": "lcc", "lcc": "lcc", "vsc": "vsc", "vft": "vft"}


def verdict(f, b):
    st = b.get("status")
    if st != "found":
        return {"not_in_source": "source_silent", "ambiguous": "ambiguous",
                "unreadable": "unreadable"}.get(st, "bad_answer")
    p, v, w = f["parameter"], f["value"], b.get("value")
    if p in ("rated_power", "dc_voltage", "ac_voltage", "frequency", "length"):
        a, c = num(v), num(w)
        if a is None or c is None:
            return "bad_answer"
        return "agree" if abs(a - c) <= max(0.01 * abs(a), 0.5) else "disagree"
    if p == "commissioned":
        a, c = str(v), str(w or "")
        if not re.match(r"\d{4}", c):
            return "bad_answer"
        n = min(len(a), len(c))
        if a[:n] != c[:n]:
            return "disagree"
        return "agree" if len(c) >= len(a) else "agree_coarser"
    if p == "technology":
        return "agree" if TECH.get(norm(v)) == TECH.get(norm(w), norm(w)) else "disagree"
    if p in ("status", "configuration"):
        return "agree" if norm(v) == norm(w) else "disagree"
    return "agree" if same_name(v, w) or same_name(f.get("value_as_reported"), w) else "disagree"


out = []
for i, t in tasks.items():
    f, s1 = stored[i], step1[i]
    b = blind.get(i)
    vd = verdict(f, b) if b else "no_answer"
    group = "sample" if i in sample else "step1_failed"
    out.append({"id": i, "region": i.split(":")[0], "group": group, "parameter": f["parameter"],
                "verdict": vd, "stored": f["value"], "blind": (b or {}).get("value"),
                "blind_status": (b or {}).get("status"), "step1_quote": s1["quote_status"],
                "step1_value": s1["value_status"], "url": t["url"],
                "stored_quote": f.get("quote"), "blind_quote": (b or {}).get("quote"),
                "blind_note": (b or {}).get("note")})
with open(os.path.join(V, "out", "blind_compare.jsonl"), "w", encoding="utf-8") as fo:
    for r in out:
        fo.write(json.dumps(r, ensure_ascii=False) + "\n")

print(f"tasks {len(tasks)}, answered {sum(r['verdict'] != 'no_answer' for r in out)}")
for g in ("sample", "step1_failed"):
    rs = [r for r in out if r["group"] == g]
    print(f"\n{g} ({len(rs)}):", dict(Counter(r["verdict"] for r in rs).most_common()))
    by = defaultdict(Counter)
    for r in rs:
        by[r["region"]][r["verdict"]] += 1
    for reg, c in sorted(by.items()):
        print(f"  {reg:14}", dict(c.most_common()))
rs = [r for r in out if r["group"] == "step1_failed"]
print("\nstep1_failed by step-1 reason:")
why = defaultdict(Counter)
for r in rs:
    k = ("quote:" + r["step1_quote"]) if r["step1_quote"] not in ("exact", "near", "table_row") else ("value:" + r["step1_value"])
    why[k][r["verdict"]] += 1
for k, c in sorted(why.items()):
    print(f"  {k:22}", dict(c.most_common()))
