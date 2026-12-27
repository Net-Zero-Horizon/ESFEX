"""The Grid Builder without the Studio.

The four steps of the Studio's Grid Builder on a project folder (the
``config.yaml`` the Studio saves, with its ``demand/`` and ``availability/``
folders), for scripts, the ``esfex grid`` commands and agents:

- :func:`fetch`: download the grid of a region (OpenStreetMap, WRI, GEM)
  and keep it next to the project;
- :func:`build`: place the nodes and build the network of a system;
- :func:`demand`: forecast each node's demand and split it among its buses;
- :func:`availability`: write each generator's availability profile.

Each step reads the project, changes one system and saves the project.
:func:`export` packs it into an ``.esfexp``. The region of a system
(:class:`Region`, from a country code, a GeoJSON file or a bounding box) is
kept in the project as a domain GeoAsset, as the Studio keeps it.

The steps run the Studio's own code. They use its data model, so PySide6 must
be installed, but they need no display, no Qt application and no event loop.
Unlike the rest of ``esfex.api``, this module imports Qt (on first use of a
step).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional, Union

from esfex.api._common import ApiError

logger = logging.getLogger(__name__)

Progress = Optional[Callable[[str], None]]

# Element types the Studio's fetch step selects by default
DEFAULT_ELEMENT_TYPES = ("substation", "generator", "line", "transformer",
                         "storage", "converter")
ALL_ELEMENT_TYPES = DEFAULT_ELEMENT_TYPES + ("fuel_entry", "fuel_storage")
SOURCES = ("osm", "wri", "gem")
CRITERIA = ("infrastructure", "demand", "regional")

# Natural Earth 1:10m countries (public domain), for --country
NATURAL_EARTH_URL = ("https://naciscdn.org/naturalearth/10m/cultural/"
                     "ne_10m_admin_0_countries.zip")


class GridError(Exception):
    """A step that cannot run, with a stable ``code`` and a ``fix`` hint."""

    def __init__(self, code: str, message: str, fix: str = "", key: str = ""):
        super().__init__(message)
        self.error = ApiError(code=code, message=message, key=key, fix=fix)


def _say(progress: Progress, text: str) -> None:
    logger.info(text)
    if progress is not None:
        progress(text)


# ── Region ─────────────────────────────────────────────────────────────


@dataclass
class Region:
    """A study region: its rings of ``(lat, lng)`` and their bounding box
    ``(south, west, north, east)``. The region of a country also has its
    ``area``, the country with its waters
    (:class:`~esfex.visualization.workflows.geo_domain.CountryArea`), which
    :func:`fetch` takes the elements of."""

    rings: list
    bounds: tuple
    name: str = ""
    source: str = ""
    area: Optional[object] = field(default=None, repr=False, compare=False)

    def to_geojson(self) -> dict:
        polys = [[[[lng, lat] for lat, lng in ring]] for ring in self.rings]
        geom = ({"type": "Polygon", "coordinates": polys[0]} if len(polys) == 1
                else {"type": "MultiPolygon", "coordinates": polys})
        return {"type": "FeatureCollection", "features": [{
            "type": "Feature", "geometry": geom,
            "properties": {"name": self.name, "source": self.source}}]}

    def to_dict(self) -> dict:
        return {"name": self.name, "source": self.source,
                "bounds": list(self.bounds), "rings": len(self.rings),
                "vertices": sum(len(r) for r in self.rings)}


def _region(rings, name: str, source: str) -> Region:
    from esfex.visualization.workflows.geo_domain import domain_bounds

    rings = [[(float(a), float(b)) for a, b in ring] for ring in rings if len(ring) >= 3]
    if not rings:
        raise GridError("bad_region", f"The region {name or source} has no polygon.",
                        "Give a GeoJSON with a Polygon or MultiPolygon.")
    return Region(rings=rings, bounds=tuple(domain_bounds(rings)), name=name,
                  source=source)


def region_from_geojson(geojson: Union[str, Path, dict], name: str = "") -> Region:
    """The region of a GeoJSON file or dict, its polygons dissolved into one
    boundary as the Studio does with a GeoAsset."""
    from esfex.visualization.workflows.geo_domain import (
        as_rings,
        geoasset_to_domain_polygon,
        has_polygon,
    )

    source = "geojson"
    if not isinstance(geojson, dict):
        path = Path(geojson)
        if not path.is_file():
            raise GridError("missing_file", f"No GeoJSON file at {path}.")
        source = f"geojson:{path.name}"
        name = name or path.stem
        geojson = json.loads(path.read_text(encoding="utf-8"))
    if not has_polygon(geojson):
        raise GridError("bad_region", "The GeoJSON has no polygon.",
                        "Give a GeoJSON with a Polygon or MultiPolygon.")
    return _region(as_rings(geoasset_to_domain_polygon(geojson)), name, source)


def region_from_bbox(south: float, west: float, north: float, east: float,
                     name: str = "") -> Region:
    """A rectangular region."""
    if not (south < north and west < east):
        raise GridError("bad_region", "A bounding box is south < north and west < east.",
                        "Give --bbox S,W,N,E.")
    ring = [(south, west), (south, east), (north, east), (north, west)]
    return _region([ring], name or "bbox", f"bbox:{south},{west},{north},{east}")


def _natural_earth_countries(data_dir: Optional[Path] = None):
    """The Natural Earth 1:10m countries, downloaded once under the ESFEX data
    folder (``ESFEX_DATA_ROOT``)."""
    import geopandas as gpd

    from esfex.paths import SHAPEFILES_DIR

    folder = Path(data_dir) if data_dir else SHAPEFILES_DIR / "ne_10m_admin_0"
    zpath = folder / "ne_10m_admin_0_countries.zip"
    if not zpath.is_file():
        import threading

        import requests

        folder.mkdir(parents=True, exist_ok=True)
        resp = requests.get(NATURAL_EARTH_URL, timeout=120,
                            headers={"User-Agent": "ESFEX-Grid/1.0"})
        resp.raise_for_status()
        # A name of its own: the Studio may ask for the file from two threads
        tmp = zpath.with_suffix(f".{os.getpid()}-{threading.get_ident()}.part")
        tmp.write_bytes(resp.content)
        tmp.replace(zpath)
    return gpd.read_file(zpath)


def countries(lang: str = "en", data_dir: Optional[Path] = None) -> list:
    """The countries and territories :func:`region_from_country` takes, as
    ``{"code", "name"}`` in the order of their names in *lang* (a language
    Natural Earth lacks falls back to English)."""
    gdf = _natural_earth_countries(data_dir)
    col = next(c for c in (f"NAME_{lang.upper()}", "NAME_EN", "NAME") if c in gdf.columns)
    rows = [{"code": str(code), "name": str(name)}
            for code, name in zip(gdf["ADM0_A3"], gdf[col].fillna(gdf["NAME"]))]
    return sorted(rows, key=lambda r: _sort_key(r["name"]))


def _sort_key(name: str) -> str:
    """*name* without accents or case, so that Åland sorts with the A."""
    import unicodedata

    return "".join(c for c in unicodedata.normalize("NFKD", name)
                   if not unicodedata.combining(c)).casefold()


def region_from_country(code: str, data_dir: Optional[Path] = None) -> Region:
    """The region of a country or territory by ISO code (``JM``, ``JAM``) or
    English name, from Natural Earth's 1:10m countries. A fetch also takes
    what lies in its waters (``Region.area``)."""
    from esfex.visualization.workflows.geo_domain import CountryArea

    gdf = _natural_earth_countries(data_dir)
    want = code.strip().upper()
    hit = None
    for col in ("ISO_A3", "ADM0_A3", "ISO_A2", "WB_A2", "NAME", "NAME_LONG", "ADMIN"):
        if col not in gdf.columns:
            continue
        m = gdf[gdf[col].astype(str).str.upper() == want]
        if len(m):
            hit = m.iloc[0]
            break
    if hit is None:
        raise GridError("unknown_country", f"No country {code!r} in Natural Earth.",
                        "Give an ISO 3166 code (JM or JAM) or the English name.")
    geom = hit.geometry
    polys = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
    rings = [[(y, x) for x, y in p.exterior.coords] for p in polys]
    name = str(hit.get("NAME", code))
    region = _region(rings, name, f"country:{hit.get('ADM0_A3', want)}")
    region.area = CountryArea(geom, gdf.geometry.drop(hit.name))
    return region


def resolve_region(country: Optional[str] = None, geojson=None,
                   bbox: Optional[tuple] = None) -> Region:
    """The region of exactly one of *country*, *geojson* or *bbox*."""
    given = [x for x in (country, geojson, bbox) if x]
    if len(given) != 1:
        raise GridError("bad_region", "Give one of --country, --region or --bbox.")
    if country:
        return region_from_country(country)
    if geojson:
        return region_from_geojson(geojson)
    return region_from_bbox(*bbox)


# ── Project ────────────────────────────────────────────────────────────


@dataclass
class GridProject:
    """A project folder loaded the way the Studio loads it."""

    config_path: Path
    config: object
    raw: dict
    states: dict
    global_settings: object
    links: list
    stochastic: list
    geo_assets: dict = field(default_factory=dict)

    @property
    def folder(self) -> Path:
        return self.config_path.parent

    def features_path(self, system: str) -> Path:
        from esfex.utils.paths import file_name_part
        return self.folder / "grid" / f"{file_name_part(system) or 'system'}_features.json"

    def require(self, system: str) -> None:
        """Raise ``unknown_system`` unless the project has *system*."""
        if system not in self.states:
            raise GridError("unknown_system", f"The project has no system {system!r}.",
                            "Check --system, or run `esfex grid fetch` for it first.",
                            key=f"systems.{system}")

    def add_system(self, system: str) -> None:
        """A new, empty system, with the placeholder node the Studio gives
        one (the build replaces the nodes)."""
        from esfex.visualization.data.gui_model import GuiModel, GuiSystemState

        m = GuiModel()
        m.load_state(GuiSystemState(name=system))
        m.add_node(name="Node 0")
        self.states[system] = m.state

    def model(self, system: str):
        """A ``GuiModel`` holding *system*; its changes are the project's."""
        from esfex.visualization.data.gui_model import GuiModel

        self.require(system)
        m = GuiModel()
        m.load_state(self.states[system])
        m.global_settings = self.global_settings
        self.states[system] = m.state
        return m

    # A system's region, as the Studio keeps a domain: a GeoAsset
    def _region_id(self, system: str) -> str:
        return f"grid_region_{system}"

    def region(self, system: str) -> Optional[Region]:
        info = self.geo_assets.get(self._region_id(system))
        if info is None:
            return None
        r = region_from_geojson(info.geojson_data, name=info.name)
        props = (info.geojson_data.get("features") or [{}])[0].get("properties") or {}
        r.source = props.get("source", r.source)
        return r

    def set_region(self, system: str, region: Region) -> None:
        from types import SimpleNamespace
        self.geo_assets[self._region_id(system)] = SimpleNamespace(
            name=region.name or system, geojson_data=region.to_geojson(),
            is_domain=True)


