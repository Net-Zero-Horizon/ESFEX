# Staging spec: converter stations and HVDC links

You are filling the first release of an open, sourced database of power
infrastructure that is hard to find in OpenStreetMap: back-to-back
converter stations (frequency converters between 50 Hz and 60 Hz grids,
and asynchronous ties), variable frequency transformers, HVDC links and
their converter stations. A power-system planning tool will read it to give
each converter its rating, so every number must be traceable to a primary
source.

## What to record

Assets in service, decommissioned (with dates), under construction, and
planned **only** when an operator, regulator or government document states
the plan. Every asset needs at least: rated power, status with a date, and
a location (stations) or its stations (links). For a back-to-back station
also the frequency of each side. Next in priority: DC voltage, AC voltage of
each side, technology (LCC, VSC, VFT), commissioning date of each stage,
length (links: overhead and cable apart), operator, manufacturer.

## Sources: the rule that matters most

- Cite **primary sources only**: the operator or owner (TSO, utility), the
  regulator or market operator (OCCTO, FERC, ENTSO-E TYNDP, CEA, …),
  government documents, the manufacturer's project page or press release
  (Hitachi Energy, Siemens Energy, GE Vernova, Toshiba, Mitsubishi
  Electric, Hitachi, …), CIGRE papers, peer-reviewed papers.
- Wikipedia, blogs and aggregator lists are for **finding** assets only.
  Never cite them, never copy their text. If you only find a value on
  Wikipedia, do not record it as a fact: list it under `unsourced` (see
  below) so a later pass can look for a primary source.
