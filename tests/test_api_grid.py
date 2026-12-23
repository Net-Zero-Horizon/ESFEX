"""The Grid Builder without the Studio: ``esfex.api.grid``, ``grid_demand``
and the ``esfex grid`` commands, on small synthetic data and without network
(the downloads and the forecast are replaced)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pytest
import yaml
from typer.testing import CliRunner

from esfex.api import grid as G
from esfex.visualization.workflows import grid_demand as gd
from esfex.visualization.workflows.grid_mapping_fetchers import GridFeature

# Two 110 kV substations 30 km apart joined by a line, a plant at each
A, B = (21.00, -80.00), (21.00, -79.71)


def _features():
    def f(ftype, name, lat, lng, **kw):
        return GridFeature(source="osm", feature_type=ftype, name=name,
                           latitude=lat, longitude=lng, frequency_hz=60.0, **kw)
    return [
        f("substation", "West", *A, voltage_kv=110.0),
        f("substation", "East", *B, voltage_kv=110.0),
        f("line", "West-East", 21.0, -79.85, voltage_kv=110.0,
          line_coords=[A, (21.0, -79.85), B]),
        f("generator", "West plant", 21.001, -80.001, capacity_mw=200.0,
          fuel="gas", gen_type="Non-renewable"),
        f("generator", "East plant", 21.001, -79.711, capacity_mw=100.0,
          fuel="oil", gen_type="Non-renewable"),
    ]


def _region():
    return G.region_from_bbox(20.8, -80.2, 21.2, -79.5, name="Island")


@pytest.fixture
def project(tmp_path):
    """A project whose system 'Island' was fetched (no download)."""
    proj = G.open_project(tmp_path / "proj", create=True)
    proj.add_system("Island")
    G.save_features(_features(), proj.features_path("Island"))
    proj.set_region("Island", _region())
    G.save_project(proj)
    return tmp_path / "proj"


# ── Regions ────────────────────────────────────────────────────────────


def test_a_bbox_region_is_its_rectangle():
    r = G.region_from_bbox(1, 2, 3, 4)
    assert r.bounds == (1, 2, 3, 4)
    assert len(r.rings) == 1 and len(r.rings[0]) == 4


def test_a_bad_bbox_is_refused():
    with pytest.raises(G.GridError) as e:
        G.region_from_bbox(3, 2, 1, 4)
    assert e.value.error.code == "bad_region"


def test_a_geojson_region_dissolves_its_polygons(tmp_path):
    gj = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon",
         "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}},
        {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon",
         "coordinates": [[[3, 0], [4, 0], [4, 1], [3, 1], [3, 0]]]}}]}
    path = tmp_path / "two.geojson"
    path.write_text(json.dumps(gj))
    r = G.region_from_geojson(path)
    assert r.name == "two" and len(r.rings) == 2
    assert r.bounds == pytest.approx((0, 0, 1, 4))


def test_a_country_region_comes_from_natural_earth(monkeypatch):
    import geopandas as gpd
    from shapely.geometry import MultiPolygon, Polygon

    gdf = gpd.GeoDataFrame({
        "ISO_A3": ["-99", "XYZ"], "ADM0_A3": ["FRA", "XYZ"], "ISO_A2": ["-99", "XY"],
        "NAME": ["France", "Testland"],
        "geometry": [Polygon([(0, 40), (5, 40), (5, 45)]),
                     MultiPolygon([Polygon([(10, 1), (11, 1), (11, 2)]),
                                   Polygon([(12, 1), (13, 1), (13, 2)])])]},
        crs="EPSG:4326")
    monkeypatch.setattr(G, "_natural_earth_countries", lambda data_dir=None: gdf)
    r = G.region_from_country("xy")
    assert r.name == "Testland" and len(r.rings) == 2
    assert r.rings[0][0] == (1.0, 10.0)          # (lat, lng)
    # Natural Earth gives France ISO_A3 -99; its ADM0_A3 still finds it
    assert G.region_from_country("FRA").name == "France"
    # The list the Studio offers: codes that function takes
    assert [r["code"] for r in G.countries()] == ["FRA", "XYZ"]
    with pytest.raises(G.GridError) as e:
        G.region_from_country("QQQ")
    assert e.value.error.code == "unknown_country"


def test_a_country_is_fetched_with_its_waters(tmp_path, monkeypatch):
    """What stands on the shore, outside the 1:10m outline, or at sea is the
    country's; what stands in the country next door is not."""
    import geopandas as gpd
    from shapely.geometry import box

    from esfex.visualization.workflows import grid_mapping_fetchers as fetchers
    from esfex.visualization.workflows import grid_mapping_geofabrik as geofabrik

    gdf = gpd.GeoDataFrame({"ISO_A2": ["XY", "XZ"], "NAME": ["Testland", "Next"],
                            "geometry": [box(10, 1, 11, 2), box(11, 1, 12, 2)]},
                           crs="EPSG:4326")
    monkeypatch.setattr(G, "_natural_earth_countries", lambda data_dir=None: gdf)
    asked = {}

    def source(name, feats):
        class S:
            def __init__(self, bounds, **k):
                from unittest.mock import MagicMock
                self.progress = MagicMock()
                asked[name] = (bounds, k.get("area"))

            def _fetch(self):
                return feats
        return S

    def plant(src, name, lat, lng):
        return GridFeature(source=src, feature_type="generator", name=name,
                           latitude=lat, longitude=lng, capacity_mw=100.0, fuel="Coal")

    monkeypatch.setattr(geofabrik, "make_osm_fetcher", source("osm", [
        plant("osm", "Inland", 1.5, 10.5), plant("osm", "Quay", 1.5, 9.97),
        plant("osm", "Next door", 1.5, 11.01)]))
    monkeypatch.setattr(fetchers, "GEMGridFetcher", source("gem", [
        plant("gem", "Offshore", 1.5, 9.0), plant("gem", "Their quay", 1.5, 12.02)]))
    region = G.region_from_country("XY")
    proj = G.open_project(tmp_path / "p", create=True)
    rep = G.fetch(proj, "S", region, sources=("osm", "gem"))
    assert not rep["errors"]
    names = {f.name for f in G.load_features(proj.features_path("S"))}
    assert names == {"Inland", "Quay", "Offshore"}
    # Plants are asked for as far as the waters reach; the region kept is the
    # country's outline
    assert asked["osm"] == (region.bounds, region.area)
    assert asked["gem"][0] == region.area.bounds
    assert proj.region("S").bounds == pytest.approx((1, 10, 2, 11))