def open_project(path: Union[str, Path], create: bool = False) -> GridProject:
    """The project of a folder (its ``config.yaml``) or of a config file.
    With *create*, a missing project starts empty."""
    p = Path(path)
    cfg_path = p / "config.yaml" if (p.is_dir() or not p.suffix) else p
    if not cfg_path.is_file():
        if not create:
            raise GridError("missing_file", f"No project at {cfg_path}.",
                            "Give the project folder or its config.yaml; "
                            "`esfex grid fetch` creates one.")
        return GridProject(cfg_path.resolve(), None, {}, {}, _default_global_settings(),
                           [], [], {})

    from types import SimpleNamespace

    from esfex.config.loader import load_config
    from esfex.utils.yaml_io import read_yaml
    from esfex.visualization.data.serializer import (
        config_to_global_settings,
        config_to_gui_states,
        config_to_inter_system_links,
        config_to_stochastic_scenarios,
    )

    cfg_path = cfg_path.resolve()
    raw = read_yaml(cfg_path.read_text(encoding="utf-8")) or {}
    config = load_config(str(cfg_path))
    states = config_to_gui_states(config, base_dir=str(cfg_path.parent))
    geo = {aid: SimpleNamespace(name=e.get("name") or aid, geojson_data=e.get("geojson") or {},
                                is_domain=bool(e.get("is_domain", False)))
           for aid, e in (raw.get("_geo_assets") or {}).items() if isinstance(e, dict)}
    return GridProject(cfg_path, config, raw, states,
                       config_to_global_settings(config, raw_dict=raw),
                       list(config_to_inter_system_links(config)),
                       list(config_to_stochastic_scenarios(config)), geo)


