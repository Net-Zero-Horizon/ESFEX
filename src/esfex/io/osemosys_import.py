"""Import an OSeMOSYS model as an ESFEX project (``.esfexp``).

otoole, OSeMOSYS's own reader, reads the model (a MathProg data file, a
folder of CSV files or an Excel workbook); its electricity part is then
translated by one rule per element, and what has no ESFEX counterpart is
named in the report instead of being dropped silently, as the PyPSA
importer does.

Where the two models differ and more than one translation is reasonable
(the "friction points"), the choice is the user's: every one is a field
of :class:`OsemosysImportOptions`, which the Studio's import window, the
``esfex import osemosys --options`` file and the API share. The defaults
are only the window's starting values. :func:`inspect_osemosys` says what
a model holds and which of those points concern it, before importing.

Rules:

- Electricity: the fuels with a demand of their own
  (``SpecifiedAnnualDemand``) and those that feed them through an
  electricity-to-electricity technology (one input fuel, an efficiency of
  at least 75 %). A technology from one electricity fuel to another that
  works both ways (one mode each way) is a line between two nodes; one that
  works one way is a loss stage, and its two fuels are one node whose
  demand after the stage is divided by the stage's efficiency.
  ``TradeRoute`` of an electricity fuel joins the regions' nodes.
- Time: every hour of a year takes the value of its timeslice. The hours
  follow OSeMOSYS's own structure (``SEASON``, ``DAYTYPE``,
  ``DAILYTIMEBRACKET`` and the ``Conversionls/ld/lh`` maps): seasons one
  after another from 1 January, the days of each daytype spread evenly
  through the season, the brackets in order within each day, every part
  as long as its timeslices' ``YearSplit`` (a season in whole days). A
  timeslice's energy is kept.
- A technology producing electricity: existing units from its
  ``ResidualCapacity`` (one unit per step of the trajectory, retired by
  age the year the step ends) and a candidate technology of the master
  where OSeMOSYS may build it. Its fuel price is the variable cost of the
  technologies that supply the fuel.
- Storage charged and discharged with electricity: a battery; charged
  with another fuel (water): the reservoir of the plant that discharges it.
- Policies: CO2 price and cap, RE target, reserve margin, and the yearly
  investment limits as custom constraints of the master.

Units: the model's activity unit (``energy_unit``, PJ by default) and
currency (``currency_unit``, M$); a technology's capacity unit is what its
``CapacityToActivityUnit`` makes of the activity unit (31.536 PJ per
GW-year: GW).
"""

from __future__ import annotations

import copy
import math
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Callable, Optional, Union

import numpy as np
import pandas as pd

from esfex.io.pypsa_import import TRANSMISSION_LIFE, ImportNote, _Names, crf, typical_inertia
from esfex.utils.paths import file_name_part

Progress = Optional[Callable[[str], None]]

HOURS = 8760
FORMATS = ("datafile", "csv", "excel")
# MWh per activity unit, $ per currency unit, t per emission unit (point 4)
ENERGY_UNITS = {"PJ": 1e9 / 3600.0, "TJ": 1e6 / 3600.0, "TWh": 1e6, "GWh": 1e3, "MWh": 1.0}
CURRENCY_UNITS = {"B$": 1e9, "M$": 1e6, "k$": 1e3, "$": 1.0}
EMISSION_UNITS = {"Gt": 1e9, "Mt": 1e6, "kt": 1e3, "t": 1.0}
# CapacityToActivityUnit of a GW-year in each energy unit: the guess of point 4
_CTA_UNITS = {31.536: "PJ", 8.76: "TWh", 8760.0: "GWh"}
# An electricity-to-electricity stage loses at most this much
STAGE_MIN_EFFICIENCY = 0.75
# A cost at or above this (in the model's currency per unit) switches a mode off
DISABLED_COST = 9.9e4
VRE_FUELS = ("Sun", "Wind", "Water")
NOMINAL_KV = 220.0


class OsemosysImportError(Exception):
    """The model could not be imported: ``code`` names why, ``fix`` what
    to do about it."""

    def __init__(self, code: str, message: str, fix: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.fix = fix


# ── Options ───────────────────────────────────────────────────────────


@dataclass
class OsemosysImportOptions:
    """The user's choice at each friction point between OSeMOSYS and ESFEX.

    The numbers are those of the friction inventory (docs: "Importing an
    OSeMOSYS model"). Defaults are the Studio window's starting values;
    :func:`inspect_osemosys` replaces some of them with the model's own.
    """

    # A. Reading and structure
    config: Optional[str] = None             # 1  otoole parameter YAML; None: OSeMOSYS's standard
    regions: str = "systems"                 # 2  systems | one_system
    region_list: list = field(default_factory=list)  # regions imported; empty: all
    electricity_fuels: list = field(default_factory=list)  # 3 empty: detected
    energy_unit: str = "PJ"                  # 4
    currency_unit: str = "M$"
    emission_unit: str = "Mt"
    # B. Time
    timeslices: str = "structure"            # 5  structure | hour_map
    hour_map: Optional[str] = None           #    CSV: the timeslice of each hour (8760 rows)
    season_starts: dict = field(default_factory=dict)  # 6 season -> "DD/MM"; empty: from 1 January
    demand_profiles: Optional[str] = None    # 7  CSV, 8760 rows, a column per electricity fuel
    availability_profiles: Optional[str] = None  #  CSV, 8760 rows, a column per technology
    first_year: Optional[int] = None         # 8  None: the model's
    last_year: Optional[int] = None
    missing_years: str = "interpolate"       #    interpolate | repeat
    yearly_costs: str = "first"              # 9  first | mean
    price_growth: str = "fitted"             # 10 fitted | none
    # C. Network
    electric_links: dict = field(default_factory=dict)  # 11 technology -> line | stage
    line_model: str = "link"                 # 12 link | ac
    line_losses: str = "efficiency"          # 13 efficiency | none
    downstream_plants: str = "upstream"      # 14 upstream | skip
    coordinates: Optional[str] = None        # 15 CSV node,latitude,longitude; None: a grid
    corridor_cost: str = "cheapest"          #    cheapest | mean | dearest
    # D. Units
    technologies: dict = field(default_factory=dict)  # 16 technology -> {"type", "fuel"}
    residual_capacity: str = "tranches"      # 18 tranches | one_unit
    mode: str = "electric"                   # 19 electric | first
    availability_factor: str = "multiply"    # 20 multiply | ignore
    backstop: list = field(default_factory=list)  # 21 technologies left to load shedding
    accumulated_demand: str = "flat"         # 22 flat | skip
    unlimited_factor: float = 1.0            #    x the bound of an unlimited investment
    # E. Costs
    fuel_price: str = "cheapest"             # 23 cheapest | mean | dearest | user
    fuel_prices: dict = field(default_factory=dict)  # fuel -> $/MWh of fuel
    non_fuel_om_adder: bool = False          # 24
    load_shedding_cost: float = 50000.0      # 25 $/MWh
    curtailment_cost: float = 20.0           # 26 $/MWh
    discount_rate: Optional[float] = None    # 27 None: the region's
    # F. Storage
    water_storage: str = "reservoir"         # 29 reservoir | skip
    # G. Policies
    co2_cap: str = "strictest"               # 30 strictest | first | off | value
    co2_cap_value: Optional[float] = None    #    t/yr when co2_cap is "value"
    co2_violation_price: float = 500.0       #    $/t over the cap
    co2_emission: Optional[str] = None       # 31 the EMISSION that is CO2; None: detected
    target_re_penetration: Optional[float] = None  # 32 None: the model's last-year target
    min_annual_increment: float = 0.0
    max_annual_increment: float = 1.0
    reserve_margin: str = "largest"          # 33 largest | first
    investment_limits: str = "constraints"   # 34 constraints | off
    capacity_limits: str = "model"           # 35 model | off
    max_annual_investment: Optional[float] = 20e9  # 37 None: no budget
    max_curtailment_ratio: float = 0.05
    reserve_static_ratio: float = 0.15
    inertia: str = "off"                     #    off | typical
    investment_zones: int = 0

    CHOICES = {
        "regions": ("systems", "one_system"),
        "energy_unit": tuple(ENERGY_UNITS),
        "currency_unit": tuple(CURRENCY_UNITS),
        "emission_unit": tuple(EMISSION_UNITS),
        "timeslices": ("structure", "hour_map"),
        "missing_years": ("interpolate", "repeat"),
        "yearly_costs": ("first", "mean"),
        "price_growth": ("fitted", "none"),
        "line_model": ("link", "ac"),
        "line_losses": ("efficiency", "none"),
        "downstream_plants": ("upstream", "skip"),
        "corridor_cost": ("cheapest", "mean", "dearest"),
        "residual_capacity": ("tranches", "one_unit"),
        "mode": ("electric", "first"),
        "availability_factor": ("multiply", "ignore"),
        "accumulated_demand": ("flat", "skip"),
        "fuel_price": ("cheapest", "mean", "dearest", "user"),
        "water_storage": ("reservoir", "skip"),
        "co2_cap": ("strictest", "first", "off", "value"),
        "reserve_margin": ("largest", "first"),
        "investment_limits": ("constraints", "off"),
        "capacity_limits": ("model", "off"),
        "inertia": ("off", "typical"),
    }

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "OsemosysImportOptions":
        """Options from a mapping (an options file); unknown keys and values
        out of range are errors."""
        data = dict(data or {})
        names = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - names)
        if unknown:
            raise OsemosysImportError(
                "bad_options", f"Unknown import option(s): {', '.join(unknown)}.",
                f"Valid options: {', '.join(sorted(names))}.")
        # OSeMOSYS names are text; a YAML file reads seasons 1, 2, ... as numbers
        for key in ("season_starts", "fuel_prices", "technologies", "electric_links"):
            if isinstance(data.get(key), dict):
                data[key] = {str(k): v for k, v in data[key].items()}
        for key in ("region_list", "backstop"):
            if isinstance(data.get(key), list):
                data[key] = [str(v) for v in data[key]]
        opt = cls(**data)
        opt.validate()
        return opt

    def validate(self) -> None:
        def bad(key, why):
            raise OsemosysImportError("bad_options", f"Import option {key}: {why}.")

        for key, allowed in self.CHOICES.items():
            if getattr(self, key) not in allowed:
                bad(key, f"{getattr(self, key)!r} is not one of {', '.join(allowed)}")
        for key in ("max_curtailment_ratio", "reserve_static_ratio",
                    "min_annual_increment", "max_annual_increment"):
            if not 0.0 <= float(getattr(self, key)) <= 1.0:
                bad(key, "must be between 0 and 1")
        if self.target_re_penetration is not None and not 0.0 <= self.target_re_penetration <= 1.0:
            bad("target_re_penetration", "must be between 0 and 1")
        if self.discount_rate is not None and not 0.0 <= self.discount_rate < 1.0:
            bad("discount_rate", "must be between 0 and 1")
        if self.unlimited_factor <= 0:
            bad("unlimited_factor", "must be positive")
        if self.investment_zones < 0:
            bad("investment_zones", "must not be negative")
        if self.load_shedding_cost <= 0:
            bad("load_shedding_cost", "must be positive")
        for key in ("curtailment_cost", "co2_violation_price"):
            if float(getattr(self, key)) < 0:
                bad(key, "must not be negative")
        if self.co2_cap == "value" and (self.co2_cap_value is None or self.co2_cap_value < 0):
            bad("co2_cap_value", "a non-negative t/yr is needed when co2_cap is 'value'")
        if self.timeslices == "hour_map" and not self.hour_map:
            bad("hour_map", "a CSV file is needed when timeslices is 'hour_map'")
        if (self.first_year is not None and self.last_year is not None
                and self.last_year < self.first_year):
            bad("last_year", "is before first_year")
        for tech, how in (self.electric_links or {}).items():
            if how not in ("line", "stage"):
                bad("electric_links", f"{tech!r} must be 'line' or 'stage'")
        for tech, spec in (self.technologies or {}).items():
            if not isinstance(spec, dict) or spec.get("type") not in ("Renewable", "Non-renewable"):
                bad("technologies", f"{tech!r} needs a type, Renewable or Non-renewable")
            if not str(spec.get("fuel") or "").strip():
                bad("technologies", f"{tech!r} needs a fuel")
        for season, day in (self.season_starts or {}).items():
            try:
                _day_of_year(str(day))
            except ValueError:
                bad("season_starts", f"{season!r}: {day!r} is not a DD/MM date")
        for fuel, price in (self.fuel_prices or {}).items():
            try:
                float(price)
            except (TypeError, ValueError):
                bad("fuel_prices", f"{fuel!r}: {price!r} is not a number")


