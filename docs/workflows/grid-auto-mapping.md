# Grid Builder

Automated power grid construction from open geospatial databases. Access via **Workflows > Grid Builder...**.

The Grid Builder creates a power system network (buses, generators, batteries, transmission lines, transformers, converters and, optionally, fuel infrastructure) from publicly available geographic databases. Starting from a study area drawn on the map, taken from an imported GeoAsset or given as a country, it fetches real-world infrastructure, normalizes it into a common intermediate format, removes cross-source duplicates, places nodes, and builds the network from the real substation and line topology. A final step forecasts hourly demand per node and splits it among the buses.

The wizard has three steps:

1. **Region & Fetch**: define the study area, select data sources and filters, and download infrastructure data.
2. **Build & Connect**: choose the target system, create nodes (spatial clustering or manual), and build and simplify the network.
3. **Demand**: forecast hourly demand per node and distribute it among each node's buses.

The build always imports the real topology ("faithful import"). It does not fabricate connectivity: there is no automatic bridging of isolated components, no node star-coupling and no generator step-up chains, so island subsystems are kept as islands.

The same steps run without the Studio as the `esfex grid` commands and the `esfex.api.grid` functions; the spatial computations live in the `esfex.visualization.workflows.grid_mapping_fetchers`, `grid_mapping_clustering`, `grid_mapping_builder` and `grid_demand` modules. See [Scripting](#scripting).


---


### Step 1: Region & Fetch

Define the study area, configure the data sources and filters, then click **Fetch Data**.

**Region:**

The study area is set with the shared domain selector (see [Study area selector](index.md#study-area-selector)): **Draw domain** (click vertices on the map and close the polygon), **Use imported area as domain** > **Apply as domain** with an imported GeoAsset, or **Country, with its waters** > **Apply** with a country searched by name or three-letter code. Multi-ring domains (for example an archipelago) are kept. The status line shows the vertex count and an approximate area computed from the polygon's bounding box (see [GM-4](#gm-4-bounding-box-area)).

The fetchers query by bounding box. After download, a point-in-polygon test (ray casting) clips the results to the actual domain: point features must lie inside a ring. A power line is kept when both of its ends lie in the domain, widened by 0.02° (about 2 km) so that a line ending at the shore is inside; this is the rule of PyPSA-Earth. The line is kept whole or left out, whatever its course in between: a sea or bay crossing between two points of the domain is kept (the cables between two islands of an archipelago, a line across a bay), and a line that leaves the domain is left out with its far end. A drawn or imported polygon has no sea area of its own: a plant or substation outside it, or a line that ends at sea more than 2 km from it, is left out. Draw the domain around them to keep them, or choose the country.

A country chosen in the list, or given by its code (`--country`, `region_from_country`), is fetched with its waters, as in PyPSA-Eur and PyPSA-Earth. Its outline is Natural Earth's 1:10m one, which leaves many plants on reclaimed land or on the shore in the water (62 GW of South Korea's). A point at sea belongs to the country of the nearest land, up to 200 nautical miles, the reach of an exclusive economic zone; one on the land of another country does not. The same holds for the two ends of a line, so a port, a coastal station, an offshore wind farm and its cable are kept. WRI and GEM give their plants over all of the waters, a Geofabrik extract as far as the extract goes, and Overpass up to 12 nautical miles (0.2°) from the outline. The region that `esfex grid fetch --country` keeps in the project is the outline, as a GeoAsset; applying it as the domain chooses the country again, waters included, unless its outline has been changed. A polygon drawn after choosing a country replaces it and is exact.

**Data sources:**

All three sources are enabled by default. The network itself is built from OSM: its substations and the lines whose voltage it states. WRI and GEM add plants.

| Source | Default | Description |
|--------|---------|-------------|
| **OpenStreetMap** | Enabled | Crowd-sourced geographic data. Provides substations, generators, transmission lines, transformers, AC/DC converters, energy storage, fuel entry points and fuel storage. The authoritative source for network topology. Fetched from the Overpass API or from a local Geofabrik extract (see [Country-scale OSM (Geofabrik)](#country-scale-osm-geofabrik)). |
| **WRI Global Power Plant Database** | Enabled | World Resources Institute database (~30,000 plants worldwide) with capacity and fuel type. |
| **GEM Global Power Plants (2025)** | Enabled | Global Energy Monitor database (February 2025 update): capacity, fuel, commissioning year, owner and technology sub-type. Only units with status "operating" (or a blank status) are kept. The workbook is downloaded once and its sheet kept as a CSV under the ESFEX data directory (`data/gem`), reused for 30 days. |

**Filters:**

| Parameter | Range | Default | Description |
|-----------|-------|---------|-------------|
| Min voltage | 10 -- 750 kV, in steps of 0.1 kV | 30 kV | The voltage floor of the network. It differs between systems: a level that is distribution in one is the grid of another (Puerto Rico's 38 kV, Japan's 33 kV), so the default is low, and the fetch summary lists what the floor leaves out per level (lines, their length and substations), pointing out a level that weighs at least a tenth of those kept. A substation counts at its primary (highest) voltage: a 110/13.8 kV substation is kept at 110 kV, and its 13.8 kV side is not modelled. Substations and lines with a known voltage below this value are excluded at fetch time, as are pole-mounted substations (`substation=minor_distribution`) without a voltage when the floor is above 60 kV. A `substation=distribution` without a voltage is kept: the tag is no voltage (Jamaica's JPS tags its 69 and 138 kV substations so), and the build gives it the voltage of its lines. A substation the data gives no line at all joins the nearest substation with lines within 5 km, and the build report names it (*Substations with no line in the data ..., joined*); one with none in reach is dropped and named too. A correction that adds its lines keeps it apart. After the build, buses that ended up below the floor are collapsed into the nearest bus at or above it (see [Build pipeline](#build-pipeline)). The 66 kV default keeps the sub-transmission layer that holds regional grids together; a higher floor can split a regional grid into disconnected islands. |
| Min gen capacity | 0 -- 10,000 MW | 0.3 MW per kV of Min voltage (9 MW at 30 kV) | Generator capacity floor. The default follows Min voltage (0.3 MW/kV, rounded) until you edit the value by hand, which pins it. When the value is above 0, the build drops every generator below it, **including generators with unknown capacity** (0 MW in the source). Set it to 0 to include every generator. |

**Element types to import:**

| Element Type | Default | OSM Tags |
|--------------|---------|----------|
| Substations / Buses | Enabled | `power=substation` |
| Generators | Enabled | `power=generator`, `power=plant` |
| Transmission Lines | Enabled | `power=line`, `power=cable`. A line or cable tagged `frequency=0` (or `line=dc`) is direct current. |
| Transformers | Enabled | `power=transformer` |
| Energy Storage | Enabled | `power=storage` |
| AC/DC Converters | Enabled | `power=converter` |
| Fuel Entry Points | Disabled | `industrial=refinery`, `industrial=fuel_depot`, `man_made=oil_terminal`, fuel-cargo ports |
| Fuel Storage | Disabled | `man_made=storage_tank` (fuel content), `industrial=tank_farm` |

**Bus creation strategy:**

| Strategy | Description |
|----------|-------------|
| **One bus per voltage level** (recommended, default) | Multi-voltage substations produce one bus per voltage level, connected by auto-created transformers. |
| **One bus per substation** | Each substation becomes a single bus at its highest voltage. |

**Fetching:**

Click **Fetch Data** to start one download thread per enabled source. Each source shows its own progress bar and status message. A failed source is reported in the error log but does not block the others. After completion the button changes to **Re-fetch Data**.

When all sources finish, a background worker:

1. **Clips to the domain** (the APIs return the larger bounding box).
2. **Removes cross-source duplicates** (see [Deduplication Algorithm](#deduplication-algorithm)).
3. **Summarizes** the feature counts by type.

There is no manual review table: the fetched features go straight to Step 2.

**Tips:**

- Keep OSM and GEM enabled. OSM provides the network topology (substations, lines); GEM adds capacities and plants missing from OSM.
- Enable fuel entry and fuel storage only if you plan to model fuel supply chains. The OSM fetch then also downloads major roads near the fuel features.
- For large domains, install `osmium` so the OSM data comes from a local Geofabrik extract instead of the rate-limited Overpass API.


#### Country-scale OSM (Geofabrik)

The OSM backend is chosen automatically:

- **Geofabrik**: used when the domain spans 2 degrees or more (latitude or longitude) and is a polygon. The smallest Geofabrik regional `.osm.pbf` extract covering the domain is downloaded once, cached under the ESFEX data directory (`data/geofabrik`), and filtered locally by tag with `pyosmium` (South Korea, 295 MB: 12 s, or 40 s with fuel infrastructure and roads; Japan, 2.6 GB: 104 s and 2.6 GB of memory). A cached extract younger than 30 days is reused. The extracted elements go through the same conversion and filters as the Overpass path, so the resulting features are the same.
- **Overpass API**: used for smaller domains.

Set the environment variable `ESFEX_OSM_BACKEND` to `geofabrik`, `overpass` or `auto` (default) to override the choice. The Geofabrik backend needs the `osmium` Python package (`pip install osmium`); if it is not importable, the fetch falls back to Overpass and logs a warning.


### Step 2: Build & Connect

Choose the target system, create nodes, and build the network. The build runs on a background thread; while it runs, the **Build Network** button becomes **Cancel**. A cancelled build keeps the partial network.

**Target system:**

Select an existing system from the dropdown, or click **New System...** to create one. The wizard switches the editor to the selected system before building. Building again after going back restores the system to its state before the first build, so elements are not duplicated.

**Node placement:**

With **Automatically create nodes from spatial clustering** checked (default), node locations come from K-means clustering of the fetched features. The Grid Builder replaces any existing nodes of the target system (for example the default "Node 0").

| Setting | Range | Default | Description |
|---------|-------|---------|-------------|
| Minimum nodes | 1 -- 5000 | 2 | Lower bound on the number of nodes |
| Maximum nodes | 1 -- 5000 | 20 | Upper bound on the number of nodes (also capped by the number of features) |

**Clustering criteria (select one or more):**

When several criteria are checked, each runs independently and the candidate positions are merged by a consensus K-means pass (pool all candidate centroids, re-cluster to the mean of the individual k values).

| Criterion | Method | Description |
|-----------|--------|-------------|
| **Infrastructure Density** | K-means on infrastructure positions | Clusters the positions of substations, generators, batteries, transformers, converters and fuel entries. Places nodes where physical infrastructure is concentrated. Default criterion. |
| **Demand Proxy (Building Footprints)** | Fetch + cluster building centroids | Downloads building footprints from Overture Maps, Microsoft ML Buildings or Google Open Buildings (tried in that order). Clusters by building density to approximate demand hotspots. Requires an additional download. Falls back to Infrastructure Density if building data is unavailable. |
| **Regional Balance (Uniform Coverage)** | Grid-seeded K-means | Seeds the initial centroids on a regular grid over the study area, then runs K-means. Gives even geographic coverage regardless of infrastructure density. |

The number of clusters is chosen with the elbow method (see [GM-3](#gm-3-elbow-method-knee-detection)). Clustering works on coordinates projected to approximate kilometers (see [GM-5](#gm-5-utm-approximation-for-metric-distances)).

**Node naming:** clustered nodes are named after the place they fall in:

1. Nominatim (OpenStreetMap) reverse geocoding, at about one request per 1.1 s and stopping after 80 calls or 30 s.
2. For the remaining nodes, an offline point-in-polygon lookup in the Natural Earth admin-1 boundaries (state, province, prefecture). They are not shipped with ESFEX nor downloaded on demand: put the 1:10m *Admin 1 – States, Provinces* shapefile from [naturalearthdata.com](https://www.naturalearthdata.com/downloads/10m-cultural-vectors/) at `$ESFEX_DATA_ROOT/data/gridded/shapefiles/ne_10m_admin_1/ne_10m_admin_1_states_provinces.shp` (with its `.shx`, `.dbf` and `.prj`; `ESFEX_DATA_ROOT` defaults to `~/.esfex/data`). Without it this step is skipped, and ESFEX logs a warning once with that path.
3. Otherwise "Node i".

Repeated names get a numeric suffix ("Springfield", "Springfield 2").

**Manual nodes:**

With auto-creation unchecked, a node editor appears: a table (Name, Lat, Lng) with **Add node** (click the map to place it), **Add row** (type its coordinates) and **Delete selected**. Each node's Voronoi territory, clipped to the domain, is drawn live on the map. Buses are assigned to the nearest node centroid, so the territories show where elements will land. At least one node must exist before building.

**Build options:**

| Setting | Range | Default | Description |
|---------|-------|---------|-------------|
| Generate availability profiles | on/off | on | After the build, write one availability CSV per generator (see [Availability profiles](#availability-profiles)). |
| Station merge radius | 0.05 -- 5 km | 1.0 km | Buses of the same voltage within this radius are treated as one physical station and merged. This is what connects line endpoints to their substation. It is a "same station" tolerance, not a reach distance: lines are never snapped to a distant bus. Increase it if large substations split into separate components; decrease it if two distinct stations merge. |
| Simplification level | 0 -- 2 | 0 | Simplification applied after the build, before the network is drawn (see below). |
| Drop isolated < N bus(es) | 1 -- 50 | 2 | Connected components with fewer buses than N are removed. The largest component is always kept. Set to 1 to keep everything. |

**Simplification levels:**

| Level | Effect |
|-------|--------|
| 0 -- Cleanup only | Repairs broken references and self-loops, removes orphaned fuel infrastructure and buses with nothing attached. |
| 1 -- Aggregate equipment & parallel lines | Level 0, plus merging of parallel lines and aggregation of equivalent generators and batteries in place. |
| 2 -- Equivalent network (one bus per node and voltage level) | Level 1, plus an equivalent-network reduction (PyPSA-style): each node becomes one bus per voltage level that carries lines, with the generation and demand of that level, and the buses are joined by one equivalent branch per connected pair (see [Equivalent branches](#equivalent-branches) below). A node containing a frequency converter keeps one set of levels per side of the converter, and a node whose buses run at two frequencies keeps one set per frequency: a single bus joined the 50 Hz and 60 Hz networks (east and west Honshu through 18 equivalent lines). The buses of one frequency are one set even when their lines meet only in other nodes. A DC bus stays a bus of its own, joined to the AC side by its converter, and a chain of DC lines becomes one DC line between its end points (see [Direct current](#direct-current-at-level-2) below). |

<a id="voltage-levels"></a>**Voltage levels at level 2.** A node keeps the voltage levels its lines run at: the voltages of lines whose two buses are at that voltage. A line between buses of two voltages (a bus whose tag disagrees with its only line, a generator terminal wired to its bus by a line) does not make a level, and its bus joins the level it is wired to. Its transformers between two levels stay transformers: those of the same pair of levels are combined in parallel (MVA summed, X and R as for the lines below), from the higher to the lower voltage, and named after the transformer when there is one. A bus at a level without lines (a generator terminal, a bus without a voltage) joins the nearest kept level through its transformers and lines, so a generator behind a 13.8/110 kV step-up transformer lands on the 110 kV bus. A level the data does not connect to the node's main levels, inside the node or through other nodes (OSM often lacks the transformer), joins the main level of the nearest voltage. The main levels are those on the largest connected network; earlier, the highest level anchored the node, so a stray 500 kV fragment of a few buses absorbed a node's whole 275–77 kV network. <a id="levels-joined-elsewhere"></a>Two levels of a node that the data joins only through other nodes take a transformer inside the node, from the next level above: the reduction stands for a node by one place, as PyPSA's clustering does, where a node is one bus at one voltage. Without it the demand of the lower level depended on the lines of other nodes, with power to spare at the node's own higher level. Its rating is the one PyPSA-Eur gives the transformers of a station, the larger of the summed line capacities of its two buses, so it does not limit what the lines bring. Two AC networks that meet in a node (two frequencies, the two sides of a converter or of a DC link) take none. The build report names each with its voltages, its rating and the distance between the two levels in the data: a long one means that the node covers several substations, so check there that the two levels do meet in the real grid, and delete the transformer if they do not. The highest level keeps the node's name and the others add their voltage (`Node A (110 kV)`). Two AC networks that a DC link joins keep apart inside a node, one set of levels each: where the two shores of a strait fall in the same node, their buses are not merged and the DC link keeps its two ends. A loose fragment, which no DC link joins to the rest, is merged as before. A node's demand is shared between its levels as its buses carried it. All the buses of a node are placed at the position of its highest level, so the single-line diagram draws the node as one substation with its transformers inside; the equivalent branches keep the length between the buses they stand for. Earlier versions collapsed each node to one bus and dropped its transformers, so 220 and 110 kV lines met on the same bus.

<a id="direct-current-at-level-2"></a>**Direct current at level 2.** A DC bus is never merged with the AC buses of its node and takes no transformer, no demand and no unit. A DC bus without a converter that exactly two DC lines meet at is folded into the line that passes it, so each chain of DC lines becomes one DC line between its end points, as PyPSA's `simplify_links` folds a multi-node link into one link between its end points. That line carries the smallest capacity and circuit count of its parts, their summed length, R, X and B, and keeps the folded points as waypoints on the map. Parallel DC lines between the same two DC buses are combined first, as AC lines are. In the dispatch the two converters and the DC line between them act as one controllable link: its flow is bounded by the ratings and is not set by the angles of the AC network.

**Merged units.** Every merge of generators or batteries (these levels, the equipment and small-generator merges of the Validate dialog's reduction levels) combines their parameters the same way. Rated power, energy capacity, charge/discharge limits and the start-up cost ($ per start) add up. Values per MW of rating or as a fraction of it (`min_power`, ramps, inertia H, efficiencies, costs in $/MWh, $/MW·yr and $/MW, degradation, min up/down times, governor constants, risk derating) are averaged with rated power as the weight, battery efficiencies and initial SOC with energy capacity. A ramp of 0 (no limit) counts as a full rating per hour, so the merged ramp is 0 only if no unit was limited; the droop is the parallel equivalent ΣP / Σ(P/R). The lifetime is the shortest, the age the oldest and the battery depth of discharge the smallest. Studio versions up to 0.3.0 summed `min_power`, ramps, inertia and decommissioning cost, so four units at `min_power` 0.4 became 1.6.

**Lines without an impedance.** Parallel, series and equivalent-branch combinations give a line with no reactance (a bridge line, a line added by hand) the R, X and B of its length and voltage, as the builder derives the others: the standard line type of its voltage (or its own `reactance_per_km`), on the system base `ac_power_flow.base_mva`, divided over its circuits. The length is its `length_km`, else the distance from its end buses through its waypoints; the voltage is its own, else the higher of its end buses. In an equivalent branch, a line with neither a length nor end-bus coordinates spans the distance between the two node buses. A line with a reactance but no resistance gets the R/X of the standard line type of its voltage (0.2 at 110 kV, 0.15 at 220 kV). Earlier versions left such lines out of the combination, and gave a node pair where no line had a reactance 0.01 p.u. whatever its length.

<a id="equivalent-branches"></a>**Equivalent branches.** Level 2 joins two reduced buses by one branch standing for every line between them, and every transformer between two buses of the same level, in parallel, all with the same set of branches:

| Value | Rule |
|-------|------|
| Capacity | Sum of the lines' ratings and the transformers' MVA. |
| X | \(1/x_{eq} = \sum 1/x_i\), with each line's values at the length it stands for ([below](#length-of-a-reduced-line)). |
| R | \(r_{eq} = x_{eq}^2 \sum r_i / x_i^2\): the DC flow splits as \(f_i = f\,x_{eq}/x_i\), so the branch loses what its lines lose, \(\sum r_i f_i^2\). It equals \(1/r_{eq} = \sum 1/r_i\) only when every line has the same R/X. A transformer's R is its `losses_fraction` × impedance, as the model derives it. |
| B | Sum. |
| Voltage | The highest voltage of its lines (the reduced buses' voltage for a transformer-only branch). |
| Circuits | Sum of its lines' circuits. |
| Length | Distance between the two reduced buses (map and costs per km). |

<a id="length-of-a-reduced-line"></a>**A line stands for the distance between its two reduced buses.** A reduced bus is at the mean position of the buses it stands for, and a line between two nodes now ends at two of them. Before the lines of a pair are combined, the R, X and B of each line are multiplied by the distance between the two reduced buses over the line's own length, as PyPSA's clustering does (`pypsa.clustering.spatial.aggregatelines`, with its `line_length_factor` of 1). Earlier versions kept each line's own values, so the part of its route that a line ran inside its nodes was lost: a 22 km cable that crossed between two nodes as a piece of 2.5 km gave their equivalent line, 21 km long, the reactance of 2.5 km. A line longer than the distance is shortened by the same rule. A line without a length (no `length_km` and no coordinates at its end buses), a transformer, a DC line and a line between two levels of one node keep their values.

The reduction keeps the summed capacity of the lines between two reduced buses. It does not reproduce the flows of the unreduced network: the buses of a node at one level become one bus whether or not lines inside the node join them. Where the flows inside a node matter, use level 1.

Each line's p.u. values are on its own voltage base, as the model reads them, so lines of different voltages combine directly. Parallel lines between the same two buses (level 1) use the same X and R rules. In earlier versions the R of an equivalent branch was \(1/\sum 1/r_i\) over the lines that had a resistance (one lossy line beside lossless ones set the branch R), transformers had R = 0, a line with neither a length nor coordinates added its capacity but no admittance, and the branch was labelled with the higher node-bus voltage and one circuit (two 220 kV circuits and a 110 kV one, 1543 MW, read as a single circuit).

Levels 3 and 4 of earlier versions ran the same reduction as level 2 and are no longer offered; `apply_simplification_level` still accepts them as level 2. The selective L1–L4 suggestions of the Validate dialog's **Network reduction (levels)** check are a different tool (radial, series, voltage and node collapse suggestions you apply one by one).

#### Build pipeline

`build_grid_from_features` creates the elements in this order:

| Phase | Input | Result |
|-------|-------|--------|
| 0. Voltage tags | `substation`, `transformer`, `line` | Station voltages are checked against the lines (see [Voltages](#voltages)). |
| 1. Substations | `substation` | Buses (one per voltage level or per substation, depending on the strategy). In per-voltage mode, transformers between the levels. A substation shares an existing bus of its voltage only within the station merge radius: two substations farther apart keep a bus each. |
| 1.5. Fuels & technologies | Generator fuels | `GuiFuel` and `GuiTechnology` objects (see [Fuel & Technology Mapping](#fuel-technology-mapping)). |
| 2. Generators | `generator` | Generators with mapped fuel, technology, capacity and initial age (from the commissioning year). Generators below Min gen capacity are dropped first. |
| 3. Batteries | `battery` | Batteries with power rating and energy capacity (explicit, or a 4-hour default duration). |
| 4. Lines | `line` | An OSM way tagged with several voltages becomes one line per voltage (see [Line Capacity Estimation](#line-capacity-estimation)). Lines without a stated voltage are left out and counted in the report (see [Voltages](#voltages)). OSM segments are merged into contiguous lines where exactly two of the same voltage and number of circuits meet, and split where a substation sits on them. Endpoints share a bus only when they coincide (0.05 km). Capacity from tags or the standard-line-type estimate (see [Line Capacity Estimation](#line-capacity-estimation)). Self-loops are skipped. |
| 5. Transformers | `transformer` | Transformers with HV and LV buses. A side with no voltage tag snaps to the nearest bus of any voltage; when that is the other side's bus, the transformer is skipped (the station's levels are tied by its auto-transformer instead). |
| 6. Converters | `converter` | A converter is placed with the DC line that ends at its station (see Direct current below): the `power=converter` feature gives it its name and its `rating`. A converter feature no DC line reaches, a back-to-back station for instance, has no DC side in the data: it is left out and named in the build report. The back-to-back stations come from ESFEX's infrastructure database (Back-to-back stations, below). |
| 7. Fuel entries | `fuel_entry` | Fuel entry points with mapped fuel type. |
| 8. Fuel storage | `fuel_storage` | Fuel storage facilities with mapped fuel type. |
| 8.4. Voltage propagation | Buses with no voltage tag | An untagged bus takes the voltage of the lines on it. A bus no line reaches gets medium voltage (see [Voltages](#voltages)). Transformer and converter voltages follow their buses. |
| 8.5. Voltage floor | Buses below Min voltage | Generators and batteries on sub-floor buses move to the nearest bus at or above the floor; the sub-floor buses and their lines and transformers are removed. Buses not connected to any tagged voltage (an island's grid, a loose plant) are kept. |
| 9. Fuel consistency | All generators | Every generator fuel exists in the catalog and is supplied. |
| Station clustering | All buses | Same-voltage buses within the station merge radius are merged; internal self-loops are dropped. Two buses the data gives different frequencies never merge (the two sides of a frequency converter station); a bus whose frequency is unknown joins its nearest station. A substation that no line reaches then joins the nearest substation with lines within 5 km (of its voltage, or of any when it has no voltage tag), with its generators, and the build report names it with the distance; without one in reach it stays and is dropped with the isolated components. A line-end bus left with nothing on it (a span mapped inside the station, whose two ends merged) is removed, so it gets no transformer and no demand. |
| Direct current | DC lines and cables | A DC line ends on DC buses, apart from the AC buses of the same station: no AC line, substation, transformer, plant or demand uses them. Each end of a DC link (a DC bus that DC lines reach from one side only) takes a converter to the AC bus of the closest voltage within the station merge radius, the nearest on a tie, as PyPSA-Earth joins the DC and the AC bus of a station. Where the AC buses of the station state two frequencies, a link whose other end runs at one of them takes the bus of the other: the Hida–Shinano link comes from the 60 Hz side to the 50 Hz grid at Shin-Shinano, and Itaipu's 50 Hz generation leaves Foz do Iguaçu for the 60 Hz grid at Ibiúna. A DC bus two lines meet at, a cable landing for instance, takes none, whatever substation lies beside it. The converter is rated as the DC lines it serves, so the link is limited by its lines, unless a `power=converter` feature of the station states a `rating`. The lines of a link in the bundled infrastructure database carry its [rated power](#registered-hvdc-links). This runs before the substations without lines are joined, so the converter follows the AC bus of its station to where the lines arrive. The build report names each converter placed, and each end with no AC bus in its station, which stays unconnected. |
| Co-located voltage levels | Buses of different voltage at one station | A transformer is inserted between adjacent voltage levels of one node whose buses lie within 300 m of each other (one substation), or belong to one substation of the data, or lie within the station merge radius when the network does not connect the two levels any other way. A bus belongs to its nearest substation within the station merge radius, up to the highest voltage of its tag: the lower-voltage lines of a large yard end up to 1 km from its centre, and OSM often gives only the higher level (Korean 345 kV stations with their 154 kV lines). Converter, switching and traction stations (`substation` tag) tie no levels this way. Two substations of different voltage farther apart than 300 m whose levels meet elsewhere get none: a transformer there would open a path the real grid lacks (the 230 kV Quisqueya yard and a 138 kV substation 620 m apart at San Pedro de Macorís). |
| Generation islands | Plants no line reaches | A plant whose connection line is not in the data sits on a bus of its own, or on a substation without lines, in a component with no line. Its units move to the nearest bus of a component with lines, at any distance (no line is added), and the build report names each with its MW and the distance. PyPSA-Eur and PyPSA-Earth give a plant to the nearest bus of the network in the same way. An island with lines of its own is not touched here; the isolated-component cleanup decides on it. |
| Frequency consistency | All buses | The frequency the data states is kept: an element's `frequency` tag gives it (`50;60` on a station gives it buses at both), and an element without one has none. Stated frequencies are part of a bus's identity, like direct current: two of them never share a bus, in the snapping of line ends, the station clustering, the splitting of lines at substations, the joining of substations without lines and the transformers between voltage levels. A bus without a stated frequency takes that of the nearest bus, in lines and transformers, that has one. An AC area where the data states none takes the frequency of the 50/60 Hz map at most of its buses (coarse outlines of the 60 Hz countries, which follow the borders with their 50 Hz neighbours, e.g. Brazil/Peru 60 Hz but Bolivia, Paraguay, Argentina, Uruguay and Chile 50 Hz, Saudi Arabia 60 Hz but the other Gulf states 50 Hz, Jamaica and most of the Lesser Antilles 50 Hz, Japan split at the Fossa Magna), and the build report gives their count. A line or transformer joining buses of two stated frequencies (a wrong tag, or a converter the data lacks) is kept as the data gives it and named in the build report; earlier versions set each AC area to its majority frequency, which turned Japan's west to 50 Hz over 1,914 buses tagged 60 Hz. Stations that state two frequencies are named too. Equipment and lines take the frequency of their bus. On save, the system's `frequency_nominal` becomes the frequency its AC buses run at (see [Frequency Stability](../formulation/frequency-stability.md)). |
| Back-to-back stations | Stations of the infrastructure database | A back-to-back station has no DC line in the data, so it gets no converter with the DC links; PyPSA-Eur and PyPSA-Earth build none either. The stations in service of ESFEX's [infrastructure database](../reference/data-sources.md#infrastructure-database-srcesfexassetsinfrastructure) that lie at buses of the network (within the station merge radius) are read once every bus has its frequency. A station that joins two frequencies, and whose sources agree on one rated power, takes a frequency converter of that power between its two sides. On each side that is the AC bus of the side's frequency whose voltage is closest to the one the database states for the side (the nearest on a tie, or when it states none), among the buses within the station merge radius or, when the station has none of that frequency, within 5 km. Only a bus with a line, a transformer or a unit on it counts: Sakuma's own 60 Hz bus has none, its 60 Hz lines ending at a switching station 1.1 km from it. A build of Japan gets Shin-Shinano (600 MW), Sakuma (300 MW) and Higashi-Shimizu (300 MW). A station is not placed when its two sides are of one frequency, when its sources state more than one rating, or when no bus of one of its frequencies is in reach: the build report names it with its ratings, the frequencies of its sides and the AC buses at it, to be added by hand between the buses of its two sides. Of a station between two networks of one frequency the data do not say which lines and transformers belong to each side (at Châteauguay, Canada, the line to New York is drawn into the 735 kV yard of Québec's network). Stations planned, under construction or decommissioned, and those without coordinates, are left out. |

#### Voltages

The builder takes voltages from the data and never fills a gap with a fixed number. The `voltage` tag is read as mappers write it: a list separated by `;`, `,` or `/`, in volts or with a unit (`110 kV`, `13,8 kV`, `220/110 kV`, where the unit applies to the whole list), with a circuit prefix (`2x220000`) or repeated levels, as the OSM cleaning of PyPSA-Eur and PyPSA-Earth also accepts. Earlier versions read only plain numbers, so `110 kV` counted as untagged. Words such as `medium` or `high` stay unknown (PyPSA turns them into fixed numbers); the rules below resolve them. A substation, transformer or converter without a `voltage` tag enters the build with an unknown voltage (earlier versions read 220 kV off `substation=transmission`, 110 kV off `sub_transmission` and 33 kV off `distribution`, and gave an untagged transformer secondary 110 kV and an untagged converter 220 kV, the same numbers in every country). Unknown voltages are then resolved in this order:

1. **From the lines.** Every line of the network states its voltage; a line without one is not built (rule 3). A bus takes the voltage of the lines on it (phase 8.4). A line end snaps to a bus of its own voltage or to an untagged one, so an untagged bus can collect lines of several voltages: an untagged substation with its 220 and 110 kV lines. The bus takes the highest voltage, and each other voltage of its lines gets a bus of its own at the same place, in the same node, with those lines moved onto it; the co-located voltage levels step then joins them with the substation's transformer. The build report lists these buses. Earlier versions left the other lines on the higher-voltage bus, joining two voltages with no transformer (Boca de Jaruco, Cuba).
2. **Medium voltage.** A bus no line reaches gets the standard medium-voltage level (10 to 60 kV) that the fetched data tags most often, or, when it tags none, the standard default of its frequency: 33 kV at 50 Hz (IEC practice), 34.5 kV at 60 Hz (ANSI practice). Where a bus's whole component (over transformers and converters) knows no voltage, the voltage floor keeps it: an island has no HV grid to fold into. Earlier versions set these buses to 220 kV, so Isla de la Juventud, a 34.5 kV system, became a 220 kV one.
3. **Lines without a stated voltage.** The network is built from the lines whose voltage the data gives. An OSM way without a `voltage` tag has no level to be built at, and is left out, as PyPSA-Eur and PyPSA-Earth leave it; the build report gives their count and length. Earlier versions inferred a voltage for these lines, and added to them the routes GridFinder predicts from night lights, a dataset whose authors state that it "does not attempt to replicate actual network configurations" as power-flow modelling needs; GridFinder is no longer a source. At the level of the substation at their end these lines doubled the transmission grid: on the Greater Antilles, where GridFinder lines were 95 % of the lines without a voltage, the transmission levels came out at about twice their published length (circuit-km, Cuba 110 kV: 10,323 against 4,560 published and 4,400 tagged in OSM). At medium voltage they formed a mesh in parallel with the transmission grid (Cuba: 9,950 circuit-km at 33 kV, Dominican Republic 4,740 at 34.5 kV), whose short ties between nodes saturated in the dispatch. An island whose lines carry no voltage tag in OSM (Isla de la Juventud) keeps its substations and plants and has no lines.

Before any bus is created, station tags that the lines contradict are corrected, at high voltage (60 kV and above) only:

- **Line consensus.** A substation or transformer tagged with one level, whose own lines (at least two, each end counted for the nearest station within the station merge radius) all carry another single level and none carries its own, takes the lines' level.
- **Level no line carries.** Grid voltages follow standards: the builder keeps the nominal system voltages of IEC 60038 and ANSI C84.1, plus national levels such as Japan's 77/154/187 kV (`esfex.visualization.workflows.voltage_standards`). A standard level can still be wrong for a country (138 kV is used in Jamaica and the Dominican Republic but not in Cuba's 220/110 kV grid), so a level no line in the data carries is resolved in this order:
    1. *Name.* When the station's name states another level, the name wins: "Taguasco 13.8 kV", tagged 138 kV, becomes 13.8 kV.
    2. *Name repeats the tag.* "Ciudad Libertad 138 kV" means a high-voltage level was intended, so step 3 is skipped.
    3. *Misplaced decimal.* When the level divided or multiplied by 10 is a standard voltage the data uses, and the station is tagged `substation=distribution` or `minor_distribution` (or its level is not a standard voltage at all), the decimal is moved.
    4. *Nearest line level.* Otherwise the station takes the nearest level the lines carry, when within 30 %: Ciudad Libertad, San José PCC and La Mambisa (132 kV) become 110 kV.

  Levels the lines carry are never changed.

Medium voltage is left as tagged: generator terminals and distribution levels legitimately have no lines in a transmission fetch.

Every voltage assigned or corrected is listed in the build summary under **Voltage decisions**: corrections station by station with the old and new level and the reason, medium-voltage assignments grouped by node, and inference from tagged lines as a count. `build_grid_from_features` returns the same list as `ParseResult.voltage_decisions` (one dict per decision: `element`, `id`, `name`, `node`, `lat`, `lng`, `kv`, `was`, `rule`, `detail`), with `rule` one of `inferred_from_lines`, `isolated_mv`, `unreached_mv`, `line_consensus`, `name_level`, `decimal_slip` or `off_standard_level`.

The build worker then runs:

1. **Parameter inference** (`infer_electrical_params`): fills missing line and transformer ratings and raises (never lowers) a rating below the worst-case flow across the branch. A raised line is treated as extra parallel circuits of its type (R and X divided, B multiplied by the rating ratio). Its counts and notes appear under *Parameter Inference* in the build result.
2. **Simplification** at the selected level.
3. **Isolated-component cleanup** (`drop_isolated_components`, keeping the largest component). The generators, batteries and electrolyzers of a dropped component move to the nearest bus the network keeps, at any distance, and the build result names each with its MW and the distance. Where the nearest place has several voltage levels (a reduced node), the unit takes the level nearest the voltage of the bus it stood on, the higher on a tie.
4. **Node pruning**: nodes whose only buses were removed in the cleanup, or when their plants moved to the network, are deleted, so every node keeps at least one bus. Nodes that never had a bus are kept.
5. **Dangling-reference sweep** (`drop_dangling_refs`).
6. **Availability profiles**, if enabled.

The result panel shows the build summary, the simplification log, the isolated-component cleanup, and the time spent in each phase.

#### Availability profiles

With **Generate availability profiles** checked, the build writes `<system>_<instance_id>_availability.csv` for each generator into the project's `availability/` folder (the folder the project was loaded from; `./availability/` when the project has no file yet) and assigns it to the generator. The file name carries the system, as the demand files do, so the systems of a project do not replace each other's profiles. Thermal, geothermal and biomass profiles are synthetic. A thermal profile is flat, at the unit's availability outside planned maintenance: its fuel family's mean availability (for example 0.92 for gas with 3 weeks of maintenance a year) divided by the share of the year it is not in maintenance. The maintenance itself is not in the profile. Once the system has its demand, schedule it from the interruptions calendar ([Planned maintenance of thermal units](../user-guide/scheduled-interruptions.md#planned-maintenance-of-thermal-units)). Wind and solar use weather-based capacity factors (Open-Meteo, via `windrex`/`solarex`), which adds time per unique location. One request per ~11 km cell fetches the weather for both; the downloads are paced to Open-Meteo's free-tier limit of calls per minute (one location-year costs about 26 calls) and cached on disk (`~/.cache/esfex/weather/open_meteo`, or the directory in `ESFEX_WEATHER_CACHE`), so a rebuild fetches only the missing locations. When the hourly or daily quota is used up, the downloads stop with a warning in the log; run the build again later to fetch the rest. A wind, solar or hydro generator with no weather data gets no profile; there is no flat fallback. The weather comes in UTC; the profiles are saved on the [model clock](../user-guide/configuration.md#model-clock), which the build sets (when it is still `auto`) to the standard time of the zone holding the most nodes and records in the project's global settings. The demand step then writes demand on the same clock.

Hydro takes the season of its river: the daily discharge of the 0.05° (~5 km) cell the plant is in, in the same weather year (2023), from the GloFAS reanalysis of the Copernicus Emergency Management Service [**[90]**](../reference/bibliography.md#ref90) [**[91]**](../reference/bibliography.md#ref91), served by Open-Meteo's Flood API [**[92]**](../reference/bibliography.md#ref92). The cell is the one nearest to the plant's coordinates, as atlite reads GloFAS [**[93]**](../reference/bibliography.md#ref93). It is not always the cell the model routes the river through: beside a large river it can hold a tributary or only the cell's own runoff. In a humid basin that cell has the river's seasons: against two years of official monthly energy of a fleet of 21 hydro plants, the plant's cell correlated as well as the largest of its eight neighbours (0.80 and 0.81 for the fleet's monthly shape; the curve by latitude of earlier versions gave 0.38). In an arid basin the cell can be dry: a plant whose cell has no flow in the weather year gets no profile and the build report names it, as it names a wind or solar unit without weather data. Open-Meteo bills a year of one cell as about 26 calls, on the same pacing and disk cache as the weather. Each day's flow is held over its 24 hours and the output follows the flow up to rated power. The rated flow is the one that gives the plant an annual capacity factor of 0.45, so the river sets when the plant produces and not how much it produces in the year. Every generator of fuel water takes this profile, whatever its technology. Open-Meteo has discharge from 1997 on: an earlier weather year leaves hydro without a profile.

Without weather data (`esfex grid availability --no-weather`) wind, solar and hydro get their annual capacity factor, flat (0.32, 0.20 and 0.45): no day or season is drawn without data.

**Tips:**

- Start with the default Infrastructure Density criterion. Add Demand Proxy or Regional Balance only if the default placement is unsatisfactory.
- For island systems, set minimum nodes to 1. National models can need hundreds of nodes; raise the maximum accordingly.
- Check the build log. Warnings list features that could not be placed (for example lines with no geometry) and the effect of each pipeline phase.


### Step 3: Demand

Forecast hourly demand for each node and split it among the node's buses. The same panel is available for a single node from the node attributes panel (**Forecast** button). It has four parts:

1. **Demand Forecast**: country (with **Auto-detect**), base year, horizon, ML engine, national demand, GDP scenario (SSP1--SSP5), elasticity and efficiency, then **Forecast**.
2. **Forecast Results**: Node, Peak (MW), Annual (GWh) and Load Factor per node.
3. **Validate against observed demand** (optional): import an observed hourly CSV per node, compare, and optionally apply a month-hour correction.
4. **Bus Distribution**: each node's demand is split among its buses as soon as the forecast finishes (spatial demand, the default; a building-footprint proxy has its own button), then **Apply**, which writes `demand_<system>_<node>.csv` files under the project's `demand/` folder.

See [Demand Forecast & Bus Distribution](demand-distribution.md) for the parameters and methods.


---


## Data Sources


### GridFeature Schema

All fetchers normalize raw source data into a common `GridFeature` dataclass before any processing:

| Field | Type | Description |
|-------|------|-------------|
| `source` | str | Origin database: `"osm"`, `"wri"` or `"gem"` |
| `feature_type` | str | Element category: `"substation"`, `"generator"`, `"line"`, `"transformer"`, `"battery"`, `"converter"`, `"fuel_entry"`, `"fuel_storage"`, `"road"` |
| `name` | str | Feature name from the source database |
| `latitude` | float | WGS-84 latitude (decimal degrees) |
| `longitude` | float | WGS-84 longitude (decimal degrees) |
| `voltage_kv` | float | Primary voltage in kV (0 = unknown) |
| `voltage_kv_secondary` | float | Secondary voltage for multi-voltage substations (0 = single voltage) |
| `capacity_mw` | float | Rated capacity in MW or MVA (0 = unknown) |
| `frequency_hz` | float | Mains frequency in Hz (0 = unknown: the bus takes the frequency of its network, or of its location where the data states none). For OSM features the `frequency` tag decides, so a fetch stored by an earlier version, which carries the location's value, is read correctly |
| `current_type` | str | `"AC"`, `"DC"` or `"AC_DC"` |
| `fuel` | str | Fuel type for generators (e.g., `"Solar"`, `"Natural Gas"`, `"Diesel"`) |
| `gen_type` | str | `"Renewable"`, `"Non-renewable"` or `"Storage"` |
| `energy_mwh` | float | Energy capacity for batteries in MWh (0 = unknown, builder defaults to 4h duration) |
| `line_coords` | list | Line geometry as `[(lat, lng), ...]` waypoints |
| `num_circuits` | int | Number of parallel circuits (lines only, default 1) |
| `operator` | str | Plant owner or grid operator |
| `commissioning_year` | int | Year commissioned (0 = unknown) |
| `technology` | str | Technology sub-type (e.g., `"CCGT"`, `"Onshore"`, `"Offshore"`) |
| `raw_tags` | dict | Raw source tags |
| `osm_id` | str | OpenStreetMap element ID (e.g., `"node/123456"`) |
| `include` | bool | Whether the builder uses the feature (default `True`; the GUI no longer exposes a toggle) |


### Fuel & Technology Mapping

The builder creates a fuel for each distinct generator fuel, and a technology for each (technology, fuel) pair. Fuel names are normalized to canonical keys with an alias table; a generator with no detected fuel goes to `other`.

**Fuel alias table (selected entries):**

| Input variants | Canonical key | Created fuel |
|---------------|---------------|-------------|
| solar, solarpv, pv, photovoltaic, sun | `sun` | Sun |
| wind, eolica, eolico | `wind` | Wind |
| hydro, hydroelectric, hydropower, water | `water` | Water |
| naturalgas, gas, ng, gasnatural | `naturalgas` | Natural Gas |
| diesel, gasoil, dieselengine | `diesel` | Diesel |
| oil, fueloil, hfo, heavyfueloil, residualfueloil, petroleum, crude, bunker, mazut, steamoil | `fuel_oil` | Fuel Oil |
| coal, carbon, petcoke | `coal` | Coal |
| nuclear, uranium | `nuclear` | Nuclear |
| biomass, biomasa | `biomass` | Biomass |
| biogas | `biogas` | Biogas |
| waste, residuos | `waste` | Waste |
| geothermal, geotermica | `geothermal` | Geothermal |
| otec | `otec` | OTEC |
| other, otro, otros | `other` | Other |

An unrecognized fuel keeps its own name and gets the `other` numeric defaults.

**Default fuel parameters:**

| Canonical Key | Unit | Emission Factor (tCO2/unit) | Energy Content (MWh/unit) | Base Price ($/unit) |
|--------------|------|----------------------------|--------------------------|-------------------|
| `naturalgas` | MMBTU | 0.202 | 0.293 | 4.0 |
| `coal` | kTon | 0.341 | 8.14 | 60.0 |
| `diesel` | kTon | 0.267 | 11.63 | 600.0 |
| `fuel_oil` | kTon | 0.279 | 11.30 | 450.0 |
| `nuclear` | kgU | 0.0 | 45,000.0 | 0.006 |
| `biomass` | kTon | 0.0 | 4.5 | 40.0 |
| `biogas` | Nm3 | 0.0 | 0.006 | 0.3 |
| `waste` | kTon | 0.33 | 3.0 | -20.0 |
| `other` | MWh | 0.5 | 1.0 | 50.0 |

Renewable fuels (sun, wind, water, geothermal, otec) have no unit, no emission factor and zero price.

**Technology catalog:**

Each generator is classified into a technology from its canonical fuel, the technology hint of the source (GEM technology column, OSM `generator:method`) and its capacity:

| Technology | Fuel | Efficiency (rated / min) | Lifetime (years) | Assigned when |
|-----------|------|--------------------------|------------------|---------------|
| Solar PV | sun | 1.00 / 1.00 | 25 | always for sun |
| Onshore Wind | wind | 1.00 / 1.00 | 25 | wind, no "offshore" hint |
| Offshore Wind | wind | 1.00 / 1.00 | 27 | hint contains "offshore" |
| Run-of-River Hydro | water | 0.90 / 0.85 | 60 | hint contains "run" or "ror" |
| Reservoir Hydro | water | 0.90 / 0.85 | 60 | other hydro |
| Pumped-Storage Hydro | water | 0.80 / 0.75 | 60 | hint contains "pump" |
| Geothermal | geothermal | 0.90 / 0.85 | 30 | always for geothermal |
| CCGT | naturalgas | 0.58 / 0.45 | 30 | hint "ccgt"/"combined", or no hint and capacity ≥ 100 MW or unknown |
| OCGT | naturalgas | 0.40 / 0.28 | 25 | hint "ocgt"/"open"/"peak", or no hint and capacity < 100 MW |
| Coal Steam Turbine | coal | 0.40 / 0.30 | 40 | always for coal |
| Fuel-Oil Steam Turbine | fuel_oil | 0.35 / 0.28 | 35 | fuel oil, or diesel with a "steam"/"boiler" hint |
| Diesel Engine | diesel | 0.42 / 0.30 | 25 | other diesel |
| Nuclear | nuclear | 0.33 / 0.33 | 60 | always for nuclear |
| Biomass Steam Turbine | biomass | 0.30 / 0.20 | 25 | always for biomass |
| Biogas Engine | biogas | 0.40 / 0.30 | 20 | always for biogas |
| Waste-to-Energy | waste | 0.25 / 0.18 | 25 | always for waste |
| Other Generator | other | 0.35 / 0.25 | 25 | anything else |

If a fuel or technology with a matching key or name already exists in the system, it is reused instead of duplicated.


### Deduplication Algorithm

When several sources report the same asset, `deduplicate_features` keeps one record. OSM is treated as authoritative.

**Generators:**

1. **Plant/unit reconciliation (OSM).** OSM often maps a station both as a `power=plant` polygon and as the `power=generator` units inside it. Units within 1 km of a plant polygon are matched to it. If the polygon carries a capacity, it is kept and its units are dropped; a polygon without capacity is dropped in favour of its units. Within any source, a record whose capacity matches the sum of its co-located neighbours (±15%) is dropped as an aggregate.
2. **OSM-authoritative gap fill.** Every OSM generator is kept. A GEM or WRI generator is kept only if no OSM generator of the same fuel with a capacity of at least 2 MW lies within 2 km. For fossil plants (gas, oil, coal) an OSM plant of another of these fuels also counts within 500 m: sources often disagree on the fuel of a plant converted to gas or burning two fuels, while distinct plants of different fuels stand farther apart. OSM markers without a real capacity therefore do not hide a GEM/WRI entry with a known capacity.
3. **Plausibility caps.** A capacity above the largest plausible single plant for its fuel is capped: hydro 27 GW, nuclear 8.3 GW, gas and oil 8.2 GW, coal 7.7 GW, solar 4.8 GW, wind 3.6 GW, biomass/biogas/waste 3.1 GW, geothermal 0.5 GW (unknown fuels 27 GW).

The GEM fetcher returns units with status "operating" and units with a blank status; units with any other status (construction, mothballed, retired, ...) are skipped and counted in the progress message.

**Other point features:** batteries are merged by proximity (1 km) and capacity (±20%); substations by proximity (1 km); transformers by proximity (0.5 km). The higher-priority source (OSM > GEM > WRI) is kept and its empty fields are filled from the duplicate.

**Lines:** only OSM gives lines, and all of them are kept.


### Line Capacity Estimation

A line without a capacity tag gets the thermal rating of the standard overhead line type with the nearest nominal voltage:

\[
P = \sqrt{3}\, V\, I_{nom} \times 0.9 \times n_{circuits}
\]

| Nominal voltage (kV) | \(I_{nom}\) per circuit (kA) | Rating per circuit at nominal voltage (MW) |
|---------------------|------------------------------|-------------------------------------------|
| 33 | 0.45 | 23 |
| 66 | 0.65 | 67 |
| 110 | 1.00 | 171 |
| 132 | 1.05 | 216 |
| 220 | 2.00 | 686 |
| 300 | 2.80 | 1,309 |
| 380 | 3.60 | 2,133 |
| 500 | 4.30 | 3,352 |
| 750 | 5.80 | 6,781 |

\(V\) is the line's own voltage and 0.9 is a thermal margin (not an N-1 derate). The same line type provides the per-km impedance, so rating and impedance stay consistent. The number of circuits comes from the OSM `circuits` tag, or else from `cables` (3 cables per AC circuit); default 1. A way tagged with several voltages (`voltage=230000;115000`, circuits of two voltages on shared towers) is one line per voltage, as PyPSA-Eur's OSM cleaning splits it: a `circuits` or `cables` tag with one value per voltage gives each line its own, a single value is shared out evenly (`circuits // n`, at least one per line), and each line has one otherwise; a `frequency`, `capacity` or `rating` tag with one value per voltage goes with its voltage, and a single `capacity` or `rating` value, the whole way's, is not given to either line. Two values of the same voltage and frequency are one line with both circuit counts. The build report counts the ways split. Earlier versions built such a way as one line at the highest voltage with the first `circuits` value. A tagged capacity is multiplied by the number of circuits. The builder writes the whole line: its rating is that of all circuits together and its R and X those of one circuit divided by the number of circuits (B multiplied by it), which is how the model reads a line's values. Per-unit values are on the system base `ac_power_flow.base_mva` (\(Z_{base} = V^2 / S_{base}\)), for the lines it builds, those whose voltage it infers and those it adds when reconnecting islands. A transformer it creates has a typical impedance on its own rating, 10 % (6 % below 10 MVA), referred to the same system base: \(z_{own} \times S_{base} / S_{rated}\), at least 0.005 p.u. Earlier versions used 100 MVA whatever `base_mva` was, and gave units under 100 MVA a flat 0.10 p.u. (0.06 p.u. below 10 MVA) whatever their rating, and units of 100 MVA or more at most 0.14 p.u.

A **direct-current** line without a capacity tag takes \(P = V \times 1.638\ \text{kA} \times n_{circuits}\) (two cables per DC circuit), with no factor of \(\sqrt{3}\) and no margin: the rating PyPSA-Earth gives a DC line, from PyPSA's "HVDC XLPE 1000" line type. That is 410 MW per circuit at 250 kV and 819 MW at 500 kV. The estimate of an AC line of the same voltage is about three times as much.

<a id="registered-hvdc-links"></a>An **HVDC link of the bundled [infrastructure database](../reference/data-sources.md)** takes its rated power from there instead of the estimate. A built link is a registered one when its two ends lie within the station merge radius of the two converter stations of that link, and of no other. The database states the power of the link as a whole, so the lines the map draws for it (circuits, poles, cable and overhead parts) share it: together they carry it from end to end, and the converters at its ends have it. Hokkaido–Honshu is 600 MW, whether its cable is tagged with one circuit or two. A link with a line whose rating the data states keeps the data's ratings. A link whose sources state different powers, a multi-terminal one and a decommissioned one keep the estimate. The build report names each link rated this way.

Parameter inference later raises a line or transformer rating that is below 1.25 times the worst-case flow across it, capped by the system peak demand (×1.25) and by a surge-impedance-loading ceiling per voltage class (500 kV: 2,400 MW; 345 kV: 1,200; 220 kV: 600; 110 kV: 250; 66 kV: 120; 33 kV: 60; 10 kV: 20; below: 10), with a 5 MW floor. It never lowers a rating. A line whose rating it raises from \(S_{old}\) to \(S_{new}\) counts as \(k = S_{new}/S_{old}\) times its circuits of the same type in parallel, as the simplification's equivalent lines do: its R and X are divided by \(k\) and its B multiplied by \(k\), so the impedance matches the larger rating. A line without a reactance first gets the one the builder derives from its length and voltage; one whose length or voltage is unknown keeps its values and is named in the result notes. `num_circuits` is unchanged (it is descriptive: the line's values already hold every circuit). Earlier versions raised the rating and kept the impedance of the smaller line, so the raised line drew too little of the flow in the DC power flow. A transformer whose rating is raised gets its impedance re-derived from the new rating.


---


## Mathematical Formulations


### GM-1: Haversine Distance

The great-circle distance between two points on the Earth's surface, used for proximity calculations throughout the wizard (snapping, deduplication, station clustering):

\[
d = 2R \arctan2\!\left(\sqrt{a},\; \sqrt{1-a}\right) \tag{GM-1}
\]

where

\[
a = \sin^2\!\left(\frac{\Delta\varphi}{2}\right) + \cos\varphi_1 \cos\varphi_2 \sin^2\!\left(\frac{\Delta\lambda}{2}\right)
\]

| Symbol | Description |
|--------|-------------|
| \(R\) | Earth's mean radius (6,371 km) |
| \(\varphi_1, \varphi_2\) | Latitudes of the two points (radians) |
| \(\lambda_1, \lambda_2\) | Longitudes of the two points (radians) |
| \(\Delta\varphi\) | \(\varphi_2 - \varphi_1\) |
| \(\Delta\lambda\) | \(\lambda_2 - \lambda_1\) |

The Haversine formula assumes a spherical Earth. For the distance scales in this wizard (typically 0.05 -- 100 km), the error relative to an ellipsoidal calculation is negligible (< 0.3%).


### GM-2: K-Means Clustering Objective

Node placement minimizes the within-cluster sum of squared distances:

\[
J = \sum_{c=1}^{k} \sum_{\mathbf{x}_i \in C_c} \|\mathbf{x}_i - \boldsymbol{\mu}_c\|^2 \tag{GM-2}
\]

| Symbol | Description |
|--------|-------------|
| \(k\) | Number of clusters (nodes to create) |
| \(C_c\) | Set of points assigned to cluster \(c\) |
| \(\mathbf{x}_i\) | Position of infrastructure feature \(i\) (in projected km) |
| \(\boldsymbol{\mu}_c\) | Centroid of cluster \(c\) |

The algorithm uses k-means++ initialization (10 restarts, random state 42) for the Infrastructure Density and Demand Proxy criteria. The Regional Balance criterion uses a regular grid as the initial centroid seed instead.


### GM-3: Elbow Method (Knee Detection)

The number of clusters \(k^*\) is chosen at the "knee" of the inertia curve, the point of diminishing returns where adding clusters yields little improvement:

\[
k^* = \arg\max_{k \in [k_{\min},\, k_{\max}]} \; d_\perp(k) \tag{GM-3}
\]

where \(d_\perp(k)\) is the perpendicular distance from the point \((k,\, J(k))\) to the line connecting \((k_{\min},\, J(k_{\min}))\) and \((k_{\max},\, J(k_{\max}))\):

\[
d_\perp(k) = \frac{|\hat{x}_k \cdot \Delta \hat{y} - \hat{y}_k \cdot \Delta \hat{x}|}{\sqrt{\Delta\hat{x}^2 + \Delta\hat{y}^2}}
\]

Both axes are normalized to \([0, 1]\) before computing distances so that the number of clusters and the inertia value contribute equally:

\[
\hat{x}_k = \frac{k - k_{\min}}{k_{\max} - k_{\min}}, \qquad \hat{y}_k = \frac{J(k) - J(k_{\max})}{J(k_{\min}) - J(k_{\max})}
\]

This avoids the low-\(k\) bias of the silhouette score and needs no extra parameter.


### GM-4: Bounding-Box Area

The area shown in the domain status line is an estimate from the domain's bounding box, not the polygon area:

\[
A \approx (\Delta\varphi \times 111.32) \times (\Delta\lambda \times 111.32 \times \cos\varphi_{\text{mid}}) \tag{GM-4}
\]

| Symbol | Description |
|--------|-------------|
| \(\Delta\varphi, \Delta\lambda\) | Latitude and longitude span of the bounding box (degrees) |
| \(\varphi_{\text{mid}}\) | Mid-latitude of the bounding box |

For irregular polygons the value overstates the enclosed area. It is used for display only.


### GM-5: UTM Approximation for Metric Distances

All clustering computations project geographic coordinates to approximate Cartesian kilometers before running K-means, so that distances in both axes are comparable:

\[
x_{\text{km}} = \varphi \times 111.32, \qquad y_{\text{km}} = \lambda \times 111.32 \times \cos\left(\frac{\pi}{180}\bar{\varphi}\right) \tag{GM-5}
\]

| Symbol | Description |
|--------|-------------|
| \(\varphi\) | Latitude (decimal degrees) |
| \(\lambda\) | Longitude (decimal degrees) |
| \(\bar{\varphi}\) | Mean latitude of all points in the dataset |

This is equivalent to a simplified UTM projection centered at the mean latitude. For study areas spanning less than 5 degrees of latitude (roughly 550 km), the approximation error is below 0.5%.

After clustering, centroids are back-projected to geographic coordinates by dividing by the same scale factors.


---


## Scripting

The wizard's three steps run without the Studio as the [`esfex grid`](../user-guide/cli.md#esfex-grid) commands, on a project folder:

```bash
esfex grid fetch  -p island -s Island --country MT     # or --region area.geojson, --bbox S,W,N,E
esfex grid build  -p island -s Island --max-nodes 5
esfex grid demand -p island -s Island
```

and from Python as `esfex.api.grid`, which runs the same code as the wizard (the demand step's logic is in `esfex.visualization.workflows.grid_demand`) and returns what the commands print:

```python
from esfex.api import grid

project = grid.open_project("island", create=True)
grid.fetch(project, "Island", grid.region_from_country("MT"))
report = grid.build(project, "Island", max_nodes=5)
print(report["buses"], report["generation_mw"])
grid.demand(project, "Island")
```

The lower-level modules can also be called one by one:

```python
from esfex.visualization.workflows.grid_mapping_fetchers import (
    GEMGridFetcher,
    deduplicate_features,
    filter_features_by_polygon,
)
from esfex.visualization.workflows.grid_mapping_geofabrik import make_osm_fetcher
from esfex.visualization.workflows.grid_mapping_clustering import (
    _determine_optimal_k,
    _extract_infrastructure_points,
    _project_to_km,
    _run_kmeans,
)

# Define study area (south, west, north, east)
bounds = (21.4, -83.0, 23.3, -79.5)  # Cuba

# Polygon vertices [(lat, lng), ...]
polygon = [
    (21.5, -83.0), (23.2, -83.0),
    (23.3, -79.5), (21.4, -79.5),
]

# Fetch features (outside Qt, call _fetch() directly).
# make_osm_fetcher picks Geofabrik or Overpass like the GUI does.
osm = make_osm_fetcher(
    bounds, min_voltage_kv=30, min_capacity_mw=9.0,
    element_types=None, polygon=polygon,
)
features = osm._fetch()
features += GEMGridFetcher(bounds, min_capacity_mw=20.0)._fetch()

# Clip and deduplicate
features = filter_features_by_polygon(features, polygon)
features = deduplicate_features(features)

for f in features:
    print(f"{f.feature_type:15s} {f.name:40s} "
          f"{f.capacity_mw:8.1f} MW  {f.fuel}")

# Determine the node count from infrastructure positions
pts = _extract_infrastructure_points(features)
pts_km = _project_to_km(pts)
k = _determine_optimal_k(pts_km, min_k=2, max_k=20)
print(f"Optimal k = {k}")

# Run K-means
labels, centroids = _run_kmeans(pts_km, k)
```

The fetcher classes inherit from `QThread` and emit Qt signals for GUI progress. When used in scripts without a Qt event loop, call the `_fetch()` method directly instead of `start()`.

To build the network, create a `GuiModel`, load a blank `GuiSystemState` into it, add the nodes and call `build_grid_from_features()`:

```python
import math

import numpy as np

from esfex.visualization.data.gui_model import GuiModel, GuiSystemState
from esfex.visualization.workflows.grid_mapping_builder import (
    build_grid_from_features,
)

model = GuiModel()
model.load_state(GuiSystemState(name="scripted_grid"))

# Add nodes from the clustering result (back-project km to lat/lng)
cos_lat = math.cos(math.radians(float(np.mean(pts[:, 0]))))
for i, (cy, cx) in enumerate(centroids):
    idx = model.add_node(f"Node {i}")
    model.update_node(idx, centroid_lat=cy / 111.32,
                      centroid_lng=cx / (111.32 * cos_lat))

result = build_grid_from_features(
    model=model,
    features=features,
    bus_strategy="per_voltage",
    station_radius_km=1.0,
    min_capacity_mw=9.0,
    min_voltage_kv=30.0,
)
print(result.summary())
```

`build_grid_from_features` runs the build phases listed in [Build pipeline](#build-pipeline); the GUI worker additionally runs parameter inference, simplification and the isolated-component cleanup (`infer_electrical_params` in `grid_mapping_inference`, `apply_simplification_level` and `drop_isolated_components` in `esfex.visualization.data.validation`).