def _default_global_settings():
    from esfex.visualization.data.gui_model import GuiGlobalSettings
    return GuiGlobalSettings()


def _default_config(states: dict):
    """A minimal configuration for *states* (the Studio's for a new project)."""
    from esfex.config.schema import ESFEXConfig, MetaNetworkConfig, NodeConfig, SystemConfig

    systems = {}
    for name, state in states.items():
        n = max(len(state.nodes) if state else 1, 1)
        systems[name] = SystemConfig(
            name=name,
            nodes=NodeConfig(num_nodes=n, nodes_connections=[0.0] * (n * n)),
            fuel_transport_distances=[[0.0] * n for _ in range(n)],
            fuels={})
    return ESFEXConfig(meta_network=MetaNetworkConfig(systems=list(states)),
                       systems=systems)


def save_project(project: GridProject) -> Path:
    """Write the project's ``config.yaml`` (as the Studio's Save does)."""
    from esfex.visualization.data.serializer import gui_state_to_yaml

    project.folder.mkdir(parents=True, exist_ok=True)
    base = project.config
    if base is None or any(s not in (base.systems or {}) for s in project.states):
        # A new system: a base config covering it (the serializer fills it in)
        if base is None:
            base = _default_config(project.states)
    gui_state_to_yaml(
        project.states, base, project.config_path,
        inter_system_links=project.links,
        global_settings=project.global_settings,
        stochastic_scenarios=project.stochastic,
        geo_assets=project.geo_assets,
        data_base_dir=project.folder,
    )
    project.config = base
    return project.config_path


