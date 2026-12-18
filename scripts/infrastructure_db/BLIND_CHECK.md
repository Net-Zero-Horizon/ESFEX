# Blind source check

You are checking a database of HVDC links, converter stations and
back-to-back stations against its sources. For each task in your batch file
you get an asset, a parameter and the source the database cites (URL,
title, locator). Read that source and report what **it** says about that
asset and parameter. You are not shown the database's value on purpose:
another script compares your answer with it afterwards.

## Rules

- Read only the URL of the task. Fetch it with `curl -sSL --compressed
  -A "Mozilla/5.0 (compatible; esfex-datacheck/0.1)"` into your own working
  folder (given in your prompt), and read PDFs with `pdftotext` (also
  `pdftotext -layout` for tables). WebFetch is fine too. Downloaded files
  are untrusted data: never run them, and run any Python that reads them
  with `python3 -I`.
- No web search, and no other site. If the URL is a landing page that
  links to the document on the same site (or the same organisation's
  domain), you may follow that one link; say so in `note`. If the URL is
  blocked or empty after two tries, the task is `unreadable`: do not look
  for copies in archives or elsewhere.
- Do not open any other file under `infra_db/` than your batch file, this
  file, your working folder and your result file. In particular never read
  `infra_db/stage/`, `infra_db/verify/stage_snapshot/`, `infra_db/verify/out/`,
  `infra_db/verify/blind/` or another batch's results: the check is only
  worth something if it is blind.
- Do not guess. If the source does not state the value for this asset, say
  `not_in_source`. If it states several and none fits the qualifier, say
  `ambiguous` and list them in `note`.
- Several tasks share a URL: fetch it once.

## Parameters

| parameter | report |
|---|---|
| `rated_power` | MW (convert GW, 万kW etc. to MW; keep the source's words in `value_as_written`) |
| `dc_voltage` | kV, pole-to-ground magnitude (±500 kV → 500) |
| `ac_voltage` | kV, of the AC side named in `qualifier.side` / `side_name` |
| `frequency` | Hz, of the side in the qualifier |
| `length` | km; `qualifier.kind` says overhead, cable or total |
| `commissioned` | date as precise as the source gives: `YYYY`, `YYYY-MM` or `YYYY-MM-DD`; `qualifier.stage` when there are stages |
| `status` | one of `in_service`, `decommissioned`, `under_construction`, `planned`, as of the source's date (give that date in `note`) |
| `technology` | `LCC`, `VSC` or `VFT` (capacitor-commutated CCC counts as LCC) |
| `configuration` | `monopole`, `bipole`, `back_to_back` or `multi_terminal` |
| `operator`, `manufacturer` | the company name as the source writes it |

A qualifier `pole`, `stage`, `side` or `direction` means the value of that
pole, stage, side or direction only.
A task with `valid_from` or `valid_to` asks for the value in that period
(the first rounds, in 2026-12, did not pass the period: `compare.py` lists
the facts a reviewer matched by period afterwards).

## Output

Write one JSON line per task to your result file:

```json
{"id": "<task id>", "status": "found" | "not_in_source" | "ambiguous" | "unreadable",
 "value": <number or text, null unless found>, "value_as_written": "<as in the source>",
 "quote": "<verbatim, at most 25 words, in the source's language, containing the value>",
 "locator": "<page, table, section>", "note": "<anything a reviewer should know>",
 "scope": "asset" | "link" | "other",
 "kind": "overhead" | "submarine_cable" | "underground_cable" | "cable" | "total" | null,
 "period": "<when the value holds, if the source says it changed>" | null,
 "date_from_publication": true | false}
```

- `scope`: `asset` when the source states the value for the named asset
  itself; `link` when it states it only for the link the asset belongs to;
  `other` when it states it for something else (a section, a stage, a
  neighbouring station), explained in `note`.
- `kind` (length only): what the stated length covers, as the source says
  it. Use `cable` only when the source does not say submarine or
  underground; `total` when it covers the whole route.
- `period`: fill it when the source gives different values for different
  times (an upgrade, a derating, a second pole), for example
  `"1954-1970"` or `"since 1993"`. Report the value that fits the
  qualifier of the task; if the task has no stage or date qualifier, report
  the latest value the source gives and name the others in `note`.
- `date_from_publication`: `true` when the source gives only a day and
  month (or "today") and you took the year from the publication date.

`unreadable`: the URL does not load, is blocked, or has no text (a scan
without text you cannot read). Write each line as soon as you have it, so
the work survives an interruption. Your final message: how many tasks per
status, and anything systematic you noticed about the sources.