def load_options(path: Union[str, Path]) -> OsemosysImportOptions:
    """The options of a YAML or JSON file."""
    import yaml

    p = Path(path)
    if not p.is_file():
        raise OsemosysImportError("missing_file", f"No options file at {p}.")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise OsemosysImportError("bad_options", f"{p.name} is not YAML or JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise OsemosysImportError("bad_options", f"{p.name} must hold a mapping of options.")
    return OsemosysImportOptions.from_dict(data)


def _day_of_year(day: str) -> int:
    """0-based day of a "DD/MM" date in a 365-day year."""
    d, m = (int(x) for x in str(day).strip().split("/"))
    starts = np.cumsum([0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30])
    lengths = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    if not (1 <= m <= 12 and 1 <= d <= lengths[m - 1]):
        raise ValueError(day)
    return int(starts[m - 1]) + d - 1


# ── Report ────────────────────────────────────────────────────────────


@dataclass
class OsemosysImportReport:
    """What :func:`import_osemosys` made of a model."""

    source: str
    dest: str = ""
    systems: list = field(default_factory=list)
    years: list = field(default_factory=list)       # [first, last]
    hours: int = 0                                  # hours written per series
    date_start: str = ""
    timeslices: str = ""                            # structure | hour_map | blocks
    discount_rates: dict = field(default_factory=dict)
    units: dict = field(default_factory=dict)
    created: dict = field(default_factory=dict)
    technologies: dict = field(default_factory=dict)
    not_imported: list[ImportNote] = field(default_factory=list)
    approximated: list[ImportNote] = field(default_factory=list)
    settings: list[dict] = field(default_factory=list)
    options: dict = field(default_factory=dict)
    run: str = ""

    def skip(self, component: str, name: str, code: str, message: str) -> None:
        self.not_imported.append(ImportNote(component, str(name), code, message))

    def approx(self, component: str, name: str, code: str, message: str) -> None:
        self.approximated.append(ImportNote(component, str(name), code, message))

    def to_dict(self) -> dict:
        return asdict(self)


# ── Reading ───────────────────────────────────────────────────────────


def standard_config() -> Path:
    """otoole's parameter list of OSeMOSYS (the one it ships)."""
    from importlib.resources import files

    return Path(str(files("otoole") / "preprocess" / "config.yaml"))


def source_format(source: Union[str, Path]) -> str:
    """otoole's name of the format at *source*: a folder is CSV, a
    workbook Excel, anything else a MathProg data file."""
    p = Path(source)
    if p.is_dir():
        return "csv"
    if p.suffix.lower() in (".xlsx", ".xls", ".xlsm"):
        return "excel"
    return "datafile"


class _Data:
    """otoole's tables of a model with OSeMOSYS's defaults.

    Members of a set are strings; a year is an int. A parameter is a
    mapping from its index (every index but the year, as strings) to its
    value, or to ``{year: value}`` when it has a year."""

    def __init__(self, data: dict, defaults: dict, config: dict):
        self.raw = data
        self.defaults = defaults
        self.config = config
        self._sets: dict[str, list[str]] = {}
        self._params: dict[str, dict] = {}

    def members(self, name: str) -> list[str]:
        if name not in self._sets:
            df = self.raw.get(name)
            vals = [] if df is None or not len(df) else list(df["VALUE"])
            out = [str(int(v)) if isinstance(v, float) and float(v).is_integer() else str(v)
                   for v in vals]
            if out and all(v.lstrip("-").isdigit() for v in out):
                out = sorted(out, key=int)
            self._sets[name] = list(dict.fromkeys(out))
        return self._sets[name]

    def years(self) -> list[int]:
        return sorted(int(y) for y in self.members("YEAR"))

    def given(self, name: str) -> bool:
        df = self.raw.get(name)
        return df is not None and len(df) > 0

    def default(self, name: str) -> float:
        v = self.defaults.get(name, self.config.get(name, {}).get("default", 0))
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    def param(self, name: str) -> dict:
        if name in self._params:
            return self._params[name]
        out: dict = {}
        df = self.raw.get(name)
        if df is not None and len(df):
            names = list(df.index.names)
            flat = df.reset_index()
            has_year = "YEAR" in names
            others = [n for n in names if n != "YEAR"]
            cols = [flat[n].tolist() for n in others]
            vals = flat["VALUE"].astype(float).tolist()
            years = flat["YEAR"].astype(int).tolist() if has_year else None
            for i, v in enumerate(vals):
                key = tuple(_str(c[i]) for c in cols)
                if has_year:
                    out.setdefault(key, {})[years[i]] = v
                else:
                    out[key] = v
        self._params[name] = out
        return out


def _str(v) -> str:
    if isinstance(v, float) and float(v).is_integer():
        return str(int(v))
    return str(v)


def read_model(source: Union[str, Path], config: Union[str, Path, None] = None) -> _Data:
    """The model at *source* as otoole reads it, with the parameter list
    *config* (otoole's YAML; None: OSeMOSYS's standard one)."""
    import logging

    import yaml

    p = Path(source)
    if not p.exists():
        raise OsemosysImportError("missing_file", f"No model at {p}.",
                                  "Give a MathProg data file, a CSV folder or an Excel workbook.")
    cfg_path = Path(config) if config else standard_config()
    if not cfg_path.is_file():
        raise OsemosysImportError("missing_file", f"No otoole configuration at {cfg_path}.")
    try:
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise OsemosysImportError("bad_config", f"{cfg_path.name} is not YAML: {exc}") from exc
    try:
        from otoole.convert import read
    except ImportError as exc:  # pragma: no cover - otoole is a dependency
        raise OsemosysImportError("missing_dependency", "otoole is not installed.",
                                  "pip install otoole") from exc
    # otoole reports every column's type, partly on the root logger
    # (otoole.preprocess.longify_data): keep only its errors
    import otoole

    package = str(Path(otoole.__file__).parent)

    def quiet(record: logging.LogRecord) -> bool:
        return record.levelno >= logging.ERROR or not record.pathname.startswith(package)

    otoole_log, root = logging.getLogger("otoole"), logging.getLogger()
    level = otoole_log.level
    otoole_log.setLevel(logging.ERROR)
    root.addFilter(quiet)
    try:
        data, defaults = read(str(cfg_path), source_format(p), str(p))
    except Exception as exc:
        raise OsemosysImportError(
            "unreadable", f"otoole could not read {p.name}: {exc}",
            "Check the format, or give the model's own otoole configuration (option config).") from exc
    finally:
        otoole_log.setLevel(level)
        root.removeFilter(quiet)
    d = _Data(data, defaults or {}, cfg)
    if not d.members("REGION") or not d.years() or not d.members("TECHNOLOGY"):
        raise OsemosysImportError("empty", f"{p.name} has no regions, years or technologies.")
    return d


# ── The horizon and the hours ─────────────────────────────────────────


class _Source:
    """A model's values over the imported horizon."""

    def __init__(self, data: _Data, opt: OsemosysImportOptions, report: OsemosysImportReport):
        self.d = data
        self.opt = opt
        self.r = report
        model_years = data.years()
        first = opt.first_year if opt.first_year is not None else model_years[0]
        last = opt.last_year if opt.last_year is not None else model_years[-1]
        if first not in model_years or last not in model_years:
            raise OsemosysImportError(
                "bad_options", f"The horizon {first}-{last} is not within the model's years.",
                f"Years of the model: {model_years[0]}-{model_years[-1]}.")
        self.model_years = [y for y in model_years if first <= y <= last]
        self.years = list(range(first, last + 1))
        self.n = len(self.years)
        gaps = sorted(set(self.years) - set(self.model_years))
        if gaps:
            how = "interpolated" if opt.missing_years == "interpolate" else "the previous year's"
            report.approx("Model", "", "missing_years",
                          f"The model has no year {_years_text(gaps)}; their values are {how}.")
        self.e_mwh = ENERGY_UNITS[opt.energy_unit]
        self.cur = CURRENCY_UNITS[opt.currency_unit]
        self.emis = EMISSION_UNITS[opt.emission_unit]

    def yearly(self, name: str, *key) -> np.ndarray:
        """Values over the horizon (the default where the model gives none)."""
        by_year = self.d.param(name).get(tuple(str(k) for k in key))
        dflt = self.d.default(name)
        if not by_year:
            return np.full(self.n, dflt)
        known = np.array([by_year.get(y, dflt) for y in self.model_years], dtype=float)
        if len(self.model_years) == self.n:
            return known
        xs = np.array(self.model_years, dtype=float)
        if self.opt.missing_years == "interpolate":
            return np.interp(np.array(self.years, dtype=float), xs, known)
        pos = np.searchsorted(xs, np.array(self.years, dtype=float), side="right") - 1
        return known[np.clip(pos, 0, len(known) - 1)]

    def value(self, name: str, *key) -> float:
        """A parameter without a year."""
        return float(self.d.param(name).get(tuple(str(k) for k in key), self.d.default(name)))

    def one(self, arr: np.ndarray) -> float:
        """Point 9: one number for a yearly cost."""
        return float(arr[0] if self.opt.yearly_costs == "first" else np.mean(arr))


def _years_text(years: list[int]) -> str:
    if len(years) > 6:
        return f"{years[0]}-{years[-1]} ({len(years)} years)"
    return ", ".join(str(y) for y in years)


class _Clock:
    """Point 5: the timeslice of every hour of each year."""

    def __init__(self, src: _Source):
        self.src = src
        d, opt, r = src.d, src.opt, src.r
        self.ts = d.members("TIMESLICE")
        if not self.ts:
            raise OsemosysImportError("no_timeslices", "The model has no timeslices.")
        self.pos = {t: i for i, t in enumerate(self.ts)}
        self.ys = np.array([src.yearly("YearSplit", t) for t in self.ts])  # (ts, years)
        total = self.ys.sum(axis=0)
        if np.any(np.abs(total - 1.0) > 1e-3):
            r.approx("Model", "", "year_split_sum",
                     f"YearSplit adds up to {total.min():.4g}-{total.max():.4g}, not 1; the hours "
                     "of the year are shared in its proportions.")
        self._cache: dict = {}
        self.how = "blocks"
        self.map_file: Optional[np.ndarray] = None
        if opt.timeslices == "hour_map":
            self.map_file = self._read_map(opt.hour_map)
            self.how = "hour_map"
        else:
            self.triple = self._structure()
            if self.triple is not None:
                self.how = "structure"
            else:
                r.approx("Model", "", "no_structure",
                         "The timeslices do not map one to one onto seasons, daytypes and "
                         "daily brackets; each timeslice is one block of the year, in the order "
                         "of the TIMESLICE set (give hour_map to place them).")
        r.timeslices = self.how
        idx, counts = self.hours(0)
        want = self.ys[:, 0] / max(self.ys[:, 0].sum(), 1e-12) * HOURS
        off = np.abs(counts - want)
        worst = int(np.argmax(off))
        if off[worst] > max(1.0, 0.05 * want[worst]):
            r.approx("TIMESLICE", self.ts[worst], "timeslice_hours",
                     f"{counts[worst]} h in the first year, YearSplit asks {want[worst]:.1f} h; "
                     "its energy is kept.")
        for i in np.where((counts == 0) & (self.ys[:, 0] > 0))[0]:
            r.skip("TIMESLICE", self.ts[i], "timeslice_without_hours",
                   "Shorter than an hour: it gets no hour, and its demand is left out.")

    def _read_map(self, path) -> np.ndarray:
        p = Path(str(path))
        if not p.is_file():
            raise OsemosysImportError("missing_file", f"No hour map at {p}.")
        vals = [line.split(",")[0].strip().strip('"') for line in
                p.read_text(encoding="utf-8").splitlines() if line.strip()]
        if vals and vals[0] not in self.pos:
            vals = vals[1:]                     # a header
        if len(vals) != HOURS:
            raise OsemosysImportError("bad_hour_map", f"{p.name} has {len(vals)} rows; it needs "
                                      f"{HOURS}, one timeslice per hour.")
        unknown = sorted(set(vals) - set(self.pos))
        if unknown:
            raise OsemosysImportError("bad_hour_map", f"{p.name} names timeslices the model "
                                      f"does not have: {', '.join(unknown[:5])}.")
        return np.array([self.pos[v] for v in vals], dtype=int)

    def _structure(self) -> Optional[dict]:
        """(season, daytype, bracket) of each timeslice, or None when the
        model's maps do not give exactly one of each to every timeslice, or
        give two timeslices the same three."""
        d = self.src.d

        def member_of(param: str, set_name: str) -> Optional[dict]:
            members = d.members(set_name) or ["1"]
            table = d.param(param)
            out = {}
            for t in self.ts:
                hits = [m for m in members if table.get((t, m), 0.0) > 0.5]
                if not hits and len(members) == 1:
                    hits = members
                if len(hits) != 1:
                    return None
                out[t] = hits[0]
            return out

        ls = member_of("Conversionls", "SEASON")
        ld = member_of("Conversionld", "DAYTYPE")
        lh = member_of("Conversionlh", "DAILYTIMEBRACKET")
        if ls is None or ld is None or lh is None:
            return None
        triple = {t: (ls[t], ld[t], lh[t]) for t in self.ts}
        if len(set(triple.values())) != len(self.ts):
            return None
        self.seasons = d.members("SEASON") or ["1"]
        self.daytypes = d.members("DAYTYPE") or ["1"]
        self.brackets = d.members("DAILYTIMEBRACKET") or ["1"]
        return triple

    def hours(self, k: int) -> tuple[np.ndarray, np.ndarray]:
        """The timeslice index of each hour of horizon year *k* and the hours
        of each timeslice."""
        if self.map_file is not None:
            idx = self.map_file
        else:
            ys = self.ys[:, k]
            key = tuple(np.round(ys, 9))
            if key not in self._cache:
                self._cache[key] = (self._structured(ys) if self.how == "structure"
                                    else self._blocks(ys))
            idx = self._cache[key]
        return idx, np.bincount(idx, minlength=len(self.ts))

    def _blocks(self, ys: np.ndarray) -> np.ndarray:
        bounds = np.rint(HOURS * np.cumsum(ys) / max(ys.sum(), 1e-12)).astype(int)
        idx = np.searchsorted(bounds, np.arange(HOURS), side="right")
        return np.minimum(idx, len(self.ts) - 1)

    def _season_hours(self, share: dict) -> dict:
        """The hours of the year of each season (point 6): from the user's
        dates, else one after another from 1 January, each as many whole
        days as its share of the year."""
        starts = self.src.opt.season_starts or {}
        out = {}
        if starts:
            order = sorted(((_day_of_year(str(starts[s])) * 24, s) for s in self.seasons
                            if s in starts), key=lambda x: x[0])
            missing = [s for s in self.seasons if s not in starts and share[s] > 0]
            if missing:
                raise OsemosysImportError(
                    "bad_options", f"season_starts gives no date to season(s) {', '.join(missing)}.")
            for i, (h0, s) in enumerate(order):
                h1 = order[(i + 1) % len(order)][0]
                span = (h1 - h0) % HOURS or HOURS
                out[s] = (h0 + np.arange(span)) % HOURS
            return out
        total = sum(share.values()) or 1.0
        acc, prev = 0.0, 0
        for s in self.seasons:
            acc += share[s] / total
            end = int(round(HOURS // 24 * acc)) * 24      # whole days: none split
            out[s] = np.arange(prev, end)
            prev = end
        return out

    def _structured(self, ys: np.ndarray) -> np.ndarray:
        trip = self.triple
        ts_of = {v: self.pos[t] for t, v in trip.items()}
        share_s = {s: 0.0 for s in self.seasons}
        share_sd: dict = {}
        share_sdb: dict = {}
        for t, (s, dd, b) in trip.items():
            v = float(ys[self.pos[t]])
            share_s[s] += v
            share_sd[(s, dd)] = share_sd.get((s, dd), 0.0) + v
            share_sdb[(s, dd, b)] = share_sdb.get((s, dd, b), 0.0) + v
        idx = np.zeros(HOURS, dtype=int)
        for s, hrs in self._season_hours(share_s).items():
            if not len(hrs) or share_s[s] <= 0:
                continue
            days = list(dict.fromkeys((hrs // 24).tolist()))
            q = np.array([share_sd.get((s, dd), 0.0) for dd in self.daytypes]) / share_s[s]
            kinds = _spread(len(days), q)
            bounds = {}
            for j, dd in enumerate(self.daytypes):
                tot = share_sd.get((s, dd), 0.0)
                if tot <= 0:
                    continue
                bs = [b for b in self.brackets if share_sdb.get((s, dd, b), 0.0) > 0]
                cum = np.cumsum([share_sdb[(s, dd, b)] / tot for b in bs])
                bounds[j] = (bs, np.rint(24 * cum).astype(int))
            day_of = hrs // 24
            for day, j in zip(days, kinds):
                bs, cum = bounds[j]
                sel = hrs[day_of == day]
                pick = np.minimum(np.searchsorted(cum, sel % 24, side="right"), len(bs) - 1)
                idx[sel] = [ts_of[(s, self.daytypes[j], bs[p])] for p in pick]
        return idx


def _spread(n: int, shares: np.ndarray) -> list[int]:
    """*n* days shared among kinds in proportion to *shares*, each kind's
    days spread evenly (error diffusion)."""
    shares = np.asarray(shares, dtype=float)
    shares = shares / shares.sum() if shares.sum() > 0 else np.full(len(shares), 1 / len(shares))
    acc = np.zeros(len(shares))
    out = []
    for _ in range(n):
        acc += shares
        j = int(np.argmax(acc))
        acc[j] -= 1.0
        out.append(j)
    return out


# ── What each technology is ───────────────────────────────────────────


@dataclass
class _Tech:
    """A technology of one region, as the importer reads it."""

    name: str
    region: str
    role: str = "other"     # generator | line | stage | storage | consumer | supply | backstop | other
    mode: str = ""
    out_fuel: str = ""
    oar: float = 0.0        # electricity per unit of activity
    inputs: dict = field(default_factory=dict)  # fuel -> per unit of activity
    note: str = ""


class _Region:
    """One region: its electricity fuels, nodes and technologies."""

    def __init__(self, src: _Source, region: str):
        self.src = src
        self.name = region
        d = src.d
        self.y0 = src.model_years[0]
        self.techs_all = d.members("TECHNOLOGY")
        self.iar = self._ratios("InputActivityRatio")
        self.oar = self._ratios("OutputActivityRatio")
        self.to_sto = self._storage_map("TechnologyToStorage")
        self.from_sto = self._storage_map("TechnologyFromStorage")
        self.fuels = d.members("FUEL")
        self.elec = self._electricity()
        self.techs: dict[str, _Tech] = {t: _Tech(t, region) for t in self.techs_all}
        self._classify()
        self.groups, self.group_of, self.gross = self._nodes()

    # -- the model's ratios at the first year --------------------------

    def _ratios(self, name: str) -> dict:
        """tech -> mode -> fuel -> value (non-zero, first imported year)."""
        out: dict = {}
        for key, by_year in self.src.d.param(name).items():
            r, t, f, m = key
            if r != self.name:
                continue
            v = by_year.get(self.y0, 0.0)
            if v:
                out.setdefault(t, {}).setdefault(m, {})[f] = v
        return out

    def _storage_map(self, name: str) -> dict:
        """tech -> mode -> storage -> value (non-zero)."""
        out: dict = {}
        for (r, t, s, m), v in self.src.d.param(name).items():
            if r == self.name and v:
                out.setdefault(t, {}).setdefault(m, {})[s] = v
        return out

    def cost(self, name: str, *key) -> np.ndarray:
        return self.src.yearly(name, self.name, *key)

    def cta(self, tech: str) -> float:
        return self.src.value("CapacityToActivityUnit", self.name, tech)

    def mw_per_cap(self, tech: str) -> float:
        """MW of one capacity unit of *tech*."""
        return self.cta(tech) * self.src.e_mwh / HOURS

    # -- electricity fuels ---------------------------------------------

    def demand_fuels(self) -> list[str]:
        sad = self.src.d.param("SpecifiedAnnualDemand")
        return [f for f in self.fuels
                if any(v > 0 for y, v in sad.get((self.name, f), {}).items()
                       if y in self.src.model_years)]

    def _electricity(self) -> set:
        """Point 3: the user's list, else the demand fuels and what feeds
        them through electricity-to-electricity technologies."""
        if self.src.opt.electricity_fuels:
            return {f for f in self.src.opt.electricity_fuels if f in self.fuels}
        elec = set(self.demand_fuels())
        grew = True
        while grew:
            grew = False
            for t, modes in self.oar.items():
                for m, outs in modes.items():
                    ins = self.iar.get(t, {}).get(m, {})
                    if len(ins) != 1 or not outs or not set(outs) <= elec:
                        continue
                    (x, iv), = ins.items()
                    if x in elec or t in self.to_sto or t in self.from_sto:
                        continue
                    if max(outs.values()) / iv >= STAGE_MIN_EFFICIENCY:
                        elec.add(x)
                        grew = True
        return elec

    # -- roles ---------------------------------------------------------

    def _modes(self, t: str) -> list[str]:
        return sorted(set(self.iar.get(t, {})) | set(self.oar.get(t, {})),
                      key=lambda m: (len(m), m))

    def _classify(self) -> None:
        opt = self.src.opt
        elec = self.elec
        for t, tech in self.techs.items():
            modes = self._modes(t)
            if not modes:
                tech.role, tech.note = "other", "no activity ratios"
                continue
            if t in self.to_sto or t in self.from_sto:
                tech.role = "storage"
                continue
            ee = []
            for m in modes:
                ins = set(self.iar.get(t, {}).get(m, {})) & elec
                outs = set(self.oar.get(t, {}).get(m, {})) & elec
                if ins and outs:
                    ee.append((m, ins, outs))
            if ee:
                pairs = {(min(i), min(o)) for _, i, o in ee}
                two_way = any((b, a) in pairs for a, b in pairs if a != b)
                how = opt.electric_links.get(t) or ("line" if two_way else "stage")
                tech.role = how
                m, ins, outs = ee[0]
                tech.mode = m
                tech.inputs = {min(ins): self.iar[t][m][min(ins)]}
                tech.out_fuel = min(outs)
                tech.oar = self.oar[t][m][min(outs)]
                continue
            out_el = {m: outs for m in modes
                      if (outs := {f: v for f, v in self.oar.get(t, {}).get(m, {}).items()
                                   if f in elec})}
            if out_el:
                tech.role = "backstop" if t in opt.backstop else "generator"
                m = self._pick_mode(t, sorted(out_el, key=lambda m: (len(m), m)))
                tech.mode = m
                outs = out_el[m]
                tech.out_fuel = max(outs, key=outs.get)
                tech.oar = outs[tech.out_fuel]
                tech.inputs = dict(self.iar.get(t, {}).get(m, {}))
                continue
            if any(set(self.iar.get(t, {}).get(m, {})) & elec for m in modes):
                tech.role = "consumer"
                continue
            produced = {f for m in modes for f in self.oar.get(t, {}).get(m, {})}
            tech.role = "supply" if produced else "other"

    def _pick_mode(self, t: str, modes: list[str]) -> str:
        """Point 19: the cheapest mode producing electricity, or the first."""
        if self.src.opt.mode == "first" or len(modes) == 1:
            return modes[0]
        return min(modes, key=lambda m: self.cost("VariableCost", t, m)[0])

    # -- nodes ---------------------------------------------------------

    def _nodes(self):
        """Groups of electricity fuels joined by loss stages, each fuel's
        group and the factor its demand is divided by (its gross-up)."""
        parent = {f: f for f in self.elec}

        def find(f):
            while parent[f] != f:
                parent[f] = parent[parent[f]]
                f = parent[f]
            return f

        edges = []
        for tech in self.techs.values():
            if tech.role == "stage":
                (x, iv), = tech.inputs.items()
                y = tech.out_fuel
                if x in parent and y in parent:
                    parent[find(x)] = find(y)
                    edges.append((x, y, tech.oar / iv))
        groups: dict[str, list[str]] = {}
        for f in sorted(self.elec):
            groups.setdefault(find(f), []).append(f)
        gross = {}
        incoming = {y for _, y, _ in edges}
        out_ordered = []
        group_of = {}
        for members in groups.values():
            roots = [f for f in members if f not in incoming] or [members[0]]
            for f in roots:
                gross[f] = 1.0
            queue = list(roots)
            while queue:
                x = queue.pop(0)
                for a, b, eff in edges:
                    if a == x and b not in gross:
                        gross[b] = gross[x] / max(eff, 1e-9)
                        queue.append(b)
            for f in members:
                gross.setdefault(f, 1.0)
            name = roots[0]
            out_ordered.append((name, members))
        for k, (_, members) in enumerate(out_ordered):
            for f in members:
                group_of[f] = k
        return out_ordered, group_of, gross


# ── Fuel prices and emissions ─────────────────────────────────────────


class _Fuels:
    """Point 23 and 31: the price (model currency per unit) and the CO2
    (emission unit per unit) of each fuel of a region, by year, from the
    technologies that supply it."""

    def __init__(self, reg: _Region, co2: Optional[str]):
        self.reg = reg
        self.co2 = co2
        self._memo: dict = {}

    def price_and_co2(self, fuel: str, depth: int = 0) -> tuple[np.ndarray, np.ndarray, list]:
        """(price by year, CO2 by year, supplying technologies)."""
        if fuel in self._memo:
            return self._memo[fuel]
        reg, n = self.reg, self.reg.src.n
        zero = (np.zeros(n), np.zeros(n), [])
        if depth > 6 or fuel in reg.elec:
            return zero
        self._memo[fuel] = zero          # cycles count nothing
        offers = []
        for t, modes in reg.oar.items():
            tech = reg.techs.get(t)
            if tech is None or tech.role in ("storage", "line", "stage"):
                continue
            best = None
            for m, outs in modes.items():
                out = outs.get(fuel, 0.0)
                if out <= 0:
                    continue
                vc = reg.cost("VariableCost", t, m)
                if vc[0] >= DISABLED_COST:
                    continue
                ins = reg.iar.get(t, {}).get(m, {})
                if set(ins) & reg.elec:
                    continue
                price = vc.copy()
                co2 = (reg.cost("EmissionActivityRatio", t, self.co2, m) if self.co2
                       else np.zeros(n))
                for x, iv in ins.items():
                    p, c, _ = self.price_and_co2(x, depth + 1)
                    price = price + iv * p
                    co2 = co2 + iv * c
                offer = (price / out, co2 / out, t)
                if best is None or offer[0][0] < best[0][0]:
                    best = offer
            if best is not None:
                offers.append(best)
        if not offers:
            return zero
        how = reg.src.opt.fuel_price
        if how == "dearest":
            pick = [max(offers, key=lambda o: o[0][0])]
        elif how == "mean":
            pick = offers
        else:
            pick = [min(offers, key=lambda o: o[0][0])]
        out = (np.mean([o[0] for o in pick], axis=0), np.mean([o[1] for o in pick], axis=0),
               [o[2] for o in offers])
        self._memo[fuel] = out
        return out


# ── The import ────────────────────────────────────────────────────────


def _kind_fuel(opt: OsemosysImportOptions, reg: _Region, tech: _Tech,
               co2_per_mwh: float) -> tuple[str, str]:
    """Point 16: the ESFEX type and fuel of a technology: the user's, else
    renewable when RE-tagged or without an input fuel (nuclear apart),
    and non-renewable when it emits or burns a fuel."""
    spec = (opt.technologies or {}).get(tech.name)
    if spec:
        return spec["type"], str(spec["fuel"])
    main = max(tech.inputs, key=tech.inputs.get) if tech.inputs else None
    tagged = reg.cost("RETagTechnology", tech.name)[0] > 0
    if co2_per_mwh > 0 or (main is None and (_nuclear(tech.name) or _backstop_like(reg, tech))):
        return "Non-renewable", main or tech.name
    if tagged or main is None:
        return "Renewable", _vre_fuel(main or tech.name) or _vre_fuel(tech.name) or (main or tech.name)
    vre = _vre_fuel(main)
    if vre:
        return "Renewable", vre
    return "Non-renewable", main


def _gen_data(src: _Source, reg: _Region, tech: _Tech, fuels: "_Fuels", co2: Optional[str],
              report: OsemosysImportReport) -> dict:
    """Costs ($/MWh, $/MW), efficiency, emissions, type and fuel of a
    technology producing electricity."""
    opt, t, m = src.opt, tech.name, tech.mode
    e = src.e_mwh
    fuel_cost = np.zeros(src.n)
    co2_act = (reg.cost("EmissionActivityRatio", t, co2, m) if co2 else np.zeros(src.n)).copy()
    for x, iv in tech.inputs.items():
        if x in opt.fuel_prices:
            p = np.full(src.n, float(opt.fuel_prices[x]) * e / src.cur)
        elif opt.fuel_price == "user":
            p = np.zeros(src.n)
            report.approx("FUEL", x, "no_user_price",
                          "fuel_price is 'user' but fuel_prices gives it no price; it costs 0.")
        else:
            p, c, offers = fuels.price_and_co2(x)
            co2_act = co2_act + iv * c
            if not offers and x not in reg.elec:
                report.approx("FUEL", x, "fuel_without_price",
                              "No technology supplies it at a price; it costs 0.")
        fuel_cost = fuel_cost + iv * p
    per = src.cur / (tech.oar * e)            # $ per MWh of electricity
    vom = reg.cost("VariableCost", t, m) * per
    fuel = fuel_cost * per
    t_per_mwh = float(co2_act[0]) * src.emis / (tech.oar * e)
    kind, fuel_name = _kind_fuel(opt, reg, tech, t_per_mwh)
    main = max(tech.inputs, key=tech.inputs.get) if tech.inputs else None
    eff = (tech.oar / tech.inputs[main]) if main else 1.0
    if eff > 1.0:
        report.approx("TECHNOLOGY", t, "efficiency_above_one",
                      f"Output per input {eff:.4g}; ESFEX's efficiency is 1.")
        eff = 1.0
    mw = reg.mw_per_cap(t) * tech.oar        # MW of electricity per capacity unit
    vre = fuel_name in VRE_FUELS
    growth = 0.0
    if (opt.price_growth == "fitted" and not vre and fuel[0] > 0 and fuel[-1] > 0
            and src.n > 1):
        growth = (fuel[-1] / fuel[0]) ** (1.0 / (src.n - 1)) - 1.0
        fuel_one = float(fuel[0])
    else:
        fuel_one = src.one(fuel)
    vom_one = src.one(vom)
    if kind == "Non-renewable" and main is None:
        # Without an input fuel its variable cost is its fuel (a backstop,
        # a plant whose fuel chain the model leaves out)
        fuel_one, vom_one = vom_one + fuel_one, 0.0
    return {
        "kind": kind, "fuel": fuel_name, "eff": eff, "mw": mw,
        "fuel_cost": 0.0 if vre else fuel_one, "growth": growth,
        "vom": vom_one + (src.one(fuel) if vre else 0.0),
        "fixed": src.one(reg.cost("FixedCost", t)) * src.cur / mw if mw else 0.0,
        "capex": src.one(reg.cost("CapitalCost", t)) * src.cur / mw if mw else 0.0,
        "life": max(1, int(round(src.value("OperationalLife", reg.name, t)))),
        "ef": t_per_mwh * eff,         # t per MWh of fuel
        "inertia": typical_inertia(fuel_name) if opt.inertia == "typical" else 0.0,
    }


def _backstop_like(reg: _Region, tech: _Tech) -> bool:
    """Point 21: a technology without an input fuel whose cost switches it
    off unless nothing else serves the demand (a backstop)."""
    return bool(not tech.inputs and (
        reg.cost("VariableCost", tech.name, tech.mode)[0] >= DISABLED_COST
        or reg.cost("CapitalCost", tech.name)[0] >= DISABLED_COST))


def _vre_fuel(name: str) -> Optional[str]:
    k = name.lower()
    if "solar" in k or k.startswith(("sol", "pv", "pwrsol", "pwrcsp")) or "pv" in k:
        return "Sun"
    if "wind" in k or k.startswith(("won", "wof", "wnd", "pwrwon", "pwrwof", "pwrwnd")):
        return "Wind"
    if "hydro" in k or "water" in k or k.startswith(("hyd", "ror", "riv", "pwrhyd")):
        return "Water"
    return None


def _nuclear(name: str) -> bool:
    k = name.lower()
    return "nuc" in k or "uran" in k or k.startswith("urn")


def _tranches(cap: np.ndarray, eps: float = 1e-9) -> list[tuple[float, int, int]]:
    """Point 18: a capacity trajectory as steps ``(MW, first year, last
    year)`` (1-based years of the horizon), each in service without a gap."""
    levels = sorted({0.0} | {float(v) for v in cap if v > eps})
    out: dict = {}
    for lo, hi in zip(levels[:-1], levels[1:]):
        on = cap >= hi - eps
        y = 0
        while y < len(cap):
            if on[y]:
                start = y
                while y < len(cap) and on[y]:
                    y += 1
                out[(start + 1, y)] = out.get((start + 1, y), 0.0) + (hi - lo)
            else:
                y += 1
    return sorted(((mw, a, b) for (a, b), mw in out.items()), key=lambda x: (x[1], -x[2]))


class _Importer:
    """Builds the Studio state and the base configuration of one system."""

    def __init__(self, src: _Source, clock: _Clock, regions: list[_Region], system: str,
                 report: OsemosysImportReport, folder: Path, progress: Progress,
                 co2: Optional[str]):
        from esfex.visualization.data.gui_model import GuiModel, GuiSystemState

        self.src = src
        self.clock = clock
        self.regions = regions
        self.system = system
        self.r = report
        self.opt = src.opt
        self.folder = folder
        self.say = progress or (lambda _t: None)
        self.co2 = co2
        self.model = GuiModel()
        self.model.load_state(GuiSystemState(name=system))
        self.state = self.model.state
        self.keys = _Names()
        self._file_names = _Names()
        self.rate = 0.05
        self.node_of: dict = {}          # (region, group index) -> node index
        self.bus_of: dict = {}           # node index -> bus id
        self.techs: dict[str, dict] = {}
        self.bat_techs: dict[str, dict] = {}
        self.fuels: dict[str, dict] = {}
        self.expandable: list[dict] = []
        self.fixed_branches: list[tuple] = []
        self.constraints: list = []
        self.peak = 0.0
        self.energy = 0.0
        self.profiles: dict = {}
        self.counts = {k: 0 for k in (
            "nodes", "generators", "reservoirs", "batteries", "lines", "dc_links",
            "technologies", "battery_technologies", "expandable_branches", "constraints",
            "outage_windows")}
        self.multi = len(regions) > 1
        self._user_demand = _read_columns(self.opt.demand_profiles, "demand_profiles")
        self._user_avail = _read_columns(self.opt.availability_profiles, "availability_profiles")

    # -- helpers -------------------------------------------------------

    def write(self, sub: str, stem: str, data, header=None) -> str:
        d = self.folder / self.system / sub
        d.mkdir(parents=True, exist_ok=True)
        name = self._file_names(stem, "profile") + ".csv"
        arr = np.asarray(data, dtype=float)
        if arr.ndim == 1:
            arr = arr[:, None]
        with open(d / name, "w", encoding="utf-8") as f:
            if header:
                f.write(",".join(str(h).replace(",", " ") for h in header) + "\n")
            np.savetxt(f, arr, fmt="%.6g", delimiter=",")
        return f"{self.system}/{sub}/{name}"

    def node_name(self, reg: _Region, k: int) -> str:
        name = reg.groups[k][0]
        return f"{reg.name}_{name}" if self.multi else name

    # -- nodes and demand ----------------------------------------------

    def nodes(self) -> None:
        from esfex.visualization.data.gui_model import GeoPoint

        self.say("Nodes and demand…")
        coords = _read_coordinates(self.opt.coordinates)
        total = sum(len(reg.groups) for reg in self.regions)
        ncol = max(1, math.ceil(math.sqrt(total)))
        i = 0
        demand_total = np.zeros(self.src.n * HOURS)
        for reg in self.regions:
            for k, (root, members) in enumerate(reg.groups):
                name = self.node_name(reg, k)
                idx = self.model.add_node(name=name)
                node = self.state.nodes[idx]
                if name in coords:
                    lat, lng = coords[name]
                elif root in coords and not self.multi:
                    lat, lng = coords[root]
                else:
                    lat, lng = -float(i // ncol), float(i % ncol)
                node.centroid_lat, node.centroid_lng = lat, lng
                d = self._demand(reg, members)
                load = bool(d.any())
                bid = self.model.add_bus(
                    parent_node=idx, name=name, voltage_kv=NOMINAL_KV, current_type="AC",
                    role="load" if load else "connection", demand_fraction=1.0 if load else 0.0,
                    latitude=lat, longitude=lng)
                self.node_of[(reg.name, k)] = idx
                self.bus_of[idx] = bid
                self.counts["nodes"] += 1
                if load:
                    node.demand.csv_path = self.write("demand", name, d)
                    node.demand.num_hours = len(d)
                    node.demand.peak_mw = float(d.max())
                    node.demand.total_mwh = float(d.sum())
                    demand_total += d
                if len(members) > 1:
                    stages = ", ".join(f"{f} (÷{reg.gross[f]:.4g})" for f in members
                                       if reg.gross[f] != 1.0)
                    self.r.approx("Node", name, "loss_stage",
                                  f"Fuels {', '.join(members)} joined by loss stages; the "
                                  f"demand after a stage is divided by its efficiency: {stages}.")
                i += 1
        if not demand_total.any():
            raise OsemosysImportError(
                "no_demand", f"System {self.system} has no electricity demand.",
                "Name the model's electricity fuels (option electricity_fuels).")
        years = demand_total.reshape(self.src.n, HOURS)
        self.peak = float(years.max())
        self.energy = float(years.sum(axis=1).max())
        lats = [nd.centroid_lat for nd in self.state.nodes]
        lngs = [nd.centroid_lng for nd in self.state.nodes]
        self.state.map_center = GeoPoint(float(np.mean(lats)), float(np.mean(lngs)))
        self.state.map_zoom = 5

    def _demand(self, reg: _Region, members: list[str]) -> np.ndarray:
        """The hourly demand (MW) of a node over the horizon."""
        src, clock = self.src, self.clock
        out = np.zeros(src.n * HOURS)
        for f in members:
            sad = src.yearly("SpecifiedAnnualDemand", reg.name, f)
            aad = src.yearly("AccumulatedAnnualDemand", reg.name, f)
            g = reg.gross[f]
            if aad.any():
                if self.opt.accumulated_demand == "flat":
                    self.r.approx("FUEL", f, "accumulated_demand",
                                  "AccumulatedAnnualDemand has no profile; it is spread evenly "
                                  "over the hours of each year.")
                else:
                    self.r.skip("FUEL", f, "accumulated_demand",
                                "AccumulatedAnnualDemand is left out.")
                    aad = np.zeros_like(aad)
            if not sad.any() and not aad.any():
                continue
            prof = np.array([src.yearly("SpecifiedDemandProfile", reg.name, f, t)
                             for t in clock.ts])           # (ts, years)
            sums = prof.sum(axis=0)
            if sad.any() and np.any(np.abs(sums[sad > 0] - 1.0) > 0.01):
                self.r.approx("FUEL", f, "demand_profile_sum",
                              f"SpecifiedDemandProfile adds up to {sums.min():.4g}-"
                              f"{sums.max():.4g}; the demand is OSeMOSYS's as it is.")
            user = self._user_demand.get(f)
            for k in range(src.n):
                idx, counts = clock.hours(k)
                energy = sad[k] * prof[:, k] * src.e_mwh            # MWh per timeslice
                if user is not None:
                    hourly = _shape(energy, idx, counts, user)
                else:
                    with np.errstate(divide="ignore", invalid="ignore"):
                        per_h = np.where(counts > 0, energy / np.maximum(counts, 1), 0.0)
                    hourly = per_h[idx]
                hourly = hourly + aad[k] * src.e_mwh / HOURS
                out[k * HOURS:(k + 1) * HOURS] += hourly * g
        return out

    # -- generators ----------------------------------------------------

    def availability(self, reg: _Region, t: str) -> Optional[np.ndarray]:
        """The hourly availability of *t* over the horizon (None: always 1)."""
        key = (reg.name, t)
        if key in self.profiles:
            return self.profiles[key]
        src, clock = self.src, self.clock
        cf = np.array([src.yearly("CapacityFactor", reg.name, t, ts) for ts in clock.ts])
        af = src.yearly("AvailabilityFactor", reg.name, t)
        if self.opt.availability_factor == "ignore":
            if np.any(af < 1.0):
                self.r.approx("TECHNOLOGY", t, "availability_factor",
                              "AvailabilityFactor is left out.")
            af = np.ones_like(af)
        elif np.any(af < 1.0):
            self.r.approx("TECHNOLOGY", t, "availability_factor",
                          "AvailabilityFactor limits OSeMOSYS's yearly output; ESFEX multiplies "
                          "every hour's availability by it.")
        user = self._user_avail.get(t)
        if np.all(cf == 1.0) and np.all(af == 1.0) and user is None:
            self.profiles[key] = None
            return None
        out = np.empty(src.n * HOURS)
        clipped = False
        for k in range(src.n):
            idx, counts = clock.hours(k)
            if user is not None:
                h = _shape_rate(cf[:, k], idx, counts, user)
                clipped |= bool((h > 1.0).any())
                h = np.clip(h, 0.0, 1.0)
            else:
                h = cf[idx, k]
            out[k * HOURS:(k + 1) * HOURS] = h * af[k]
        if clipped:
            self.r.approx("TECHNOLOGY", t, "profile_clipped",
                          "The user profile scaled to the timeslice's capacity factor passes 1 "
                          "in some hours; those hours are 1.")
        if (out > 1.0).any() or (out < 0.0).any():
            self.r.approx("TECHNOLOGY", t, "capacity_factor_range",
                          "Capacity factor outside 0-1; ESFEX clips it to 0-1.")
        self.profiles[key] = out
        return out

    def _fuel_key(self, fuel: str, ef: float, growth: float, tech: str) -> str:
        """Point 31: one ESFEX fuel per OSeMOSYS fuel, or per technology
        where the same fuel emits differently."""
        if fuel in VRE_FUELS:
            return fuel
        f = self.fuels.get(fuel)
        if f is None:
            self.fuels[fuel] = {"ef": ef, "growth": growth}
            return fuel
        if math.isclose(f["ef"], ef, rel_tol=1e-6, abs_tol=1e-9):
            return fuel
        key = f"{fuel}_{tech}"
        self.r.approx("TECHNOLOGY", tech, "own_fuel",
                      f"Emits {ef:.4g} t per MWh of {fuel}, other technologies {f['ef']:.4g}; "
                      f"it burns its own fuel {key!r}.")
        self.fuels[key] = {"ef": ef, "growth": growth}
        return key

    def generators(self) -> None:
        self.say("Technologies…")
        for reg in self.regions:
            fuels = _Fuels(reg, self.co2)
            for tech in reg.techs.values():
                if tech.role == "backstop":
                    self.r.skip("TECHNOLOGY", tech.name, "backstop",
                                "A backstop: ESFEX sheds load at its own cost instead, "
                                f"{self.opt.load_shedding_cost:g} $/MWh.")
                    continue
                if tech.role != "generator":
                    continue
                k = reg.group_of.get(tech.out_fuel)
                if k is None:
                    continue
                if reg.gross[tech.out_fuel] != 1.0:
                    if self.opt.downstream_plants == "skip":
                        self.r.skip("TECHNOLOGY", tech.name, "downstream_plant",
                                    f"Feeds {tech.out_fuel}, after a loss stage.")
                        continue
                    self.r.approx("TECHNOLOGY", tech.name, "downstream_plant",
                                  f"Feeds {tech.out_fuel}, after a loss stage; it counts as "
                                  "connected before the stage, without its loss.")
                self._generator(reg, tech, self.node_of[(reg.name, k)], fuels)

    def _report_tech(self, reg: _Region, tech: _Tech, **kw) -> None:
        self.r.technologies[f"{reg.name}/{tech.name}" if self.multi or len(
            self.r.systems) > 1 else tech.name] = dict(
                {"region": reg.name, "role": tech.role, "mode": tech.mode}, **kw)

    def _generator(self, reg: _Region, tech: _Tech, node: int, fuels: _Fuels) -> None:
        src, t = self.src, tech.name
        g = _gen_data(self.src, reg, tech, fuels, self.co2, self.r)
        fuel_key = self._fuel_key(g["fuel"], g["ef"], g["growth"], t)
        others = [m for m in reg._modes(t) if m != tech.mode and reg.oar.get(t, {}).get(m)]
        if others:
            self.r.approx("TECHNOLOGY", t, "other_modes",
                          f"ESFEX runs it in mode {tech.mode}; mode(s) {', '.join(others)} "
                          "are left out.")
        if src.d.param("CapacityOfOneTechnologyUnit").get((reg.name, t)):
            self.r.approx("TECHNOLOGY", t, "unit_size",
                          "CapacityOfOneTechnologyUnit is left out: ESFEX builds any size.")
        prof = self.availability(reg, t)
        residual = reg.cost("ResidualCapacity", t) * g["mw"]
        self._report_tech(reg, tech, type=g["kind"], fuel=fuel_key,
                          node=self.state.nodes[node].name)
        if residual.any():
            avail = self.write("availability", t, prof) if prof is not None else None
            self._units(reg, t, node, g, fuel_key, residual, avail)
        self._candidate(reg, tech, node, g, fuel_key, prof, residual)

    def _units(self, reg, t, node, g, fuel_key, residual, avail) -> None:
        src = self.src
        n = src.n
        if self.opt.residual_capacity == "one_unit":
            steps = [(float(residual[0]), 1, None)]
            if np.any(np.abs(residual - residual[0]) > 1e-6 * max(residual[0], 1.0)):
                self.r.approx("TECHNOLOGY", t, "residual_one_unit",
                              f"ResidualCapacity changes over the years; one unit of "
                              f"{residual[0]:.6g} MW with a {g['life']}-year life stands for it.")
        else:
            steps = _tranches(residual)
        bus = self.bus_of[node]
        for j, (mw, a, b) in enumerate(steps):
            if mw <= 0:
                continue
            key = self.keys(self._key(reg, t if len(steps) == 1 else f"{t}_{j + 1}"), "unit")
            if b is None:
                life, ends = g["life"], False
            else:
                ends = b < n
                life = b if ends else max(n, g["life"])
            self.model.add_generator_instance(
                key, key, g["kind"], fuel_key, bus=bus, rated_power=mw, min_power=0.0,
                life_time=int(life), initial_age=0, life_extension=False if ends else None,
                fuel_cost=g["fuel_cost"], maintenance_cost=g["vom"], fixed_cost=g["fixed"],
                eff_at_rated=g["eff"], eff_at_min=g["eff"], ramp_up=1.0, ramp_down=1.0,
                inertia=g["inertia"], availability_file=avail, current_type="AC",
                latitude=self.state.nodes[node].centroid_lat,
                longitude=self.state.nodes[node].centroid_lng)
            self.counts["generators"] += 1
            if a > 1:
                self._late(key, a, f"In service from {src.years[a - 1]} (ResidualCapacity)")

    def _late(self, key: str, first: int, label: str, element: str = "generator") -> None:
        """A unit OSeMOSYS has from year *first* on: out until then."""
        from esfex.visualization.data.gui_model import GuiOutageWindow

        self.state.outage_schedule.append(GuiOutageWindow(
            element_type=element, element_id=key, start_hour=0,
            end_hour=(first - 1) * HOURS, availability=0.0, label=label))
        self.counts["outage_windows"] += 1
        self.r.approx("TECHNOLOGY", key, "late_unit",
                      f"{label}: out of service until then (a scheduled interruption), with "
                      "its fixed O&M paid.")

    def _room(self, reg: _Region, t: str, residual: np.ndarray, mw: float,
              bound: float, what: str = "what alone covers the peak demand") -> float:
        """Points 34-35: what the master may build of *t* over the horizon
        (MW of activity): the last year's TotalAnnualMaxCapacity less the
        residual capacity, at most the yearly investment limits' sum; where
        OSeMOSYS sets no limit, *bound* x ``unlimited_factor``."""
        maxinv = reg.cost("TotalAnnualMaxCapacityInvestment", t)
        limits_on = self.opt.investment_limits == "constraints"
        if limits_on and np.all((maxinv >= 0) & (maxinv * mw <= 1e-9)):
            return 0.0
        room = math.inf
        if self.opt.capacity_limits == "model":
            maxcap = reg.cost("TotalAnnualMaxCapacity", t)
            if maxcap[-1] >= 0:
                room = max(0.0, maxcap[-1] * mw - residual[-1])
                if np.any(np.abs(maxcap - maxcap[-1]) > 1e-9):
                    self.r.approx("TECHNOLOGY", t, "capacity_limit_path",
                                  f"TotalAnnualMaxCapacity changes over the years; ESFEX limits "
                                  f"the build over the horizon to the last year's, {room:.6g} MW.")
        if limits_on and np.all(maxinv >= 0):
            room = min(room, float(maxinv.sum()) * mw)
        if not np.isfinite(room):
            room = bound * self.opt.unlimited_factor
            self.r.approx("TECHNOLOGY", t, "unlimited",
                          f"OSeMOSYS sets no limit; ESFEX takes {room:.6g} MW, {what}.")
        return room

    def _bound(self, prof: Optional[np.ndarray]) -> float:
        a = prof if prof is not None else np.ones(1)
        hi, mean = float(np.max(a)), float(np.mean(a))
        return max(self.peak / hi if hi > 0 else 0.0,
                   self.energy / (mean * HOURS) if mean > 0 else 0.0)

    def _key(self, reg: _Region, name: str) -> str:
        """A configuration key: the OSeMOSYS name, after the region's in a
        system of several regions."""
        return file_name_part(f"{reg.name}_{name}" if self.multi else name) or "x"

    def _candidate(self, reg, tech, node, g, fuel_key, prof, residual) -> None:
        t = tech.name
        room = self._room(reg, t, residual, g["mw"], self._bound(prof),
                          "what alone covers the peak demand or, at its mean availability, "
                          "the year's demand")
        if room <= 0:
            return
        key = self._key(reg, t)
        self.techs[key] = {"name": key, "type": g["kind"], "fuel": fuel_key, "life": g["life"],
                           "node": node, "cost": g["capex"], "max": room, "eff": g["eff"],
                           "fuel_cost": g["fuel_cost"], "vom": g["vom"], "fixed": g["fixed"],
                           "inertia": g["inertia"], "profile": prof}
        self._limits(reg, t, key, g["mw"], residual, room)

    def _limits(self, reg: _Region, t: str, key: str, mw: float, residual: np.ndarray,
                room: float) -> None:
        """Point 34: OSeMOSYS's yearly investment limits, and its minimum
        capacities above the residual one, as constraints of the master on
        the technology's yearly build (``tech_investment``)."""
        from esfex.visualization.data.gui_model import (
            GuiCustomConstraint,
            GuiCustomConstraintTerm,
        )

        src = self.src
        maxinv = reg.cost("TotalAnnualMaxCapacityInvestment", t) * mw
        mininv = reg.cost("TotalAnnualMinCapacityInvestment", t) * mw
        need = reg.cost("TotalAnnualMinCapacity", t) * mw - residual
        rows = []
        for k, y in enumerate(src.years):
            if 0 <= maxinv[k] < room - 1e-9:
                rows.append((f"osemosys_max_invest_{key}_{y}", "<=", maxinv[k], [y]))
            if mininv[k] > 1e-9:
                rows.append((f"osemosys_min_invest_{key}_{y}", ">=", mininv[k], [y]))
            if need[k] > 1e-6:
                rows.append((f"osemosys_min_capacity_{key}_{y}", ">=", need[k],
                             src.years[:k + 1]))
        if not rows:
            return
        if self.opt.investment_limits == "off":
            self.r.skip("TECHNOLOGY", t, "investment_limits",
                        f"Its {len(rows)} yearly investment limits are left out.")
            return
        for name, sense, rhs, years in rows:
            self.state.custom_constraints.append(GuiCustomConstraint(
                name=name, target="investment", sense=sense, rhs=float(rhs),
                terms=[GuiCustomConstraintTerm(variable="tech_investment",
                                               index=[int(y), key, "all"], coefficient=1.0)
                       for y in years]))
            self.counts["constraints"] += 1
        self.r.approx("TECHNOLOGY", t, "investment_limits",
                      f"{len(rows)} yearly investment limits are custom constraints of the "
                      "master, which name the years: run the whole horizon.")

    # -- storage -------------------------------------------------------

    def storage(self) -> None:
        self.say("Storage…")
        for reg in self.regions:
            for s in self.src.d.members("STORAGE"):
                charge = [(t, m, v) for t, modes in reg.to_sto.items()
                          for m, sts in modes.items() for ss, v in sts.items() if ss == s]
                dis = [(t, m, v) for t, modes in reg.from_sto.items()
                       for m, sts in modes.items() for ss, v in sts.items() if ss == s]
                if not charge and not dis:
                    continue
                if not charge or not dis:
                    self.r.skip("STORAGE", s, "storage_one_way",
                                "Only charged or only discharged.")
                    continue
                self._storage(reg, s, charge, dis)

    def _storage(self, reg, s, charge, dis) -> None:
        (tc, mc, to_v), (td, md, from_v) = charge[0], dis[0]
        if len(charge) > 1 or len(dis) > 1:
            self.r.approx("STORAGE", s, "storage_techs",
                          f"Charged by {len(charge)} and discharged by {len(dis)} technologies; "
                          f"ESFEX takes {tc} and {td}.")
        outs = {f: v for f, v in reg.oar.get(td, {}).get(md, {}).items() if f in reg.elec}
        if not outs:
            self.r.skip("STORAGE", s, "storage_not_electric", "It does not discharge electricity.")
            return
        out_fuel = max(outs, key=outs.get)
        k = reg.group_of[out_fuel]
        node = self.node_of[(reg.name, k)]
        ins = reg.iar.get(tc, {}).get(mc, {})
        elec_in = {f: v for f, v in ins.items() if f in reg.elec}
        eta_d = min(1.0, outs[out_fuel] / from_v)
        for t in {tc, td}:
            reg.techs[t].role = "storage"
        if elec_in:
            self._battery(reg, s, tc, mc, td, md, node, elec_in, to_v, eta_d, outs[out_fuel])
        elif self.opt.water_storage == "reservoir":
            self._reservoir(reg, s, tc, mc, td, md, node, ins, to_v, eta_d, outs[out_fuel])
        else:
            self._plain_plant(reg, s, td, md, node)

    def _sto_energy(self, reg, s, power_mw: float) -> tuple[float, bool]:
        """Existing energy (MWh) of a storage and whether the model gives it."""
        src = self.src
        if src.d.param("ResidualStorageCapacity").get((reg.name, s)):
            return float(src.yearly("ResidualStorageCapacity", reg.name, s)[0]) * src.e_mwh, True
        e = power_mw * HOURS
        self.r.approx("STORAGE", s, "storage_unlimited",
                      "No ResidualStorageCapacity: OSeMOSYS's default (999) leaves it almost "
                      f"unlimited; ESFEX takes a year of full output, {e:.6g} MWh.")
        return e, False

    def _battery(self, reg, s, tc, mc, td, md, node, elec_in, to_v, eta_d, oar_d) -> None:
        src = self.src
        f_in, iv = max(elec_in.items(), key=lambda x: x[1])
        eta_c = to_v / iv
        if eta_c > 1.0:
            self.r.approx("STORAGE", s, "efficiency_above_one",
                          f"Charge efficiency {eta_c:.4g}; ESFEX takes 1.")
            eta_c = 1.0
        mw_c, mw_d = reg.mw_per_cap(tc), reg.mw_per_cap(td)
        res_c = reg.cost("ResidualCapacity", tc) * mw_c
        res_d = reg.cost("ResidualCapacity", td) * mw_d
        charge = float(res_c[0]) * iv
        power = float(res_d[0]) * oar_d
        rate_c = src.value("StorageMaxChargeRate", reg.name, s)
        rate_d = src.value("StorageMaxDischargeRate", reg.name, s)
        if rate_c > 0:
            charge = min(charge, rate_c * src.e_mwh / HOURS / max(eta_c, 1e-9))
        if rate_d > 0:
            power = min(power, rate_d * src.e_mwh / HOURS * eta_d)
        dod = 1.0 - float(src.yearly("MinStorageCharge", reg.name, s)[0])
        life = max(1, int(round(src.value("OperationalLifeStorage", reg.name, s)
                                or src.value("OperationalLife", reg.name, td))))
        fixed = src.one(reg.cost("FixedCost", td)) * src.cur / mw_d if mw_d else 0.0
        vom = src.one(reg.cost("VariableCost", td, md)) * src.cur / (oar_d * src.e_mwh)
        bus = self.bus_of[node]
        if power > 0 or charge > 0:
            energy, _ = self._sto_energy(reg, s, max(power, charge))
            start = src.value("StorageLevelStart", reg.name, s) * src.e_mwh
            soc0 = min(1.0, max(0.0, start / energy)) if energy > 0 else 0.0
            key = self.keys(self._key(reg, s), "battery")
            self.model.add_battery_instance(
                key, key, bus=bus, rated_power=power, capacity=energy,
                MaxChargePower=charge, MaxDischargePower=power,
                efficiency_charge=eta_c, efficiency_discharge=eta_d, soc_initial=soc0,
                max_DoD=dod, life_time=life, initial_age=0, throughput_degradation_cost=vom,
                fixed_cost=fixed, current_type="AC")
            self.counts["batteries"] += 1
            if np.any(np.abs(res_d - res_d[0]) > 1e-9):
                self.r.approx("STORAGE", s, "storage_residual_path",
                              "The discharging technology's ResidualCapacity changes over the "
                              "years; the battery keeps the first year's.")
        self.r.technologies[s] = {"region": reg.name, "role": "battery", "charge": tc,
                                  "discharge": td, "node": self.state.nodes[node].name}
        room_p = self._room(reg, td, res_d, mw_d, self.peak) * oar_d
        if room_p <= 0:
            return
        capex_p = src.one(reg.cost("CapitalCost", td)) * src.cur / (mw_d * oar_d) if mw_d else 0.0
        if tc != td:
            capex_p += (src.one(reg.cost("CapitalCost", tc)) * src.cur / mw_c / iv
                        if mw_c else 0.0)
        capex_e = src.one(reg.cost("CapitalCostStorage", s)) * src.cur / src.e_mwh
        if not capex_e:
            self.r.approx("STORAGE", s, "free_energy",
                          "No CapitalCostStorage: new energy capacity is free, up to a year of "
                          "full output.")
        key = self._key(reg, s)
        self.bat_techs[key] = {"name": key, "life": life, "node": node, "cost_p": capex_p,
                               "cost_e": capex_e, "room_p": room_p, "room_e": room_p * HOURS,
                               "eta_c": eta_c, "eta_d": eta_d, "soc0": 0.0, "dod": dod,
                               "cost": vom, "fixed": fixed}

    def _reservoir(self, reg, s, tc, mc, td, md, node, ins, to_v, eta_d, oar_d) -> None:
        """Point 29: a storage charged with water: the discharging plant's
        reservoir, its inflow what the charging fuel's suppliers give."""
        src = self.src
        tech = reg.techs[td]
        mw = reg.mw_per_cap(td)
        residual = reg.cost("ResidualCapacity", td) * mw * oar_d
        if not residual[0] > 0:
            self.r.approx("STORAGE", s, "reservoir_not_candidate",
                          f"A reservoir is not a candidate in ESFEX; {td} has no existing "
                          "capacity and is imported as a plant without storage.")
            self._plain_plant(reg, s, td, md, node)
            return
        inflow = np.zeros(src.n * HOURS)
        for f, iv in ins.items():
            for t, modes in reg.oar.items():
                for m, outs in modes.items():
                    if outs.get(f, 0.0) <= 0 or t in (tc, td):
                        continue
                    cap = reg.cost("ResidualCapacity", t)
                    if not cap.any():
                        cap = reg.cost("TotalAnnualMaxCapacity", t)
                    if np.any(cap < 0):
                        continue
                    prof = self.availability(reg, t)
                    hourly = np.repeat(cap * reg.mw_per_cap(t), HOURS)
                    hourly = hourly * (prof if prof is not None else 1.0)
                    inflow += hourly * outs[f] / iv * to_v * eta_d
        if not inflow.any():
            self.r.approx("STORAGE", s, "reservoir_inflow",
                          "No supplier of its water with a finite capacity; the inflow is what "
                          f"{td} could produce at its capacity factor.")
            prof = self.availability(reg, td)
            inflow = np.repeat(residual, HOURS) * (prof if prof is not None else 1.0)
        energy, given = self._sto_energy(reg, s, float(residual[0]))
        start = src.value("StorageLevelStart", reg.name, s) * src.e_mwh
        key = self.keys(self._key(reg, td), "hydro")
        tech.mode = md
        tech.out_fuel = max(reg.oar[td][md], key=reg.oar[td][md].get)
        tech.oar = oar_d
        life = max(1, int(round(src.value("OperationalLife", reg.name, td))))
        fixed = src.one(reg.cost("FixedCost", td)) * src.cur / mw if mw else 0.0
        vom = src.one(reg.cost("VariableCost", td, md)) * src.cur / (oar_d * src.e_mwh)
        self.model.add_generator_instance(
            key, key, "Renewable", "Water", bus=self.bus_of[node], rated_power=float(residual[0]),
            life_time=max(life, src.n), initial_age=0, maintenance_cost=vom, fixed_cost=fixed,
            eff_at_rated=1.0, eff_at_min=1.0, reservoir_capacity=energy * eta_d,
            reservoir_initial_level=min(1.0, start / energy) if energy > 0 else 0.0,
            reservoir_min_level=float(src.yearly("MinStorageCharge", reg.name, s)[0]),
            reservoir_max_level=1.0,
            reservoir_inflow_file=self.write("inflow", key, inflow),
            reservoir_turbine_efficiency=1.0, reservoir_spillage_allowed=True,
            current_type="AC")
        self.counts["reservoirs"] += 1
        self.r.technologies[s] = {"region": reg.name, "role": "reservoir", "charge": tc,
                                  "discharge": td, "node": self.state.nodes[node].name}

    def _plain_plant(self, reg, s, td, md, node) -> None:
        tech = reg.techs[td]
        tech.role = "generator"
        tech.mode = md
        outs = {f: v for f, v in reg.oar.get(td, {}).get(md, {}).items() if f in reg.elec}
        tech.out_fuel = max(outs, key=outs.get)
        tech.oar = outs[tech.out_fuel]
        tech.inputs = {f: v for f, v in reg.iar.get(td, {}).get(md, {}).items()}
        self.r.approx("STORAGE", s, "storage_left_out",
                      f"{td} is a plant without the storage, at its capacity factor.")
        self._generator(reg, tech, node, _Fuels(reg, self.co2))

    # -- network -------------------------------------------------------

    def lines(self) -> None:
        self.say("Lines…")
        for reg in self.regions:
            for tech in reg.techs.values():
                if tech.role == "stage":
                    self._stage_note(reg, tech)
                if tech.role != "line":
                    continue
                (x, iv), = tech.inputs.items()
                a, b = reg.group_of.get(x), reg.group_of.get(tech.out_fuel)
                if a is None or b is None or a == b:
                    self.r.skip("TECHNOLOGY", tech.name, "line_within_node",
                                "Both ends are one node.")
                    continue
                eff = tech.oar / iv if self.opt.line_losses == "efficiency" else 1.0
                mw = reg.mw_per_cap(tech.name)
                residual = reg.cost("ResidualCapacity", tech.name) * mw
                if np.any(np.abs(residual - residual[0]) > 1e-9):
                    self.r.approx("TECHNOLOGY", tech.name, "line_residual_path",
                                  "ResidualCapacity changes over the years; the line keeps the "
                                  "first year's.")
                room = self._room(reg, tech.name, residual, mw, self.peak,
                                  "the peak demand")
                capex = (self.src.one(reg.cost("CapitalCost", tech.name)) * self.src.cur / mw
                         if mw else 0.0)
                life = max(1, int(round(self.src.value("OperationalLife", reg.name, tech.name))))
                na, nb = self.node_of[(reg.name, a)], self.node_of[(reg.name, b)]
                self._line(self._key(reg, tech.name), na, nb, float(residual[0]), min(eff, 1.0),
                           room, capex, life)
                self._report_tech(reg, tech, node=f"{self.state.nodes[na].name} - "
                                  f"{self.state.nodes[nb].name}")

    def _stage_note(self, reg: _Region, tech: _Tech) -> None:
        costs = [p for p in ("CapitalCost", "FixedCost") if reg.cost(p, tech.name).any()]
        if reg.cost("VariableCost", tech.name, tech.mode).any():
            costs.append("VariableCost")
        (x, iv), = tech.inputs.items()
        msg = (f"A loss stage from {x} to {tech.out_fuel} (efficiency {tech.oar / iv:.4g}): its "
               "fuels are one node")
        if costs:
            msg += f"; its {', '.join(costs)} and capacity are left out"
        self.r.approx("TECHNOLOGY", tech.name, "loss_stage", msg + ".")
        self._report_tech(reg, tech)

    def _line(self, name: str, a: int, b: int, cap: float, eff: float, room: float,
              capex: float, life: int = TRANSMISSION_LIFE) -> None:
        """Point 12: a line between nodes *a* and *b*: a controllable link
        (a DC bus and a converter at each end and a DC line, each converter
        with half the loss) or an AC line. ESFEX charges a corridor's
        overnight cost over its transmission life; the cost is the one whose
        annuity equals OSeMOSYS's over the technology's life."""
        if self.opt.line_model == "ac":
            self.model.add_line(capacity_mw=cap, from_bus=self.bus_of[a], to_bus=self.bus_of[b])
            line = self.state.transmission_lines[-1]
            line.reactance_pu = None
            base = float(self.state.ac_power_flow.base_mva)
            line.resistance_pu = ((1.0 - eff) * base / cap) if (eff < 1.0 and cap > 0) else 0.0
            line.voltage_kv = NOMINAL_KV
            line.current_type = "AC"
            self.counts["lines"] += 1
        else:
            half = math.sqrt(eff) if eff > 0 else 1.0
            size = cap + room
            ends = []
            for node in (a, b):
                acb = self.state.buses[self.bus_of[node]]
                dcb = self.model.add_bus(parent_node=node, name=f"{name} DC {acb.name}",
                                         voltage_kv=NOMINAL_KV, current_type="DC",
                                         role="connection", latitude=acb.latitude,
                                         longitude=acb.longitude)
                self.model.add_acdc_converter(
                    f"{name} {acb.name}", from_bus=self.bus_of[node], to_bus=dcb,
                    rated_power_mva=size, efficiency_rectify=half, efficiency_invert=half,
                    from_voltage_kv=NOMINAL_KV, dc_voltage_kv=NOMINAL_KV, fixed_cost=0.0,
                    min_power_mva=0.0, standby_losses_mw=0.0, variable_cost=0.0,
                    life_time=life, initial_age=0, degradation_rate=0.0)
                ends.append(dcb)
            self.model.add_line(capacity_mw=cap, from_bus=ends[0], to_bus=ends[1])
            line = self.state.transmission_lines[-1]
            line.current_type, line.resistance_pu, line.reactance_pu = "DC", 0.0, None
            self.counts["dc_links"] += 1
        if room > 0:
            cost = capex * crf(self.rate, life) / crf(self.rate, TRANSMISSION_LIFE) if capex else 0.0
            self.expandable.append({"name": name, "a": a, "b": b, "cost": cost, "room": room})
            self.counts["expandable_branches"] += 1
        else:
            self.fixed_branches.append((name, a, b))

    def trade_line(self, name: str, a: int, b: int) -> None:
        """A TradeRoute inside one system: a line as large as the peak demand."""
        cap = self.peak * self.opt.unlimited_factor
        self._line(name, a, b, cap, 1.0, 0.0, 0.0)
        self.r.approx("TradeRoute", name, "trade_route",
                      f"OSeMOSYS trades without limit or loss; ESFEX's line carries up to "
                      f"{cap:.6g} MW, the peak demand.")

    def corridors(self) -> tuple[list[float], list[float]]:
        """Each node's transmission cost and room from the expandable lines
        at it (as the PyPSA importer's)."""
        nn = len(self.state.nodes)
        costs: list[list[float]] = [[] for _ in range(nn)]
        room = [0.0] * nn
        for e in self.expandable:
            for k in (e["a"], e["b"]):
                costs[k].append(e["cost"])
                room[k] = max(room[k], e["room"])
        pick = {"cheapest": min, "dearest": max,
                "mean": lambda v: float(np.mean(v))}[self.opt.corridor_cost]
        cost = [pick(c) if c else 0.0 for c in costs]
        for e in self.expandable:
            c = max(cost[e["a"]], cost[e["b"]])
            if not math.isclose(c, e["cost"], rel_tol=1e-6, abs_tol=1e-6):
                self.r.approx("TECHNOLOGY", e["name"], "corridor_cost",
                              f"ESFEX prices a corridor per node: {c:.6g} $/MW instead of "
                              f"{e['cost']:.6g}.")
        for name, a, b in self.fixed_branches:
            if room[a] > 0 and room[b] > 0:
                self.r.approx("TECHNOLOGY", name, "expandable_in_esfex",
                              "OSeMOSYS may not build it, but both its nodes allow transmission "
                              "investment, so ESFEX may expand it.")
        for k, node in enumerate(self.state.nodes):
            node.transference_invest_cost, node.transference_invest_max = cost[k], room[k]
        return cost, room

    # -- policies ------------------------------------------------------

    def policies(self) -> None:
        src, opt, r = self.src, self.opt, self.r
        s, p = self.state.settings, self.state.penalties
        regs = self.regions
        rates = {reg.name: src.value("DiscountRate", reg.name) for reg in regs}
        if opt.discount_rate is not None:
            self.rate = float(opt.discount_rate)
        else:
            self.rate = rates[regs[0].name]
            if len(set(rates.values())) > 1:
                r.approx("Model", "", "discount_rates",
                         f"The regions' discount rates differ ({rates}); system {self.system} "
                         f"takes {self.rate:g}.")
        for name in ("DiscountRateIdv", "DiscountRateStorage", "DepreciationMethod"):
            if src.d.given(name):
                r.approx("Model", "", name.lower(),
                         f"{name} is left out: ESFEX discounts every asset at "
                         f"{self.rate:g}, with annuities over its life.")
        s.discount_rate = self.rate
        r.discount_rates[self.system] = self.rate
        p.loss_of_load = float(opt.load_shedding_cost)
        p.curtailment_cost = float(opt.curtailment_cost)
        p.max_curtailment_ratio = float(opt.max_curtailment_ratio)
        s.max_annual_investment = (None if opt.max_annual_investment is None
                                   else float(opt.max_annual_investment))
        if opt.inertia == "off":
            s.inertia_limit_threshold = 0.0
        # CO2 price and cap (points 10, 30)
        price, cap_by_year = 0.0, []
        if self.co2:
            pens = [src.yearly("EmissionsPenalty", reg.name, self.co2) for reg in regs]
            pen = np.mean(pens, axis=0) * src.cur / src.emis
            price = src.one(pen)
            if np.any(np.abs(pen - pen[0]) > 1e-9):
                r.approx("EMISSION", self.co2, "co2_price_path",
                         f"EmissionsPenalty goes {pen[0]:.4g}-{pen[-1]:.4g} $/t over the years; "
                         f"ESFEX charges {price:.4g} $/t in every year.")
            lims = np.array([src.yearly("AnnualEmissionLimit", reg.name, self.co2)
                             for reg in regs])
            if np.all(lims >= 0, axis=0).any():
                cap_by_year = [float(lims[:, k].sum()) * src.emis for k in range(src.n)
                               if np.all(lims[:, k] >= 0)]
            for reg in regs:
                if src.d.param("ModelPeriodEmissionLimit").get((reg.name, self.co2), -1) >= 0:
                    r.skip("EMISSION", self.co2, "model_period_limit",
                           "ModelPeriodEmissionLimit (over the whole horizon) is left out.")
        p.co2_cost = price
        cap = None
        if opt.co2_cap == "value":
            cap = float(opt.co2_cap_value)
        elif opt.co2_cap in ("strictest", "first") and cap_by_year:
            cap = min(cap_by_year) if opt.co2_cap == "strictest" else cap_by_year[0]
            if len(set(round(c, 6) for c in cap_by_year)) > 1:
                r.approx("EMISSION", self.co2, "co2_cap_path",
                         f"AnnualEmissionLimit changes over the years ({min(cap_by_year):.6g}-"
                         f"{max(cap_by_year):.6g} t); ESFEX's yearly budget is {cap:.6g} t.")
        s.co2_budget_enabled = cap is not None
        s.co2_annual_budget = float(cap or 0.0)
        p.co2_budget_violation = float(opt.co2_violation_price)
        if cap is not None:
            r.approx("EMISSION", self.co2 or "", "co2_soft",
                     f"The CO2 cap ({cap:.6g} t/yr) is ESFEX's CO2 budget: what goes over it costs "
                     f"{opt.co2_violation_price:g} $/t instead of being forbidden.")
        # RE target (point 32)
        tgt = np.max([src.yearly("REMinProductionTarget", reg.name) for reg in regs], axis=0)
        if opt.target_re_penetration is not None:
            target = float(opt.target_re_penetration)
        else:
            target = float(tgt[-1])
        if tgt.any():
            r.approx("Model", "", "re_target_path",
                     f"REMinProductionTarget goes {tgt[0]:.3g}-{tgt[-1]:.3g}; ESFEX's target "
                     f"rises in a straight line from the starting share to {target:.3g}, over the "
                     "generation of every renewable unit.")
        s.target_re_penetration = target
        s.min_annual_increment = float(opt.min_annual_increment)
        s.max_annual_increment = float(opt.max_annual_increment)
        # Reserve margin (point 33)
        self.margin = 1.0
        for reg in regs:
            tagged = any(v > 0 for (rr, f), by in src.d.param("ReserveMarginTagFuel").items()
                         if rr == reg.name and f in reg.elec for v in by.values())
            if tagged:
                rm = src.yearly("ReserveMargin", reg.name)
                v = float(rm.max() if opt.reserve_margin == "largest" else rm[0])
                self.margin = max(self.margin, v)
                if np.any(np.abs(rm - rm[0]) > 1e-9):
                    r.approx("Model", "", "reserve_margin_path",
                             f"ReserveMargin goes {rm.min():.3g}-{rm.max():.3g}; ESFEX's is "
                             f"{v:.3g} in every year, over its own firm capacity.")
        if self.margin == 1.0:
            r.approx("Model", "", "reserve_margin",
                     "The model has no reserve margin; ESFEX asks firm capacity to cover the peak "
                     "demand (margin 1.0).")
        # Activity limits (point 36)
        for reg in regs:
            for name in ("TotalTechnologyAnnualActivityUpperLimit",
                         "TotalTechnologyAnnualActivityLowerLimit",
                         "TotalTechnologyModelPeriodActivityUpperLimit",
                         "TotalTechnologyModelPeriodActivityLowerLimit"):
                for key, v in src.d.param(name).items():
                    if key[0] != reg.name or key[1] not in reg.techs:
                        continue
                    vals = list(v.values()) if isinstance(v, dict) else [v]
                    upper = "Upper" in name
                    if (upper and any(x >= 0 for x in vals)) or (not upper and any(x > 0 for x in vals)):
                        if reg.techs[key[1]].role in ("generator", "storage", "line"):
                            r.skip("TECHNOLOGY", key[1], "activity_limit",
                                   f"{name} is left out: ESFEX has no limit on a "
                                   "technology's output over a year.")

    # -- configuration -------------------------------------------------

    def base_system(self, cost, room):
        from esfex.config.schema import (
            BatteryTechnologyConfig,
            CO2BudgetConfig,
            DCPowerFlowConfig,
            NodeConfig,
            SystemConfig,
            TechnologyConfig,
        )

        nn = len(self.state.nodes)

        def at(node, value, default=0.0):
            out = [default] * nn
            out[node] = value
            return out

        techs = {}
        for key, t in self.techs.items():
            avail = None
            if t["profile"] is not None:
                cols = [t["profile"] if k == t["node"] else np.ones(self.src.n * HOURS)
                        for k in range(nn)]
                avail = self.write("availability", f"tech_{key}", np.column_stack(cols),
                                   header=[nd.name for nd in self.state.nodes])
            n = t["node"]
            techs[key] = TechnologyConfig(
                name=t["name"], type=t["type"], fuel=t["fuel"], lifetime=t["life"],
                invest_cost=at(n, t["cost"]), invest_max_power=at(n, t["max"]),
                availability_file=avail, eff_at_rated=at(n, t["eff"], 1.0),
                eff_at_min=at(n, t["eff"], 1.0), degradation_rate=[0.0] * nn,
                min_output=[0.0] * nn, ramp_up=[1.0] * nn, ramp_down=[1.0] * nn,
                fuel_cost=at(n, t["fuel_cost"]), maintenance_cost=at(n, t["vom"]),
                fixed_cost=at(n, t["fixed"]), start_up_cost=[0.0] * nn, min_up=[0] * nn,
                min_down=[0] * nn, inertia=at(n, t["inertia"]))
            self.counts["technologies"] += 1
        bat_techs = {}
        for key, t in self.bat_techs.items():
            n = t["node"]
            bat_techs[key] = BatteryTechnologyConfig(
                name=t["name"], lifetime=t["life"],
                invest_cost_power=at(n, t["cost_p"]), invest_cost_energy=at(n, t["cost_e"]),
                invest_max_power=at(n, t["room_p"]), invest_max_capacity=at(n, t["room_e"]),
                min_duration_hours=0.0, max_duration_hours=float(HOURS),
                efficiency_charge=at(n, t["eta_c"], 1.0),
                efficiency_discharge=at(n, t["eta_d"], 1.0),
                degradation_rate=[0.0] * nn, soc_initial=[0.0] * nn,
                max_DoD=at(n, t["dod"], 1.0), throughput_degradation_cost=at(n, t["cost"]),
                fixed_cost=at(n, t["fixed"]))
            self.counts["battery_technologies"] += 1
        return SystemConfig(
            name=self.system,
            nodes=NodeConfig(num_nodes=nn, nodes_connections=[0.0] * (nn * nn),
                             transference_invest_cost=cost, transference_invest_max=room),
            fuel_transport_distances=[[0.0] * nn for _ in range(nn)], fuels={},
            technologies=techs, battery_technologies=bat_techs,
            non_fuel_om_adder=bool(self.opt.non_fuel_om_adder),
            reserve_margin=float(self.margin),
            reserve_static_default_ratio=float(self.opt.reserve_static_ratio),
            dc_power_flow=DCPowerFlowConfig(
                loss_model="pwl" if self.opt.line_losses == "efficiency" else "none"),
            co2_budget=CO2BudgetConfig(enabled=self.state.settings.co2_budget_enabled,
                                       annual_budget=self.state.settings.co2_annual_budget))

    def fuels_to_state(self) -> None:
        from esfex.visualization.data.gui_model import GuiFuel

        for fuel, f in self.fuels.items():
            self.state.fuels[fuel] = GuiFuel(fuel_id=fuel, name=fuel, unit="MWh",
                                             emission_factor=f["ef"], energy_content=1.0,
                                             price_base=0.0, price_growth_rate=f["growth"])

    def settings_written(self) -> list[dict]:
        sk = f"systems.{self.system}"
        s, p = self.state.settings, self.state.penalties
        return [
            {"key": f"{sk}.non_fuel_om_adder", "value": bool(self.opt.non_fuel_om_adder)},
            {"key": f"{sk}.discount_rate", "value": s.discount_rate},
            {"key": f"{sk}.penalties.CO2_cost", "value": p.co2_cost},
            {"key": f"{sk}.penalties.curtailment_cost", "value": p.curtailment_cost},
            {"key": f"{sk}.penalties.LOSS_OF_LOAD", "value": p.loss_of_load},
            {"key": f"{sk}.target_re_penetration", "value": s.target_re_penetration},
            {"key": f"{sk}.min_annual_increment", "value": s.min_annual_increment},
            {"key": f"{sk}.max_annual_increment", "value": s.max_annual_increment},
            {"key": f"{sk}.max_annual_investment", "value": s.max_annual_investment},
            {"key": f"{sk}.reserve_margin", "value": float(self.margin)},
            {"key": f"{sk}.penalties.max_curtailment_ratio", "value": p.max_curtailment_ratio},
            {"key": f"{sk}.reserve_static_default_ratio",
             "value": float(self.opt.reserve_static_ratio)},
            {"key": f"{sk}.co2_budget.enabled", "value": s.co2_budget_enabled},
            {"key": f"{sk}.co2_budget.annual_budget", "value": s.co2_annual_budget},
            {"key": f"{sk}.penalties.CO2_budget_violation", "value": p.co2_budget_violation},
            {"key": f"{sk}.inertia_limit_threshold", "value": s.inertia_limit_threshold},
        ]

    def run(self):
        self.policies()
        self.nodes()
        self.generators()
        self.storage()
        self.lines()
        return self

    def finish(self):
        for reg in self.regions:
            for tech in reg.techs.values():
                if tech.role == "consumer":
                    self.r.skip("TECHNOLOGY", tech.name, "electricity_consumer",
                                "Uses electricity for another sector; its demand is decided by "
                                "OSeMOSYS's own solution and is left out.")
                elif tech.role in ("supply", "other"):
                    self.r.skip("TECHNOLOGY", tech.name, "not_electric",
                                "Not part of the electricity system"
                                + (" (it prices a fuel)" if tech.role == "supply" else "") + ".")
        cost, room = self.corridors()
        self.fuels_to_state()
        base = self.base_system(cost, room)
        return base


def _read_columns(path, what: str) -> dict:
    """A CSV of 8760 rows with one named column per fuel or technology."""
    if not path:
        return {}
    p = Path(str(path))
    if not p.is_file():
        raise OsemosysImportError("missing_file", f"No {what} file at {p}.")
    df = pd.read_csv(p)
    if len(df) != HOURS:
        raise OsemosysImportError("bad_profiles", f"{p.name} has {len(df)} rows; {what} needs "
                                  f"{HOURS}, one per hour, with a header row.")
    return {str(c): df[c].to_numpy(dtype=float) for c in df.columns}


def _read_coordinates(path) -> dict:
    if not path:
        return {}
    p = Path(str(path))
    if not p.is_file():
        raise OsemosysImportError("missing_file", f"No coordinates file at {p}.")
    df = pd.read_csv(p)
    cols = {c.lower(): c for c in df.columns}
    need = ("node", "latitude", "longitude")
    if not all(c in cols for c in need):
        raise OsemosysImportError("bad_coordinates",
                                  f"{p.name} needs the columns node, latitude, longitude.")
    return {str(row[cols["node"]]): (float(row[cols["latitude"]]), float(row[cols["longitude"]]))
            for _, row in df.iterrows()}


def _shape(energy: np.ndarray, idx: np.ndarray, counts: np.ndarray,
           profile: np.ndarray) -> np.ndarray:
    """Point 7: each timeslice's energy over its hours in the shape of
    *profile* (flat where the profile is zero over the timeslice)."""
    sums = np.bincount(idx, weights=profile, minlength=len(energy))
    flat = np.where(counts > 0, energy / np.maximum(counts, 1), 0.0)
    scale = np.where(sums > 0, energy / np.where(sums > 0, sums, 1.0), 0.0)
    return np.where(sums[idx] > 0, profile * scale[idx], flat[idx])


def _shape_rate(rate: np.ndarray, idx: np.ndarray, counts: np.ndarray,
                profile: np.ndarray) -> np.ndarray:
    """Point 7: a rate per timeslice (capacity factor) in the shape of
    *profile*, the timeslice's mean kept."""
    sums = np.bincount(idx, weights=profile, minlength=len(rate))
    mean = np.where(counts > 0, sums / np.maximum(counts, 1), 0.0)
    scale = np.where(mean > 0, rate / np.where(mean > 0, mean, 1.0), 0.0)
    return np.where(mean[idx] > 0, profile * scale[idx], rate[idx])


# ── What a model holds ────────────────────────────────────────────────


def _trade_routes(d: _Data, years: list[int], report: OsemosysImportReport) -> list[tuple]:
    """The model's trade routes ``(region, other region, fuel, {year: 1})``,
    each pair once. otoole's standard configuration indexes TradeRoute by
    region, fuel and year only (a model with trade gives its own, with
    ``_REGION``): then the other region is the other one of two; among
    more regions it cannot be told."""
    regions = d.members("REGION")
    out, seen = [], set()
    for key, by in d.param("TradeRoute").items():
        if not any(v > 0 for y, v in by.items() if y in years):
            continue
        if len(key) == 3:
            r1, r2, f = key
        elif len(regions) == 2:
            (r1, f), r2 = key, next(r for r in regions if r != key[0])
        else:
            report.skip("TradeRoute", "/".join(key), "trade_route_partner",
                        "otoole's standard configuration does not name the other region of "
                        "a trade route; give the model's own (option config).")
            continue
        pair = (min(r1, r2), max(r1, r2), f)
        if r1 != r2 and pair not in seen:
            seen.add(pair)
            out.append((*pair, by))
    return out


def _co2_name(d: _Data, opt: OsemosysImportOptions) -> Optional[str]:
    """Point 31: the EMISSION that is CO2 (the user's, else the one named
    CO2, else the only one)."""
    ems = d.members("EMISSION")
    if opt.co2_emission:
        if opt.co2_emission not in ems:
            raise OsemosysImportError(
                "bad_options", f"No emission {opt.co2_emission!r} in the model.",
                f"Emissions: {', '.join(ems) or 'none'}.")
        return opt.co2_emission
    hits = [e for e in ems if "co2" in e.lower()]
    if hits:
        return hits[0]
    return ems[0] if len(ems) == 1 else None


def _energy_unit_guess(d: _Data) -> tuple[str, dict]:
    """Point 4: the activity unit CapacityToActivityUnit suggests, and its
    values (technologies per value)."""
    by: dict[float, int] = {}
    for _key, v in d.param("CapacityToActivityUnit").items():
        by[round(float(v), 4)] = by.get(round(float(v), 4), 0) + 1
    for v, _n in sorted(by.items(), key=lambda x: -x[1]):
        for cta, unit in _CTA_UNITS.items():
            if math.isclose(v, cta, rel_tol=1e-3):
                return unit, by
    return "PJ", by


def _selected_regions(d: _Data, opt: OsemosysImportOptions) -> list[str]:
    regions = d.members("REGION")
    if not opt.region_list:
        return regions
    missing = [r for r in opt.region_list if r not in regions]
    if missing:
        raise OsemosysImportError("bad_options", f"No region {', '.join(missing)} in the model.",
                                  f"Regions: {', '.join(regions)}.")
    return [r for r in regions if r in opt.region_list]


@dataclass
class OsemosysInspection:
    """What a model holds and which friction points concern it; the
    starting options of its import (``options``)."""

    source: str
    format: str = ""
    regions: list = field(default_factory=list)
    years: list = field(default_factory=list)
    timeslices: int = 0
    time_structure: str = ""
    season_names: list = field(default_factory=list)
    seasons: int = 0
    daytypes: int = 0
    brackets: int = 0
    electricity_fuels: dict = field(default_factory=dict)
    nodes: list = field(default_factory=list)
    technologies: list = field(default_factory=list)
    storages: list = field(default_factory=list)
    fuels: list = field(default_factory=list)
    trade_routes: list = field(default_factory=list)
    emissions: list = field(default_factory=list)
    co2_emission: Optional[str] = None
    discount_rates: dict = field(default_factory=dict)
    capacity_to_activity: dict = field(default_factory=dict)
    policies: dict = field(default_factory=dict)
    frictions: list = field(default_factory=list)
    options: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def inspect_osemosys(source: Union[str, Path], *, options: Union[OsemosysImportOptions, dict,
                                                                    None] = None,
                     data: Optional[_Data] = None) -> OsemosysInspection:
    """What the model at *source* holds, which friction points concern it,
    and its starting import options (*options* override the detection,
    e.g. a model's own otoole configuration or its electricity fuels)."""
    opt = (OsemosysImportOptions.from_dict(options) if isinstance(options, dict)
           else copy.deepcopy(options or OsemosysImportOptions()))
    # The options the caller gave: a mapping's keys, an object's changed fields
    default = OsemosysImportOptions().to_dict()
    given = ({k for k, v in options.items() if v not in (None, [], {})}
             if isinstance(options, dict)
             else {k for k, v in opt.to_dict().items() if v != default[k]})
    d = data if data is not None else read_model(source, opt.config)
    unit, ctas = _energy_unit_guess(d)
    if "energy_unit" not in given:
        opt.energy_unit = unit
    report = OsemosysImportReport(source=str(source))
    src = _Source(d, opt, report)
    clock = _Clock(src)
    co2 = _co2_name(d, opt)
    ins = OsemosysInspection(source=str(source), format=source_format(source))
    ins.regions = d.members("REGION")
    ins.years = [src.years[0], src.years[-1]]
    ins.timeslices = len(clock.ts)
    ins.time_structure = clock.how
    ins.seasons, ins.daytypes, ins.brackets = (len(d.members(s)) for s in
                                               ("SEASON", "DAYTYPE", "DAILYTIMEBRACKET"))
    ins.season_names = d.members("SEASON") if clock.how == "structure" else []
    ins.emissions = d.members("EMISSION")
    ins.co2_emission = co2
    ins.capacity_to_activity = {str(k): v for k, v in ctas.items()}
    technologies, links, targets, limits = {}, {}, [], False
    for name in _selected_regions(d, opt):
        reg = _Region(src, name)
        fuels = _Fuels(reg, co2)
        ins.electricity_fuels[name] = sorted(reg.elec)
        ins.discount_rates[name] = src.value("DiscountRate", name)
        for k, (root, members) in enumerate(reg.groups):
            energy = sum(float(src.yearly("SpecifiedAnnualDemand", name, f)[0]) * reg.gross[f]
                         for f in members) * src.e_mwh
            ins.nodes.append({"region": name, "node": root, "fuels": members,
                              "demand_mwh_first_year": energy})
        burnt = sorted({x for tech in reg.techs.values() if tech.role == "generator"
                        for x in tech.inputs if x not in reg.elec})
        for x in burnt:
            price, c, offers = fuels.price_and_co2(x)
            ins.fuels.append({"region": name, "fuel": x,
                              "price_first_year": float(price[0]) * src.cur / src.e_mwh,
                              "co2_t_per_mwh": float(c[0]) * src.emis / src.e_mwh,
                              "suppliers": offers})
        for t, tech in reg.techs.items():
            row = {"region": name, "technology": t, "role": tech.role}
            if tech.role in ("generator", "backstop"):
                g = _gen_data(src, reg, tech, fuels, co2, report)
                row.update(mode=tech.mode, type=g["kind"], fuel=g["fuel"],
                           node=reg.groups[reg.group_of[tech.out_fuel]][0],
                           efficiency=round(g["eff"], 4),
                           residual_mw=float(reg.cost("ResidualCapacity", t)[0] * g["mw"]),
                           variable_cost=round(g["vom"] + g["fuel_cost"], 4),
                           backstop_like=_backstop_like(reg, tech))
                technologies[t] = {"type": g["kind"], "fuel": g["fuel"]}
            elif tech.role in ("line", "stage"):
                (x, iv), = tech.inputs.items()
                row.update(mode=tech.mode, input=x, output=tech.out_fuel,
                           efficiency=round(tech.oar / iv, 4))
                links[t] = tech.role
            ins.technologies.append(row)
        for s in d.members("STORAGE"):
            ch = sorted({t for t, ms in reg.to_sto.items() for sts in ms.values() if s in sts})
            dis = sorted({t for t, ms in reg.from_sto.items() for sts in ms.values() if s in sts})
            if ch or dis:
                elec_in = any(f in reg.elec for t in ch for m in reg.iar.get(t, {})
                              for f in reg.iar[t][m] if s in reg.to_sto.get(t, {}).get(m, {}))
                ins.storages.append({"region": name, "storage": s, "charge": ch, "discharge": dis,
                                     "kind": "battery" if elec_in else "reservoir"})
        tgt = src.yearly("REMinProductionTarget", name)
        targets.append(float(tgt[-1]))
        pol = {"re_target_last_year": float(tgt[-1])}
        if co2:
            pen = src.yearly("EmissionsPenalty", name, co2) * src.cur / src.emis
            lim = src.yearly("AnnualEmissionLimit", name, co2)
            pol.update(co2_price_first_year=float(pen[0]),
                       co2_limit_strictest=(float(lim[lim >= 0].min()) * src.emis
                                            if np.any(lim >= 0) else None))
        rm = src.yearly("ReserveMargin", name)
        pol["reserve_margin_largest"] = float(rm.max())
        n_lim = sum(1 for key, by in d.param("TotalAnnualMaxCapacityInvestment").items()
                    if key[0] == name and any(v >= 0 for v in by.values()))
        pol["technologies_with_investment_limits"] = n_lim
        limits |= n_lim > 0
        ins.policies[name] = pol
    for r1, r2, f, _by in _trade_routes(d, src.model_years, report):
        ins.trade_routes.append({"from": r1, "to": r2, "fuel": f})
    has_cap = any(p.get("co2_limit_strictest") is not None for p in ins.policies.values())
    detected = {
        "first_year": src.years[0], "last_year": src.years[-1],
        "technologies": technologies, "electric_links": links, "co2_emission": co2,
        "target_re_penetration": max(targets) if targets else 0.0,
        "co2_cap": opt.co2_cap if opt.co2_cap in ("value", "off") or has_cap else "off"}
    for key, value in detected.items():
        if key not in given:
            setattr(opt, key, value)
    ins.options = opt.to_dict()
    ins.frictions = _frictions(ins, report, limits)
    return ins


def _frictions(ins: OsemosysInspection, report: OsemosysImportReport, limits: bool) -> list[dict]:
    """The friction points that concern this model: ``{"point", "key",
    "why"}`` (the always-present ones, costs and policies, included)."""
    techs = ins.technologies
    count = lambda role: sum(1 for t in techs if t["role"] == role)  # noqa: E731
    out = [
        {"point": 3, "key": "electricity_fuels", "why": "; ".join(
            f"{r}: {', '.join(fs) or 'none'}" for r, fs in ins.electricity_fuels.items())},
        {"point": 4, "key": "energy_unit", "why": "OSeMOSYS has no units; CapacityToActivityUnit "
         f"values {ins.capacity_to_activity} suggest {ins.options['energy_unit']}."},
        {"point": 5, "key": "timeslices", "why": f"{ins.timeslices} timeslices, "
         f"{ins.time_structure}: ESFEX runs every hour."},
        {"point": 9, "key": "yearly_costs", "why": "ESFEX holds one cost per technology."},
        {"point": 10, "key": "price_growth", "why": "ESFEX grows a fuel's price at one rate."},
        {"point": 16, "key": "technologies", "why": f"{count('generator')} technologies "
         "produce electricity."},
        {"point": 23, "key": "fuel_price", "why": "OSeMOSYS prices a fuel by the technologies "
         "that supply it."},
        {"point": 25, "key": "load_shedding_cost", "why": "OSeMOSYS has no load shedding."},
        {"point": 26, "key": "curtailment_cost", "why": "OSeMOSYS does not charge curtailment."},
        {"point": 27, "key": "discount_rate", "why": f"The regions' rates: {ins.discount_rates}."},
        {"point": 30, "key": "co2_cap", "why": "; ".join(
            f"{r}: {p.get('co2_limit_strictest')}" for r, p in ins.policies.items())},
        {"point": 32, "key": "target_re_penetration", "why": "; ".join(
            f"{r}: {p['re_target_last_year']:g}" for r, p in ins.policies.items())},
        {"point": 33, "key": "reserve_margin", "why": "ESFEX always asks firm capacity for the "
         "peak demand."},
        {"point": 37, "key": "max_annual_investment", "why": "Budget, curtailment cap and static "
         "reserve are ESFEX's own policies."},
    ]
    if len(ins.regions) > 1:
        out.append({"point": 2, "key": "regions", "why": f"{len(ins.regions)} regions."})
    if ins.years[1] > ins.years[0]:
        out.append({"point": 8, "key": "first_year", "why": f"Years {ins.years[0]}-{ins.years[1]}."})
    if ins.time_structure == "structure":
        out.append({"point": 6, "key": "season_starts",
                    "why": f"{ins.seasons} seasons placed from 1 January."})
    if count("line") or count("stage"):
        out.append({"point": 11, "key": "electric_links", "why": f"{count('line')} lines, "
                    f"{count('stage')} loss stages."})
    if count("line") or ins.trade_routes:
        out.append({"point": 12, "key": "line_model", "why": "OSeMOSYS lines have no impedance."})
    if count("consumer"):
        out.append({"point": 22, "key": "accumulated_demand",
                    "why": f"{count('consumer')} technologies use electricity for other sectors."})
    if any(t.get("backstop_like") for t in techs):
        out.append({"point": 21, "key": "backstop", "why": ", ".join(
            t["technology"] for t in techs if t.get("backstop_like"))})
    if ins.storages:
        out.append({"point": 29, "key": "water_storage", "why": ", ".join(
            f"{s['storage']} ({s['kind']})" for s in ins.storages)})
    if limits:
        out.append({"point": 34, "key": "investment_limits",
                    "why": "Yearly investment limits become custom constraints of the master."})
    if len(ins.emissions) > 1:
        out.append({"point": 31, "key": "co2_emission", "why": f"Emissions {ins.emissions}."})
    for note in report.approximated:
        if note.code in ("no_structure", "year_split_sum", "missing_years"):
            out.append({"point": 5 if note.code != "missing_years" else 8, "key": "timeslices",
                        "why": note.message})
    return sorted(out, key=lambda f: f["point"])


# ── Entry point ───────────────────────────────────────────────────────


def import_osemosys(source: Union[str, Path], dest: Union[str, Path, None] = None, *,
                    options: Union[OsemosysImportOptions, dict, None] = None,
                    system: Optional[str] = None, progress: Progress = None,
                    data: Optional[_Data] = None, dry_run: bool = False) -> OsemosysImportReport:
    """Write the OSeMOSYS model at *source* as the ESFEX project *dest*
    (``.esfexp``) with the user's *options* and return what was imported
    (:class:`OsemosysImportReport`).

    *system* names the project's system when all regions are one system
    (default: the model file's name); otherwise each region is a system of
    its own name. *data* passes an already read model instead of reading
    *source*. *dry_run* translates without writing the project (the
    report alone, the Studio's preview).
    """
    from esfex.config.loader import load_config
    from esfex.config.schema import ESFEXConfig, MetaNetworkConfig
    from esfex.visualization.data.gui_model import GuiGlobalSettings, GuiInterSystemLink
    from esfex.visualization.data.project_bundle import (
        PROJECT_SUFFIX,
        export_project,
        import_project,
    )

    if isinstance(options, dict):
        opt = OsemosysImportOptions.from_dict(options)
    else:
        opt = options or OsemosysImportOptions()
        opt.validate()
    if dest is None and not dry_run:
        raise OsemosysImportError("missing_dest", "No project to write.", "Give -o PROJECT.esfexp.")
    dest = Path(dest) if dest is not None else None
    if dest is not None and dest.suffix.lower() != PROJECT_SUFFIX:
        dest = dest.with_suffix(PROJECT_SUFFIX)
    say = progress or (lambda _t: None)
    if data is None:
        say("Reading the model…")
        data = read_model(source, opt.config)
    report = OsemosysImportReport(source=str(source), options=opt.to_dict())
    src = _Source(data, opt, report)
    clock = _Clock(src)
    co2 = _co2_name(data, opt)
    for e in data.members("EMISSION"):
        if e != co2:
            report.skip("EMISSION", e, "other_emission", "ESFEX accounts for CO2 only.")
    names = _selected_regions(data, opt)
    regions = [_Region(src, r) for r in names]
    if opt.regions == "one_system":
        stem = system or Path(str(source)).stem
        groups = [(file_name_part(stem) or "OSeMOSYS", regions)]
    else:
        groups = [(file_name_part(reg.name) or f"region_{i}", [reg])
                  for i, reg in enumerate(regions)]
    report.systems = [g[0] for g in groups]
    report.years = [src.years[0], src.years[-1]]
    report.hours = src.n * HOURS
    report.date_start = f"01/01/{src.years[0]} 00:00"
    report.units = {"energy": opt.energy_unit, "currency": opt.currency_unit,
                    "emission": opt.emission_unit,
                    "mw_per_capacity_unit": {f"{r.name}/{t}": round(r.mw_per_cap(t), 6)
                                             for r in regions for t, x in r.techs.items()
                                             if x.role in ("generator", "line", "storage")}}

    with tempfile.TemporaryDirectory(prefix="esfex_osemosys_") as tmp:
        staging = Path(tmp)
        importers = []
        for name, group in groups:
            imp = _Importer(src, clock, group, name, report, staging, progress, co2)
            with imp.model.suspend_checkpoints():
                imp.model.blockSignals(True)
                try:
                    imp.run()
                finally:
                    imp.model.blockSignals(False)
            importers.append(imp)
        owner = {(r.name): imp for imp in importers for r in imp.regions}
        links = []
        for r1, r2, f, _by in _trade_routes(data, src.model_years, report):
            if r1 not in owner or r2 not in owner:
                continue
            reg1 = next(r for r in regions if r.name == r1)
            reg2 = next(r for r in regions if r.name == r2)
            if f not in reg1.elec or f not in reg2.elec:
                report.skip("TradeRoute", f"{r1}-{r2} {f}", "trade_not_electric",
                            "Trade of a fuel that is not electricity.")
                continue
            i1, i2 = owner[r1], owner[r2]
            n1 = i1.node_of[(r1, reg1.group_of[f])]
            n2 = i2.node_of[(r2, reg2.group_of[f])]
            name = f"{r1}-{r2} {f}"
            if i1 is i2:
                i1.trade_line(name, n1, n2)
                continue
            cap = max(i1.peak, i2.peak) * opt.unlimited_factor
            links.append(GuiInterSystemLink(
                link_id=f"islink_{len(links)}", link_type="transmission",
                from_system=i1.system, to_system=i2.system, from_node=n1, to_node=n2,
                capacity_mw=cap))
            report.approx("TradeRoute", name, "trade_route",
                          f"OSeMOSYS trades without limit or loss; ESFEX's link between the "
                          f"systems carries up to {cap:.6g} MW, the larger peak demand.")
        systems = {}
        for imp in importers:
            systems[imp.system] = imp.finish()
            report.settings += imp.settings_written()
        base = ESFEXConfig(meta_network=MetaNetworkConfig(systems=report.systems),
                           systems=systems)
        gs = GuiGlobalSettings()
        gs.date_start = report.date_start
        gs.model_clock = "UTC"
        gs.mp_use_uc_in_dispatch = False
        gs.mp_investment_zones = int(opt.investment_zones)
        report.settings += [
            {"key": "date_start", "value": gs.date_start},
            {"key": "master_problem.investment_zones", "value": gs.mp_investment_zones}]
        report.created = {k: sum(imp.counts[k] for imp in importers) for k in importers[0].counts}
        report.created["inter_system_links"] = len(links)
        report.run = f"esfex run -c <the project's config> --years {src.n}"
        report.approx("Model", "", "horizon",
                      f"The project holds {src.n} years ({src.years[0]}-{src.years[-1]}); run it "
                      f"with --years {src.n} (the default runs fewer).")
        if dry_run:
            return report
        say("Writing the project…")
        export_project({imp.system: imp.state for imp in importers}, base, str(dest),
                       inter_system_links=links, global_settings=gs, src_base=str(staging),
                       project_name=report.systems[0] if len(report.systems) == 1
                       else Path(str(source)).stem)
        check = staging / "check"
        try:
            load_config(str(import_project(dest, check)))
        except Exception as exc:
            raise OsemosysImportError(
                "invalid_project", f"The project written does not load: {exc}",
                "Report this with the model; the importer wrote an invalid project.") from exc
    report.dest = str(dest.resolve())
    return report


__all__ = ["OsemosysImportError", "OsemosysImportOptions", "OsemosysImportReport",
           "OsemosysInspection", "import_osemosys", "inspect_osemosys", "load_options",
           "read_model", "source_format", "standard_config"]