def test_one_region_kind_at_a_time():
    with pytest.raises(G.GridError):
        G.resolve_region()
    with pytest.raises(G.GridError):
        G.resolve_region(country="JM", bbox=(1, 2, 3, 4))


# ── Project ────────────────────────────────────────────────────────────


def test_the_project_keeps_the_system_its_region_and_its_grid(project):
    proj = G.open_project(project)
    assert list(proj.states) == ["Island"]
    r = proj.region("Island")
    assert r.bounds == pytest.approx(_region().bounds)
    feats = G.load_features(proj.features_path("Island"))
    assert [f.name for f in feats] == [f.name for f in _features()]
    assert feats[2].line_coords[0] == A


def test_a_missing_project_is_an_error(tmp_path):
    with pytest.raises(G.GridError) as e:
        G.open_project(tmp_path / "nowhere")
    assert e.value.error.code == "missing_file"


def test_fetch_keeps_the_sources_that_answer(tmp_path, monkeypatch):
    feats = _features()

    class Ok:
        def __init__(self, *a, **k):
            from unittest.mock import MagicMock
            self.progress = MagicMock()

        def _fetch(self):
            return feats

    class Down(Ok):
        def _fetch(self):
            raise ConnectionError("unreachable")

    import esfex.visualization.workflows.grid_mapping_fetchers as F
    import esfex.visualization.workflows.grid_mapping_geofabrik as GF
    monkeypatch.setattr(GF, "make_osm_fetcher", lambda *a, **k: Ok())
    monkeypatch.setattr(F, "WRIGridFetcher", Down)
    proj = G.open_project(tmp_path / "p", create=True)
    rep = G.fetch(proj, "Island", _region(), sources=("osm", "wri"))
    assert rep["features"] == len(feats)
    assert [e["key"] for e in rep["errors"]] == ["wri"]
    again = G.open_project(tmp_path / "p")
    assert "Island" in again.states and again.region("Island") is not None


def test_fetch_has_three_sources(tmp_path):
    """GridFinder is no longer one: its routes carry no voltage and the
    network is built from the lines whose voltage the data states."""
    assert G.SOURCES == ("osm", "wri", "gem")
    proj = G.open_project(tmp_path / "p", create=True)
    with pytest.raises(G.GridError) as e:
        G.fetch(proj, "Island", _region(), sources=("osm", "gridfinder"))
    assert e.value.error.code == "bad_option"


