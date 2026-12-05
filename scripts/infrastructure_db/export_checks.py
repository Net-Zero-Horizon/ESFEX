"""Write the results of the checks to checks/, the build's input besides stage/.

usage: python3 -I export_checks.py WORKDIR CHECKS_DIR

WORKDIR is the folder where verify.py, compare.py, compare_cable.py and
archive_lookup.py ran (README.md). Only verdicts and the values that ship are
kept: the blind readers' quotes and notes stay in WORKDIR.
"""
import csv
import json
import os
import sys


def jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write(path, header, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def main(work, checks):
    os.makedirs(checks, exist_ok=True)
    out = os.path.join(work, "out")
    write(os.path.join(checks, "check1.csv"),
          ["fact_id", "quote_status", "value_status", "verified"],
          sorted((r["id"], r["quote_status"], r["value_status"], int(bool(r["auto_verified"])))
                 for r in jsonl(os.path.join(out, "facts.jsonl"))))
    write(os.path.join(checks, "check2.csv"),
          ["fact_id", "group", "verdict", "ships_as", "ships_value"],
          sorted((r["id"], r["group"], r["verdict"], r["ships_as"],
                  r["ships"] if isinstance(r["ships"], str) else json.dumps(r["ships"]))
                 for r in jsonl(os.path.join(out, "blind_compare.jsonl"))))
    rows = []
    for r in jsonl(os.path.join(out, "cable_compare.jsonl")):
        for kind, v in r["kinds"].items():
            if v.get("verdict", "").startswith("agree"):
                rows.append((r["link"], kind, "%g" % v["value"], v["verdict"].split("_")[1],
                             ";".join(v["stored_ids"]), r["url"]))
        u = r.get("cable_unspecified") or {}
        if str(u.get("verdict", "")).startswith("agree"):
            rows.append((r["link"], "cable_unspecified", "%g" % float(u["value"]),
                         u["verdict"].split("_")[1], ";".join(u["stored_ids"]), r["url"]))
    write(os.path.join(checks, "check3.csv"),
          ["link", "kind", "value", "method", "stored_fact_ids", "url"], sorted(rows))
    write(os.path.join(checks, "archive.csv"),
          ["url", "archived_url", "archive_timestamp", "via"],
          sorted((r["url"], r["archived_url"] or "", r["timestamp"] or "", r["via"])
                 for r in jsonl(os.path.join(out, "archive.jsonl"))))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
