"""Unit tests for GeoAsset → workflow domain dissolving."""

import pytest

from esfex.visualization.workflows.geo_domain import (
    domain_bounds,
    domain_shapely,
    geoasset_to_domain_polygon,
)


def _poly_feature(ring_lnglat):
    return {"type": "Feature", "geometry": {
        "type": "Polygon", "coordinates": [ring_lnglat]}}


def _fc(*features):
    return {"type": "FeatureCollection", "features": list(features)}


# A 0..10 x 0..10 square in (lng, lat).
SQUARE = [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]


def _area(ring):
    from esfex.visualization.workflows.geo_domain import domain_shapely
    return domain_shapely(ring).area


def test_single_polygon_returns_latlng_ring():
    poly = geoasset_to_domain_polygon(_fc(_poly_feature(SQUARE)))
    assert len(poly) == 4
    # (lat, lng) order — GeoJSON was (lng, lat).
    assert (0.0, 0.0) in poly and (10.0, 10.0) in poly
    assert _area(poly) == pytest.approx(100.0)


def test_overlapping_polygons_union_to_one():
    a = _poly_feature(SQUARE)
    b = _poly_feature([[5, 5], [15, 5], [15, 15], [5, 15], [5, 5]])
    poly = geoasset_to_domain_polygon(_fc(a, b))
    # Union of two overlapping squares → one L-shaped ring (area 175, not 200).
    assert _area(poly) == pytest.approx(175.0)


def test_disjoint_polygons_keep_every_part():
    small = _poly_feature([[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]])      # area 4
    big = _poly_feature([[20, 20], [30, 20], [30, 30], [20, 30], [20, 20]])  # area 100
    poly = geoasset_to_domain_polygon(_fc(small, big))
    # Every disjoint part is preserved (archipelago domains like Japan) — the
    # earlier "largest part only" collapse dropped whole islands.
    assert len(poly) == 2  # multi-ring: one ring per island
    assert _area(poly) == pytest.approx(104.0)  # both parts, not just the big one


def test_polygon_with_hole_keeps_exterior_only():
    geom = {"type": "Feature", "geometry": {
        "type": "Polygon",
        "coordinates": [
            SQUARE,
            [[3, 3], [3, 7], [7, 7], [7, 3], [3, 3]],  # hole
        ],
    }}
    poly = geoasset_to_domain_polygon(_fc(geom))
    assert _area(poly) == pytest.approx(100.0)  # hole ignored


def test_multipolygon_geometry_supported():
    geom = {"type": "Feature", "geometry": {
        "type": "MultiPolygon",
        "coordinates": [
            [[[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]]],     # area 16
            [[[20, 20], [22, 20], [22, 22], [20, 22], [20, 20]]],  # area 4
        ],
    }}
    poly = geoasset_to_domain_polygon(_fc(geom))
    # Both parts of the MultiPolygon are kept (16 + 4).
    assert len(poly) == 2  # multi-ring
    assert _area(poly) == pytest.approx(20.0)


def test_no_polygons_returns_empty():
    point = {"type": "Feature", "geometry": {
        "type": "Point", "coordinates": [1, 2]}}
    line = {"type": "Feature", "geometry": {
        "type": "LineString", "coordinates": [[0, 0], [1, 1]]}}
    assert geoasset_to_domain_polygon(_fc(point, line)) == []
    assert geoasset_to_domain_polygon(_fc()) == []


def test_bare_geometry_and_feature_accepted():
    bare = {"type": "Polygon", "coordinates": [SQUARE]}
    assert len(geoasset_to_domain_polygon(bare)) == 4
    feat = _poly_feature(SQUARE)
    assert len(geoasset_to_domain_polygon(feat)) == 4


def test_domain_bounds():
    poly = [(1.0, 2.0), (3.0, 8.0), (5.0, 4.0)]
    assert domain_bounds(poly) == (1.0, 2.0, 5.0, 8.0)


def test_domain_shapely_roundtrip():
    poly = geoasset_to_domain_polygon(_fc(_poly_feature(SQUARE)))
    shp = domain_shapely(poly)
    assert shp.area == pytest.approx(100.0)


# ── Multi-ring (archipelago) domains ─────────────────────────────────