def test_fetch_reports_what_the_voltage_floor_leaves_out(tmp_path, monkeypatch):
    """The floor differs between systems: the report gives, per level, what
    it keeps and leaves out, and points out a level left out that weighs at
    least a tenth of those kept."""
    from esfex.visualization.workflows.grid_mapping_fetchers import (
        voltage_level_summary,
    )

    def line(kv, lng0, lng1):
        return GridFeature(source="osm", feature_type="line", name="L",
                           latitude=18.0, longitude=lng0, voltage_kv=kv,
                           line_coords=[(18.0, lng0), (18.0, lng1)])

    def sub(kv):
        return GridFeature(source="osm", feature_type="substation", name="S",
                           latitude=18.0, longitude=-66.0, voltage_kv=kv)

    raw = [line(115.0, -66.0, -65.0), sub(115.0), sub(115.0),
           line(38.0, -66.0, -65.5), sub(38.0),      # half the length kept
           line(13.2, -66.0, -65.99), sub(13.2),     # 1 % of it
           line(0.0, -66.0, -65.0)]                  # no voltage: no level
    levels = voltage_level_summary(raw, 66.0)
    assert [(r["kv"], r["kept"], r["notice"]) for r in levels] == [
        (115.0, True, False), (38.0, False, True), (13.2, False, True)]
    assert levels[0]["line_km"] == pytest.approx(105.8, abs=0.5)
    assert (levels[1]["lines"], levels[1]["substations"]) == (1, 1)
    # At 30 kV the 38 kV level is kept and the 13.2 kV one is a third of the
    # substations kept
    assert [(r["kv"], r["kept"], r["notice"])
            for r in voltage_level_summary(raw, 30.0)] == [
        (115.0, True, False), (38.0, True, False), (13.2, False, True)]
    # A level with a short line and no substation is listed, not pointed out
    few = [line(115.0, -66.0, -65.0), sub(115.0), line(13.2, -66.0, -65.99)]
    assert [r["notice"] for r in voltage_level_summary(few, 30.0)] == [False, False]

    class Osm:
        def __init__(self):
            from unittest.mock import MagicMock
            self.progress = MagicMock()
            self.voltage_levels = levels

        def _fetch(self):
            return _features()

    import esfex.visualization.workflows.grid_mapping_geofabrik as GF
    monkeypatch.setattr(GF, "make_osm_fetcher", lambda *a, **k: Osm())
    proj = G.open_project(tmp_path / "p", create=True)
    rep = G.fetch(proj, "Island", _region(), sources=("osm",), min_voltage_kv=66.0)
    assert [r["kv"] for r in rep["voltage_levels"]] == [115.0, 38.0, 13.2]
    assert [r["kv"] for r in rep["floor_notices"]] == [38.0, 13.2]


# ── Build, demand, availability ────────────────────────────────────────


def test_build_places_the_nodes_and_builds_the_network(project):
    rep = G.build(G.open_project(project), "Island", min_nodes=1, max_nodes=2,
                  availability=False)
    assert rep["generators"] == 2 and rep["lines"] >= 1
    assert rep["generation_mw"] == pytest.approx(300.0)
    s = G.open_project(project).states["Island"]
    assert len(s.generators) == 2 and s.transmission_lines


def test_the_build_report_counts_a_plant_of_several_units_once(project):
    """``rated_power`` is the plant's total, ``num_units`` how many units it
    is made of: units merged by the simplification count with their sum."""
    proj = G.open_project(project)
    unit = {"feature_type": "generator", "source": "osm", "frequency_hz": 60.0,
            "capacity_mw": 50.0, "fuel": "gas", "gen_type": "Non-renewable"}
    G.save_features(_features() + [
        GridFeature(name=f"Unit {i}", latitude=21.001 + i * 1e-4,
                    longitude=-80.001, **unit) for i in range(4)],
        proj.features_path("Island"))
    rep = G.build(proj, "Island", min_nodes=1, max_nodes=2, availability=False,
                  simplify_level=1)
    gens = G.open_project(project).states["Island"].generators.values()
    assert max(g.num_units for g in gens) > 1
    assert rep["generation_mw"] == pytest.approx(500.0)
    assert rep["generation_mw"] == pytest.approx(sum(g.rated_power for g in gens))


def test_a_built_system_is_rebuilt_only_on_request(project):
    G.build(G.open_project(project), "Island", min_nodes=1, max_nodes=2,
            availability=False)
    with pytest.raises(G.GridError) as e:
        G.build(G.open_project(project), "Island", availability=False)
    assert e.value.error.code == "exists"
    G.build(G.open_project(project), "Island", min_nodes=1, max_nodes=2,
            availability=False, replace=True)


def _fake_forecast(state, nodes, bounds, polygon, country, wb, era5, settings,
                   single_node=False, progress=None):
    hours = 8760 * settings.horizon
    t = np.arange(hours)
    series = np.stack([(i + 1) * 10 * (1.2 + np.sin(2 * np.pi * t / 24))
                       for i in range(len(nodes))], axis=1)
    year = series[:8760]
    gwh = year.sum(axis=0) / 1000
    return SimpleNamespace(
        demand_multi_year=series, demand=year, peak_mw=list(year.max(axis=0)),
        annual_gwh=list(gwh), total_peak_mw=float(year.sum(axis=1).max()),
        total_annual_gwh=float(gwh.sum()), total_load_factor=0.5,
        demand_source="test", warnings=[],
        cell_lats=[n.centroid_lat for n in nodes], cell_lons=[n.centroid_lng for n in nodes],
        cell_annual_mwh=list(gwh * 1000), cell_nodes=list(range(len(nodes))),
        config=SimpleNamespace(base_year=settings.base_year,
                               simulation_years=settings.horizon))