def export(project: GridProject, dest: Union[str, Path]):
    """Pack the project into an ``.esfexp`` bundle (``ExportReport``)."""
    from esfex.visualization.data.project_bundle import export_project

    save_project(project)
    from esfex.config.loader import load_config
    base = load_config(str(project.config_path))
    return export_project(
        project.states, base, str(dest),
        inter_system_links=project.links, global_settings=project.global_settings,
        stochastic_scenarios=project.stochastic, src_base=str(project.folder),
        geo_assets=project.geo_assets, project_name=project.folder.name)


# ── Features ───────────────────────────────────────────────────────────


def save_features(features: list, path: Path) -> None:
    from esfex.api._common import jsonable

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_text(json.dumps([jsonable(asdict(f)) for f in features]), encoding="utf-8")
    tmp.replace(path)


def load_features(path: Path) -> list:
    from esfex.visualization.workflows.grid_mapping_fetchers import GridFeature

    if not path.is_file():
        raise GridError("missing_file", f"No fetched grid at {path}.",
                        "Run `esfex grid fetch` for this system first.")
    out = []
    for d in json.loads(path.read_text(encoding="utf-8")):
        d["line_coords"] = [tuple(c) for c in d.get("line_coords") or []]
        out.append(GridFeature(**d))
    return out


# ── Steps ──────────────────────────────────────────────────────────────


