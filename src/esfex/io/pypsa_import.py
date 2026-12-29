"""Import a PyPSA network as an ESFEX project (``.esfexp``).

PyPSA reads its own formats (netCDF, HDF5 or a folder of CSV files); each
component is then translated by one rule, and what has no ESFEX
counterpart is named in the report instead of being dropped silently,
as the Grid Builder reports what it could not map.

Where the two models differ and more than one translation is reasonable
(the "friction points"), the choice is the user's: every one is a field
of :class:`PypsaImportOptions`, which the Studio's import window, the
``esfex import pypsa --options`` file and the API share. The defaults
are only the window's starting values. :func:`inspect_pypsa` says what a
network holds and which of those points concern it, before importing.

Rules (one node per electric bus):

- ``Bus`` with carrier AC or DC: a node holding one bus (``x``/``y`` as
  longitude/latitude, ``v_nom`` as kV). Buses of other carriers (heat,
  gas, H2...) are a sector-coupled model ESFEX does not have.
- ``Load``: the node's hourly demand.
- ``Generator``: an existing unit with its availability profile
  (``p_max_pu``); the extendable part (up to ``p_nom_max``) is a candidate
  technology of the master, one per carrier. Load-shedding generators
  (carrier ``load``, as PyPSA-Eur adds them) give ESFEX's cost of
  shedding load instead.
- ``StorageUnit``: with inflow, a hydro unit with a reservoir; without, a
  battery (``max_hours`` x ``p_nom`` of energy), or pumped hydro as a
  reservoir with a pump. Extendable batteries are candidate battery
  technologies.
- ``Store`` on its own bus with one charging and one discharging ``Link``
  to an electric bus (PyPSA-Eur's batteries and H2): a battery.
- ``Line`` and ``Transformer``: lines and transformers, reactance and
  resistance on ESFEX's base; extendable ones make their corridors
  expandable.
- ``Link`` between an AC and a DC bus: an AC/DC converter; between two AC
  buses (an HVDC link): a DC bus at each end, two converters and a DC line.
- ``GlobalConstraint`` on CO2 (``primary_energy`` on ``co2_emissions``):
  the system's CO2 budget.

Costs: PyPSA charges each MW a periodic cost (``capital_cost``, or the
annuity of ``overnight_cost``, for the modelled horizon) and ESFEX an
overnight cost paid as annuities. The overnight cost is the one whose
annuity at the project's discount rate and the asset's lifetime equals
PyPSA's cost per year, so a one-year ESFEX run pays what PyPSA charges.
"""

from __future__ import annotations

import functools
import logging
import math
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Callable, Optional, Union

import numpy as np
import pandas as pd

from esfex.utils.paths import file_name_part

logger = logging.getLogger(__name__)

Progress = Optional[Callable[[str], None]]

HOURS_PER_YEAR = 8760
ELECTRIC_CARRIERS = ("AC", "DC")
DEFAULT_DATE_START = "01/01/2025 00:00"
# ESFEX charges transmission over DEFAULT_ASSET_LIFETIME years
TRANSMISSION_LIFE = 40
# Networks larger than this are slow to plan node by node (point 27)
MANY_NODES = 50
VRE_FUELS = ("Sun", "Wind", "Water")
# Carriers PyPSA-Eur gives its load-shedding generators
LOAD_SHEDDING_CARRIERS = ("load", "loadshedding", "lostload", "voll")
# Carriers of pumped hydro storage (point 23)
PUMPED_HYDRO_CARRIERS = ("phs", "pumpedhydro", "pumpedstorage", "pumpedhydrostorage", "phes")
# PyPSA(-Eur) carriers by the Grid Builder's canonical fuel keys (point 14)
_PYPSA_FUEL_KEYS = {
    "ccgt": "naturalgas", "ocgt": "naturalgas", "lignite": "coal", "ror": "water",
    "phs": "water", "hydro": "water", "onwind": "wind",
}


class PypsaImportError(Exception):
    """The network could not be imported: ``code`` names why, ``fix`` what
    to do about it."""

    def __init__(self, code: str, message: str, fix: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.fix = fix


# ── Options ───────────────────────────────────────────────────────────


@dataclass
class PypsaImportOptions:
    """The user's choice at each friction point between PyPSA and ESFEX.

    The numbers are those of the friction inventory (docs: "Importing a
    PyPSA network"). Defaults are the Studio window's starting values;
    the policy defaults are ESFEX's own for a new system.
    """

    # A. Costs
    non_fuel_om_adder: bool = False          # 1  ESFEX's non-fuel O&M added at load
    co2_price: float = 0.0                   # 2  penalties.co2_cost ($/t)
    discount_rate: Optional[float] = None    # 3  None: the network's, else 0.05
    lifetime_generation: int = 25            # 4  years, where PyPSA gives inf
    lifetime_storage: int = 20
    lifetime_converter: int = 30
    curtailment_cost: float = 20.0           # 5  $/MWh
    load_shedding_cost: Optional[float] = None  # 6 None: the network's, else 50 000
    corridor_cost: str = "cheapest"          # 7  cheapest | mean | dearest
    # B. Policies
    target_re_penetration: float = 1.0       # 8
    min_annual_increment: float = 0.01
    max_annual_increment: float = 0.10
    max_annual_investment: Optional[float] = 20e9  # 9  None: no budget
    reserve_margin: Optional[float] = None   # 10 None: no adequacy rule, else at least 1.0
    max_curtailment_ratio: float = 0.05      # 11 1.0: no cap
    reserve_static_ratio: float = 0.15       # 12 0: no static reserve
    co2_cap: str = "network"                 # 13 network | off | value
    co2_cap_value: Optional[float] = None    #    t/yr when co2_cap is "value"
    co2_violation_price: float = 500.0       #    $/t over the cap
    inertia: str = "off"                     # 14 off | typical
    # C. Time
    resolution: str = "network"              # 15 network | hourly
    investment_period: Optional[int] = None  # 16 the period of a multi-period network
    scenario: Optional[str] = None           #    the scenario of a stochastic network
    # D. Units
    carriers: dict = field(default_factory=dict)  # 18 carrier -> {"type", "fuel"}
    existing_capacity: str = "p_nom_min"     # 19 p_nom_min | p_nom | p_nom_opt
    initial_age: str = "build_year"          # 20 build_year | zero
    unlimited_factor: float = 1.0            # 21 x the bound of an unlimited extension
    unit_commitment: str = "auto"            # 22 auto | on | off
    # E. Storage
    pumped_hydro: str = "battery"            # 23 battery | reservoir
    max_dod: float = 1.0                     # 24
    # F. Network
    losses: str = "quadratic"                # 25 quadratic | pwl | none
    line_rating: str = "s_max_pu"            # 26 s_max_pu | s_nom
    investment_zones: int = 0                # 27

    CHOICES = {
        "corridor_cost": ("cheapest", "mean", "dearest"),
        "co2_cap": ("network", "off", "value"),
        "inertia": ("off", "typical"),
        "resolution": ("network", "hourly"),
        "existing_capacity": ("p_nom_min", "p_nom", "p_nom_opt"),
        "initial_age": ("build_year", "zero"),
        "unit_commitment": ("auto", "on", "off"),
        "pumped_hydro": ("battery", "reservoir"),
        "losses": ("quadratic", "pwl", "none"),
        "line_rating": ("s_max_pu", "s_nom"),
    }

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "PypsaImportOptions":
        """Options from a mapping (an options file); unknown keys and values
        out of range are errors."""
        data = dict(data or {})
        names = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - names)
        if unknown:
            raise PypsaImportError(
                "bad_options", f"Unknown import option(s): {', '.join(unknown)}.",
                f"Valid options: {', '.join(sorted(names))}.")
        opt = cls(**data)
        opt.validate()
        return opt

    def validate(self) -> None:
        def bad(key, why):
            raise PypsaImportError("bad_options", f"Import option {key}: {why}.")

        for key, allowed in self.CHOICES.items():
            if getattr(self, key) not in allowed:
                bad(key, f"{getattr(self, key)!r} is not one of {', '.join(allowed)}")
        for key in ("target_re_penetration", "max_curtailment_ratio", "reserve_static_ratio",
                    "min_annual_increment", "max_annual_increment"):
            if not 0.0 <= float(getattr(self, key)) <= 1.0:
                bad(key, "must be between 0 and 1")
        if self.reserve_margin is not None and self.reserve_margin < 1.0:
            bad("reserve_margin", "must be at least 1.0")
        if not 0.0 < self.max_dod <= 1.0:
            bad("max_dod", "must be above 0 and at most 1")
        if self.unlimited_factor <= 0:
            bad("unlimited_factor", "must be positive")
        for key in ("lifetime_generation", "lifetime_storage", "lifetime_converter"):
            if int(getattr(self, key)) < 1:
                bad(key, "must be at least 1 year")
        if self.investment_zones < 0:
            bad("investment_zones", "must not be negative")
        if self.discount_rate is not None and not 0.0 <= self.discount_rate < 1.0:
            bad("discount_rate", "must be between 0 and 1")
        if self.co2_cap == "value" and (self.co2_cap_value is None or self.co2_cap_value < 0):
            bad("co2_cap_value", "a non-negative t/yr is needed when co2_cap is 'value'")
        for key in ("co2_price", "curtailment_cost", "co2_violation_price"):
            if float(getattr(self, key)) < 0:
                bad(key, "must not be negative")
        if self.load_shedding_cost is not None and self.load_shedding_cost <= 0:
            bad("load_shedding_cost", "must be positive")
        for carrier, spec in (self.carriers or {}).items():
            if not isinstance(spec, dict) or spec.get("type") not in ("Renewable", "Non-renewable"):
                bad("carriers", f"{carrier!r} needs a type, Renewable or Non-renewable")
            if not str(spec.get("fuel") or "").strip():
                bad("carriers", f"{carrier!r} needs a fuel")