@pytest.fixture
def offline_demand(monkeypatch):
    seen = {}
    monkeypatch.setattr(gd, "fetch_world_bank", lambda iso2, **k: seen.setdefault("wb", iso2) and {})
    monkeypatch.setattr(gd, "fetch_era5_temperature",
                        lambda bounds, year, **k: {"temperature_utc": [], "lat": 0,
                                                   "lon": 0, "year": year})
    monkeypatch.setattr(gd, "run_forecast", _fake_forecast)
    return seen


def test_demand_writes_node_files_the_project_can_be_moved_with(project, offline_demand,
                                                                tmp_path):
    G.build(G.open_project(project), "Island", min_nodes=1, max_nodes=2,
            availability=False)
    rep = G.demand(G.open_project(project), "Island", gd.DemandSettings(horizon=1),
                   country="CU")
    assert offline_demand["wb"] == "CU"
    assert rep["nodes_with_demand"] == len(G.open_project(project).states["Island"].nodes)
    paths = yaml.safe_load((project / "config.yaml").read_text())["systems"]["Island"]["demand_paths"]
    # Written inside the project, saved relative to it (finding 18)
    assert paths and all(p.startswith("demand/") for p in paths)
    assert all((project / p).is_file() for p in paths)
    from esfex.api import validate_case
    assert validate_case(project / "config.yaml").ok


def test_demand_needs_a_built_system(project, offline_demand):
    with pytest.raises(G.GridError) as e:
        G.demand(G.open_project(project), "Island", country="CU")
    assert e.value.error.code == "missing"


def test_availability_is_written_into_the_project(project):
    G.build(G.open_project(project), "Island", min_nodes=1, max_nodes=2,
            availability=False)
    rep = G.availability(G.open_project(project), "Island", use_weather=False)
    assert rep["written"] == 2
    assert len(list((project / "availability").glob("*.csv"))) == 2


# ── grid_demand ────────────────────────────────────────────────────────


def test_the_weather_year_is_the_year_before_within_era5():
    assert gd.DemandSettings(base_year=2025).weather_year == 2024
    assert gd.DemandSettings(base_year=2040).weather_year == gd.ERA5_LAST_YEAR


def test_a_connection_bus_with_a_share_becomes_a_load_bus(qapp):
    from esfex.visualization.data.gui_model import GuiBus, GuiModel, GuiSystemState

    st = GuiSystemState(name="S")
    m = GuiModel()
    m.load_state(st)
    m.add_node(name="N")
    m.state.buses = {
        "a": GuiBus(bus_id="a", parent_node=0, voltage_kv=110, role="connection",
                    demand_fraction=0.0),
        "b": GuiBus(bus_id="b", parent_node=0, voltage_kv=110, role="connection",
                    demand_fraction=0.0),
    }
    n_nodes, n_buses = gd.store_demand(m, m.state.nodes, [], [
        {"bus_id": "a", "new_fraction": 1.0}, {"bus_id": "b", "new_fraction": 0.0}])
    assert (n_nodes, n_buses) == (0, 1)
    assert m.state.buses["a"].role == "load" and m.state.buses["a"].demand_fraction == 1.0
    assert m.state.buses["b"].role == "connection"


def test_no_spatial_split_without_cells():
    assert gd.spatial_assignments(SimpleNamespace(), [], SimpleNamespace(cell_annual_mwh=[])) is None


# ── CLI ────────────────────────────────────────────────────────────────


def test_the_cli_reports_a_step_as_json(project):
    from esfex.cli import app

    res = CliRunner().invoke(app, ["grid", "build", "-p", str(project), "-s", "Island",
                                   "--min-nodes", "1", "--max-nodes", "2",
                                   "--no-availability", "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.stdout)
    assert doc["schema"] == "esfex.grid-build/1" and doc["ok"] and doc["generators"] == 2


def test_the_cli_reports_a_failed_step_with_a_fix(project):
    from esfex.cli import app

    res = CliRunner().invoke(app, ["grid", "demand", "-p", str(project), "-s", "Nowhere",
                                   "--json"])
    assert res.exit_code == 1
    doc = json.loads(res.stdout)
    assert not doc["ok"] and doc["errors"][0]["code"] == "unknown_system"
    assert doc["errors"][0]["fix"]
