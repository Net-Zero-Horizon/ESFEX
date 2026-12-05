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
for p in sorted(glob.glob(os.path.join(V, "blind", "batch_*.json")) + glob.glob(os.path.join(V, "blind2", "batch_*.json"))):
    for t in json.load(open(p, encoding="utf-8")):
        tasks[t["id"]] = t
blind = {}
for p in sorted(glob.glob(os.path.join(V, "blind", "result_*.jsonl")) + glob.glob(os.path.join(V, "blind2", "result_*.jsonl"))):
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


# One company, several spellings: the source's language and the database's.
COMPANY = [
    ("toshiba", "東芝"), ("hitachi", "日立"), ("mitsubishi", "三菱"), ("fuji electric", "富士電機"),
    ("nissin", "日新電機"), ("meidensha", "明電舎"), ("tepco", "東京電力"), ("chubu", "中部電力"),
    ("kansai", "関西電力"), ("hokkaido electric", "北海道電力"), ("tohoku electric", "東北電力"),
    ("shikoku", "四国電力"), ("kyushu", "九州電力"), ("electric power development", "電源開発"),
    ("j-power", "電源開発"), ("state grid", "国家电网"), ("state grid", "国家電網"),
    ("china southern", "南方电网"), ("csg", "南方电网"), ("three gorges", "三峡"),
    ("xj ", "许继"), ("xuji", "许继"), ("nr electric", "南瑞继保"), ("nari", "南瑞"),
    ("tbea", "特变电工"), ("c-epri", "中电普瑞"), ("kepco", "한국전력"), ("kepco", "한전"),
    ("ls electric", "ls산전"), ("hyosung", "효성"), ("abb", "hitachi energy"),
    ("siemens", "siemens energy"), ("chubu", "中部"), ("hokkaido", "北海道"), ("hokkaido", "ほくでん"),
    ("kyushu", "九州"), ("j-power", "電発"), ("toshiba", "東京芝浦"), ("ls cable", "ls전선"),
    ("kapes", "카페스"), ("cjsc", "closed joint"),
]


def same_company(a, b):
    na, nb = str(a or "").lower(), str(b or "").lower()
    return any((x in na and y in nb) or (y in na and x in nb) for x, y in COMPANY)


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
    if p == "status":
        return "agree" if norm(v) == norm(w) else "disagree"
    if p == "configuration":
        # stored values sometimes add words to the term ("monopole (symmetric)")
        terms = ("back_to_back", "multi_terminal", "bipole", "monopole")
        tv = next((t for t in terms if norm(t) in norm(v)), norm(v))
        return "agree" if tv == next((t for t in terms if norm(t) in norm(w)), norm(w)) else "disagree"
    if same_name(v, w) or same_name(f.get("value_as_reported"), w):
        return "agree"
    return "agree" if same_company(v, w) or same_company(f.get("value_as_reported"), w) else "disagree"


# Status rule (SPEC.md): under_construction only once works on site have
# begun; a contract award, a permit or a framework agreement is planned (as
# Global Energy Monitor and the ENTSO-E TYNDP count them). The extraction
# stored awards as under_construction. These read the same source alike but
# for the rule: the reader's planned stands. Facts where both said
# under_construction although the source states only an award, read by a
# reviewer in the reader's note:
AWARD_ONLY = {
    "europe:de-balwin1-wehrendorf:1": "source dated the day of the contract award; no works",
    "rest_of_world:sa-saudi-egypt:9": "EPC contract award only, future tense",
    "europe:nl-ijmuiden-ver-alpha:2": "contract award only; nothing on construction",
}


def status_rule(fid, f, b, vd):
    """(verdict, value that ships) after the status rule."""
    if f["parameter"] != "status":
        return vd, f["value"]
    if vd == "disagree" and f["value"] == "under_construction" and norm((b or {}).get("value")) == "planned":
        return "agree_by_rule", "planned"
    if vd == "agree" and f["value"] == "under_construction" and fid in AWARD_ONLY:
        return "agree_by_rule", "planned"
    return vd, f["value"]


# Values the source states for something else than the asset (the reader's
# scope "other"). A frequency or AC voltage of the grid the converter
# connects to is the asset's (SPEC.md). Of the others, a reviewer read each
# reader's note: a value for a whole holds for a part only when it must (a
# station's DC side for its point-to-point link, one value given for each
# member of a group). These do not hold for the asset and do not ship:
SCOPE_OUT = {
    "europe:gb-sofia:5": "status of the wind farm, not of its link",
    "europe:gb-dogger-bank-b:6": "status of the wind farm; the HVDC connection in future tense",
    "europe:gb-dogger-bank-c:3": "status of the wind farm; the HVDC connection in future tense",
    "rest_of_world:tn-elmed:3": "status of the Tunisian components only",
    "europe:be-de-alegro:3": "length of the German section only",
    "europe:fi-se-fenno-skan-1:9": "configuration of Fenno-Skan as a whole, whose pole 1 this link is",
    "europe:fi-se-fenno-skan-2:8": "configuration of Fenno-Skan as a whole, whose pole 2 this link is",
    "rest_of_world:ge-akhaltsikhe-btb:9": "the source names neither the station nor HVDC",
    "europe:ru-vyborg-b2b:5": "import limit of all connections to Russia, not a rating",
    "china:cn-gaozhao:10": "Gaopo station serves two links; its operation does not say which",
    "rest_of_world:in-chandrapur-padghe:3": "distance from the plant to Mumbai, not a line length",
    "china:cn-sanshandao:0": "installed capacity of the wind farms, not of the converter",
}

