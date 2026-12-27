"""Turn an imported GeoAsset (vector GeoJSON) into a workflow study domain.

Workflows (Grid Builder, Solar PV, Wind, …) operate over a spatial domain. Today
the user draws it by hand; this module lets an imported GeoAsset polygon define
it instead — dissolving multi-feature assets into a single boundary.

Pure (no Qt) so it is unit-testable. Only depends on ``shapely`` (already a
project dependency).
"""

from __future__ import annotations

import copy
import logging
import math

logger = logging.getLogger(__name__)

LatLng = tuple[float, float]

# Margin, in degrees (about 2 km), by which the domain is widened when a line
# is tested against it. PyPSA-Earth widens its country shapes by the same
# amount (``build_shapes.country_cover``): a line that ends at the shore, on a
# coast the polygon simplifies, ends inside.
LINE_DOMAIN_MARGIN_DEG = 0.02

# Reach of a country's waters: the 200 nautical miles of an exclusive
# economic zone (60 nautical miles to a degree of latitude).
WATERS_DEG = 200 / 60


def _polygon_geoms(geojson: dict) -> list:
    """Collect every Polygon/MultiPolygon as a shapely geometry.

    Accepts a FeatureCollection, a bare Feature, or a bare geometry (mirroring
    ``geojson_importer``). Non-polygon features (points, lines) are skipped.
    """
    from shapely.geometry import shape

    gtype = geojson.get("type")
    if gtype == "FeatureCollection":
        geoms_src = [f.get("geometry") for f in geojson.get("features", [])]
    elif gtype == "Feature":
        geoms_src = [geojson.get("geometry")]
    else:
        geoms_src = [geojson]  # bare geometry

    out = []
    for g in geoms_src:
        if not g or g.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        try:
            out.append(shape(g))
        except Exception as exc:  # malformed geometry — skip, don't crash
            logger.warning("Skipping invalid polygon geometry: %s", exc)
    return out


def has_polygon(geojson: dict) -> bool:
    """Cheap check (no shapely) — does this GeoAsset hold any polygon feature?"""
    if not isinstance(geojson, dict):
        return False
    gtype = geojson.get("type")
    if gtype == "FeatureCollection":
        geoms = [(f or {}).get("geometry") or {} for f in geojson.get("features", [])]
    elif gtype == "Feature":
        geoms = [geojson.get("geometry") or {}]
    else:
        geoms = [geojson]
    return any(g.get("type") in ("Polygon", "MultiPolygon") for g in geoms)


def country_code(geojson: dict) -> str:
    """Code of the country a GeoAsset is the region of, or ``""``.

    ``esfex grid fetch --country`` keeps the region in the project with
    ``source: country:<code>``.
    """
    try:
        source = str(geojson["features"][0]["properties"]["source"])
    except (KeyError, IndexError, TypeError):
        return ""
    kind, _, code = source.partition(":")
    return code if kind == "country" else ""


def as_rings(polygon) -> list[list[LatLng]]:
    """Normalize a domain to a list of rings.

    A domain is either a single ring ``[(lat, lng), ...]`` or a multi-ring
    ``[[(lat, lng), ...], ...]`` (an archipelago / disjoint region). Returns
    the list of rings with < 3 vertices dropped. Backward-compatible: a bare
    ring is wrapped into a one-element list.

    Detection is by nesting depth of the first element: for a single ring the
    first element is a point ``(lat, lng)`` whose ``[0]`` is a number; for a
    multi-ring it is itself a ring whose ``[0]`` is a point (a sequence).
    """
    if not polygon:
        return []
    first = polygon[0]
    is_multi = (
        isinstance(first, (list, tuple))
        and len(first) > 0
        and isinstance(first[0], (list, tuple))
    )
    rings = polygon if is_multi else [polygon]
    return [list(r) for r in rings if r and len(r) >= 3]


def geoasset_to_domain_polygon(geojson: dict):
    """Dissolve a GeoAsset's polygons into a domain ring — or multi-ring.

    All Polygon/MultiPolygon geometries are unioned (``shapely.unary_union``).
    Coordinates are returned in ``(lat, lng)`` order (GeoJSON stores
    ``(lng, lat)``; every ESFEX consumer expects ``(lat, lng)``).

    Returns a single ring ``[(lat, lng), ...]`` when the union is one polygon
    (the common case), or a multi-ring ``[[(lat, lng), ...], ...]`` when it is
    disjoint (an archipelago such as Japan — Honshu, Hokkaido, Kyushu, …). This
    preserves every island: the earlier "keep only the largest ring" collapse
    silently dropped whole islands from both the fetch bbox and the clip.

    Returns ``[]`` when the asset has no polygon features.
    """
    from shapely import unary_union
    from shapely.geometry import MultiPolygon, Polygon

    geoms = _polygon_geoms(geojson)
    if not geoms:
        return []

    dissolved = unary_union(geoms)
    if isinstance(dissolved, MultiPolygon):
        parts = list(dissolved.geoms)
    elif isinstance(dissolved, Polygon):
        parts = [dissolved]
    else:
        parts = []

    rings: list[list[LatLng]] = []
    for part in parts:
        if not isinstance(part, Polygon) or part.is_empty:
            continue
        coords = list(part.exterior.coords)
        if len(coords) > 1 and coords[0] == coords[-1]:
            coords = coords[:-1]  # drop the closing duplicate
        rings.append([(lat, lng) for lng, lat in coords])

    if not rings:
        return []
    return rings[0] if len(rings) == 1 else rings


