# Scheduled Interruptions

## Overview

Scheduled interruptions take an infrastructure element out of service, fully or as a partial derate, over explicit time windows that the dispatch must respect. Typical uses are **planned maintenance**, a **known forced outage**, or a **fuel-supply disruption**.

Each interruption is one record, an *outage window*, that applies an **availability multiplier** to one element over an hour range. `0.0` is a full cut, `0.5` a 50 % derate, and `1.0` has no effect. Before each operational window is solved, the schedule is compiled into per-element, per-timestep capacity factors. The formulation itself does not change, and a system with an empty schedule behaves exactly as before.

!!! note "Different from N-1 contingency analysis"
    Scheduled interruptions are **deterministic** events that *you* place on the calendar. They are not the automatic [N-1 security](../gui/global-settings.md) screening, which tests whether the system survives the loss of any single element. Use interruptions for known maintenance and outages; use N-1 for reliability against unplanned failures.

!!! note "Generators and batteries: unit key and node"
    A generator or battery unit can have capacity at several nodes. A window with `element_id: <unit key>` cuts the unit at every node; add `node: <n>` to cut only its capacity at node *n*. The calendar works per node (one entry per unit and node) and saves windows as unit key plus `node`. The same window on every node of a unit is saved once, as a window on the whole unit; so is the same window on several nodes of a battery, because a battery window cuts the whole battery and overlapping windows multiply. A window on the whole unit therefore keeps its form through a load and a save. Projects saved by earlier versions, which stored the Studio instance id (`<unit key>_n<node>`, for example `diesel_n1`), are read as that unit and node. Battery windows always apply to the whole battery; a warning is logged when a single-node window targets a battery with capacity at several nodes.

---

## How it works

- **Hours of the horizon.** `start_hour` and `end_hour` count from the first hour of the base year (hour 0 = 1 January of `base_year`, 00:00). Every simulated year is 8,760 hours, so year *k* of the horizon starts at hour `k * 8760`. A window covers `[start_hour, end_hour)`: start inclusive, end exclusive. A one-week maintenance from the start of week 20 of the base year is `start_hour = 20 * 168 = 3360`, `end_hour = 3360 + 168 = 3528`; the same week two years later is `3360 + 2 * 8760`.
- **Once, or every year.** A window happens once, at the hours given. Set `recurring: true` to repeat it every year at the same hours of the year (its `start_hour` is then taken modulo 8,760, and a window that runs past 31 December continues into 1 January).
- **Availability multiplier.** During the window the element's capacity is multiplied by `availability` ∈ [0, 1]. Outside the window the element is fully available.
- **Per element.** Each window targets exactly one element.
- **Overlaps multiply.** Overlapping windows on the same element compound: two windows of 0.5 in the same hour give 0.25.
- **Coarse time steps.** With `temporal.resolution_hours > 1`, a timestep that is only partly inside a window gets `(1 - f) + f × availability`, where `f` is the covered fraction.
- **Dispatch and master problem.** The dispatch applies every window. The master problem (perfect foresight, stochastic, MGA, Benders and each year of a myopic run) applies the generator and battery windows on the representative days or TSAM periods it models, with the same hours, recurrence, node and partial-step rules, and in the capacity-adequacy credit at the peak; so a plant out for months, or not yet commissioned, does not count in the plan for the energy it cannot deliver. The other element types (lines, converters, electrolyzers, fuel elements) are dispatch only, apart from the fuel-source window the master's fuel block sees (below).
- **Persisted.** The schedule is saved with the project and travels inside `.esfexp` bundles.

### A unit that leaves for good

A window gives the element back when it ends, also when it ends with a year or with the calendar. A window drawn to the end of the 25-year calendar ends at hour 219,000, and a longer run has the unit back from its 26th year. A unit that leaves for good (sold, moved away, dismantled) is retired instead, as PyPSA (`lifetime`), GenX and OSeMOSYS (`ResidualCapacity`) retire a plant, by the year:

- **Retire it by its age.** In year *y* of the horizon (1 = the base year) a unit is in service while `initial_age + y − 1 < life_time` (see [Configuration](configuration.md#generators)). To take it out from year *k* on, set its `life_time` to `initial_age + k − 1` at each of its nodes; a unit that leaves during the base year has `life_time = initial_age + 1`.
- **Keep the master from extending it.** Where the system allows life extension, set the unit's own `life_extension: false`.
- **Cover the rest of its last year with a window**, availability 0, from the day it leaves to the end of that year (`end_hour = k × 8760`).

From the year it retires, the unit pays no fixed O&M, gives no firm capacity and is out of the master's days. Its `decommissioning_cost` is charged in that year; leave it at 0 when there is nothing to decommission. A window alone keeps the unit in service: it still pays its fixed O&M, which is charged on the power in service whether or not the unit runs.

```yaml
systems:
  MySystem:
    generators:
      barge_1:
        initial_age: [8.0]
        life_time: [9.0]          # out of service from year 2 on
        life_extension: false     # the master may not keep it
        decommissioning_cost: [0.0]
    outage_schedule:
      # Out from 2 August of the base year to the end of that year
      - element_type: generator
        element_id: barge_1
        start_hour: 5112          # 2 August, 00:00
        end_hour: 8760            # end of year 1
        availability: 0.0
        label: "Leaves on 2 August"
```

### A unit that enters service later

A plant under construction gives the year it enters service in `in_service_year` ([Units under construction](configuration.md#units-under-construction)), not a window from the start: with a window the unit is in service from the first year, pays its fixed O&M and grows old before it exists. When it enters during a year, cover that year up to the day with a window of availability 0.

---

## From the Studio

### The interruptions calendar

**Edit → Interruptions…** opens the **Service Interruptions** calendar for the current system. It is a Gantt-style timeline over the whole simulation horizon, with one row per element, grouped by category. The horizon starts on 1 January of the year of `date_start` (Global Settings) and spans the 25 years a Studio run simulates (8,760 hours each), or more if a window is already scheduled later; the axis shows months for a one-year horizon and years otherwise. The element rows are:

- Generators
- Batteries
- Transmission lines
- Transformers
- AC/DC converters
- Frequency converters

**Drag on an element's row** to create an interruption over that span; **click** an existing window to edit it. Each window has:

| Field | Meaning |
| --- | --- |
| **Start** / **End** | The window's hour range, shown as dates. Dates follow the model calendar: every year has 8,760 hours and no 29 February, so in a leap base year 1 March is still hour 1,416 and a date typed as 29 February is read as 28 February |
| **Availability** | Capacity fraction during the window (0 = full cut, 1 = no effect) |
| **Note** | Optional free-text label shown on the calendar |
| **Repeat every year** | Repeat the window in every simulated year (`recurring`); unchecked, it happens once, at its hours of the horizon |

Use **Add** / **Delete** to manage windows directly. Windows with `end <= start` are dropped when you apply.

A unit that leaves for good is retired through its **Life Time** and **Initial Age**, not with a window to the end of the calendar: see [A unit that leaves for good](#a-unit-that-leaves-for-good).

### Planned maintenance of thermal units

**Schedule maintenance** in the calendar places the planned maintenance of every thermal unit of the system. Thermal units are those whose fuel is gas, coal, diesel, fuel oil, nuclear, geothermal, biomass, biogas or waste. The schedule needs the system's hourly demand; without demand the button says so and schedules nothing.

- **Weeks per unit.** Each fuel family has its maintenance weeks a year and its mean availability:

    | Family | Mean availability | Maintenance (weeks/year) |
    |---|---|---|
    | Gas | 0.92 | 3 |
    | Coal | 0.85 | 4 |
    | Diesel | 0.90 | 2 |
    | Fuel oil | 0.85 | 4 |
    | Nuclear | 0.93 | 4 |
    | Geothermal | 0.95 | 2 |
    | Biomass, biogas | 0.85 | 3 |
    | Waste | 0.83 | 3 |

    When a mean leaves no room for the weeks (above 1 − weeks × 168 / 8760), the maintenance is shortened to fit it, and the run log says so. The unit's synthetic profile (Grid Builder) holds the availability outside maintenance, so profile and maintenance together give the mean.
- **By margin.** The outages are placed for the whole fleet at once, largest first. Each one starts on the day whose span has the lowest peak of demand plus the capacity already out, so the maintenance goes to the low-demand part of the year and the units do not stop together. The demand is the first model year's, summed over the nodes.
- **Unit by unit.** A plant of several units (`num_units`) is maintained one unit at a time: each unit has its own window, at availability (n − 1)/n. Its windows do not overlap while the year has room for them.
- **Every year.** The windows repeat every year (`recurring`) and carry the note *Planned maintenance*. They are ordinary windows: move, edit or delete them on the calendar.
- **Again.** Pressing the button again replaces the windows with that note and keeps every window you placed. A message gives the number of windows and the largest capacity out at one time. The windows are kept when you close the calendar with **OK**.

From a script, `esfex.plugins.availability_generator.maintenance.schedule_state_maintenance(state)` returns the windows for a Studio system state (`GuiSystemState`), with the units scheduled and the largest capacity out.

### From the element tree

Right-click a generator, battery, line, transformer or converter in the element tree and choose **Schedule interruption…** to open the calendar on that element's row.

---

## From YAML

The schedule lives under each system's `outage_schedule`, as a list of outage windows:

```yaml
systems:
  MySystem:
    outage_schedule:
      # Two-week full maintenance outage of generator "nuclear_1" (unit key)
      - element_type: generator
        element_id: nuclear_1
        start_hour: 3360          # start of week 20
        end_hour: 3696            # + 2 weeks (2 * 168)
        availability: 0.0         # fully offline
        label: "Annual refuelling"

      # Summer 50 % derate of a transmission line (by line_id), every year
      - element_type: line
        element_id: L_north_tie
        start_hour: 4344          # ~1 July
        end_hour: 5088
        availability: 0.5
        recurring: true
        label: "Conductor thermal derate"
```

### Element types and `element_id`

| `element_type` | In calendar | `element_id` | Effect |
| --- | --- | --- | --- |
| `generator` | yes | Generator unit key (optionally with `node`) | Multiplies the generator's availability at the window's node, or at every node, which caps its output. Works for dispatchable units too |
| `battery` | yes | Battery unit key | Scales the charge and discharge power limits of the whole battery |
| `line` | yes | `line_id` of the transmission line | Scales the line's flow limit in both directions. At availability 0 the line is open: the flows on the paths around it no longer count its reactance |
| `transformer` | yes | Transformer name | Scales the transformer's flow limit; open at availability 0, like a line |
| `acdc_converter` | yes | Converter name | Scales the rated power |
| `freq_converter` | yes | Converter name | Scales the rated power |
| `fuel_source` | no | Fuel name | Primary-energy supply disruption (see below) |
| `electrolyzer` | no | Electrolyzer key | Scales the electrolyzer's rated power (whole unit) |
| `fuel_storage` | no | Fuel name (optionally with `node`) | The fuel's tank at the window's node, or at every node of the system: its contents are locked in proportion to the outage and only the available share of its capacity can be used (see below) |
| `fuel_route` | no | `route_id` of the fuel transport route (`route_<i>` for a route without one) | Scales the route's capacity (see below) |

!!! note "`fuel_storage` and `fuel_route` windows"
    Like `fuel_source`, they only matter when primary-energy modelling is active. A tank out of service keeps the fuel it held: with `availability: 0` its level is frozen and the node's fuel only passes through, as at a node without a tank; with `availability: 0.5` half of its contents stay locked and only half of its capacity can be used. Its minimum levels do not apply during the outage. A route's capacity is scaled per primary-energy period by the share of the period's hours available, because shipments are decided per period. Unknown fuels are reported at load time; unknown route ids are reported, and ignored, when the run reaches the window.

!!! note "`fuel_source` windows"
    A `fuel_source` window is passed to the primary-energy model's built-in supply-disruption window, so it only matters when primary-energy modelling is active (`enable_primary_energy`, with `primary_energy_sources` or `fuel_entry_points`). It uses the same horizon hours as the other windows. The master's fuel block sees the first such window of the horizon on its representative days. The primary-energy model takes **one** window per fuel in each operational window: the first scheduled window that falls inside it is used, and a warning is logged if more than one does. The disruption scales the fuel's supply limit for each primary-energy period by the share of the period's hours inside the window.

### Window fields

| Field | Required | Default | Meaning |
| --- | --- | --- | --- |
| `element_type` | yes | — | One of the types above |
| `element_id` | yes | — | Target element key or id (see table) |
| `node` | no | none | Generators: node of the unit to cut; `fuel_storage`: node of the tank (none = every node). Batteries and electrolyzers are cut as a whole unit |
| `start_hour` | yes | — | Horizon hour, inclusive (≥ 0; hour 0 = 1 January of `base_year`) |
| `end_hour` | yes | — | Horizon hour, exclusive (> `start_hour`) |
| `availability` | no | `0.0` | Capacity fraction in the window (0 = full cut, 1 = none) |
| `recurring` | no | `false` | Repeat the window every year at the same hours of the year |
| `label` | no | `""` | Optional note shown on the calendar |

---

## Examples

```yaml
outage_schedule:
  # Battery offline for a firmware upgrade (3 days)
  - {element_type: battery, element_id: bat_a, start_hour: 1200, end_hour: 1272,
     availability: 0.0, label: "BMS upgrade"}

  # AC/DC converter running at 70 % for a month
  - {element_type: acdc_converter, element_id: Conv_1, start_hour: 2000,
     end_hour: 2744, availability: 0.7, label: "Cooling maintenance"}

  # Two overlapping 50 % derates on one line: 25 % available in hours 100-123
  - {element_type: line, element_id: L_north_tie, start_hour: 0, end_hour: 124,
     availability: 0.5}
  - {element_type: line, element_id: L_north_tie, start_hour: 100, end_hour: 200,
     availability: 0.5}
```

---

## Notes

- An empty `outage_schedule` leaves the model unchanged.
- `availability = 0.0` removes the element for the window, and a value in `(0, 1)` derates it. The reduced capacity is a hard cap that dispatch cannot exceed.
- Reference elements by their config keys, `line_id`, `route_id` or names. An unknown generator, battery, electrolyzer or `fuel_storage` fuel is reported with a warning at load time and an unknown fuel route when the run reaches the window, and the window is ignored; for other element types an unknown id is ignored without a warning, so check names when a scheduled outage seems to have no effect.
- Windows round-trip through save/load and `.esfexp` bundles.
- Maintenance driven by operating hours (every *X* hours of operation) is not modelled; place the windows manually.