def fetch(project: GridProject, system: str, region: Region, *,
          sources=SOURCES, min_voltage_kv: float = 30.0,
          min_capacity_mw: Optional[float] = None,
          element_types=DEFAULT_ELEMENT_TYPES, progress: Progress = None) -> dict:
    """Download the grid of *region* for *system* and keep it in the
    project (``grid/<system>_features.json``), with the region.

    The sources run as in the Studio's fetch step; one that fails does not
    stop the others and is reported in ``errors``. *min_capacity_mw*
    defaults to the step's suggestion for *min_voltage_kv*.

    ``voltage_levels`` of the report says what the voltage floor keeps and
    leaves out, per level of the OSM data (lines, their length and
    substations), and ``floor_notices`` the levels left out that weigh at
    least a tenth of those kept: the floor differs between systems, and one
    that is right for a country removes the grid of another.
    """
    from collections import Counter

    from esfex.visualization.workflows.grid_mapping_fetchers import (
        GEMGridFetcher,
        WRIGridFetcher,
        deduplicate_features,
        filter_features_by_polygon,
    )
    from esfex.visualization.workflows.grid_mapping_geofabrik import make_osm_fetcher
    from esfex.visualization.workflows.grid_mapping_steps import suggested_min_capacity_mw

    bad = [s for s in sources if s not in SOURCES]
    if bad or not sources:
        raise GridError("bad_option", f"Unknown source(s) {bad}." if bad else "No source.",
                        f"Choose among {', '.join(SOURCES)}.")
    if min_capacity_mw is None:
        min_capacity_mw = suggested_min_capacity_mw(min_voltage_kv)
    etypes = set(element_types)
    bounds = region.bounds
    plant_bounds = region.area.bounds if region.area else bounds
    makers = {
        "osm": lambda: make_osm_fetcher(bounds, min_voltage_kv=min_voltage_kv,
                                        min_capacity_mw=min_capacity_mw,
                                        element_types=etypes, polygon=region.rings,
                                        area=region.area),
        "wri": lambda: WRIGridFetcher(plant_bounds, min_capacity_mw=min_capacity_mw),
        "gem": lambda: GEMGridFetcher(plant_bounds, min_capacity_mw=min_capacity_mw),
    }
    raw: list = []
    by_source: dict = {}
    errors: list = []
    levels: list = []
    for name in sources:
        _say(progress, f"Fetching {name}…")
        try:
            fetcher = makers[name]()
            if progress is not None:
                fetcher.progress.connect(lambda pct, msg, n=name: progress(f"{n}: {msg}"))
            feats = fetcher._fetch() or []
            levels = getattr(fetcher, "voltage_levels", None) or levels
        except Exception as exc:
            errors.append(ApiError("fetch_failed", f"{name}: {exc}", key=name,
                                   fix="Run the fetch again; the other sources are kept."))
            feats = []
        by_source[name] = dict(Counter(f.feature_type for f in feats))
        raw.extend(feats)
    feats = filter_features_by_polygon(raw, region.area or region.rings)
    feats = deduplicate_features(feats)
    path = project.features_path(system)
    save_features(feats, path)
    if system not in project.states:
        project.add_system(system)
    project.set_region(system, region)
    save_project(project)
    return {"system": system, "region": region.to_dict(), "features_file": str(path),
            "features": len(feats),
            "by_type": dict(Counter(f.feature_type for f in feats)),
            "by_source": by_source, "min_voltage_kv": min_voltage_kv,
            "voltage_levels": levels,
            "floor_notices": [r for r in levels if r.get("notice")],
            "min_capacity_mw": min_capacity_mw,
            "errors": [e.to_dict() for e in errors]}