def domain_bounds(polygon) -> tuple[float, float, float, float]:
    """Bounding box ``(south, west, north, east)`` over every ring of a domain
    (single ring or multi-ring)."""
    pts = [p for ring in as_rings(polygon) for p in ring]
    lats = [p[0] for p in pts]
    lngs = [p[1] for p in pts]
    return (min(lats), min(lngs), max(lats), max(lngs))


def domain_shapely(polygon):
    """A shapely geometry in ``(lng, lat)`` for GeoDataFrame clipping — a
    ``Polygon`` for a single-ring domain, a ``MultiPolygon`` for a multi-ring
    (archipelago) domain."""
    from shapely.geometry import MultiPolygon, Polygon

    polys = [
        Polygon([(lng, lat) for lat, lng in ring])
        for ring in as_rings(polygon)
    ]
    if not polys:
        return Polygon()
    return polys[0] if len(polys) == 1 else MultiPolygon(polys)


class CountryArea:
    """A country with its waters, to test points against.

    Ports, power stations on reclaimed land and offshore wind farms lie
    outside a country's outline. PyPSA-Eur and PyPSA-Earth add the exclusive
    economic zone to it; here a point at sea belongs to the country of the
    nearest land, up to :data:`WATERS_DEG` (PyPSA-Eur's rule for a bus outside
    every shape, and the median line a zone follows between two coasts). A
    point on the land of another country never does.

    Natural Earth's 1:10m outlines leave 2,278 of GEM's operating plants at
    sea; this gives 2,245 of them to the country GEM states.

    *country* and *others* (the rest of the countries) are shapely geometries
    in ``(lng, lat)``.
    """

    def __init__(self, country, others=()):
        import shapely

        def parts(geom):
            geom = geom if geom.is_valid else geom.buffer(0)
            return [p for p in shapely.get_parts(geom) if not p.is_empty]

        west, south, east, north = country.bounds
        # A degree of longitude counted as long as one of latitude
        self._k = max(math.cos(math.radians((south + north) / 2)), 0.01)
        own = parts(country)
        land = own + [p for g in others for p in parts(g)]
        self._own = len(own)
        self._land = shapely.transform(land, lambda xy: xy * [self._k, 1.0])
        self._tree = shapely.STRtree(self._land)
        self._country = shapely.union_all(own)
        self._inside = self._prepared(self._country)
        reach = WATERS_DEG / self._k
        self.bounds = (max(south - WATERS_DEG, -90.0), max(west - reach, -180.0),
                       min(north + WATERS_DEG, 90.0), min(east + reach, 180.0))

    @staticmethod
    def _prepared(geom):
        from shapely.prepared import prep
        return prep(geom)

    def contains(self, point) -> bool:
        """Whether a shapely point ``(lng, lat)`` lies in the country or in
        its waters."""
        from shapely.geometry import Point

        if self._inside.contains(point):
            return True
        p = Point(point.x * self._k, point.y)
        i = int(self._tree.nearest(p))
        return i < self._own and p.distance(self._land[i]) <= WATERS_DEG

    def widened(self, margin_deg: float) -> CountryArea:
        """The same area with the country's outline widened by *margin_deg*."""
        out = copy.copy(self)
        out._inside = self._prepared(self._country.buffer(margin_deg))
        return out


def line_domain(polygon, margin_deg: float = LINE_DOMAIN_MARGIN_DEG):
    """The area a line must end in: the domain widened by *margin_deg*.

    *polygon* is a single ring, a multi-ring, a shapely geometry in
    ``(lng, lat)`` or a :class:`CountryArea`. Returns what
    :func:`line_ends_in` takes, or ``None`` when there is no domain (every
    line is then kept).
    """
    from shapely.geometry import Polygon
    from shapely.geometry.base import BaseGeometry
    from shapely.ops import unary_union
    from shapely.prepared import prep

    if isinstance(polygon, CountryArea):
        return polygon.widened(margin_deg)
    if isinstance(polygon, BaseGeometry):
        geom = polygon
    else:
        polys = []
        for ring in as_rings(polygon):
            poly = Polygon([(lng, lat) for lat, lng in ring])
            if not poly.is_valid:
                poly = poly.buffer(0)
            if not poly.is_empty:
                polys.append(poly)
        if not polys:
            return None
        geom = unary_union(polys)
    if geom.is_empty:
        return None
    return prep(geom.buffer(margin_deg))


def line_ends_in(coords, domain) -> bool:
    """Whether a line belongs to the domain: both of its ends lie in it.

    The rule of PyPSA-Earth (``clean_osm_data``:
    ``geometry.boundary.within(extended_country_shape)``). A line is kept
    whole or left out, whatever its course in between: a sea or bay crossing
    between two points of the domain is kept, and a line that leaves the
    domain is left out with its far end. *coords* are ``(lat, lng)`` and
    *domain* comes from :func:`line_domain`; ``None`` keeps every line.
    """
    from shapely.geometry import Point

    if domain is None:
        return True
    if not coords:
        return False
    (lat0, lng0), (lat1, lng1) = coords[0], coords[-1]
    return (domain.contains(Point(lng0, lat0))
            and domain.contains(Point(lng1, lat1)))