- For every fact give: the URL, the publisher, the document title, its
  date if shown, a locator (page, section, table, or "press release
  paragraph 2"), and a short **verbatim quote** (at most 25 words, in the
  source's own language) that contains the value. The quote is how another
  agent will check your value, so it must contain the number as the source
  writes it.
- `checked_on` is the date you read the page: 2026-12-04.
- If two primary sources disagree, record both facts; do not pick one.
- If a source gives a value per stage or per pole, record one fact per
  stage or pole, with the qualifier, not a sum you computed. A total the
  source itself states is also a fact.

## Location

- Stations: latitude and longitude in decimal degrees (WGS84), with where
  they came from. Best is the OpenStreetMap element of the station
  (`power=substation` or `power=converter`), which also gives the OSM id we
  match on. You may query Overpass read-only with GET, for example
  `https://overpass-api.de/api/interpreter?data=[out:json];nwr["power"~"substation|converter"]["name"~"Sakuma"];out center tags;`
  Keep it to a few small queries, never a whole country. Otherwise use
  the operator's map or Wikidata (`P625`), and say which.
- Record OSM ids (`way/123`, `node/…`, `relation/…`) and the Wikidata item
  (`Q…`) when you find them.

## Do not

- Write anywhere except your own output file below.
- Put anything about the requester or the tool into search queries: search
  only for the assets.
- Invent, round or convert silently. If you convert units (for example
  `30万kW` to 300 MW), keep the original in `value_as_reported`.

## Output

One JSON object per line (JSON Lines) in your file
`/tmp/claude-1000/-home-manuel-Dropbox-Net-zero-horizon-esfex/216055c8-c850-4ddb-ad51-0e706e600d96/scratchpad/infra_db/stage/<region>.jsonl`.
Write the file as you go (append each finished asset), so work is not lost.

```json
{"key": "jp-sakuma-fc",
 "asset_type": "back_to_back_station",
 "name": "Sakuma Frequency Converter Station",
 "name_local": "佐久間周波数変換所",
 "countries": ["JP"],
 "parent": null,
 "location": {"lat": 35.09, "lon": 137.80, "from": "osm way/123456"},
 "identifiers": {"osm": ["way/123456"], "wikidata": "Q11500000"},
 "facts": [
   {"parameter": "rated_power", "value": 300, "unit": "MW",
    "value_as_reported": "30万kW", "qualifier": {},
    "valid_from": "1965-10", "valid_to": null,
    "source": {"url": "https://…", "publisher": "…", "title": "…",
               "date": "2021-03", "kind": "operator"},
    "locator": "p. 3, table 1", "quote": "…30万kW…",
    "checked_on": "2026-12-04"}
 ]}
```

- `key`: your own unique slug, `<country>-<name>`, lower case.
- `asset_type`: one of `back_to_back_station`, `variable_frequency_transformer`,
  `hvdc_link`, `hvdc_converter_station`.
- An HVDC link is one record of type `hvdc_link` (no location, its
  length, DC voltage, rating, status) plus one `hvdc_converter_station`
  record per terminal with `"parent": "<link key>"` and its location.
  A back-to-back station has no parent.
- `parameter` (unit): `rated_power` (MW), `dc_voltage` (kV), `ac_voltage`
  (kV, qualifier `side`), `frequency` (Hz, qualifier `side`), `technology`
  (text: LCC, VSC, VFT), `poles` (text: monopole, bipole), `topology`
  (text: point_to_point, back_to_back, multi_terminal), `length` (km,
  qualifier `kind`: overhead, submarine_cable, underground_cable, total; see
  below), `status` (text:
  in_service, decommissioned, under_construction, planned; its date in
  `valid_from`), `commissioned`
  (date, qualifier `stage` when there are several), `operator` (text),
  `manufacturer` (text).
- `qualifier` keys: `side` (`a`, `b`, and name the grid in a `side_name`
  key, for example `{"side": "a", "side_name": "TEPCO 50 Hz"}`), `stage`,
  `pole`, `direction`, `kind`.
- `kind` of source: `operator`, `regulator`, `government`, `manufacturer`,
  `paper`, `other`.
- `length` of a link, one value per `kind` and source: `overhead` (DC
  overhead line), `submarine_cable` (DC cable in the sea, a lake or a strait),
  `underground_cable` (DC cable on land, buried, in ducts or in a tunnel) and
  `total` (the whole route, only when the source states it). These are the
  three line types that cost data tell apart (PyPSA technology-data: HVDC
  overhead, HVDC submarine, HVDC underground). Give km of route, not km of
  conductor: two cables along one 400 km route are 400 km. When the source
  gives a kind in sections (per country, sea part and landfall part), record
  their sum. AC cables between a converter and its grid are not part of the
  link. A cable length that the source does not place in the sea or on land
  is not recorded.
  The first extraction (2026-12) used one kind `cable` for both cable kinds;
  check 3 (`scripts/infrastructure_db/README.md`) gives those facts their kind.
- `poles` and `topology` answer two questions that sources often answer at
  once ("Bipole – Multi-terminal"): how many poles the link has, and how its
  stations are arranged. Record each the source states; a link without a
  `topology` fact is not taken as point to point. The first extraction had
  one `configuration` parameter for both; `compare.py` ships each of its
  values as the parameter its term belongs to.
- `ac_voltage` is the voltage of the AC grid where the converter connects:
  the substation or line it feeds, as a network model attaches the link to
  a bus. `frequency` is that of the synchronous grid on that side. A source
  that states them for that grid or substation is enough.
- A value stated for a whole is the asset's only when it must hold for it:
  the DC side of a station for its point-to-point link, the poles of a
  station for its link, one value given for each member of a group. A
  status, length or rating of a project, a wind farm, a section or a group
  total is not; `compare.py` lists those its reviewer found.
- `status` holds on the date of its source, in `valid_from` (the source's
  publication date when the source gives no other). `under_construction`
  only when the source says that works on site have begun (site
  preparation, foundations, cable laying, installation). Before that the
  asset is `planned`: announced, in permitting, approved, or with its
  contracts awarded or a framework agreement signed. This is the line Global
  Energy Monitor (pre-construction against construction) and the ENTSO-E
  TYNDP draw. An asset's current status is the one of its latest source.
  The first extraction counted contract awards as under construction;
  `compare.py` applies this rule to them.

At the end of the file add one line `{"unsourced": [...]}` listing the assets
or values you found only on secondary sources, each as
`{"name": …, "parameter": …, "value": …, "where": "<url>"}`, and one line
`{"notes": "…"}` with anything a reviewer should know (doubtful values,
conflicting sources, assets you could not finish).

Your final message: how many assets and facts you wrote, how many have a
location with an OSM id, and the main gaps.