def test_as_rings_single_and_multi():
    from esfex.visualization.workflows.geo_domain import as_rings
    single = [(0.0, 0.0), (0.0, 1.0), (1.0, 1.0)]
    assert as_rings(single) == [single]                 # bare ring wrapped
    multi = [single, [(5.0, 5.0), (5.0, 6.0), (6.0, 6.0)]]
    assert as_rings(multi) == multi                     # already multi-ring
    assert as_rings([]) == []
    assert as_rings([(0.0, 0.0), (0.0, 1.0)]) == []     # < 3 vertices dropped


def test_domain_bounds_spans_all_rings():
    # Two disjoint islands: bounds must be the union bbox, not one island's.
    multi = [
        [(0.0, 0.0), (0.0, 2.0), (2.0, 2.0), (2.0, 0.0)],
        [(20.0, 30.0), (20.0, 32.0), (22.0, 32.0), (22.0, 30.0)],
    ]
    assert domain_bounds(multi) == (0.0, 0.0, 22.0, 32.0)


def test_multiring_domain_keeps_disjoint_island_features():
    # The Japan bug: a feature on a second island must survive the polygon
    # clip when the domain is multi-ring (was dropped when only the largest
    # ring was kept).
    from esfex.visualization.workflows.grid_mapping_fetchers import (
        GridFeature,
        filter_features_by_polygon,
    )
    honshu = [(0.0, 0.0), (0.0, 10.0), (10.0, 10.0), (10.0, 0.0)]
    hokkaido = [(40.0, 140.0), (40.0, 142.0), (42.0, 142.0), (42.0, 140.0)]
    domain = [honshu, hokkaido]

    def _sub(lat, lng):
        return GridFeature(source="osm", feature_type="substation",
                           name="s", latitude=lat, longitude=lng)
    on_honshu = _sub(5.0, 5.0)
    on_hokkaido = _sub(41.0, 141.0)
    offshore = _sub(60.0, 60.0)

    kept = filter_features_by_polygon([on_honshu, on_hokkaido, offshore], domain)
    assert on_honshu in kept
    assert on_hokkaido in kept      # would be dropped before the fix
    assert offshore not in kept


class TestLineEndsInDomain:
    """A power line belongs to the domain when both of its ends lie in it,
    the rule of PyPSA-Earth. The earlier rules looked at the vertices in
    between: the Geofabrik reader kept a line by the mean of its vertices,
    which for a sea crossing falls in the water (Japan lost the three
    Hokkaido-Honshu and Kii Channel cables and a 97 km overhead section
    whose mean falls in a bay), and the clip kept any line with one vertex
    inside, a line that leaves the domain included."""

    # Two islands 2 degrees apart, as (lat, lng) rings
    WEST = [(0.0, 0.0), (0.0, 1.0), (1.0, 1.0), (1.0, 0.0)]
    EAST = [(0.0, 3.0), (0.0, 4.0), (1.0, 4.0), (1.0, 3.0)]

    @staticmethod
    def _line(coords, name="l"):
        from esfex.visualization.workflows.grid_mapping_fetchers import (
            GridFeature,
        )
        lat = sum(c[0] for c in coords) / len(coords)
        lng = sum(c[1] for c in coords) / len(coords)
        return GridFeature(source="osm", feature_type="line", name=name,
                           latitude=lat, longitude=lng, voltage_kv=220.0,
                           line_coords=coords)

    def _kept(self, coords, domain=None):
        from esfex.visualization.workflows.grid_mapping_fetchers import (
            filter_features_by_polygon,
        )
        line = self._line(coords)
        return line in filter_features_by_polygon(
            [line], domain or [self.WEST, self.EAST])

    def test_a_sea_crossing_between_two_islands_is_kept(self):
        assert self._kept([(0.5, 0.9), (0.5, 2.0), (0.5, 3.1)])

    def test_a_line_that_leaves_the_domain_is_left_out(self):
        # One vertex inside was enough before
        assert not self._kept([(0.5, 0.5), (0.5, 0.9), (0.5, 2.0)])

    def test_a_line_that_only_passes_through_is_left_out(self):
        assert not self._kept([(0.5, -1.0), (0.5, 0.5), (0.5, 2.0)])

    def test_an_end_at_the_shore_is_inside(self):
        # 0.015 degrees beyond the polygon: a coast the polygon simplifies
        assert self._kept([(0.5, 0.5), (0.5, 1.015)])
        assert not self._kept([(0.5, 0.5), (0.5, 1.05)])

    def test_without_a_domain_every_line_is_kept(self):
        from esfex.visualization.workflows.geo_domain import (
            line_domain,
            line_ends_in,
        )
        assert line_domain([]) is None
        assert line_ends_in([(50.0, 50.0), (60.0, 60.0)], None)

    def test_a_road_is_kept_by_any_vertex(self):
        from esfex.visualization.workflows.grid_mapping_fetchers import (
            GridFeature,
            filter_features_by_polygon,
        )
        road = GridFeature(source="osm", feature_type="road", name="r",
                           latitude=0.5, longitude=1.2,
                           line_coords=[(0.5, 0.5), (0.5, 2.0)])
        assert road in filter_features_by_polygon([road], [self.WEST])


