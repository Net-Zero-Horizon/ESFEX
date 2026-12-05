"""Build the shipped infrastructure database from stage/ and checks/.

usage: python3 -I build.py STAGE_DIR CHECKS_DIR OUT_DIR

OUT_DIR is src/esfex/assets/infrastructure/. A fact ships only when the
checks confirm it (README.md):

- check 2 (a blind reading) agrees with it, as the value and the parameter
  compare.py ship it: a contract award as planned, a configuration as
  `poles` or `topology`;
- a length stored as `cable` ships with the kind check 3 gave it, the
  sections of one kind summed into one fact;
- a station fact that repeats its link's (same parameter, value and source)
  does not ship: the station takes its link's. Frequency and AC voltage,
  which belong to one side, are the exception;
- operators and manufacturers are not in this release.

Every asset ships, with its location and identifiers, whether or not any of
its facts do. The output is deterministic: the same input gives the same
bytes.
"""
import csv
import hashlib
import json
import os
import sys
from collections import Counter, defaultdict

NOT_IN_RELEASE = {"operator", "manufacturer"}
SIDE_PARAMETERS = {"ac_voltage", "frequency"}
QUALIFIERS = ("side", "side_name", "pole", "stage", "direction", "segment")
KIND_ORDER = ("submarine_cable", "underground_cable", "overhead", "total")
VERIFICATION = {
    "agree": "blind",
    "agree_coarser": "blind_coarser_date",
    "agree_by_rule": "blind_status_rule",
    "agree_split": "blind_both_terms",
    "agree_period": "blind_period",
}

PARAMETERS = [
    ("rated_power", "MW", "rated power; qualifier pole, stage or direction when the source gives it so"),
    ("dc_voltage", "kV", "DC voltage, pole to ground (±500 kV is 500)"),
    ("ac_voltage", "kV", "voltage of the AC grid where the converter connects, on the side named"),
    ("frequency", "Hz", "frequency of the synchronous grid on the side named"),
    ("technology", "", "converter technology"),
    ("poles", "", "how many poles the link or station has"),
    ("topology", "", "how the stations of the link are arranged"),
    ("length", "km", "route length of the link, by kind (length_kind)"),
    ("status", "", "status on the date in valid_from (the source's date); the latest is the current one"),
    ("commissioned", "", "date of commissioning, as precise as the source gives it; qualifier stage when there are several"),
]
# the stage writes "", "text" or "date" for a term or a date; the numeric units
# are the same in both
UNIT = {p: u for p, u, _ in PARAMETERS}
VALUES = [
    ("asset_type", "back_to_back_station", "converter station joining two AC grids at one site"),
    ("asset_type", "variable_frequency_transformer", "rotary transformer joining two AC grids"),
    ("asset_type", "hvdc_link", "HVDC link; its stations are the assets whose parent_id it is"),
    ("asset_type", "hvdc_converter_station", "converter station at one end of an HVDC link"),
    ("technology", "LCC", "line-commutated converter (thyristors, mercury arc, capacitor-commutated)"),
    ("technology", "VSC", "voltage-source converter (IGBT, MMC)"),
    ("technology", "VFT", "variable-frequency transformer"),
    ("poles", "monopole", "one pole (asymmetric or symmetric)"),
    ("poles", "bipole", "two poles of opposite polarity"),
    ("topology", "point_to_point", "two stations"),
    ("topology", "back_to_back", "both converters at one site"),
    ("topology", "multi_terminal", "more than two stations on one DC system"),
    ("status", "planned", "announced, in permitting, approved, or with contracts awarded; no works on site yet"),
    ("status", "under_construction", "works on site have begun"),
    ("status", "in_service", "in operation"),
    ("status", "decommissioned", "out of service for good"),
    ("length_kind", "overhead", "DC overhead line"),
    ("length_kind", "submarine_cable", "DC cable in the sea, a lake or a strait"),
    ("length_kind", "underground_cable", "DC cable on land: buried, in ducts or in a tunnel"),
    ("length_kind", "total", "the whole route, as the source states it"),
    ("source_kind", "operator", "operator or owner of the asset"),
    ("source_kind", "regulator", "regulator, system or market operator, planning body"),
    ("source_kind", "government", "government document"),
    ("source_kind", "manufacturer", "manufacturer's project page, release or reference list"),
    ("source_kind", "paper", "CIGRE or peer-reviewed paper"),
    ("source_kind", "other", "other primary source"),
    ("verification", "blind", "a reader who did not see the value read the same from the source"),
    ("verification", "blind_coarser_date", "as blind; the reader's date is less precise than the stored one"),
    ("verification", "blind_status_rule", "as blind once a contract award counts as planned"),
    ("verification", "blind_both_terms", "the source gives poles and topology together; the reader named both"),
    ("verification", "blind_period", "the reader gives the value for the stored period"),
    ("verification", "blind_kind", "a reader read this length of this kind from the source"),
    ("verification", "blind_kind_sum", "as blind_kind; the sum of the sections of one kind"),
]


