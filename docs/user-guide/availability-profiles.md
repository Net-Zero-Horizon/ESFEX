# Availability Profiles

## What Are Availability Profiles?

An availability profile is a time series of **capacity factors** (0.0 to 1.0): the fraction of a unit's capacity that can be used in each hour. A 100 MW solar PV generator with availability 0.85 at hour 12 can produce up to 85 MW.

- **0.0**: the resource is unavailable (solar at night, wind during calm)
- **1.0**: the unit can run at full capacity
- Values in between reflect partial availability (clouds, moderate wind)

A generator or technology without a profile has a constant availability of 1.0. That is right for dispatchable units, but not for solar or wind: a `Renewable` unit without a profile (other than a reservoir hydro unit) is therefore logged once at the start of the run (`... is Renewable but has no availability_file: it is modelled as available at full capacity in every hour (capacity factor 1.0) ...`). A profile is not limited to renewables: in operational dispatch, the profile caps the output of **any** generator that has one (for example a seasonal derating of a biomass plant). A battery or battery technology with a profile has its charge and discharge power (and the power it can offer as reserve) multiplied by it each hour, in the dispatch and in the master problem; without one it is always fully available.


---


## File Format

| Format | Extension | Header row |
|--------|-----------|------------|
| CSV | `.csv` | None. Every row is data |
| Excel | `.xlsx`, `.xls` | None. Every row is data |