class TestCountryArea:
    """A country is fetched with its waters. Clipped to Natural Earth's 1:10m
    outline, South Korea lost 62 GW of plants on reclaimed land or on the
    shore: a point at sea now belongs to the country of the nearest land, and
    one on the land of another country never does."""

    @staticmethod
    def _area():
        from shapely.geometry import MultiPolygon, Polygon, box

        from esfex.visualization.workflows.geo_domain import CountryArea
        enclave = box(0.4, 0.4, 0.6, 0.6)
        home = MultiPolygon([Polygon(box(0, 0, 1, 1).exterior,
                                     [enclave.exterior.coords])])
        east = box(1, 0, 2, 1)          # shares a land border
        south = box(0, -1.2, 1, -1.0)   # across a strait 1 degree wide
        return CountryArea(home, [east, south, enclave])

    def _in(self, lat, lng, area=None):
        from shapely.geometry import Point
        return (area or self._area()).contains(Point(lng, lat))

    def test_the_sea_belongs_to_the_nearest_land(self):
        assert self._in(0.2, 0.2)
        assert self._in(0.5, -0.05) and self._in(0.5, -2.0)   # off its coast
        assert not self._in(0.5, -3.5)                         # over 200 nm
        assert self._in(-0.4, 0.5) and not self._in(-0.6, 0.5)  # the strait
        assert not self._in(1.1, 1.5)                          # off the neighbour's

    def test_the_land_of_another_country_does_not_belong_to_it(self):
        assert not self._in(0.5, 1.001)
        assert not self._in(0.5, 0.5)       # an enclave

    def test_bounds_reach_as_far_as_the_waters(self):
        s, w, n, e = self._area().bounds
        assert (s, n) == pytest.approx((-200 / 60, 1 + 200 / 60))
        assert w < -200 / 60 and e > 1 + 200 / 60

    def test_the_clip_of_a_country(self):
        from esfex.visualization.workflows.grid_mapping_fetchers import (
            GridFeature,
            filter_features_by_polygon,
        )

        def point(name, lat, lng):
            return GridFeature(source="osm", feature_type="generator",
                               name=name, latitude=lat, longitude=lng)

        def way(name, coords, kind="line"):
            return GridFeature(source="osm", feature_type=kind, name=name,
                               latitude=0.5, longitude=0.5, line_coords=coords)
        feats = [
            point("inland", 0.2, 0.2), point("quay", 0.5, -0.01),
            point("wind farm", 0.5, -1.0), point("next door", 0.5, 1.01),
            point("their quay", 0.5, 2.01),
            way("export cable", [(0.5, 0.1), (0.5, -1.0)]),
            way("to the border station", [(0.3, 0.9), (0.3, 1.015)]),
            way("interconnector", [(0.3, 0.9), (0.3, 1.5)]),
            way("road", [(0.3, 0.9), (0.3, 1.5)], "road"),
            way("their road", [(0.3, 1.2), (0.3, 1.5)], "road"),
        ]
        kept = [f.name for f in filter_features_by_polygon(feats, self._area())]
        assert kept == ["inland", "quay", "wind farm", "export cable",
                        "to the border station", "road"]
