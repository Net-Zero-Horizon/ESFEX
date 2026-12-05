# Infrastructure database: where the shipped files come from

ESFEX's own database of infrastructure that OpenStreetMap describes poorly:
back-to-back converter stations, variable-frequency transformers, HVDC links
and their converter stations. Each value carries its primary source (operator,
regulator, government or manufacturer), the page or table it is on, a short
verbatim quote and the date it was checked.

The shipped database will live in `src/esfex/assets/infrastructure/` and hold
only facts that passed the checks below. This folder holds what produces it.
It is not shipped with the package.

The database is under the Open Database License (ODbL 1.0), because its
station locations come from OpenStreetMap; `DATA_SOURCES.md` at the top of
the repository gives the attribution and the status of the quotes.

## Files here

| File | What it is |
|---|---|
| `SPEC.md` | the extraction rules: scope, primary sources only, record and fact fields, parameters and units |
| `stage/*.jsonl` | the extracted records by region, one JSON record per line, then an `unsourced` line (values found only on secondary sources) and a `notes` line (doubts and gaps for a reviewer) |
| `verify.py` | check 1, without agents: fetches every source once, checks that each quote is in its source's text and that each value is in its quote |
| `BLIND_CHECK.md` | check 2: instructions for agents that read the source of a fact without seeing its stored value |
| `compare.py` | check 2: compares the blind answers with the stored values |

## State (2026-12-05)

- `stage/` holds 722 records and 4,706 facts: Europe 287 records and 2,118
  facts, China 182 and 1,072, rest of the world 128 and 768, Americas 101 and
  472, Japan 24 and 276. None of it is verified yet.
- Check 1 verified 4,211 facts (89 %).
- Check 2 is running on the other 495 and on a random sample of 200 of the
  verified ones.

## Running the checks

Both scripts work in a folder outside the repository, because the sources
they download are untrusted and are not ours to redistribute:

```bash
W=/path/to/workdir
cp -r stage "$W/stage_snapshot"
python3 -I verify.py "$W/stage_snapshot" "$W/cache" "$W/out" all
# check 2: batches built from $W/out/facts.jsonl, answers in $W/blind/result_*.jsonl
python3 -I compare.py "$W"
```