Both formats are read without a header. A text header (for example node names) is not detected; it makes the file unreadable, and the whole profile then falls back to a constant 1.0 (an error is logged, see [Troubleshooting](#common-errors-and-troubleshooting)).

### Layout

Each row is one hour; each column is one **node**.

```
0.00,0.00,0.00
0.00,0.00,0.00
0.00,0.00,0.00
0.00,0.00,0.00
0.00,0.00,0.00
0.05,0.04,0.06
0.15,0.12,0.18
0.35,0.30,0.40
0.55,0.50,0.60
0.75,0.72,0.78
0.85,0.80,0.90
0.90,0.87,0.92
0.88,0.85,0.91
0.80,0.76,0.84
0.60,0.55,0.65
0.35,0.30,0.40
0.10,0.08,0.12
0.00,0.00,0.00
0.00,0.00,0.00
0.00,0.00,0.00
0.00,0.00,0.00
0.00,0.00,0.00
0.00,0.00,0.00
0.00,0.00,0.00
```

| | Node 0 | Node 1 | Node 2 |
|---|--------|--------|--------|
| Hour 1 | 0.00 | 0.00 | 0.00 |
| ... | ... | ... | ... |
| Hour 7 | 0.15 | 0.12 | 0.18 |
| Hour 12 | 0.90 | 0.87 | 0.92 |
| ... | ... | ... | ... |
| Hour 8760 | 0.00 | 0.00 | 0.00 |

- **Values**: 0.0 to 1.0. Values outside this range are clipped. Values below 0.001 (0.1 % of capacity) reach the models as 0: such tiny coefficients make interior-point solvers stall (see the [Solver Guide](solver-guide.md#numerical-trouble-in-a-master-problem)).
- **Rows**: one per hour; 8,760 rows for one year. A header row is optional and skipped. Leap-year data lose their Feb 29 rows when read (see [Demand Data](demand-data.md#leap-years)), so a year is always 8,760 rows.
- **Columns**: one per node of the unit's own system. A bus uses the column of its parent node. In a multi-system run the columns stay with that system's nodes: the file of a unit in the second system still starts with that system's first node. Reservoir inflow files (`reservoir_inflow_file`) follow the same rule.

### Column Handling

The file does not need exactly one column per node (of the unit's system):

| Columns in the file | Result |
|---------------------|--------|
| 1 | The single profile is used at **every** node |
| Fewer than the number of nodes | The **last** column is repeated for the missing nodes |
| Equal to the number of nodes | Used as-is |
| More than the number of nodes | Extra columns are dropped |

Missing columns are filled from the last column, not with 1.0. No warning is logged for any of these adjustments.


---


## Example Profiles

### Solar PV (one day)

```
Hour,  Node 0 (South),  Node 1 (North)
  1        0.00              0.00
  ...
  7        0.12              0.08
  8        0.30              0.22
  9        0.52              0.45
 10        0.70              0.62
 11        0.82              0.75
 12        0.88              0.82
 13        0.90              0.84
 14        0.85              0.80
 15        0.72              0.68
 16        0.55              0.50
 17        0.32              0.28
 18        0.10              0.07
 19        0.01              0.00
 20        0.00              0.00
  ...
```

Typical features: zero at night, peaks of 0.80 to 0.95 on clear days, seasonal variation, and an annual capacity factor of roughly 0.15 to 0.25.

### Wind (one day)

```
Hour,  Node 0 (Coastal),  Node 1 (Inland)
  1        0.45               0.20
  2        0.50               0.22
  3        0.48               0.18
  4        0.52               0.25
  ...
 12        0.30               0.12
 13        0.28               0.10
  ...
 20        0.60               0.40
 21        0.55               0.35
  ...
```

Typical features: no fixed daily pattern, higher hour-to-hour variability than solar, and an annual capacity factor of roughly 0.20 to 0.45 depending on the site.

The header lines and the hour column above are only for display. The files themselves contain numbers only.


---


## Mapping Profiles to Units in YAML

Reference a profile with the `Availability` key (capital A):

```yaml
systems:
  my_system:
    generators:
      solar_pv:
        name: Solar PV
        type: Renewable
        fuel: Sun
        rated_power: [50.0, 30.0]
        Availability: data/profile_sun_1.csv
        # ... other fields ...

      wind_farm:
        name: Wind Farm
        type: Renewable
        fuel: Wind
        rated_power: [20.0, 0.0]
        Availability: data/profile_wind_1.csv
        # ... other fields ...

      diesel_gen:
        name: Diesel Generator
        type: Non-renewable
        fuel: Diesel
        rated_power: [15.0, 10.0]
        # No Availability key: constant 1.0
        # ... other fields ...

    technologies:
      tech_solar:
        name: Solar PV Investment
        type: Renewable
        fuel: Sun
        invest_cost: [900000.0, 900000.0]
        invest_max_power: [500.0, 500.0]
        Availability: data/profile_sun_1.csv
        # ... other fields ...
```

- **Generators** and **technologies** accept `Availability` or `availability_file`.
- **Batteries** do not use availability profiles.

In the master problem, renewable technologies use their profile; non-renewable technologies are taken as always available.

### Path Resolution

| Unit | Absolute path | Relative path |
|------|---------------|---------------|
| Generator | Used as-is | Resolved under the directory of the configuration file. A path that leaves that directory (`../`) is refused, and the generator is skipped with a warning |
| Technology | Used as-is | Looked up under the configuration file's directory first, then relative to the current working directory |

### Which Generators Need Profiles?

| Generator Type | Profile | Typical Values |
|---------------|---------|----------------|
| Solar PV | Yes | 0.0 to 0.90, daily pattern |
| Wind | Yes | 0.0 to 0.95, weather-driven |
| Run-of-river hydro | Yes | 0.2 to 0.8, seasonal |
| Biomass, OTEC | Optional | Near-constant, planned derating |
| Diesel / Gas / Fuel oil | No | Constant 1.0 |

For planned outages over specific dates, [Scheduled Interruptions](scheduled-interruptions.md) are an alternative to editing a profile.


---


## Temporal Resolution

Profiles are hourly. With `temporal.resolution_hours > 1`, ESFEX averages each block (mean), so with `resolution_hours: 6` the 8,760 hourly values become 1,460 six-hour values.

```yaml
temporal:
  resolution_hours: 6
  rolling_horizon_hours: 48
  overlap_hours: 24
```


---


## Profile Length and Multiple Years

The master problem and the operational dispatch look up hours by their position **in the whole horizon** (year index × 8,760 + hour of the year), wrapping around when the profile is shorter:

- A one-year (8,760-row) profile is repeated every year.
- A multi-year profile gives each simulated year its own 8,760-row block (rows 8,761 to 17,520 for the second year, and so on). If it has fewer years than the horizon, it starts again from its first row after its last year.


---


## How Availability Is Used in the Optimization

In operational dispatch, availability caps the output of every generator in every hour:

\[P_{g,b,t} \leq \bar{P}_{g,b,y} \times \alpha_{g,t,n(b)}\]

where:

- \(P_{g,b,t}\): output of generator \(g\) at bus \(b\) in hour \(t\)
- \(\bar{P}_{g,b,y}\): its capacity in year \(y\), as set by the master problem (existing capacity after retirement and degradation, or the capacity built for an `inv_<technology>` unit)
- \(\alpha_{g,t,n(b)}\): the profile value for hour \(t\) at the bus's parent node \(n(b)\), multiplied by any [scheduled interruption](scheduled-interruptions.md) factor

The optimizer can produce less than the available amount (curtailment), but never more. In the master problem, the profiles cap existing generators and renewable technologies on the representative days. For capacity adequacy, a variable renewable (sun, wind, ocean, run-of-river hydro) counts with its minimum availability, and every other unit (thermal, biomass, reservoir hydro, storage) with its mean availability over the node's peak period, the top 10 % demand steps of the year.


---


## Generating Profiles from Weather Data

### Using ESFEX Built-in Workflows

Weather data come in UTC. The built-in tools (the Grid Builder, the Solar PV and Wind workflows and the `availability_generator` plugin) save each profile on the case's [model clock](configuration.md#model-clock) and record the clock in `temporal.model_clock`, so that the profiles line up with the demand hour by hour. The plugin's command `esfex availability_generator generate` writes the clock into the configuration with `--update-config`, and otherwise prints the value to set.

The packages behind them are part of the core install, so `pip install esfex` is all you need.

- **Solar PV** (`solarex`): takes the radiation of the weather source to the plane of the panel and computes hourly capacity factors (see [Panel orientation](#panel-orientation)).
- **Wind** (`windrex`): takes the wind speed of the weather source to hub height and through the power curve of the turbine.

See [Analysis Workflows](../workflows/index.md) for detailed instructions.

### Weather sources

The wizards, the availability dialog and the option `--source` of the command offer the same four sources:

| `--source` | Data | Account |
|---|---|---|
| `open_meteo` (default) | Open-Meteo's best match: ERA5 up to 2016 (temperature: ERA5-Land), ECMWF IFS (9 km) from 2017 | no |
| `era5` | ERA5 (0.25°) served by Open-Meteo | no |
| `nasa_power` | NASA POWER (MERRA-2) | no |
| `era5_atlite` | the same ERA5 data from the Copernicus Climate Data Store, through `atlite` | yes, in `~/.cdsapirc` |

- **Several years**: with `open_meteo` the weather model changes between 2016 and 2017, and the wind of the two models can differ a lot at the same place (in 2022 the mean wind capacity factor at Havana is 0.22 with `open_meteo` and 0.19 with `era5`; at Madrid, 0.17 and 0.09). `era5` is the same model in every year.
- **Free limits**: Open-Meteo takes 10,000 calls a day without an account, and one place and year costs about 26 calls.
- **Copernicus** queues the requests and may take hours. ESFEX makes one request a year for the box of all the solar sites and one for the wind sites, and keeps the files in `~/.cache/solarex/era5` and `~/.cache/windrex/era5` (or the directories in `SOLAREX_ERA5_DIR` and `WINDREX_ERA5_DIR`). Register at <https://cds.climate.copernicus.eu/>, accept the ERA5 licence there and write the key of your profile page in `~/.cdsapirc`.

### Panel orientation

A solar profile is the one of a panel with a tilt, an azimuth and, if set, a tracker, with every weather source. The sources give the radiation on the horizontal plane: it is split into its direct and diffuse parts (Erbs) and taken to the panel (Hay-Davies, ground albedo 0.2) with the sun at the middle of each hour.

By default the panel faces the equator, with the tilt of atlite's `latitude_optimal` orientation:

| Latitude φ | Tilt |
|---|---|
| up to 25° | 0.87 · \|φ\| |
| 25° to 50° | 0.76 · \|φ\| + 0.31° |
| above 50° | 40° |

The Grid Builder uses this default. The `availability_generator` plugin and the Solar PV workflow also take other values:

```bash
esfex availability_generator generate -c config.yaml --tilt 10 --azimuth 150
esfex availability_generator generate -c config.yaml --tracking horizontal
```

| `--tracking` | The panel | `--tilt` | `--azimuth` (180 = south) |
|---|---|---|---|
| `none` | fixed | tilt of the panel | direction it faces |
| `horizontal` | turns about a horizontal axis | not used | direction of the axis (default: north to south) |
| `vertical` | turns about a vertical axis, towards the sun | tilt of the panel | not used |
| `dual` | points at the sun | not used | not used |

The command refuses an angle that the tracking mode does not use, and the dialogs disable it.

Row *h* of a profile is the hour from *h* to *h* + 1. Open-Meteo and ERA5 give a radiation mean at the end of its hour (13:00 to 14:00 is labelled 14:00), so the solar profiles move it one hour earlier; NASA POWER labels the start of the hour. Wind speed and temperature are not moved.

Profiles generated by ESFEX 0.4.5 or earlier with Open-Meteo or NASA POWER are those of a horizontal panel, and those from Open-Meteo come one hour late. They stay as they are in a project until they are generated again.

### A wind farm's observed capacity factor

The wind of a weather model is the mean over cells tens of kilometres wide, so it misses the speed-up of the wind on the ridges and capes where wind farms stand. At such a farm the profile can come out at a quarter of what the farm produces (4–8 % against about 30 %). When the farm's annual capacity factor is known (its yearly energy over its capacity times 8760 h), give it to the `availability_generator` plugin: the hourly wind speed at hub height is multiplied by the one factor that gives that capacity factor over the generated years, and the log reports the factor and the capacity factor of the uncorrected data.

```bash
esfex availability_generator generate -c config.yaml --years 2021,2022,2023 \
    --generators farm_a,farm_b --annual-cf farm_a=0.30,farm_b=0.27 --update-config
```

In the Studio's availability dialog, the *Observed CF* column of a wind generator does the same (— leaves it uncorrected). From Python, pass `annual_cf={"farm_a": 0.30}` (or `{"System/farm_a": 0.30}`) to `generate_availability_profiles`.

- The correction is made on the wind speed, as in the calibration of Renewables.ninja (Staffell and Pfenninger, 2016): the hours keep the weather's shape and no hour goes above full output. It is one factor, the speed-up of the site, not Renewables.ninja's scale and offset: their scale (0.6 ε + 0.2, with ε the ratio of observed to simulated capacity factor) was fitted in Europe, where reanalysis overestimates the output; where it gives a quarter of the output, that scale makes the profile all-or-nothing (about 40 % of the hours at zero and 13 % at full output).
- The factor is fitted over all the years generated at once, since an observed capacity factor is a long-run mean; each year keeps its own weather.
- A generator present at several nodes gets the factor of each node's own weather.
- A value no factor can reach stops the generation with a message.

### Using External Tools

You can also generate profiles externally and save them in the required format:

1. **Renewables.ninja** (https://www.renewables.ninja/): solar and wind capacity factors from ERA5/MERRA-2. Download as CSV, then remove the header and timestamp columns and keep one column per node.

2. **PVLIB Python** (https://pvlib-python.readthedocs.io/). Example:
   ```python
   import pvlib
   import pandas as pd

   location = pvlib.location.Location(23.0, -82.5, tz='America/Havana')
   # On the model clock: Havana's standard time, UTC-5 all year (no DST)
   times = pd.date_range('2025-01-01', periods=8760, freq='h', tz='Etc/GMT+5')
   clearsky = location.get_clearsky(times)
   system = pvlib.pvsystem.PVSystem(
       surface_tilt=23, surface_azimuth=180,
       module_parameters={'pdc0': 1, 'gamma_pdc': -0.004},
       inverter_parameters={'pdc0': 1.1, 'eta_inv_nom': 0.96},
   )
   mc = pvlib.modelchain.ModelChain(system, location)
   mc.run_model(clearsky)
   capacity_factors = mc.results.ac.clip(0, 1)
   capacity_factors.to_csv('profile_sun_1.csv', header=False, index=False)
   ```

3. **Atlite** (https://atlite.readthedocs.io/): wind and solar resource assessment at scale (ERA5, MERRA-2, SARAH).

### Quality Checks

- All values are between 0.0 and 1.0.
- Solar profiles are zero at night.
- Annual capacity factors are plausible for the technology and site.
- No long runs of constant values, which may indicate data errors.
- 8,760 rows per year, no timestamp column.
- Rows on the [model clock](configuration.md#model-clock): a solar profile peaks near local solar noon of the clock (about 12:00 for a site near the middle of its time zone), not at the UTC hour of noon.


---


## Loading Rules

1. **Value range**: values are clipped to [0.0, 1.0] without a warning.
2. **Columns**: see [Column Handling](#column-handling).
3. **Rows**: see [Profile Length and Multiple Years](#profile-length-and-multiple-years).
4. **Missing file** (generator or technology): the run stops at startup with `FileNotFoundError: Generator '<key>': availability_file '<file>' not found under <dir>` (or `Technology '<key>': ...`). A path that resolves outside the project directory stops it the same way.
5. **No file** on a `Renewable` unit: constant 1.0, with the warning described above.
6. **Unreadable file** (non-numeric cells below the header rows): an error `Error loading availability from <path>: …` is logged, and a constant 1.0 profile is used. Leading rows with non-numeric cells are skipped as headers.

---


## Profile Caching

1. **Startup preloading**: at the start of a run, ESFEX loads every profile referenced by a generator or technology once, at hourly resolution.
2. **Deduplication**: units that point to the same file share one array, keyed by the resolved path.
3. **Cache key**: the generator or technology key.
4. **Operational windows**: each rolling-horizon window takes its slice of the cached array instead of reading the file again.

### Zone Expansion

With [development zones](development-zones.md), each zone adds a node to the network. Every cached profile with one column per original node gets a column for each zone node, copied from the parent node of the bus the zone connects to.


---


## Common Errors and Troubleshooting

### File Not Found

```
FileNotFoundError: Generator 'solar_pv': availability_file 'data/profile_sun_1.csv' not found under /path/to/project
```

**Cause**: the `Availability` path does not resolve to a file.
**Effect**: the run stops before solving.
**Solution**: check the path relative to the configuration file's directory, or use an absolute path.

### Path Outside the Project

```
ValueError: Generator 'solar_pv': availability_file '../shared/sun.csv' resolves outside config directory /path/to/project (refusing path traversal)
```

**Solution**: move the file under the project directory, or use an absolute path.

### Profile Silently Constant at 1.0

```
ERROR  Error loading availability from /path/to/profile.xlsx: /path/to/profile.xlsx: non-numeric value in data row 5
```

**Cause**: the file has non-numeric cells below its header rows.
**Solution**: below an optional header, the file must contain numbers only.

### Wrong Profile at Some Nodes

The file has fewer columns than the system has nodes, so the last column was repeated. Provide one column per node, or a single column if the same profile applies everywhere.

### Unrealistic Results (High Curtailment or Load Shedding)

- Check that solar profiles are not used for wind generators, or the other way round.
- Check that the profile is hourly and has 8,760 rows.
- For generators, the key must be `Availability`; `availability_file` is ignored and the generator runs at a constant 1.0.

### Performance

- Excel files load more slowly than CSV; convert large `.xlsx` files to `.csv`.
- All profiles are held in memory for the whole run. Very large systems with many profiles need correspondingly more RAM.