def read_csv(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, header, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def text(v):
    """A value as the CSV holds it: integers without a decimal point."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def source_id(url):
    return "S" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]


def load_stage(stage):
    recs = {}
    for fn in sorted(os.listdir(stage)):
        if not fn.endswith(".jsonl"):
            continue
        for line in open(os.path.join(stage, fn), encoding="utf-8"):
            r = json.loads(line) if line.strip() else {}
            if "key" in r:
                recs[r["key"]] = (fn[:-6], r)
    return recs


def repeats_link(f, link):
    return any(g["parameter"] == f["parameter"] and g["value"] == f["value"]
               and g["source"]["url"] == f["source"]["url"] for g in link["facts"])


def fact_row(fid, key, parameter, value, f, extra):
    q = f.get("qualifier") or {}
    kind = q.get("kind")
    return {
        "fact_id": fid, "asset_id": key, "parameter": parameter, "value": text(value),
        "unit": UNIT[parameter], "value_as_reported": f.get("value_as_reported") or "",
        **{k: text(q.get(k)) for k in QUALIFIERS},
        "length_kind": extra.get("length_kind", kind if parameter == "length" else ""),
        "measure": "" if parameter == "length" else text(kind),
        "valid_from": text(f.get("valid_from")), "valid_to": text(f.get("valid_to")),
        "source_id": source_id(f["source"]["url"]), "locator": f.get("locator") or "",
        "quote": f.get("quote") or "", "checked_on": f.get("checked_on") or "",
        "verification": extra["verification"],
    }


def build(stage, checks, out):
    recs = load_stage(stage)
    check2 = {r["fact_id"]: r for r in read_csv(os.path.join(checks, "check2.csv"))}
    check3 = read_csv(os.path.join(checks, "check3.csv"))
    archive = {r["url"]: r for r in read_csv(os.path.join(checks, "archive.csv"))}

    facts, used_sources = [], defaultdict(list)
    for key, (region, r) in sorted(recs.items()):
        link = recs.get(r.get("parent") or "", (None, None))[1]
        for i, f in enumerate(r["facts"]):
            p = f["parameter"]
            if p in NOT_IN_RELEASE:
                continue
            if link and p not in SIDE_PARAMETERS and repeats_link(f, link):
                continue  # the station takes its link's
            if p == "length" and (f.get("qualifier") or {}).get("kind") == "cable":
                continue  # ships by check 3 below
            c = check2.get(f"{region}:{key}:{i}")
            if not c or c["verdict"] not in VERIFICATION:
                continue
            parameter, value = p, f["value"]
            if p in ("status", "configuration"):
                parameter, value = c["ships_as"], c["ships_value"]
            row = fact_row(f"{key}:{i}", key, parameter, value, f,
                           {"verification": VERIFICATION[c["verdict"]]})
            if p == "status" and not row["valid_from"]:
                row["valid_from"] = f["source"].get("date") or ""
            facts.append(row)
            used_sources[f["source"]["url"]].append(f["source"])

    # lengths stored as cable, with the kind check 3 gave them
    consumed = set()
    by_link = defaultdict(list)
    for c in check3:
        by_link[c["link"]].append(c)
    for link_ref in sorted(by_link):
        region, key = link_ref.split(":", 1)
        r = recs[key][1]
        rows = sorted(by_link[link_ref], key=lambda c: (c["url"], KIND_ORDER.index(c["kind"])
                                                        if c["kind"] in KIND_ORDER else 99))
        for c in rows:
            if c["kind"] not in KIND_ORDER:
                continue  # cable_unspecified: the source does not say sea or land
            idx = [int(s.rsplit(":", 1)[1]) for s in c["stored_fact_ids"].split(";") if s]
            idx = [j for j in idx if (r["facts"][j].get("qualifier") or {}).get("kind") == "cable"]
            if not idx or any((key, j) in consumed for j in idx):
                continue
            consumed.update((key, j) for j in idx)
            fs = [r["facts"][j] for j in idx]
            first = dict(fs[0])
            if len(fs) > 1:  # a sum of sections covers the link: no section qualifier
                first["qualifier"] = {}
                first["value_as_reported"] = " + ".join(f.get("value_as_reported") or text(f["value"]) for f in fs)
                first["locator"] = "; ".join(dict.fromkeys(f.get("locator") or "" for f in fs))
                first["quote"] = " … ".join(dict.fromkeys(f.get("quote") or "" for f in fs))
                first["checked_on"] = max(f.get("checked_on") or "" for f in fs)
                for k in ("valid_from", "valid_to"):
                    vals = {f.get(k) for f in fs}
                    first[k] = vals.pop() if len(vals) == 1 else None
            value = float(c["value"])
            facts.append(fact_row(f"{key}:" + "+".join(map(str, idx)), key, "length", value, first,
                                  {"length_kind": c["kind"],
                                   "verification": "blind_kind_sum" if len(fs) > 1 else "blind_kind"}))
            used_sources[first["source"]["url"]].append(first["source"])

    facts.sort(key=lambda x: (x["asset_id"], x["parameter"], x["fact_id"]))
    os.makedirs(os.path.join(out, "vocab"), exist_ok=True)
    fact_header = ["fact_id", "asset_id", "parameter", "value", "unit", "value_as_reported",
                   *QUALIFIERS, "length_kind", "measure", "valid_from", "valid_to", "source_id",
                   "locator", "quote", "checked_on", "verification"]
    write_csv(os.path.join(out, "facts.csv"), fact_header, [[x[h] for h in fact_header] for x in facts])

    assets, idents = [], []
    for key, (region, r) in sorted(recs.items()):
        loc = r.get("location") or {}
        assets.append([key, r["asset_type"], r["name"], r.get("name_local") or "",
                       ";".join(r.get("countries") or []), r.get("parent") or "",
                       text(loc.get("lat")), text(loc.get("lon")), loc.get("from") or ""])
        ids = r.get("identifiers") or {}
        for o in sorted(ids.get("osm") or []):
            idents.append([key, "osm", o])
        if ids.get("wikidata"):
            idents.append([key, "wikidata", ids["wikidata"]])
    write_csv(os.path.join(out, "assets.csv"),
              ["asset_id", "asset_type", "name", "name_local", "countries", "parent_id",
               "lat", "lon", "location_from"], assets)
    write_csv(os.path.join(out, "identifiers.csv"), ["asset_id", "scheme", "value"], idents)

    sources = []
    for url in sorted(used_sources, key=source_id):
        meta = Counter(json.dumps(s, sort_keys=True) for s in used_sources[url]).most_common(1)[0][0]
        s = json.loads(meta)
        a = archive.get(url) or {}
        sources.append([source_id(url), url, s.get("publisher") or "", s.get("title") or "",
                        s.get("date") or "", s.get("kind") or "", a.get("archived_url") or "",
                        a.get("archive_timestamp") or ""])
    write_csv(os.path.join(out, "sources.csv"),
              ["source_id", "url", "publisher", "title", "date", "source_kind", "archived_url",
               "archive_timestamp"], sources)
    write_csv(os.path.join(out, "vocab", "parameters.csv"), ["parameter", "unit", "definition"], PARAMETERS)
    write_csv(os.path.join(out, "vocab", "values.csv"), ["field", "value", "definition"], VALUES)

    with open(os.path.join(out, "datapackage.json"), "w", encoding="utf-8") as f:
        json.dump(datapackage(), f, indent=2, ensure_ascii=False)
        f.write("\n")
    return len(assets), len(facts), len(sources)


def field(name, ftype="string", description=""):
    d = {"name": name, "type": ftype}
    if description:
        d["description"] = description
    return d


def datapackage():
    def res(name, path, fields, pk, fks=(), description=""):
        r = {"name": name, "path": path, "profile": "tabular-data-resource", "format": "csv",
             "mediatype": "text/csv", "encoding": "utf-8", "description": description,
             "schema": {"fields": fields, "primaryKey": pk}}
        if fks:
            r["schema"]["foreignKeys"] = [{"fields": a, "reference": {"resource": b, "fields": c}}
                                          for a, b, c in fks]
        return r

    s = field
    return {
        "profile": "tabular-data-package",
        "name": "esfex-infrastructure",
        "title": "ESFEX infrastructure database",
        "version": "1.0.0",
        "description": (
            "Back-to-back converter stations, variable-frequency transformers, HVDC links and "
            "their converter stations, with ratings, voltages, frequencies, lengths, dates and "
            "status. Each fact cites a primary source with a short quote, and ships only when a "
            "reader who did not see the value read the same from that source. A station takes "
            "its link's facts (parent_id) unless it has its own. Station locations and OSM "
            "identifiers come from OpenStreetMap. How the database was made: "
            "scripts/infrastructure_db/README.md in the ESFEX repository."),
        "homepage": "https://github.com/Net-Zero-Horizon/ESFEX",
        "licenses": [{"name": "ODbL-1.0", "title": "Open Data Commons Open Database License 1.0",
                      "path": "https://opendatacommons.org/licenses/odbl/1-0/"}],
        "contributors": [{"title": "The ESFEX authors", "role": "author"},
                         {"title": "OpenStreetMap contributors", "role": "contributor",
                          "path": "https://www.openstreetmap.org/copyright"}],
        "sources": [{"title": "OpenStreetMap", "path": "https://www.openstreetmap.org"},
                    {"title": "The primary source of each fact", "path": "sources.csv"}],
        "resources": [
            res("assets", "assets.csv", [
                s("asset_id"), s("asset_type"), s("name"), s("name_local"),
                s("countries", description="ISO 3166-1 alpha-2 codes, separated by ;"),
                s("parent_id", description="the link of a converter station"),
                s("lat", "number"), s("lon", "number"),
                s("location_from", description="the OpenStreetMap element the location comes from")],
                "asset_id", [("parent_id", "assets", "asset_id")]),
            res("facts", "facts.csv", [
                s("fact_id"), s("asset_id"), s("parameter"),
                s("value", description="number, date or term: see vocab/parameters.csv for the parameter"),
                s("unit"), s("value_as_reported", description="as the source writes it"),
                s("side"), s("side_name"), s("pole"), s("stage"), s("direction"), s("segment"),
                s("length_kind"), s("measure", description="what a value other than the nameplate measures, as the source says"),
                s("valid_from"), s("valid_to"), s("source_id"), s("locator"),
                s("quote", description="at most 25 words from the source; the quote remains its author's (ODbL 2.4)"),
                s("checked_on", "date"), s("verification")],
                "fact_id", [("asset_id", "assets", "asset_id"), ("source_id", "sources", "source_id")]),
            res("sources", "sources.csv", [
                s("source_id"), s("url"), s("publisher"), s("title"), s("date"), s("source_kind"),
                s("archived_url", description="the Wayback Machine copy closest to the check, if one exists"),
                s("archive_timestamp")], "source_id"),
            res("identifiers", "identifiers.csv", [s("asset_id"), s("scheme"), s("value")],
                ["asset_id", "scheme", "value"], [("asset_id", "assets", "asset_id")]),
            res("parameters", "vocab/parameters.csv", [s("parameter"), s("unit"), s("definition")], "parameter"),
            res("values", "vocab/values.csv", [s("field"), s("value"), s("definition")], ["field", "value"]),
        ],
    }


if __name__ == "__main__":
    n = build(sys.argv[1], sys.argv[2], sys.argv[3])
    print("assets %d, facts %d, sources %d" % n)