# Configuration ships as two parameters (SPEC.md): `poles` (monopole, bipole)
# and `topology` (point_to_point, back_to_back, multi_terminal). Sources that
# give both at once left the reader unable to pick one; the stored value is
# one of the two the reader named:
BOTH_TERMS = {
    "china:cn-zhangbei-vsc:23": "table: 'Topology: Bipolar'; text: a four-terminal grid",
    "europe:fr-it-sacoi-3:13": "'a bipolar multi-terminal' link",
    "rest_of_world:sa-saudi-egypt:8": "'bipolar' and 'multi-terminals'",
    "americas:ca-us-quebec-new-england:4": "data box 'Bipole'; text 'multi-terminal'",
}


# The blind tasks gave no period (valid_from, valid_to), so a reader reported
# the latest value of something that changed. A reviewer read these readers'
# notes: each names the stored value for the stored period.
PERIOD_OK = {
    "japan:jp-hokkaido-honshu-hvdc:12": "monopole 1979/80, bipole from 1993",
    "europe:dk-se-konti-skan:8": "'Before 1 Feb 2020: 740 MW towards east'",
    "europe:dk-se-konti-skan:9": "'Before 1 Feb 2020: 680 MW towards west'",
    "europe:se-gotland-1:0": "'The 20 MW, 100 kV Gotland 1 HVDC link from 1954', 30 MW from 1970",
    "europe:se-gotland-1:1": "30 MW from 1970, when the thyristor valves were added",
    "europe:se-gotland-1:2": "100 kV from 1954, 150 kV from 1970",
    "americas:py-acaray:5": "out of service since 2007-09-03 after a casualty",
    "europe:fi-se-fenno-skan-1:8": "monopole 1989-2011, bipole with Fenno-Skan 2 from December 2011",
    "europe:de-ultranet-philippsburg:4": "construction from March 2020, STATCOM operation from 2024-11-29",
    "china:cn-zangdongnan-gba:7": "approved June 2025, construction started 2025-09-16",
    "china:cn-xiamen-vsc:8": "construction from 2014-07, in service 2015-12-17",
    "china:cn-longdong-shandong:4": "put into operation 2025-05-08",
    "americas:ca-chateauguay:1": "1,000 MW until the upgrade to 1,500 MW ordered in 2022 (table: 2027)",
}


def config_parameter(value):
    """The parameter a stored configuration value ships as, and its term."""
    v = norm(value)
    for term, p in (("multi_terminal", "topology"), ("back_to_back", "topology"),
                    ("bipole", "poles"), ("monopole", "poles")):
        if norm(term) in v:
            return p, term
    return None, value


out = []
for i, t in tasks.items():
    f, s1 = stored[i], step1[i]
    b = blind.get(i)
    vd = verdict(f, b) if b else "no_answer"
    vd, ships = status_rule(i, f, b, vd)
    if i in SCOPE_OUT and vd.startswith("agree"):
        vd = "stated_for_other"
    if i in PERIOD_OK and vd in ("disagree", "ambiguous"):
        vd = "agree_period"
    parameter = f["parameter"]
    if parameter == "configuration":
        parameter, ships = config_parameter(f["value"])
        if vd == "ambiguous" and i in BOTH_TERMS:
            vd = "agree_split"
    group = "sample" if i in sample else "step1_failed" if not step1[i]["auto_verified"] else "full_check"
    out.append({"id": i, "region": i.split(":")[0], "group": group, "parameter": f["parameter"],
                "verdict": vd, "stored": f["value"], "ships_as": parameter, "ships": ships,
                "blind": (b or {}).get("value"),
                "blind_status": (b or {}).get("status"), "step1_quote": s1["quote_status"],
                "step1_value": s1["value_status"], "url": t["url"],
                "stored_quote": f.get("quote"), "blind_quote": (b or {}).get("quote"),
                "blind_note": (b or {}).get("note"), "scope": (b or {}).get("scope"),
                "kind": (b or {}).get("kind"), "period": (b or {}).get("period"),
                "date_from_publication": (b or {}).get("date_from_publication")})
with open(os.path.join(V, "out", "blind_compare.jsonl"), "w", encoding="utf-8") as fo:
    for r in out:
        fo.write(json.dumps(r, ensure_ascii=False) + "\n")

print(f"tasks {len(tasks)}, answered {sum(r['verdict'] != 'no_answer' for r in out)}")
for g in ("sample", "step1_failed", "full_check"):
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