def load_options(path: Union[str, Path]) -> PypsaImportOptions:
    """The options of a YAML or JSON file."""
    import yaml

    p = Path(path)
    if not p.is_file():
        raise PypsaImportError("missing_file", f"No options file at {p}.")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise PypsaImportError("bad_options", f"{p.name} is not YAML or JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PypsaImportError("bad_options", f"{p.name} must hold a mapping of options.")
    return PypsaImportOptions.from_dict(data)


# ── Report ────────────────────────────────────────────────────────────


@dataclass
class ImportNote:
    """One element not imported, or imported with a difference."""

    component: str    # PyPSA component ("Generator", "Line", ...) or "Network"
    name: str         # PyPSA name of the element ("" for the network)
    code: str         # stable reason code ("sector_bus", "standing_loss", ...)
    message: str      # what happened, for a human


@dataclass
class PypsaImportReport:
    """What :func:`import_pypsa` made of a network."""

    source: str
    dest: str = ""
    system: str = ""
    snapshots: int = 0
    hours: int = 0
    date_start: str = DEFAULT_DATE_START
    discount_rate: float = 0.05
    created: dict = field(default_factory=dict)
    carriers: dict = field(default_factory=dict)
    not_imported: list[ImportNote] = field(default_factory=list)
    approximated: list[ImportNote] = field(default_factory=list)
    settings: list[dict] = field(default_factory=list)
    options: dict = field(default_factory=dict)

    def skip(self, component: str, name: str, code: str, message: str) -> None:
        self.not_imported.append(ImportNote(component, str(name), code, message))

    def approx(self, component: str, name: str, code: str, message: str) -> None:
        self.approximated.append(ImportNote(component, str(name), code, message))

    def to_dict(self) -> dict:
        return asdict(self)


# ── Small helpers ─────────────────────────────────────────────────────


def crf(rate: float, life: float) -> float:
    """Capital recovery factor, as the master's ``capital_recovery_factor``."""
    if rate <= 0:
        return 1.0 / life
    g = (1.0 + rate) ** life
    return rate * g / (g - 1.0)


def _annuity(rate: float, life: float) -> float:
    """PyPSA's annuity factor (``pypsa.costs.annuity``): an infinite life
    pays the rate alone."""
    if not np.isfinite(life):
        return rate if rate > 0 else 0.0
    if rate <= 0:
        return 1.0 / life
    return rate / (1.0 - (1.0 + rate) ** -life)


def _num(v, default: float = 0.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(f) else f


def _key(name) -> str:
    """Lower case without spaces, ``_`` or ``-``."""
    return "".join(str(name or "").lower().split()).replace("_", "").replace("-", "")


def classify_carrier(carrier: str, co2: float) -> tuple[str, str]:
    """``(type, fuel)`` of an ESFEX unit for a PyPSA carrier.

    A carrier that emits CO2, or a nuclear one, is non-renewable and keeps
    its name as the fuel. The others are renewable: sun, wind and water by
    their name (ESFEX's variable renewables follow their availability
    profile and are what curtailment measures); any other one (biomass,
    geothermal) keeps its name and is dispatchable.
    """
    key = _key(carrier)
    if co2 > 0 or "nuclear" in key or "uranium" in key:
        return "Non-renewable", carrier
    if any(k in key for k in ("solar", "pv", "photovoltaic", "sun")):
        return "Renewable", "Sun"
    if "wind" in key:
        return "Renewable", "Wind"
    if key in ("ror", "runofriver", "hydro", "water", "phs") or key.startswith("hydro"):
        return "Renewable", "Water"
    return "Renewable", carrier


def typical_inertia(carrier: str) -> float:
    """Inertia constant H (s) the Grid Builder gives a unit of this carrier's
    fuel (its fleet-average table); 0 for an unknown one."""
    from esfex.visualization.workflows.grid_mapping_builder import _normalize_fuel_key
    from esfex.visualization.workflows.grid_mapping_quality import estimate_generator_defaults

    key = _key(carrier)
    canonical = _PYPSA_FUEL_KEYS.get(key)
    if canonical is None:
        if key.startswith("offwind") or "wind" in key:
            canonical = "wind"
        elif key.startswith("solar") or key in ("pv", "photovoltaic"):
            canonical = "sun"
        else:
            canonical = _normalize_fuel_key(str(carrier))
    return float(estimate_generator_defaults(canonical).get("inertia_s", 0.0) or 0.0)


def _is_load_shedding(gen) -> bool:
    return _key(gen.get("carrier")) in LOAD_SHEDDING_CARRIERS


class _Names:
    """Unique ESFEX keys from PyPSA names (letters, digits, ``.``, ``_``, ``-``)."""

    def __init__(self):
        self._used: set[str] = set()

    def __call__(self, name, default: str = "x") -> str:
        base = file_name_part(str(name)) or default
        key, k = base, 2
        while key in self._used:
            key = f"{base}_{k}"
            k += 1
        self._used.add(key)
        return key


# ── Loading ───────────────────────────────────────────────────────────


def _open_netcdf(path: Path):
    """The netCDF file as an xarray Dataset, read through h5py (the
    ``h5netcdf`` engine) when it is installed. ESFEX loads h5py, and the
    netCDF4 library bundles another HDF5: once h5py is loaded, netCDF4
    fails to open any file ("NetCDF: HDF error")."""
    import xarray as xr

    try:
        import h5netcdf  # noqa: F401
    except ImportError:
        return xr.open_dataset(path)
    return xr.open_dataset(path, engine="h5netcdf")


def load_network(source: Union[str, Path]):
    """The PyPSA network of a netCDF or HDF5 file or of a CSV folder (a CSV
    file of the folder names it too)."""
    try:
        import pypsa
    except ImportError as exc:  # pragma: no cover - pypsa is a dependency
        raise PypsaImportError("missing_dependency", "PyPSA is not installed.",
                               "pip install pypsa") from exc
    p = Path(source)
    if p.is_file() and p.suffix.lower() == ".csv":
        p = p.parent
    if not p.exists():
        raise PypsaImportError("missing_file", f"No network at {p}.",
                               "Give a .nc or .h5 file or a folder of PyPSA CSV files.")
    if p.is_file() and p.suffix.lower() not in (".nc", ".h5", ".hdf5"):
        raise PypsaImportError("unknown_format", f"{p.name} is not a PyPSA network file.",
                               "Give a .nc (netCDF) or .h5 (HDF5) file or a CSV folder.")
    try:
        if p.suffix.lower() == ".nc":
            n = pypsa.Network()
            n.import_from_netcdf(_open_netcdf(p))
        else:
            n = pypsa.Network(str(p))
    except Exception as exc:
        raise PypsaImportError("unreadable", f"PyPSA could not read {p}: {exc}") from exc
    if p.is_dir() and len(n.buses) == 0:
        raise PypsaImportError("empty", f"{p} holds no PyPSA buses.",
                               "A CSV folder needs at least buses.csv.")
    return n


def _periods(n) -> list:
    ip = getattr(n, "investment_periods", None)
    if ip is None or len(ip) == 0:
        return []
    return [int(p) if float(p).is_integer() else p for p in list(ip)]


def _scenarios(n) -> list:
    if not getattr(n, "has_scenarios", False):
        return []
    sc = n.scenarios
    return [str(s) for s in list(sc.index if isinstance(sc, (pd.Series, pd.DataFrame)) else sc)]


def _select(n, opt: PypsaImportOptions):
    """The network of the chosen scenario, and the chosen investment period
    (``None`` for a single-period network)."""
    scenarios = _scenarios(n)
    if scenarios:
        s = opt.scenario if opt.scenario is not None else scenarios[0]
        if str(s) not in scenarios:
            raise PypsaImportError("bad_options", f"No scenario {s!r} in the network.",
                                   f"Scenarios: {', '.join(scenarios)}.")
        n = n.get_scenario(str(s))
    periods = _periods(n)
    if not periods:
        if opt.investment_period is not None:
            raise PypsaImportError("bad_options", "The network has no investment periods.",
                                   "Leave investment_period empty.")
        return n, None
    p = opt.investment_period if opt.investment_period is not None else periods[0]
    if p not in periods:
        raise PypsaImportError("bad_options", f"No investment period {p} in the network.",
                               f"Periods: {', '.join(str(x) for x in periods)}.")
    return n, p


# ── The import ────────────────────────────────────────────────────────


class _Importer:
    """Builds the Studio state and the base configuration of one system."""

    def __init__(self, n, system: str, report: PypsaImportReport, folder: Path,
                 progress: Progress, opt: PypsaImportOptions, period=None):
        from esfex.visualization.data.gui_model import GuiGlobalSettings, GuiModel, GuiSystemState

        self.n = n
        self.r = report
        self.folder = folder
        self.say = progress or (lambda _t: None)
        self.system = system
        self.opt = opt
        self.period = period
        self.model = GuiModel()
        self.model.load_state(GuiSystemState(name=system))
        self.state = self.model.state
        self.gs = GuiGlobalSettings()
        self.base_mva = float(self.state.ac_power_flow.base_mva)
        self.keys = _Names()
        self.files = _Names()
        self.node_of: dict[str, int] = {}      # PyPSA electric bus -> node index
        self.bus_of: dict[str, str] = {}       # PyPSA electric bus -> ESFEX bus id
        self.techs: dict[str, dict] = {}       # candidate technologies (by key)
        self.bat_techs: dict[str, dict] = {}   # candidate battery technologies
        self.fuels: dict[str, float] = {}      # non-renewable / dispatchable fuels: CO2
        self.expandable: list[dict] = []       # branches PyPSA may extend
        self.fixed_branches: list[tuple] = []  # (component, name, node a, node b)
        self.co2_budget: Optional[float] = None
        self.peak = 0.0                         # system peak demand (MW)
        self.energy = 0.0                       # demand over the hours (MWh)
        self.sector_buses: dict[str, str] = {}  # bus -> carrier (not imported)
        self.store_buses: set[str] = set()      # sector buses that became batteries
        self.used_links: set[str] = set()
        self.committable = False
        self.shedding_cost: Optional[float] = None
        self.solved = self._is_solved()
        self.counts = {k: 0 for k in (
            "nodes", "buses", "loads", "generators", "reservoirs", "batteries",
            "lines", "transformers", "converters", "dc_links",
            "technologies", "battery_technologies", "expandable_branches")}
        self._discount_rate()

    def _is_solved(self) -> bool:
        n = self.n
        for df, attr in ((n.generators, "p_nom_opt"), (n.storage_units, "p_nom_opt"),
                         (n.lines, "s_nom_opt"), (n.links, "p_nom_opt")):
            if attr in df.columns and (df[attr].fillna(0) > 0).any():
                return True
        return False

    def _discount_rate(self) -> None:
        """Point 3: the option's rate, else the network's (when all its
        components with a rate share one), else the system default."""
        rate = self.opt.discount_rate
        if rate is None:
            rate = network_discount_rate(self.n)
        if rate is None:
            rate = float(self.state.settings.discount_rate)
        self.rate = float(rate)
        self.state.settings.discount_rate = self.rate
        self.r.discount_rate = self.rate

    # -- time ----------------------------------------------------------

    def _time(self) -> None:
        n, r = self.n, self.r
        if self.period is not None:
            sns = n.snapshots[n.snapshots.get_level_values(0) == self.period]
            stamps = sns.get_level_values(-1)
        else:
            sns = n.snapshots
            stamps = sns
        if len(sns) == 0:
            raise PypsaImportError("empty", "The network has no snapshots.")
        self.sns = sns
        w = n.snapshot_weightings.loc[sns, "objective"].astype(float).to_numpy()
        reps = np.maximum(np.rint(w).astype(int), 1)
        if not np.allclose(w, reps):
            r.approx("Network", "", "snapshot_weightings",
                     "Snapshot weightings are not whole hours; each snapshot is repeated "
                     "for its weighting rounded to whole hours (at least 1).")
        self.reps = reps
        self.hours = int(reps.sum())
        r.snapshots, r.hours = len(w), self.hours
        self.nyears = float(w.sum()) / HOURS_PER_YEAR
        # PyPSA charges capital_cost for the horizon of a single-period
        # network and per year in a multi-period one
        self.cost_years = 1.0 if self.period is not None else self.nyears
        self.step = int(reps[0]) if len(set(reps.tolist())) == 1 else 1
        # Point 15, set whatever the user's preferred resolution for new projects
        self.gs.resolution_hours = self.step if self.opt.resolution == "network" else 1
        first = stamps[0]
        self.start_year = 2025
        if isinstance(first, pd.Timestamp):
            if isinstance(self.period, int) and first.year != self.period:
                # A period's snapshots often repeat one weather year: the
                # project starts in the period's year
                try:
                    first = first.replace(year=self.period)
                except ValueError:  # 29 February
                    first = first.replace(year=self.period, day=28)
                r.approx("Network", "", "period_year",
                         f"The snapshots are dated {stamps[0].year}; the project starts in "
                         f"{self.period}, the investment period imported.")
            r.date_start = first.strftime("%d/%m/%Y %H:%M")
            self.start_year = first.year
        else:
            r.approx("Network", "", "snapshots_not_dates",
                     f"Snapshots are not dates; the project starts at {DEFAULT_DATE_START}.")
        self.gs.date_start = r.date_start
        self.gs.model_clock = "UTC"
        if self.hours != HOURS_PER_YEAR and not (self.hours == 8784 and isinstance(first, pd.Timestamp)):
            r.approx("Network", "", "year_length",
                     f"The network covers {self.hours} h; ESFEX years are {HOURS_PER_YEAR} h. "
                     "Costs per year are PyPSA's costs for the horizon divided by "
                     f"{self.nyears:.4g} years.")
        r.approx("Network", "", "one_year",
                 "The project holds one year of data; a run of several years repeats it "
                 "without growth.")

    def dense(self, comp: str, attr: str, names) -> pd.DataFrame:
        return self.n.get_switchable_as_dense(comp, attr, snapshots=self.sns)[list(names)]

    def series(self, comp: str, attr: str, names) -> pd.DataFrame:
        """Hourly values of *attr* (snapshots repeated for their weighting)."""
        df = self.dense(comp, attr, names)
        return pd.DataFrame(np.repeat(df.to_numpy(dtype=float), self.reps, axis=0),
                            columns=list(names))

    def _dynamic(self, comp: str, attr: str, name) -> bool:
        dyn = getattr(self.n, f"{self._list_name(comp)}_t", None)
        df = dyn.get(attr) if dyn is not None else None
        return df is not None and name in getattr(df, "columns", [])

    def varies(self, comp: str, attr: str, name) -> bool:
        if not self._dynamic(comp, attr, name):
            return False
        v = self.dense(comp, attr, [name])[name].to_numpy(dtype=float)
        return bool(len(v) and np.nanmax(v) - np.nanmin(v) > 1e-12)

    @staticmethod
    def _list_name(comp: str) -> str:
        return {"Generator": "generators", "Load": "loads", "StorageUnit": "storage_units",
                "Store": "stores", "Line": "lines", "Link": "links",
                "Transformer": "transformers"}[comp]

    def mean(self, comp: str, attr: str, name, static) -> float:
        """Static value, or the hour-weighted mean of a time-varying one."""
        if not self._dynamic(comp, attr, name):
            return _num(static)
        return float(np.mean(self.series(comp, attr, [name])[name].to_numpy()))

    def write(self, sub: str, stem: str, data, header=None) -> str:
        """Write an hourly CSV under the staging folder; its project path."""
        d = self.folder / sub
        d.mkdir(parents=True, exist_ok=True)
        name = self.files(stem, "profile") + ".csv"
        arr = np.asarray(data, dtype=float)
        if arr.ndim == 1:
            arr = arr[:, None]
        with open(d / name, "w", encoding="utf-8") as f:
            if header:
                f.write(",".join(str(h).replace(",", " ") for h in header) + "\n")
            np.savetxt(f, arr, fmt="%.6g", delimiter=",")
        return f"{sub}/{name}"

    # -- costs, lives and sizes ----------------------------------------

    def per_year(self, row) -> float:
        """PyPSA's periodic investment cost of one unit, per year."""
        on = _num(row.get("overnight_cost"), math.nan)
        if not math.isnan(on):
            rate = _num(row.get("discount_rate"), self.rate)
            return on * _annuity(rate, _num(row.get("lifetime"), math.inf))
        return _num(row.get("capital_cost")) / self.cost_years

    def fom(self, row) -> float:
        return _num(row.get("fom_cost")) / self.cost_years

    def overnight(self, row, life: int, per: float = 1.0) -> float:
        """ESFEX overnight cost of one unit (per *per* units of PyPSA's)."""
        return self.per_year(row) / per / crf(self.rate, life)

    def life(self, row, kind: str) -> int:
        """Point 4: an ESFEX lifetime (whole years) from PyPSA's."""
        f = _num(row.get("lifetime"), math.inf)
        if not np.isfinite(f) or f <= 0:
            return int({"generation": self.opt.lifetime_generation,
                        "storage": self.opt.lifetime_storage,
                        "converter": self.opt.lifetime_converter}[kind])
        return max(1, int(round(f)))

    def entry(self, comp: str, name, row, life: int) -> dict[str, int]:
        """Point 20: a unit's age at the project's start, or the year it
        enters service when that is later."""
        by = int(_num(row.get("build_year")))
        if self.opt.initial_age == "build_year" and by > self.start_year:
            return {"initial_age": 0, "in_service_year": by}
        return {"initial_age": self.age(comp, name, row, life)}

    def age(self, comp: str, name, row, life: int) -> int:
        """Point 20: years in service at the project's start (a converter,
        which has no in-service year, is new when it is built later)."""
        if self.opt.initial_age != "build_year":
            return 0
        by = int(_num(row.get("build_year")))
        if by <= 0:
            return 0
        if by > self.start_year:
            self.r.approx(comp, name, "future_build",
                          f"Built in {by}, after the project's start; imported as new.")
            return 0
        a = self.start_year - by
        if a >= life:
            self.r.approx(comp, name, "past_lifetime",
                          f"Built in {by} with a {life}-year life: it is past its life at "
                          "the start and retires unless its life is extended.")
        return a

    def existing(self, comp: str, name, row, attr: str = "p_nom") -> tuple[float, bool]:
        """Point 19: the installed capacity of an element and whether PyPSA
        may extend it."""
        ext = bool(row.get(f"{attr}_extendable", False))
        if not ext:
            return _num(row.get(attr)), False
        how = self.opt.existing_capacity
        if how == "p_nom":
            return _num(row.get(attr)), True
        if how == "p_nom_opt":
            if self.solved:
                return _num(row.get(f"{attr}_opt")), True
            if not getattr(self, "_unsolved_noted", False):
                self._unsolved_noted = True
                self.r.approx("Network", "", "not_solved",
                              "The network has no optimised capacities; the extendable "
                              "elements start from their minimum instead.")
        return _num(row.get(f"{attr}_min")), True

    def room(self, comp: str, name, row, attr: str, exist: float, bound: float,
             what: str) -> float:
        """What PyPSA may still build: its maximum less the existing part,
        or *bound* x the option's factor where PyPSA sets none (point 21)."""
        hi = _num(row.get(f"{attr}_max"), math.inf)
        if np.isfinite(hi):
            return max(0.0, hi - exist)
        b = bound * self.opt.unlimited_factor
        self.r.approx(comp, name, "unlimited",
                      f"PyPSA sets no limit; ESFEX takes {b:.6g} {what}.")
        return b

    def _active(self, comp: str, df: pd.DataFrame, report: bool = True) -> pd.DataFrame:
        if not len(df):
            return df
        if self.period is not None:
            on = self.n.get_active_assets(comp, self.period).reindex(df.index).fillna(False)
        elif "active" in df.columns:
            on = df["active"].astype(bool)
        else:
            return df
        on = on.astype(bool)
        for name in (df.index[~on] if report else []):
            self.r.skip(comp, name, "inactive", "Not active in the network"
                        + (f" in {self.period}." if self.period is not None else "."))
        return df.loc[on]

    # -- network -------------------------------------------------------

    def buses(self) -> None:
        n, r = self.n, self.r
        self.say("Buses and demand…")
        loads = self._active("Load", n.loads)
        on_load = set(loads.bus)
        bad_xy = False
        for name, b in n.buses.iterrows():
            carrier = str(b.get("carrier") or "AC")
            if carrier not in ELECTRIC_CARRIERS:
                self.sector_buses[name] = carrier
                continue
            x, y = _num(b.get("x")), _num(b.get("y"))
            if not (-180 <= x <= 180 and -90 <= y <= 90):
                x = y = 0.0
                bad_xy = True
            idx = self.model.add_node(name=str(name))
            node = self.state.nodes[idx]
            node.centroid_lat, node.centroid_lng = y, x
            v = _num(b.get("v_nom"), 1.0) or 1.0
            load = name in on_load and carrier == "AC"
            bid = self.model.add_bus(
                parent_node=idx, name=str(name), voltage_kv=v, current_type=carrier,
                role="load" if load else "connection", demand_fraction=1.0 if load else 0.0,
                latitude=y, longitude=x)
            self.node_of[name], self.bus_of[name] = idx, bid
            self.counts["nodes"] += 1
            self.counts["buses"] += 1
        if bad_xy:
            r.approx("Bus", "", "coordinates",
                     "Some bus coordinates are not longitude/latitude; those nodes are at 0, 0.")
        if not self.node_of:
            raise PypsaImportError("no_electric_bus", "The network has no AC or DC bus.")
        from esfex.visualization.data.gui_model import GeoPoint
        lats = [nd.centroid_lat for nd in self.state.nodes]
        lngs = [nd.centroid_lng for nd in self.state.nodes]
        self.state.map_center = GeoPoint(float(np.mean(lats)), float(np.mean(lngs)))
        self.state.map_zoom = 5

        # Demand: the loads of each bus, as consumption (sign -1 = load)
        elec = loads[loads.bus.isin(self.node_of)]
        for name in loads.index.difference(elec.index):
            r.skip("Load", name, "sector_load", "Load on a bus that is not electric.")
        if len(elec):
            p = self.series("Load", "p_set", elec.index)
            sign = -elec["sign"].astype(float).to_numpy() if "sign" in elec else 1.0
            p = p * sign
            by_bus = p.T.groupby(elec.bus.to_numpy()).sum().T
            total = by_bus.sum(axis=1).to_numpy()
            self.peak, self.energy = float(total.max()), float(total.sum())
            for bus, col in by_bus.items():
                d = col.to_numpy()
                if (d < 0).any():
                    r.approx("Load", bus, "negative_demand",
                             f"The bus's demand is negative in {(d < 0).sum()} h; ESFEX reads "
                             "it as it is.")
                node = self.state.nodes[self.node_of[bus]]
                node.demand.csv_path = self.write("demand", str(bus), d)
                node.demand.num_hours = len(d)
                node.demand.peak_mw = float(d.max())
                node.demand.total_mwh = float(d.sum())
            self.counts["loads"] = len(elec)
        if len(self.node_of) > MANY_NODES and self.opt.investment_zones == 0:
            r.approx("Network", "", "many_nodes",
                     f"{len(self.node_of)} nodes, each deciding its candidates alone; "
                     "investment zones make the master of a large network faster.")

    # -- generators ----------------------------------------------------

    def _carrier(self, carrier) -> tuple[str, str]:
        """Point 18: the carrier's type and fuel, the user's where given."""
        carrier = str(carrier or "")
        co2 = carrier_co2(self.n, carrier)
        spec = (self.opt.carriers or {}).get(carrier)
        if spec:
            kind, fuel = spec["type"], str(spec["fuel"])
        else:
            kind, fuel = classify_carrier(carrier or "unknown", co2)
        self.r.carriers.setdefault(carrier, {"type": kind, "fuel": fuel, "co2_emissions": co2})
        if fuel not in VRE_FUELS:
            self.fuels[fuel] = co2
        return kind, fuel

    def inertia(self, carrier) -> float:
        """Point 14: H of a unit of *carrier*, when the user asks for it."""
        return typical_inertia(str(carrier or "")) if self.opt.inertia == "typical" else 0.0

    def _gen_common(self, g, name, kind, fuel) -> dict:
        """Operating fields shared by a unit and a candidate."""
        comp = "Generator"
        mc = self.mean(comp, "marginal_cost", name, g.get("marginal_cost"))
        if self.varies(comp, "marginal_cost", name):
            self.r.approx(comp, name, "marginal_cost_series",
                          f"Time-varying marginal cost; ESFEX takes its mean, {mc:.4g}/MWh.")
        if _num(g.get("marginal_cost_quadratic")):
            self.r.approx(comp, name, "quadratic_cost", "The quadratic marginal cost is left out.")
        if _num(g.get("shut_down_cost")) or _num(g.get("stand_by_cost")):
            self.r.approx(comp, name, "shut_down_cost",
                          "Shut-down and stand-by costs are left out.")
        pmin = _num(g.get("p_min_pu"))
        if self.varies(comp, "p_min_pu", name):
            self.r.approx(comp, name, "p_min_pu_series",
                          "Time-varying minimum output is left out.")
            pmin = 0.0
        if bool(g.get("committable", False)) or pmin > 0:
            self.committable = True

        def ramp(v) -> float:
            # PyPSA's limit is per snapshot, ESFEX's per hour
            return 1.0 if math.isnan(_num(v, math.nan)) else min(1.0, _num(v) / self.step)

        eff = _num(g.get("efficiency"), 1.0) or 1.0
        vre = fuel in VRE_FUELS
        return {
            "fuel_cost": 0.0 if vre else mc, "maintenance_cost": mc if vre else 0.0,
            "eff": eff, "ramp_up": ramp(g.get("ramp_limit_up")),
            "ramp_down": ramp(g.get("ramp_limit_down")), "min_power": pmin,
            "start_up_cost": _num(g.get("start_up_cost")),
            "min_up": int(_num(g.get("min_up_time"))), "min_down": int(_num(g.get("min_down_time"))),
            "fixed_cost": self.fom(g), "inertia": self.inertia(g.get("carrier")),
        }

    def generators(self) -> None:
        n, r = self.n, self.r
        self.say("Generators…")
        gens = self._active("Generator", n.generators)
        shed = []
        for name, g in gens.iterrows():
            if g.bus not in self.node_of:
                r.skip("Generator", name, "sector_generator", "Generator on a bus that is not electric.")
                continue
            sign = _num(g.get("sign"), 1.0)
            if _is_load_shedding(g) and sign > 0:
                shed.append((name, _num(g.get("marginal_cost")) / sign))
                continue
            if sign != 1.0:
                r.skip("Generator", name, "sign",
                       f"sign = {g.get('sign')}: a generator that consumes.")
                continue
            kind, fuel = self._carrier(g.get("carrier"))
            common = self._gen_common(g, name, kind, fuel)
            exist, ext = self.existing("Generator", name, g)
            profile = None
            if self.varies("Generator", "p_max_pu", name) or _num(g.get("p_max_pu"), 1.0) != 1.0:
                prof = self.series("Generator", "p_max_pu", [name])[name].to_numpy()
                if (prof > 1.0).any() or (prof < 0.0).any():
                    r.approx("Generator", name, "p_max_pu_range",
                             "Availability outside 0-1 is clipped to 0-1 by ESFEX.")
                profile = prof
            life = self.life(g, "generation")
            if exist > 0:
                key = self.keys(name, "unit")
                avail = self.write("availability", key, profile) if profile is not None else None
                self.model.add_generator_instance(
                    key, str(name), kind, fuel, bus=self.bus_of[g.bus],
                    rated_power=exist, min_power=common["min_power"],
                    life_time=life, **self.entry("Generator", name, g, life),
                    fuel_cost=common["fuel_cost"], maintenance_cost=common["maintenance_cost"],
                    fixed_cost=common["fixed_cost"], eff_at_rated=common["eff"],
                    eff_at_min=common["eff"], ramp_up=common["ramp_up"],
                    ramp_down=common["ramp_down"], start_up_cost=common["start_up_cost"],
                    min_up=common["min_up"], min_down=common["min_down"],
                    inertia=common["inertia"], availability_file=avail,
                    current_type=self.state.buses[self.bus_of[g.bus]].current_type,
                    latitude=self.state.nodes[self.node_of[g.bus]].centroid_lat,
                    longitude=self.state.nodes[self.node_of[g.bus]].centroid_lng)
                self.counts["generators"] += 1
            if ext:
                a = profile if profile is not None else np.ones(1)
                hi, mean = float(np.max(a)), float(np.mean(a))
                bound = max(self.peak / hi if hi > 0 else 0.0,
                            self.energy / (mean * self.hours) if mean > 0 else 0.0)
                room = self.room("Generator", name, g, "p_nom", exist, bound,
                                 "MW, what alone covers the system's peak demand or, at its "
                                 "mean availability, the demand over the year")
                if room > 0:
                    self._candidate(name, g, kind, fuel, common, profile, room, life)
        self._load_shedding(shed)

    def _load_shedding(self, shed: list) -> None:
        """Point 6: the cost of shedding load."""
        costs = sorted({round(c, 6) for _, c in shed})
        if self.opt.load_shedding_cost is not None:
            self.shedding_cost = float(self.opt.load_shedding_cost)
        elif costs:
            self.shedding_cost = float(costs[-1])
        voll = (self.shedding_cost if self.shedding_cost is not None
                else float(self.state.penalties.loss_of_load))
        for name, c in shed:
            self.r.skip("Generator", name, "load_shedding",
                        f"Load shedding ({c:.6g} $/MWh): ESFEX sheds load at its own cost, "
                        f"{voll:.6g} $/MWh.")
        if len(costs) > 1 and self.opt.load_shedding_cost is None:
            self.r.approx("Network", "", "load_shedding_costs",
                          f"Load shedding costs from {costs[0]:.6g} to {costs[-1]:.6g} $/MWh; "
                          "ESFEX takes the highest.")

    def _candidate(self, name, g, kind, fuel, common, profile, room, life) -> None:
        node = self.node_of[g.bus]
        carrier = str(g.get("carrier") or "generator")
        key, k = file_name_part(carrier) or "generator", 2
        while key in self.techs and node in self.techs[key]["nodes"]:
            key = f"{file_name_part(carrier) or 'generator'}_{k}"
            k += 1
        t = self.techs.setdefault(key, {"name": key, "type": kind, "fuel": fuel,
                                        "life": life, "nodes": {}, "profiles": {}})
        if life != t["life"]:
            self.r.approx("Generator", name, "technology_lifetime",
                          f"Lifetime {life} y; the technology {key!r} takes {t['life']} y.")
        t["nodes"][node] = dict(common, cost=self.overnight(g, t["life"]), max=room, source=name)
        if profile is not None:
            t["profiles"][node] = profile

    # -- storage -------------------------------------------------------

    def storage_units(self) -> None:
        n, r = self.n, self.r
        self.say("Storage…")
        su = self._active("StorageUnit", n.storage_units)
        for name, s in su.iterrows():
            if s.bus not in self.node_of:
                r.skip("StorageUnit", name, "sector_storage", "Storage on a bus that is not electric.")
                continue
            inflow = self.series("StorageUnit", "inflow", [name])[name].to_numpy()
            pumped = _key(s.get("carrier")) in PUMPED_HYDRO_CARRIERS
            if (inflow > 0).any() or (pumped and self.opt.pumped_hydro == "reservoir"):
                self._reservoir(name, s, inflow)
            else:
                self._storage_unit_battery(name, s)

    def _soc0(self, cyclic: bool, initial: float, cap: float) -> float:
        if cyclic or cap <= 0:
            return 0.5
        return float(min(1.0, max(0.0, initial / cap)))

    def _reservoir(self, name, s, inflow) -> None:
        r = self.r
        p_nom, ext = self.existing("StorageUnit", name, s)
        if ext:
            r.approx("StorageUnit", name, "extendable_hydro",
                     "Hydro with a reservoir is not a candidate in ESFEX; only its "
                     "installed part is imported.")
        if p_nom <= 0:
            r.skip("StorageUnit", name, "no_capacity", "Hydro unit without capacity.")
            return
        cap = p_nom * _num(s.get("max_hours"), 1.0)
        key = self.keys(name, "hydro")
        profile = None
        if self.varies("StorageUnit", "p_max_pu", name) or _num(s.get("p_max_pu"), 1.0) != 1.0:
            profile = self.series("StorageUnit", "p_max_pu", [name])[name].to_numpy()
        pmin = _num(s.get("p_min_pu"))
        eta_store = _num(s.get("efficiency_store"), 1.0)
        pump = p_nom * -pmin if (pmin < 0 and eta_store > 0) else 0.0
        mc = self.mean("StorageUnit", "marginal_cost", name, s.get("marginal_cost"))
        life = self.life(s, "generation")
        self.model.add_generator_instance(
            key, str(name), "Renewable", "Water", bus=self.bus_of[s.bus],
            rated_power=p_nom, life_time=life,
            **self.entry("StorageUnit", name, s, life),
            maintenance_cost=mc, fixed_cost=self.fom(s),
            eff_at_rated=1.0, eff_at_min=1.0, inertia=self.inertia(s.get("carrier")),
            availability_file=self.write("availability", key, profile) if profile is not None else None,
            reservoir_capacity=cap,
            reservoir_initial_level=self._soc0(bool(s.get("cyclic_state_of_charge", False)),
                                               _num(s.get("state_of_charge_initial")), cap),
            reservoir_min_level=0.0, reservoir_max_level=1.0,
            reservoir_inflow_file=self.write("inflow", key, inflow),
            reservoir_turbine_efficiency=_num(s.get("efficiency_dispatch"), 1.0),
            reservoir_evaporation_rate=_num(s.get("standing_loss")),
            reservoir_pump_capacity=pump, reservoir_pump_efficiency=eta_store if pump else 0.85,
            reservoir_spillage_allowed=True,
            current_type=self.state.buses[self.bus_of[s.bus]].current_type)
        self.counts["reservoirs"] += 1

    def _battery(self, comp, name, row, bus, *, power, charge, energy, eta_c, eta_d, soc0,
                 life, cost=0.0, fixed=0.0) -> None:
        key = self.keys(name, "battery")
        self.model.add_battery_instance(
            key, str(name), bus=self.bus_of[bus], rated_power=power, capacity=energy,
            MaxChargePower=charge, MaxDischargePower=power,
            efficiency_charge=eta_c, efficiency_discharge=eta_d, soc_initial=soc0,
            max_DoD=self.opt.max_dod, life_time=life,
            **self.entry(comp, name, row, life),
            throughput_degradation_cost=cost, fixed_cost=fixed,
            current_type=self.state.buses[self.bus_of[bus]].current_type)
        self.counts["batteries"] += 1

    def _storage_unit_battery(self, name, s) -> None:
        r = self.r
        for attr, code in (("standing_loss", "standing_loss"), ("spill_cost", "spill_cost"),
                           ("marginal_cost_storage", "storage_cost")):
            if _num(s.get(attr)):
                r.approx("StorageUnit", name, code, f"{attr} is left out.")
        for attr in ("p_max_pu", "p_min_pu"):
            if self.varies("StorageUnit", attr, name):
                r.approx("StorageUnit", name, f"{attr}_series", f"Time-varying {attr} is left out.")
        hours = _num(s.get("max_hours"), 1.0)
        pmax, pmin = _num(s.get("p_max_pu"), 1.0), _num(s.get("p_min_pu"), -1.0)
        mc = self.mean("StorageUnit", "marginal_cost", name, s.get("marginal_cost"))
        eta_c, eta_d = _num(s.get("efficiency_store"), 1.0), _num(s.get("efficiency_dispatch"), 1.0)
        cyclic = bool(s.get("cyclic_state_of_charge", False))
        life = self.life(s, "storage")
        exist, ext = self.existing("StorageUnit", name, s)
        if exist > 0:
            self._battery("StorageUnit", name, s, s.bus, power=exist * pmax,
                          charge=exist * max(0.0, -pmin), energy=exist * hours,
                          eta_c=eta_c, eta_d=eta_d,
                          soc0=self._soc0(cyclic, _num(s.get("state_of_charge_initial")),
                                          exist * hours),
                          life=life, cost=mc, fixed=self.fom(s))
        if ext:
            room = self.room("StorageUnit", name, s, "p_nom", exist, self.peak,
                             "MW, the system's peak demand")
            if room > 0:
                self._bat_candidate(
                    str(s.get("carrier") or "storage"), name, s.bus,
                    cost_p=self.overnight(s, life), cost_e=0.0, room_p=room,
                    room_e=room * hours, dur=(hours, hours), eta_c=eta_c, eta_d=eta_d,
                    soc0=0.5 if cyclic else 0.0, life=life, cost=mc, fixed=self.fom(s))

    def _bat_candidate(self, carrier, name, bus, *, cost_p, cost_e, room_p, room_e, dur,
                       eta_c, eta_d, soc0, life, cost, fixed) -> None:
        node = self.node_of[bus]
        key, k = file_name_part(carrier) or "storage", 2
        while key in self.bat_techs and node in self.bat_techs[key]["nodes"]:
            key = f"{file_name_part(carrier) or 'storage'}_{k}"
            k += 1
        t = self.bat_techs.setdefault(key, {"name": key, "life": life, "dur": dur, "nodes": {}})
        if dur != t["dur"]:
            lo, hi = min(t["dur"][0], dur[0]), max(t["dur"][1], dur[1])
            self.r.approx("StorageUnit", name, "storage_duration",
                          f"Duration {dur[0]:g}-{dur[1]:g} h; the technology {key!r} allows "
                          f"{lo:g}-{hi:g} h at every node.")
            t["dur"] = (lo, hi)
        t["nodes"][node] = {"cost_p": cost_p, "cost_e": cost_e, "room_p": room_p,
                            "room_e": room_e, "eta_c": eta_c, "eta_d": eta_d, "soc0": soc0,
                            "cost": cost, "fixed": fixed}

    def stores(self) -> None:
        """Stores on their own bus with one charger and one discharger link
        to an electric bus become batteries; other stores are not imported."""
        n, r = self.n, self.r
        stores = self._active("Store", n.stores)
        links = self._active("Link", n.links, report=False)
        for name, st in stores.iterrows():
            b = st.bus
            if b in self.node_of:
                r.skip("Store", name, "store_on_electric_bus",
                       "A store on an electric bus has no power limit; ESFEX needs one.")
                continue
            ins = links[(links.bus1 == b) & links.bus0.isin(self.node_of)]
            outs = links[(links.bus0 == b) & links.bus1.isin(self.node_of)]
            others = (links[(links.bus0 == b) | (links.bus1 == b)].index
                      .difference(ins.index).difference(outs.index))
            crowd = (len(stores[stores.bus == b]) > 1 or (n.generators.bus == b).any()
                     or (n.loads.bus == b).any() or (n.storage_units.bus == b).any())
            if (len(ins) != 1 or len(outs) != 1 or len(others) or crowd
                    or ins.iloc[0].bus0 != outs.iloc[0].bus1):
                r.skip("Store", name, "store_pattern",
                       "Only a store with one charging and one discharging link to one "
                       "electric bus, alone on its bus, is a battery in ESFEX.")
                continue
            li, lo = ins.iloc[0], outs.iloc[0]
            if self._multi_output(li) or self._multi_output(lo):
                r.skip("Store", name, "store_pattern", "Its links have more than two buses.")
                continue
            self.used_links.update([ins.index[0], outs.index[0]])
            self.store_buses.add(b)
            self._store_battery(name, st, li, ins.index[0], lo, outs.index[0])

    def _store_battery(self, name, st, li, li_name, lo, lo_name) -> None:
        r = self.r
        eta_c, eta_d = _num(li.get("efficiency"), 1.0), _num(lo.get("efficiency"), 1.0)
        exts = [bool(st.get("e_nom_extendable", False)), bool(li.get("p_nom_extendable", False)),
                bool(lo.get("p_nom_extendable", False))]
        if any(exts) and not all(exts):
            r.skip("Store", name, "mixed_extendability",
                   f"The store and its links {li_name!r}, {lo_name!r} are not all extendable "
                   "or all fixed; ESFEX builds a battery's power and energy together.")
            return
        if _num(st.get("standing_loss")):
            r.approx("Store", name, "standing_loss", "standing_loss is left out.")
        ebus = li.bus0
        life = self.life(st, "storage")
        cyclic = bool(st.get("e_cyclic", False))
        cost = _num(lo.get("marginal_cost")) + _num(li.get("marginal_cost"))
        fixed = self.fom(li) + self.fom(lo) / max(eta_d, 1e-9)
        if _num(st.get("fom_cost")):
            r.approx("Store", name, "store_fom", "The store's fixed O&M per MWh is left out.")
        pin, ext = self.existing("Link", li_name, li)
        pout, _ = self.existing("Link", lo_name, lo)
        e, _ = self.existing("Store", name, st, "e_nom")
        if pin > 0 or pout > 0 or e > 0:
            self._battery("Store", name, st, ebus, power=pout * eta_d, charge=pin, energy=e,
                          eta_c=eta_c, eta_d=eta_d,
                          soc0=self._soc0(cyclic, _num(st.get("e_initial")), e),
                          life=life, cost=cost, fixed=fixed)
        if ext:
            room_in = self.room("Store", name, li, "p_nom", pin, self.peak,
                                "MW of charging power, the system's peak demand")
            room_out = self.room("Store", name, lo, "p_nom", pout, self.peak / max(eta_d, 1e-9),
                                 "MW of discharging link, whose output covers the system's "
                                 "peak demand")
            room_p = min(room_in, room_out * eta_d)
            r.approx("Store", name, "one_power",
                     f"PyPSA sizes the charging and discharging links ({li_name!r}, "
                     f"{lo_name!r}) apart; an ESFEX battery builds one power for both, "
                     "paying both links' cost per MW.")
            room_e = self.room("Store", name, st, "e_nom", e, self.energy,
                               "MWh of energy, the year's demand")
            if room_p > 0 and room_e > 0:
                cost_p = (self.per_year(li) + self.per_year(lo) / max(eta_d, 1e-9)) / crf(self.rate, life)
                self._bat_candidate(
                    str(st.get("carrier") or "store"), name, ebus,
                    cost_p=cost_p, cost_e=self.overnight(st, life), room_p=room_p,
                    room_e=room_e, dur=(0.0, math.inf), eta_c=eta_c, eta_d=eta_d,
                    soc0=0.5 if cyclic else 0.0, life=life, cost=cost, fixed=fixed)

    # -- branches ------------------------------------------------------

    def _expandable(self, comp, name, a, b, row, per_mw_usable: float, room: float) -> None:
        """A branch PyPSA may extend; its new MW pay its periodic cost and
        fixed O&M (ESFEX's corridors have no O&M of their own)."""
        if room <= 0:
            return
        cost = ((self.per_year(row) + self.fom(row)) / per_mw_usable
                / crf(self.rate, TRANSMISSION_LIFE))
        self.expandable.append({"component": comp, "name": str(name), "a": a, "b": b,
                                "cost": cost, "room": room})
        self.counts["expandable_branches"] += 1

    def _rating(self, comp, name, row) -> float:
        """Point 26: the usable share of a branch's rating."""
        if self.opt.line_rating == "s_nom":
            return 1.0
        smax = _num(row.get("s_max_pu"), 1.0)
        if self.varies(comp, "s_max_pu", name):
            smax = float(self.series(comp, "s_max_pu", [name])[name].min())
            self.r.approx(comp, name, "s_max_pu_series",
                          f"Time-varying s_max_pu; ESFEX takes its minimum, {smax:.3g}.")
        return smax

    def lines(self) -> None:
        n, r = self.n, self.r
        self.say("Lines and transformers…")
        lines = self._active("Line", n.lines)
        for name, ln in lines.iterrows():
            if ln.bus0 not in self.node_of or ln.bus1 not in self.node_of:
                r.skip("Line", name, "sector_branch", "Line on a bus that is not electric.")
                continue
            smax = self._rating("Line", name, ln)
            s_nom, ext = self.existing("Line", name, ln, "s_nom")
            dc = self.state.buses[self.bus_of[ln.bus0]].current_type == "DC"
            # PyPSA's DC lines carry flow by their resistance
            x = _num(ln.get("r_pu_eff") if dc else ln.get("x_pu_eff")) * self.base_mva
            if x <= 0:
                r.approx("Line", name, "zero_reactance",
                         "Zero impedance; ESFEX gives such a branch 0.01 p.u.")
            lid = self.model.add_line(capacity_mw=s_nom * smax, from_bus=self.bus_of[ln.bus0],
                                      to_bus=self.bus_of[ln.bus1])
            line = self.state.transmission_lines[-1]
            assert line.line_id == lid
            line.reactance_pu = x if x > 0 else None
            line.resistance_pu = 0.0 if dc else _num(ln.get("r_pu_eff")) * self.base_mva
            line.susceptance_pu = 0.0 if dc else _num(ln.get("b_pu_eff")) / self.base_mva
            line.voltage_kv = self.state.buses[self.bus_of[ln.bus0]].voltage_kv
            length = _num(ln.get("length"))
            line.length_km = length if length > 0 else None
            line.current_type = "DC" if dc else "AC"
            self.counts["lines"] += 1
            a, b = self.node_of[ln.bus0], self.node_of[ln.bus1]
            if ext:
                room = self.room("Line", name, ln, "s_nom", s_nom, self.peak / smax,
                                 "MVA of rating, whose usable part covers the system's peak "
                                 "demand") * smax
                self._expandable("Line", name, a, b, ln, smax, room)
            else:
                self.fixed_branches.append(("Line", str(name), a, b))

    def transformers(self) -> None:
        n, r = self.n, self.r
        trs = self._active("Transformer", n.transformers)
        for name, t in trs.iterrows():
            if t.bus0 not in self.node_of or t.bus1 not in self.node_of:
                r.skip("Transformer", name, "sector_branch", "Transformer on a bus that is not electric.")
                continue
            if _num(t.get("phase_shift")):
                r.approx("Transformer", name, "phase_shift", "The phase shift is left out.")
            if (tap := _num(t.get("tap_ratio"), 1.0) or 1.0) != 1.0:
                r.approx("Transformer", name, "tap_ratio", f"Its tap ratio of {tap:g} is taken as 1.")
            smax = self._rating("Transformer", name, t)
            s_nom, ext = self.existing("Transformer", name, t, "s_nom")
            x = _num(t.get("x_pu_eff")) * self.base_mva
            rr = _num(t.get("r_pu_eff")) * self.base_mva
            z = math.hypot(x, rr)
            b0, b1 = self.bus_of[t.bus0], self.bus_of[t.bus1]
            self.model.add_transformer(
                str(name), from_bus=b0, to_bus=b1,
                from_voltage_kv=self.state.buses[b0].voltage_kv,
                to_voltage_kv=self.state.buses[b1].voltage_kv,
                rated_power_mva=s_nom * smax, impedance_pu=z if z > 0 else 0.01,
                losses_fraction=rr / z if z > 0 else 0.0)
            self.counts["transformers"] += 1
            a, b = self.node_of[t.bus0], self.node_of[t.bus1]
            if ext:
                room = self.room("Transformer", name, t, "s_nom", s_nom, self.peak / smax,
                                 "MVA of rating, whose usable part covers the system's peak "
                                 "demand") * smax
                self._expandable("Transformer", name, a, b, t, smax, room)
            elif a != b:
                self.fixed_branches.append(("Transformer", str(name), a, b))

    @staticmethod
    def _multi_output(link) -> bool:
        return any(str(k).startswith("bus") and k not in ("bus0", "bus1")
                   and str(v or "").strip() for k, v in link.items())

    def links(self) -> None:
        n, r = self.n, self.r
        links = self._active("Link", n.links)
        for name, lk in links.iterrows():
            if name in self.used_links:
                continue
            if self._multi_output(lk):
                r.skip("Link", name, "multi_output_link", "A link with more than two buses.")
                continue
            if lk.bus0 not in self.node_of or lk.bus1 not in self.node_of:
                r.skip("Link", name, "sector_link", "Link to a bus that is not electric.")
                continue
            t0 = self.state.buses[self.bus_of[lk.bus0]].current_type
            t1 = self.state.buses[self.bus_of[lk.bus1]].current_type
            if t0 == t1 == "DC":
                r.skip("Link", name, "dc_dc_link", "A link between two DC buses.")
                continue
            pmax = _num(lk.get("p_max_pu"), 1.0)
            pmin = _num(lk.get("p_min_pu"))
            if pmin >= 0:
                r.approx("Link", name, "one_way",
                         "A one-way link; ESFEX's converters carry power both ways.")
            for attr in ("p_max_pu", "p_min_pu", "efficiency"):
                if self.varies("Link", attr, name):
                    r.approx("Link", name, f"{attr}_series", f"Time-varying {attr} is left out.")
            p_nom, ext = self.existing("Link", name, lk)
            p = p_nom * pmax
            eff = _num(lk.get("efficiency"), 1.0)
            room = (self.room("Link", name, lk, "p_nom", p_nom, self.peak / max(pmax, 1e-9),
                              "MW of rating, whose usable part covers the system's peak "
                              "demand") * pmax) if ext else 0.0
            life = self.life(lk, "converter")
            age = self.age("Link", name, lk, life)
            common = {"min_power_mva": 0.0, "standby_losses_mw": 0.0,
                      "variable_cost": _num(lk.get("marginal_cost")),
                      "life_time": life, "initial_age": age, "degradation_rate": 0.0}
            if t0 != t1:
                ac, dcb = (lk.bus0, lk.bus1) if t0 == "AC" else (lk.bus1, lk.bus0)
                idx = self.model.add_acdc_converter(
                    str(name), from_bus=self.bus_of[ac], to_bus=self.bus_of[dcb],
                    rated_power_mva=p, efficiency_rectify=eff, efficiency_invert=eff,
                    from_voltage_kv=self.state.buses[self.bus_of[ac]].voltage_kv,
                    dc_voltage_kv=self.state.buses[self.bus_of[dcb]].voltage_kv,
                    fixed_cost=self.fom(lk), **common)
                self.counts["converters"] += 1
                if room > 0:
                    self._converter_invest(idx, name, self.node_of[ac],
                                           self.overnight(lk, life, pmax), room)
                continue
            # An HVDC link between two AC buses: a DC bus beside each end,
            # a converter at each end and a DC line between the DC buses.
            # The DC line grows with the corridor, which carries the link's
            # cost; the converters are as large as the link can become, so
            # they need no investment of their own (a free one would be an
            # arbitrary build), with the link's fixed O&M on its rating.
            half = math.sqrt(eff) if eff > 0 else 1.0
            size = p + room
            fixed = self.fom(lk) / 2 * (p / size if size > 0 else 1.0)
            dc_ends = []
            for end in (lk.bus0, lk.bus1):
                acb = self.state.buses[self.bus_of[end]]
                dcb = self.model.add_bus(parent_node=self.node_of[end], name=f"{name} DC {end}",
                                         voltage_kv=acb.voltage_kv, current_type="DC",
                                         role="connection", latitude=acb.latitude,
                                         longitude=acb.longitude)
                self.model.add_acdc_converter(
                    f"{name} {end}", from_bus=self.bus_of[end], to_bus=dcb,
                    rated_power_mva=size, efficiency_rectify=half, efficiency_invert=half,
                    from_voltage_kv=acb.voltage_kv, dc_voltage_kv=acb.voltage_kv,
                    fixed_cost=fixed, **common)
                dc_ends.append(dcb)
            self.model.add_line(capacity_mw=p, from_bus=dc_ends[0], to_bus=dc_ends[1])
            line = self.state.transmission_lines[-1]
            line.current_type, line.resistance_pu, line.reactance_pu = "DC", 0.0, None
            length = _num(lk.get("length"))
            line.length_km = length if length > 0 else None
            self.counts["dc_links"] += 1
            self.counts["buses"] += 2
            a, b = self.node_of[lk.bus0], self.node_of[lk.bus1]
            if room > 0:
                self._expandable("Link", name, a, b, lk, pmax, room)
            else:
                self.fixed_branches.append(("Link", str(name), a, b))

    def _converter_invest(self, idx: int, name, node: int, cost: float, room: float) -> None:
        from esfex.visualization.data.gui_model import GuiInvestmentNodeData
        self.model.add_investment_entry(
            str(name), "acdc_converter", target_key=str(idx),
            node_data=[GuiInvestmentNodeData(node_index=node, invest_cost=cost, invest_max=room)])

    def corridors(self) -> tuple[list[float], list[float]]:
        """Point 7: each node's transmission cost and room from the
        expandable branches at it (their cheapest, mean or dearest cost,
        and their largest room). A corridor then costs the higher of its
        ends' costs and may gain the smaller of their rooms; where that
        differs from PyPSA's branch, the report says so."""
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
                self.r.approx(e["component"], e["name"], "corridor_cost",
                              f"ESFEX prices a corridor per node: {c:.6g} $/MW overnight "
                              f"instead of {e['cost']:.6g}.")
            lim = min(room[e["a"]], room[e["b"]])
            if lim > e["room"] * (1 + 1e-9):
                self.r.approx(e["component"], e["name"], "corridor_room",
                              f"The corridor may gain up to {lim:.6g} MW instead of "
                              f"{e['room']:.6g} MW (ESFEX limits it per node).")
        for comp, name, a, b in self.fixed_branches:
            if room[a] > 0 and room[b] > 0:
                self.r.approx(comp, name, "expandable_in_esfex",
                              "Not extendable in PyPSA, but both its nodes allow transmission "
                              "investment, so ESFEX may expand it.")
        # The Studio writes each node's values (node form)
        for k, node in enumerate(self.state.nodes):
            node.transference_invest_cost, node.transference_invest_max = cost[k], room[k]
        return cost, room

    # -- policies ------------------------------------------------------

    def global_constraints(self) -> None:
        """Point 13 (the CO2 cap) and the constraints ESFEX cannot hold.

        PyPSA sums a CO2 limit over the snapshots weighted by their
        ``generators`` weighting and, in a multi-period network, by the
        period's ``years``: a year's cap is the limit over that many years."""
        cap = None
        years = co2_years(self.n, self.sns, self.period)
        for name, gc in self.n.global_constraints.iterrows():
            is_co2 = (str(gc.get("type")) == "primary_energy"
                      and str(gc.get("carrier_attribute")) == "co2_emissions"
                      and str(gc.get("sense")) == "<=")
            if not is_co2:
                self.r.skip("GlobalConstraint", name, "global_constraint",
                            f"Global constraint of type {gc.get('type')!r} has no ESFEX counterpart.")
                continue
            gp = gc.get("investment_period")
            if self.period is not None and (gp is None or pd.isna(gp)):
                self.r.skip("GlobalConstraint", name, "co2_horizon",
                            "A CO2 limit over every investment period has no one-year "
                            "counterpart.")
                continue
            if self.period is not None and gp != self.period:
                continue
            if self.opt.co2_cap == "network":
                cap = (cap or 0.0) + _num(gc.get("constant")) / years
        if self.opt.co2_cap == "value":
            cap = float(self.opt.co2_cap_value)
        elif self.opt.co2_cap == "off":
            cap = None
        self.co2_budget = cap
        if cap is not None:
            self.r.approx("Network", "", "co2_soft",
                          f"The CO2 cap ({cap:.6g} t/yr) is ESFEX's CO2 budget: what goes over "
                          f"it costs {self.opt.co2_violation_price:g} $/t instead of being "
                          "forbidden.")
        for c, row in self.n.carriers.iterrows():
            for attr in ("max_growth", "max_relative_growth"):
                v = _num(row.get(attr), math.inf)
                if np.isfinite(v) and v > 0:
                    self.r.skip("Carrier", c, attr, f"{attr} has no ESFEX counterpart.")
        for name in self.n.shunt_impedances.index:
            self.r.skip("ShuntImpedance", name, "shunt", "Shunts do not enter ESFEX's DC flow.")

    # -- configuration -------------------------------------------------

    def _per_node(self, t: dict, field_: str, default):
        return [t["nodes"][k][field_] if k in t["nodes"] else default
                for k in range(len(self.state.nodes))]

    def apply_settings(self) -> None:
        """Points 1-2, 5-6, 8-15, 22, 25 and 27 on the Studio state."""
        o, s, p, gs = self.opt, self.state.settings, self.state.penalties, self.gs
        p.co2_cost = float(o.co2_price)
        p.curtailment_cost = float(o.curtailment_cost)
        if self.shedding_cost is not None:
            p.loss_of_load = self.shedding_cost
        s.target_re_penetration = float(o.target_re_penetration)
        s.min_annual_increment = float(o.min_annual_increment)
        s.max_annual_increment = float(o.max_annual_increment)
        s.max_annual_investment = (None if o.max_annual_investment is None
                                   else float(o.max_annual_investment))
        s.planning_reserve = o.reserve_margin is not None
        p.max_curtailment_ratio = float(o.max_curtailment_ratio)
        s.co2_budget_enabled = self.co2_budget is not None
        s.co2_annual_budget = float(self.co2_budget or 0.0)
        p.co2_budget_violation = float(o.co2_violation_price)
        if o.inertia == "off":
            s.inertia_limit_threshold = 0.0
        gs.mp_use_uc_in_dispatch = (o.unit_commitment == "on"
                                    or (o.unit_commitment == "auto" and self.committable))
        gs.mp_investment_zones = int(o.investment_zones)

    def settings_written(self) -> None:
        """The report's list of the ESFEX settings the import wrote."""
        sk = f"systems.{self.system}"
        s, p, gs = self.state.settings, self.state.penalties, self.gs
        self.r.settings = [
            {"key": f"{sk}.non_fuel_om_adder", "value": bool(self.opt.non_fuel_om_adder)},
            {"key": f"{sk}.penalties.CO2_cost", "value": p.co2_cost},
            {"key": f"{sk}.discount_rate", "value": s.discount_rate},
            {"key": f"{sk}.penalties.curtailment_cost", "value": p.curtailment_cost},
            {"key": f"{sk}.penalties.LOSS_OF_LOAD", "value": p.loss_of_load},
            {"key": f"{sk}.target_re_penetration", "value": s.target_re_penetration},
            {"key": f"{sk}.min_annual_increment", "value": s.min_annual_increment},
            {"key": f"{sk}.max_annual_increment", "value": s.max_annual_increment},
            {"key": f"{sk}.max_annual_investment", "value": s.max_annual_investment},
            {"key": f"{sk}.planning_reserve", "value": s.planning_reserve},
            *([{"key": f"{sk}.reserve_margin", "value": float(self.opt.reserve_margin)}]
              if s.planning_reserve else []),
            {"key": f"{sk}.penalties.max_curtailment_ratio", "value": p.max_curtailment_ratio},
            {"key": f"{sk}.reserve_static_default_ratio",
             "value": float(self.opt.reserve_static_ratio)},
            {"key": f"{sk}.co2_budget.enabled", "value": s.co2_budget_enabled},
            {"key": f"{sk}.co2_budget.annual_budget", "value": s.co2_annual_budget},
            {"key": f"{sk}.penalties.CO2_budget_violation", "value": p.co2_budget_violation},
            {"key": f"{sk}.inertia_limit_threshold", "value": s.inertia_limit_threshold},
            {"key": f"{sk}.dc_power_flow.loss_model", "value": self.opt.losses},
            {"key": "master_problem.use_uc_in_dispatch", "value": gs.mp_use_uc_in_dispatch},
            {"key": "master_problem.investment_zones", "value": gs.mp_investment_zones},
            {"key": "temporal.resolution_hours", "value": gs.resolution_hours},
        ]

    def base_config(self, cost, room):
        from esfex.config.schema import (
            BatteryTechnologyConfig,
            CO2BudgetConfig,
            DCPowerFlowConfig,
            ESFEXConfig,
            MetaNetworkConfig,
            NodeConfig,
            SystemConfig,
            TechnologyConfig,
        )

        nn = len(self.state.nodes)
        techs = {}
        for key, t in self.techs.items():
            avail = None
            if t["profiles"]:
                cols = [t["profiles"].get(k, np.ones(self.hours)) for k in range(nn)]
                avail = self.write("availability", f"tech_{key}", np.column_stack(cols),
                                   header=[nd.name for nd in self.state.nodes])
            g = functools.partial(self._per_node, t)
            techs[key] = TechnologyConfig(
                name=t["name"], type=t["type"], fuel=t["fuel"], lifetime=t["life"],
                invest_cost=g("cost", 0.0), invest_max_power=g("max", 0.0),
                availability_file=avail, eff_at_rated=g("eff", 1.0), eff_at_min=g("eff", 1.0),
                degradation_rate=[0.0] * nn, min_output=g("min_power", 0.0),
                ramp_up=g("ramp_up", 1.0), ramp_down=g("ramp_down", 1.0),
                fuel_cost=g("fuel_cost", 0.0), maintenance_cost=g("maintenance_cost", 0.0),
                fixed_cost=g("fixed_cost", 0.0), start_up_cost=g("start_up_cost", 0.0),
                min_up=g("min_up", 0), min_down=g("min_down", 0), inertia=g("inertia", 0.0))
            self.counts["technologies"] += 1
        bat_techs = {}
        for key, t in self.bat_techs.items():
            g = functools.partial(self._per_node, t)
            bat_techs[key] = BatteryTechnologyConfig(
                name=t["name"], lifetime=t["life"],
                invest_cost_power=g("cost_p", 0.0), invest_cost_energy=g("cost_e", 0.0),
                invest_max_power=g("room_p", 0.0), invest_max_capacity=g("room_e", 0.0),
                min_duration_hours=t["dur"][0], max_duration_hours=t["dur"][1],
                efficiency_charge=g("eta_c", 1.0), efficiency_discharge=g("eta_d", 1.0),
                degradation_rate=[0.0] * nn, soc_initial=g("soc0", 0.5),
                max_DoD=[float(self.opt.max_dod)] * nn,
                throughput_degradation_cost=g("cost", 0.0), fixed_cost=g("fixed", 0.0))
            self.counts["battery_technologies"] += 1
        system = SystemConfig(
            name=self.system,
            nodes=NodeConfig(num_nodes=nn, nodes_connections=[0.0] * (nn * nn),
                             transference_invest_cost=cost, transference_invest_max=room),
            fuel_transport_distances=[[0.0] * nn for _ in range(nn)], fuels={},
            technologies=techs, battery_technologies=bat_techs,
            non_fuel_om_adder=bool(self.opt.non_fuel_om_adder),
            planning_reserve=self.opt.reserve_margin is not None,
            **({} if self.opt.reserve_margin is None
               else {"reserve_margin": float(self.opt.reserve_margin)}),
            reserve_static_default_ratio=float(self.opt.reserve_static_ratio),
            dc_power_flow=DCPowerFlowConfig(loss_model=self.opt.losses),
            co2_budget=CO2BudgetConfig(enabled=self.co2_budget is not None,
                                       annual_budget=self.co2_budget or 0.0))
        return ESFEXConfig(meta_network=MetaNetworkConfig(systems=[self.system]),
                           systems={self.system: system})

    def fuels_to_state(self) -> None:
        from esfex.visualization.data.gui_model import GuiFuel
        for fuel, co2 in self.fuels.items():
            self.state.fuels[fuel] = GuiFuel(fuel_id=fuel, name=fuel, unit="MWh",
                                             emission_factor=co2, energy_content=1.0,
                                             price_base=0.0)

    def run(self):
        self._time()
        self.buses()
        self.stores()
        self.generators()
        self.storage_units()
        self.lines()
        self.transformers()
        self.links()
        self.global_constraints()
        for bus, carrier in self.sector_buses.items():
            if bus not in self.store_buses:
                self.r.skip("Bus", bus, "sector_bus", f"Bus of carrier {carrier!r}: ESFEX "
                            "models the electricity network only.")
        cost, room = self.corridors()
        self.fuels_to_state()
        self.apply_settings()
        base = self.base_config(cost, room)
        self.settings_written()
        self.r.created = dict(self.counts)
        return base


# ── What a network holds ──────────────────────────────────────────────


def carrier_co2(n, carrier: str) -> float:
    if carrier in n.carriers.index and "co2_emissions" in n.carriers.columns:
        return _num(n.carriers.at[carrier, "co2_emissions"])
    return 0.0


def co2_years(n, sns, period=None) -> float:
    """The years a CO2 limit of *period* covers in PyPSA (see
    :meth:`_Importer.global_constraints`)."""
    w = float(n.snapshot_weightings.loc[sns, "generators"].sum()) / HOURS_PER_YEAR
    if period is not None:
        w *= float(n.investment_period_weightings.at[period, "years"])
    return w


def network_discount_rate(n) -> Optional[float]:
    """The discount rate the network's components share (PyPSA 1.x's
    ``discount_rate``), or None when they set none or several."""
    rates: set[float] = set()
    for df in (n.generators, n.storage_units, n.stores, n.lines, n.links, n.transformers):
        if "discount_rate" in df.columns:
            rates.update(round(float(v), 9) for v in df["discount_rate"].dropna())
    return rates.pop() if len(rates) == 1 else None


@dataclass
class PypsaInspection:
    """What a network holds and which friction points concern it; the
    starting options of its import (``options``)."""

    source: str
    name: str = ""
    snapshots: int = 0
    step_hours: Optional[int] = None
    start: Optional[str] = None
    investment_periods: list = field(default_factory=list)
    scenarios: list = field(default_factory=list)
    electric_buses: int = 0
    other_buses: dict = field(default_factory=dict)
    components: dict = field(default_factory=dict)
    carriers: list = field(default_factory=list)
    solved: bool = False
    committable: int = 0
    load_shedding: dict = field(default_factory=dict)
    discount_rate: Optional[float] = None
    unlimited: int = 0
    lifetime_missing: int = 0
    build_years: int = 0
    pumped_hydro: int = 0
    co2_limit: Optional[float] = None
    frictions: list = field(default_factory=list)
    options: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def inspect_pypsa(source: Union[str, Path, None] = None, *, network=None) -> PypsaInspection:
    """What the network at *source* (or *network*) holds, which friction
    points concern it, and its starting import options."""
    n = network if network is not None else load_network(source)
    ins = PypsaInspection(source=str(source or ""), name=str(getattr(n, "name", "") or ""))
    ins.investment_periods = _periods(n)
    ins.scenarios = _scenarios(n)
    ins.snapshots = len(n.snapshots)
    w = n.snapshot_weightings["objective"].astype(float)
    ins.step_hours = int(round(w.iloc[0])) if len(w) and w.nunique() == 1 else None
    stamps = n.snapshots.get_level_values(-1) if isinstance(n.snapshots, pd.MultiIndex) else n.snapshots
    if len(stamps) and isinstance(stamps[0], pd.Timestamp):
        ins.start = stamps[0].strftime("%d/%m/%Y %H:%M")
    carrier_of = (n.buses["carrier"].fillna("").replace("", "AC") if "carrier" in n.buses
                  else pd.Series("AC", index=n.buses.index))
    elec = set(carrier_of.index[carrier_of.isin(ELECTRIC_CARRIERS)])
    ins.electric_buses = len(elec)
    ins.other_buses = {str(k): int(v) for k, v in
                       carrier_of[~carrier_of.isin(ELECTRIC_CARRIERS)].value_counts().items()}
    for comp, df in (("Generator", n.generators), ("Load", n.loads),
                     ("StorageUnit", n.storage_units), ("Store", n.stores),
                     ("Line", n.lines), ("Transformer", n.transformers), ("Link", n.links)):
        if not len(df):
            continue
        if "bus" in df.columns:
            on = df.bus.isin(elec)
        else:
            on = df.bus0.isin(elec) & df.bus1.isin(elec)
        ins.components[comp] = {"total": int(len(df)), "electric": int(on.sum())}
    gens = n.generators[n.generators.bus.isin(elec)]
    shed = gens[[_is_load_shedding(g) for _, g in gens.iterrows()]] if len(gens) else gens
    units = gens.drop(shed.index)
    su = n.storage_units[n.storage_units.bus.isin(elec)]
    used = pd.concat([units.carrier, su.carrier]).fillna("")
    for carrier, count in used.value_counts().items():
        co2 = carrier_co2(n, carrier)
        kind, fuel = classify_carrier(carrier or "unknown", co2)
        ins.carriers.append({"carrier": str(carrier), "co2_emissions": co2, "type": kind,
                             "fuel": fuel, "units": int(count),
                             "inertia_s": typical_inertia(str(carrier))})
    ins.solved = any(attr in df.columns and bool((df[attr].fillna(0) > 0).any())
                     for df, attr in ((n.generators, "p_nom_opt"), (n.storage_units, "p_nom_opt"),
                                      (n.lines, "s_nom_opt"), (n.links, "p_nom_opt")))
    ins.committable = int(units.get("committable", pd.Series(dtype=bool)).fillna(False)
                          .astype(bool).sum())
    if len(shed):
        sign = shed.get("sign", pd.Series(1.0, index=shed.index)).astype(float).replace(0, 1)
        cost = (shed.marginal_cost.astype(float) / sign)
        ins.load_shedding = {"generators": int(len(shed)), "cost": float(cost.max())}
    ins.discount_rate = network_discount_rate(n)
    for df, attr in ((units, "p_nom"), (su, "p_nom"), (n.lines, "s_nom"),
                     (n.transformers, "s_nom"), (n.links, "p_nom"), (n.stores, "e_nom")):
        ext = df.get(f"{attr}_extendable", pd.Series(False, index=df.index)).fillna(False).astype(bool)
        hi = df.get(f"{attr}_max", pd.Series(math.inf, index=df.index)).astype(float)
        ins.unlimited += int((ext & ~np.isfinite(hi)).sum())
    for df in (units, su, n.links, n.stores):
        if "lifetime" in df.columns:
            ins.lifetime_missing += int((~np.isfinite(df["lifetime"].astype(float))).sum())
        if "build_year" in df.columns:
            ins.build_years += int((df["build_year"].fillna(0).astype(float) > 0).sum())
    ins.pumped_hydro = int(su.carrier.fillna("").map(_key).isin(PUMPED_HYDRO_CARRIERS).sum())
    gc = n.global_constraints
    co2 = gc[(gc.get("type") == "primary_energy") & (gc.get("carrier_attribute") == "co2_emissions")
             & (gc.get("sense") == "<=")] if len(gc) else gc
    period = ins.investment_periods[0] if ins.investment_periods else None
    sns = n.snapshots
    if period is not None and len(co2):
        # The limits of the first period, the one imported unless chosen
        co2 = co2[co2.get("investment_period") == period] if "investment_period" in co2 else co2[:0]
        sns = sns[sns.get_level_values(0) == period]
    if len(co2):
        ins.co2_limit = float(co2.constant.astype(float).sum()) / co2_years(n, sns, period)

    # "None" (the network's) where the network gives a value, else the
    # number the import would take, so the window shows what is used
    opt = PypsaImportOptions(
        discount_rate=None if ins.discount_rate is not None else 0.05,
        load_shedding_cost=None if ins.load_shedding else 50000.0,
        investment_period=ins.investment_periods[0] if ins.investment_periods else None,
        scenario=ins.scenarios[0] if ins.scenarios else None,
        carriers={c["carrier"]: {"type": c["type"], "fuel": c["fuel"]} for c in ins.carriers},
        co2_cap="network" if ins.co2_limit is not None else "off")
    ins.options = opt.to_dict()
    ins.frictions = _frictions(ins)
    return ins


def _frictions(ins: PypsaInspection) -> list[dict]:
    """The friction points that concern this network: ``{"point", "key",
    "why"}`` (the always-present ones, costs and policies, included)."""
    out = [
        {"point": 1, "key": "non_fuel_om_adder", "why": "PyPSA's marginal_cost is the full "
         "variable cost; ESFEX's non-fuel O&M would charge gas, oil, diesel and biomass twice."},
        {"point": 2, "key": "co2_price", "why": "PyPSA carries a CO2 price inside marginal_cost."},
        {"point": 3, "key": "discount_rate", "why": (
            f"The network's components use {ins.discount_rate:g}." if ins.discount_rate is not None
            else "The network sets no discount rate; the overnight costs depend on it over "
                 "several years.")},
        {"point": 5, "key": "curtailment_cost", "why": "PyPSA does not charge curtailment."},
        {"point": 7, "key": "corridor_cost", "why": "PyPSA prices each branch, ESFEX each node."},
        {"point": 8, "key": "target_re_penetration", "why": "PyPSA has no renewable target."},
        {"point": 9, "key": "max_annual_investment", "why": "PyPSA has no investment budget."},
        {"point": 10, "key": "reserve_margin", "why": "PyPSA has no adequacy constraint."},
        {"point": 11, "key": "max_curtailment_ratio", "why": "PyPSA has no curtailment cap."},
        {"point": 12, "key": "reserve_static_ratio", "why": "PyPSA has no static reserve."},
        {"point": 13, "key": "co2_cap", "why": (
            f"The network caps CO2 at {ins.co2_limit:.6g} t/yr." if ins.co2_limit is not None
            else "The network has no CO2 cap.")},
        {"point": 14, "key": "inertia", "why": "PyPSA has no inertia constants."},
        {"point": 18, "key": "carriers", "why": f"{len(ins.carriers)} carriers of units."},
        {"point": 25, "key": "losses", "why": "PyPSA's dispatch is lossless unless asked."},
    ]
    if ins.load_shedding:
        out.append({"point": 6, "key": "load_shedding_cost", "why": (
            f"{ins.load_shedding['generators']} load-shedding generators at up to "
            f"{ins.load_shedding['cost']:.6g} $/MWh.")})
    if ins.lifetime_missing:
        out.append({"point": 4, "key": "lifetime_generation",
                    "why": f"{ins.lifetime_missing} elements without a lifetime."})
    if ins.step_hours and ins.step_hours > 1:
        out.append({"point": 15, "key": "resolution",
                    "why": f"Snapshots of {ins.step_hours} h."})
    if ins.investment_periods or ins.scenarios:
        out.append({"point": 16, "key": "investment_period" if ins.investment_periods else "scenario",
                    "why": "ESFEX imports one investment period and one scenario."})
    if ins.solved:
        out.append({"point": 19, "key": "existing_capacity",
                    "why": "The network is solved: its optimised capacities can be the installed ones."})
    if ins.build_years:
        out.append({"point": 20, "key": "initial_age",
                    "why": f"{ins.build_years} elements have a build year."})
    if ins.unlimited:
        out.append({"point": 21, "key": "unlimited_factor",
                    "why": f"{ins.unlimited} extendable elements without a limit."})
    if ins.committable:
        out.append({"point": 22, "key": "unit_commitment",
                    "why": f"{ins.committable} committable unit(s)."})
    if ins.pumped_hydro:
        out.append({"point": 23, "key": "pumped_hydro",
                    "why": f"{ins.pumped_hydro} pumped hydro storage unit(s)."})
    if ins.components.get("StorageUnit") or ins.components.get("Store"):
        out.append({"point": 24, "key": "max_dod", "why": "PyPSA storage uses its whole range."})
    if ins.components.get("Line") or ins.components.get("Transformer"):
        out.append({"point": 26, "key": "line_rating",
                    "why": "s_max_pu below 1 stands for N-1 security in PyPSA-Eur."})
    if ins.electric_buses > MANY_NODES:
        out.append({"point": 27, "key": "investment_zones",
                    "why": f"{ins.electric_buses} nodes."})
    return sorted(out, key=lambda f: f["point"])


# ── Entry point ───────────────────────────────────────────────────────


def import_pypsa(source: Union[str, Path], dest: Union[str, Path, None] = None, *,
                 options: Union[PypsaImportOptions, dict, None] = None,
                 system: Optional[str] = None, progress: Progress = None,
                 network=None, dry_run: bool = False) -> PypsaImportReport:
    """Write the PyPSA network at *source* as the ESFEX project *dest*
    (``.esfexp``) with the user's *options* and return what was imported
    (:class:`PypsaImportReport`).

    *system* names the project's system (the network's name, else the
    file's). *network* passes an already loaded ``pypsa.Network`` instead
    of reading *source* (which then only names the report's source).
    *dry_run* translates without writing the project (the report alone,
    the Studio's preview).
    """
    from esfex.config.loader import load_config
    from esfex.visualization.data.project_bundle import (
        PROJECT_SUFFIX,
        export_project,
        import_project,
    )

    if isinstance(options, dict):
        opt = PypsaImportOptions.from_dict(options)
    else:
        opt = options or PypsaImportOptions()
        opt.validate()
    if dest is None and not dry_run:
        raise PypsaImportError("missing_dest", "No project to write.", "Give -o PROJECT.esfexp.")
    dest = Path(dest) if dest is not None else None
    if dest is not None and dest.suffix.lower() != PROJECT_SUFFIX:
        dest = dest.with_suffix(PROJECT_SUFFIX)
    say = progress or (lambda _t: None)
    if network is None:
        say("Reading the network…")
        n = load_network(source)
    else:
        n = network
    n, period = _select(n, opt)
    n.calculate_dependent_values()
    name = system or str(getattr(n, "name", "") or "").strip() or Path(str(source)).stem
    name = file_name_part(name) or "PyPSA"
    report = PypsaImportReport(source=str(source), system=name, options=opt.to_dict())

    with tempfile.TemporaryDirectory(prefix="esfex_pypsa_") as tmp:
        staging = Path(tmp)
        imp = _Importer(n, name, report, staging, progress, opt, period)
        with imp.model.suspend_checkpoints():
            imp.model.blockSignals(True)
            try:
                base = imp.run()
            finally:
                imp.model.blockSignals(False)
        if dry_run:
            return report
        say("Writing the project…")
        export_project({name: imp.state}, base, str(dest), global_settings=imp.gs,
                       src_base=str(staging), project_name=name)
        # The project must load as ESFEX loads it
        check = staging / "check"
        try:
            load_config(str(import_project(dest, check)))
        except Exception as exc:
            raise PypsaImportError(
                "invalid_project", f"The project written does not load: {exc}",
                "Report this with the network; the importer wrote an invalid project.") from exc
    report.dest = str(dest.resolve())
    return report


__all__ = ["ImportNote", "PypsaImportError", "PypsaImportOptions", "PypsaImportReport",
           "PypsaInspection", "classify_carrier", "crf", "import_pypsa", "inspect_pypsa",
           "load_network", "load_options", "typical_inertia"]
