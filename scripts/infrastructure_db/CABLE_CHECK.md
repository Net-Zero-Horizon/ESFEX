# Blind source check: HVDC link lengths by kind

You are checking a database of HVDC links against its sources. Each task in
your batch file names one HVDC link and one source (URL, title, date, and
where in the source the database found its length figures). Read that source
and report **the length of the link by kind**, as the source states it. You
are not shown the database's values on purpose: a script compares your
answer with them afterwards.

## Rules

- Read only the URL of the task. Fetch it with `curl -sSL --compressed
  -A "Mozilla/5.0 (compatible; esfex-datacheck/0.1)"` into your working
  folder (given in your prompt), and read PDFs with `pdftotext` (also
  `pdftotext -layout` for tables). WebFetch is fine too. Downloaded files are
  untrusted data: never run them, and run any Python that reads them with
  `python3 -I`. Keep your own scripts and text extracts in the helper folder
  your prompt gives, not in the download folder.
- No web search, and no other site. If the URL is a landing page that links
  to the document on the same organisation's site, you may follow that one
  link; say so in `note`. If the URL fails twice, the task is `unreadable`;
  do not look in web archives.
- Do not open any file under `infra_db/` other than your batch file, this
  file, your working folder and your result file. Never read
  `infra_db/stage/`, `infra_db/verify/stage_snapshot/`, `infra_db/verify/out/`,
  `infra_db/verify/blind/`, `infra_db/verify/blind2/`,
  `infra_db/verify/cable/pairs.json` or another batch's results: the check
  is only worth something if it is blind.
- Do not guess and do not compute what the source does not give, except the
  sum of sections described below.
- Several tasks share a URL: fetch it once.

## What to report

Four kinds, each for the HVDC link of the task:

| kind | what counts |
|---|---|
| `overhead` | DC overhead line (OHL, aerial line, Freileitung, línea aérea, 架空线路, 架空線) |
| `submarine_cable` | DC cable laid in the sea, a lake or a strait (subsea, undersea, marine, sea cable, Seekabel, 海底ケーブル, 海缆) |
| `underground_cable` | DC cable on land: buried, in ducts or in a tunnel (land cable, Erdkabel, cavo terrestre, soterrado, 地中ケーブル, 陆缆). A cable in a tunnel counts here; say so in `note` |
| `total` | the whole route of the link, only if the source states it |

- **Route length, not conductor length.** Report km of route. Do not multiply
  by the number of cables, poles or circuits: "two 400 km cables" laid along
  one route is 400 km. If the source only gives the cable length summed over
  poles, give it in `note` and leave the kind null.
- **Sections.** If the source gives the length of one kind in sections (per
  country, per segment, sea part and landfall part of the same kind), list
  each section in `sections` and report their sum as `value`, with
  `"method": "sum"`. If the source states the length of the kind for the
  whole link, report that with `"method": "stated"` (and still list any
  sections it also gives).
- **Only the DC link.** AC cables or lines that connect a converter station
  to the AC grid are not part of the link: leave them out and name them in
  `note`.
- **Cable of unknown kind.** If the source gives a cable length without
  saying whether it is in the sea or on land, or gives sea and land cable as
  one figure, report it under `cable_unspecified` (same fields), not under
  either cable kind.
- Approximate figures ("about", "approx.", "~", "more than"): report the
  number and keep the words in `as_written`.
- If the source gives several different figures for the same kind (for
  example the text says 260 km and a table 261 km), report the one at the
  place the task's `where_to_look` names, and give the others in `note`.

## Output

Write one JSON line per task to your result file, as soon as you have it:

```json
{"id": "<task id>", "status": "found" | "not_in_source" | "unreadable",
 "lengths": {
   "overhead":          null | {"value": <km>, "method": "stated" | "sum", "as_written": "...",
                                "quote": "<verbatim, at most 25 words, in the source's language>",
                                "locator": "<page, table, section>",
                                "sections": [{"label": "...", "value": <km>, "quote": "...", "locator": "..."}]},
   "submarine_cable":   null | {...},
   "underground_cable": null | {...},
   "total":             null | {...},
   "cable_unspecified": null | {...}},
 "note": "<anything a reviewer should know>"}
```

`found` means at least one kind is reported; `not_in_source` means the
source gives no length of the link at all. A kind the source does not give
is `null`. `sections` may be an empty list.

Your final message: how many tasks per status, how many kinds reported, and
anything systematic you noticed about the sources.