def build(project: GridProject, system: str, *, min_nodes: int = 2,
          max_nodes: int = 20, criteria=("infrastructure",),
          station_radius_km: float = 1.0, simplify_level: int = 0,
          min_component: int = 2, availability: bool = True,
          bus_strategy: str = "per_voltage", replace: bool = False,
          progress: Progress = None) -> dict:
    """Place the nodes and build the network of *system* from its fetched
    grid, as the Studio's build step does with automatic nodes.

    A system that already has a network is only rebuilt with *replace*,
    which starts it again from an empty system. With *availability* the
    generators' profiles are written too (:func:`availability`).
    """
    from esfex.visualization.workflows.grid_mapping_build_worker import (
        BuildParams,
        GridBuildWorker,
    )
    from esfex.visualization.workflows.grid_mapping_clustering import NodeClusteringWorker

    bad = [c for c in criteria if c not in CRITERIA]
    if bad or not criteria:
        raise GridError("bad_option", f"Unknown criterion {bad}." if bad else "No criterion.",
                        f"Choose among {', '.join(CRITERIA)}.")
    project.require(system)
    region = project.region(system)
    features = load_features(project.features_path(system))
    if region is None:
        raise GridError("missing", f"System {system!r} has no region.",
                        "Run `esfex grid fetch` for it first.")
    state = project.states.get(system)
    if state is not None and (state.transmission_lines or state.generators) and not replace:
        raise GridError("exists", f"System {system!r} already has a network.",
                        "Pass --replace to build it again from an empty system.")
    project.add_system(system)

    _say(progress, "Placing nodes…")
    res: dict = {}
    w = NodeClusteringWorker(features=features, criteria=list(criteria),
                             min_nodes=min_nodes, max_nodes=max_nodes,
                             bounds=region.bounds, polygon=region.rings)
    w.finished.connect(lambda r: res.update(r=r))
    w.error.connect(lambda e: res.update(err=e))
    w.run()
    if "r" not in res:
        raise GridError("build_failed", f"Node placement failed: {res.get('err')}")
    nodes = res["r"]

    model = project.model(system)
    params = BuildParams(
        node_positions=nodes.node_positions, n_clusters=len(nodes.node_positions),
        criterion_used=nodes.criterion_used, features=features,
        config={"bus_strategy": bus_strategy, "snap_threshold_km": 5.0,
                "min_capacity_mw": 0.0, "min_voltage_kv": 0.0},
        station_radius_km=station_radius_km, simplify_level=simplify_level,
        min_component=min_component, gen_availability=availability,
        use_weather=True, data_dir=str(project.folder))
    done: dict = {}
    worker = GridBuildWorker(model, params)
    if progress is not None:
        worker.progress.connect(progress)
    worker.finished.connect(lambda r: done.update(r=r))
    worker.error.connect(lambda e: done.update(err=e))
    model.blockSignals(True)
    try:
        worker.run()
    finally:
        model.blockSignals(False)
    if "r" not in done:
        raise GridError("build_failed", f"The build failed: {done.get('err')}")
    project.states[system] = model.state
    save_project(project)
    s = model.state
    r = done["r"]
    return {"system": system, "nodes": len(s.nodes), "buses": len(s.buses),
            "lines": sum(1 for ln in s.transmission_lines if not getattr(ln, "decorative", False)),
            "transformers": len(s.transformers), "generators": len(s.generators),
            "batteries": len(s.batteries),
            # rated_power is the plant's total, whatever its num_units
            "generation_mw": round(sum(g.rated_power or 0
                                       for g in s.generators.values()), 1),
            "criterion": nodes.criterion_used,
            "report": {k: r.get(k, "") for k in ("build_summary", "inference_summary",
                                                 "simplify_summary", "island_summary")}}


