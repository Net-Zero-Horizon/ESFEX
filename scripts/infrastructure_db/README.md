# Infrastructure database: where the shipped files come from

ESFEX's own database of infrastructure that OpenStreetMap describes poorly:
back-to-back converter stations, variable-frequency transformers, HVDC links
and their converter stations. Each value carries its primary source (operator,
regulator, government or manufacturer), the page or table it is on, a short
verbatim quote and the date it was checked.

The shipped database lives in `src/esfex/assets/infrastructure/` and holds
only facts that passed the checks below: a station takes its link's facts
unless it has its own, and operators and manufacturers are not in the first
release. This folder holds what produces it. It is not shipped with the
package.

The database is under the Open Database License (ODbL 1.0), because its
station locations come from OpenStreetMap; `DATA_SOURCES.md` at the top of
the repository gives the attribution and the status of the quotes.

## Files here

| File | What it is |
|---|---|
| `SPEC.md` | the extraction rules: scope, primary sources only, record and fact fields, parameters and units |
| `stage/*.jsonl` | the extracted records by region, one JSON record per line, then an `unsourced` line (values found only on secondary sources) and a `notes` line (doubts and gaps for a reviewer) |
| `verify.py` | check 1, without agents: fetches every source once, checks that each quote is in its source's text and that each value is in its quote |
| `BLIND_CHECK.md` | check 2: instructions for agents that read the source of a fact without seeing its stored value (the second round's version; the first round had no `scope`, `kind`, `period` or `date_from_publication`) |
| `compare.py` | check 2: compares the blind answers with the stored values |
| `cable_batches.py` | check 3: blind tasks for the lengths the extraction stored as `cable`, one per link and source |
| `CABLE_CHECK.md` | check 3: instructions for agents that read a link's length by kind (overhead, submarine cable, underground cable, total) |
| `compare_cable.py` | check 3: gives each stored `cable` length its kind where the blind reading confirms the value |
| `archive_lookup.py` | finds the Wayback Machine copy of each source closest to its check (read only: it never asks for a new copy) |
| `export_checks.py` | writes the verdicts of the checks and the archive copies to `checks/`, without the readers' quotes and notes |
| `checks/*.csv` | the build's input besides `stage/`: check 1, 2 and 3 per fact, and the archive copies |
| `build.py` | builds `src/esfex/assets/infrastructure/` from `stage/` and `checks/`; `tests/test_infrastructure_db.py` checks that it reproduces the shipped files |

## State (2026-12-05)

- `stage/` holds 722 records and 4,706 facts: Europe 287 records and 2,118
  facts, China 182 and 1,072, rest of the world 128 and 768, Americas 101 and
  472, Japan 24 and 276.
- Check 1 verified 4,211 facts (89 %).
- Check 2 read 3,478 facts blind: the 495 that check 1 did not verify, a
  random sample of 200 that it did, and the other 2,783 that will ship. 3,339
  agree with their source and ship (96 %): 34 of them only once the status
  rule of `SPEC.md` counts a contract award as planned, 4 once poles and
  topology are two parameters, and 13 once the reader's value is taken for
  the stored period (the tasks did not give it). 12 agree but the source
  states them for something else (a wind farm, a section, a group); 79 are
  ambiguous, 19 disagree, 23 are not in their source and 6 sources could
  not be read. The lengths stored as `cable` ship by check 3 instead.
  Not read blind: 740
  station facts that repeat their link's fact from the same source (the
  station takes the link's) and 488 operators and manufacturers (not in the
  first release).
- Check 3 read the 163 lengths stored as `cable` again, by kind: 132 have
  their kind (60 submarine, 64 underground, 8 the whole route), 21 are
  confirmed but their source does not say sea or land, and 10 are not
  confirmed (3 of them are distances, not lengths; 2 are AC connections).

## Added 2026-12-17

- One extraction pass added ELMED's Italian converter station at Partanna
  (the link and its Tunisian station were already in `stage/`) and the
  Great Sea Interconnector's Crete–Cyprus section with its two stations: 4
  records and 19 facts at the end of `stage/rest_of_world.jsonl`, so the
  stage holds 726 records and 4,725 facts. The facts already there keep
  their ids and their results.
- Check 1 verified 18 of the 19; the one it did not is an underground
  length the source gives in two sections, stored as their sum.
- Check 2 read all 19 blind (a third round, `$W/blind3/`; the tasks give
  no value in a qualifier or locator). 18 agree and ship. The link's status
  does not: its source says a survey vessel left for the seabed surveys,
  which `SPEC.md` counts as planned and the reader read as under
  construction.
- The archive lookup found a copy of 2 of the 8 new sources, and of 1 of
  the earlier sources that had none; 148 of the 517 shipped sources have
  no copy.

## Running the checks

Both scripts work in a folder outside the repository, because the sources
they download are untrusted and are not ours to redistribute:

```bash
W=/path/to/workdir
cp -r stage "$W/stage_snapshot"
python3 -I verify.py "$W/stage_snapshot" "$W/cache" "$W/out" all
# check 2: batches built from $W/out/facts.jsonl, answers in $W/blind*/result_*.jsonl
python3 -I compare.py "$W"
# check 3: batches in $W/cable/, answers in $W/cable/result_*.jsonl
python3 -I cable_batches.py "$W" 4
python3 -I compare_cable.py "$W"
# archive copies, then the shipped database
python3 -I archive_lookup.py stage "$W/out/archive.jsonl"
python3 -I export_checks.py "$W" checks
python3 -I build.py stage checks ../../src/esfex/assets/infrastructure
```