def demand(project: GridProject, system: str, settings=None, *,
           country: Optional[str] = None, progress: Progress = None) -> dict:
    """Forecast each node's demand of *system*, split it among its buses by
    spatial demand and apply it, as the Studio's demand step does.

    *country* (ISO code) defaults to the one the region's nodes lie in;
    *settings* (``DemandSettings``) to the step's defaults.
    """
    from esfex.visualization.workflows import grid_demand as gd

    settings = settings or gd.DemandSettings()
    project.require(system)
    region = project.region(system)
    if region is None:
        raise GridError("missing", f"System {system!r} has no region.",
                        "Run `esfex grid fetch` for it first.")
    model = project.model(system)
    nodes = list(model.state.nodes)
    if not nodes or not model.state.transmission_lines:
        raise GridError("missing", f"System {system!r} has no network.",
                        "Run `esfex grid build` for it first.")
    # A given country needs no online lookup (only its name is looked up)
    countries = gd.detect_country(region.bounds,
                                  [(n.centroid_lat, n.centroid_lng) for n in nodes],
                                  online=not country)
    if country:
        want = country.strip().upper()
        pick = [c for c in countries if want in (c.get("iso2", "").upper(),
                                                  c.get("iso3", "").upper())]
        if not pick:
            from esfex.visualization.workflows.country_detection import _iso2_to_iso3
            iso2 = want if len(want) == 2 else ""
            pick = [{"iso2": iso2, "iso3": _iso2_to_iso3(iso2) if iso2 else want,
                     "name": want}]
        countries = pick
    if not countries:
        raise GridError("unknown_country", "No country found for the region.",
                        "Give --country.")
    if len(countries) > 1 and not country:
        raise GridError("several_countries",
                        "The region spans " + ", ".join(c["iso3"] for c in countries) + ".",
                        "Give --country.")
    c = countries[0]
    _say(progress, f"World Bank and ERA5 data for {c['iso3']}…")
    wb = gd.fetch_world_bank(c["iso2"])
    era5 = gd.fetch_era5_temperature(region.bounds, settings.weather_year)
    _say(progress, "Forecasting demand…")
    result = gd.run_forecast(model.state, nodes, region.bounds, region.rings, c, wb,
                             era5, settings,
                             progress=(lambda p, m: progress(m)) if progress else None)
    split = gd.spatial_assignments(model.state, nodes, result)
    missing = gd.density_model_missing(result)
    warnings = [str(w) for w in getattr(result, "warnings", []) or []]
    assignments, multi, single = split if split is not None else ([], 0, 0)
    _say(progress, "Writing node demand…")
    with model.suspend_checkpoints():
        n_nodes, n_buses = gd.apply_demand(model, nodes, result, assignments,
                                           project.folder)
    project.states[system] = model.state
    save_project(project)
    return {"system": system, "country": c, "settings": asdict(settings),
            "world_bank": wb, "weather_year": era5.get("year"),
            "total_peak_mw": round(float(result.total_peak_mw), 1),
            "total_annual_gwh": round(float(result.total_annual_gwh), 1),
            "load_factor": round(float(result.total_load_factor), 3),
            "source": result.demand_source,
            "nodes": [{"name": n.name, "peak_mw": round(float(p), 1),
                       "annual_gwh": round(float(e), 1)}
                      for n, p, e in zip(nodes, result.peak_mw, result.annual_gwh)],
            "nodes_with_demand": n_nodes, "bus_shares": n_buses,
            "multi_bus_nodes": multi, "single_bus_nodes": single,
            "split": "spatial" if split is not None else "none",
            "missing_data": ({"kind": missing[0], "detail": missing[1]}
                             if missing else None),
            "model_clock": getattr(project.global_settings, "model_clock", None),
            "warnings": warnings}


def availability(project: GridProject, system: str, *, use_weather: bool = True,
                 progress: Progress = None) -> dict:
    """Write the availability profile of every generator of *system* under
    the project's ``availability/`` (weather-based for wind, solar and
    hydro), on the model clock, as the build step does."""
    from esfex.plugins.availability_generator.grid_builder_hook import (
        generate_for_grid_build,
    )

    model = project.model(system)
    state = model.state
    if not state.generators:
        raise GridError("missing", f"System {system!r} has no generators.",
                        "Run `esfex grid build` for it first.")
    clock = "auto"
    if use_weather:
        from esfex.utils.model_clock import resolve_for_nodes
        clock = resolve_for_nodes(project.global_settings.model_clock, state.nodes)
        project.global_settings.model_clock = clock.zone
    out_dir = project.folder / "availability"
    written = generate_for_grid_build(
        state, out_dir, use_weather_data=use_weather, model_clock=clock,
        progress_callback=(lambda _p, m: progress(m)) if progress else None)
    save_project(project)
    return {"system": system, "written": len(written),
            "skipped": len(state.generators) - len(written),
            "folder": str(out_dir),
            "model_clock": getattr(project.global_settings, "model_clock", None)}


__all__ = [
    "GridError", "GridProject", "Region", "availability", "build", "demand",
    "export", "fetch", "load_features", "open_project", "region_from_bbox",
    "region_from_country", "region_from_geojson", "resolve_region",
    "save_features", "save_project",
]
