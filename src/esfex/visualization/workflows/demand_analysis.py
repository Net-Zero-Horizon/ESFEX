"""Demand distribution analysis: building classification and spatial clustering.

Provides utilities for:
1. Classifying buildings by type (residential/commercial/industrial) based on
   footprint area and optional floor metadata.
2. Spatially clustering classified buildings using DBSCAN, KMeans, or
   Agglomerative clustering to derive demand fractions for busbars.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import pandas as pd
from PySide6.QtCore import QThread, Signal

logger = logging.getLogger(__name__)

# 10-colour categorical palette for cluster visualisation
CLUSTER_COLORS = [
    "#e6194b", "#3cb44b", "#ffe119", "#4363d8", "#f58231",
    "#911eb4", "#42d4f4", "#f032e6", "#bfef45", "#fabed4",
]


@dataclass
class BuildingTypeRule:
    """Rule for classifying a building based on footprint area and floors."""

    name: str                       # e.g. "Residential"
    area_min_m2: float = 0.0
    area_max_m2: float = math.inf
    weight_per_m2: float = 0.05
    min_floors: int = 0             # 0 = disabled
    max_floors: int = 999
    color: str = "#3498db"


DEFAULT_RULES: list[BuildingTypeRule] = [
    BuildingTypeRule(
        name="Residential",
        area_min_m2=30.0,
        area_max_m2=300.0,
        weight_per_m2=0.05,
        color="#3498db",
    ),
    BuildingTypeRule(
        name="Commercial",
        area_min_m2=300.0,
        area_max_m2=2000.0,
        weight_per_m2=0.08,
        color="#e67e22",
    ),
    BuildingTypeRule(
        name="Industrial",
        area_min_m2=2000.0,
        area_max_m2=math.inf,
        weight_per_m2=0.12,
        color="#e74c3c",
    ),
]


def classify_buildings(
    gdf,
    rules: list[BuildingTypeRule],
    fallback_weight_per_m2: float = 0.03,
):
    """Classify buildings and compute relative demand weights.

    Weights are proportional values used to distribute a node's actual demand
    among its busbars.  They are **not** absolute demand figures.

    Parameters
    ----------
    gdf : GeoDataFrame
        Must contain ``footprint_area_m2`` column; optionally ``num_floors``.
    rules : list[BuildingTypeRule]
        Ordered classification rules (first match wins).
    fallback_weight_per_m2 : float
        Weight density for buildings that match no rule.

    Returns
    -------
    GeoDataFrame
        Copy with added columns: ``building_type``, ``demand_weight``,
        ``rule_color``.
    """
    result = gdf.copy()
    result["building_type"] = "Unclassified"
    result["demand_weight"] = 0.0
    result["rule_color"] = "#95a5a6"  # grey fallback

    n = len(result)
    areas = pd.to_numeric(result["footprint_area_m2"], errors="coerce").to_numpy(
        dtype=float
    )

    has_floors = "num_floors" in result.columns
    if has_floors:
        floors = pd.to_numeric(result["num_floors"], errors="coerce").to_numpy(
            dtype=float
        )
        # NaN / missing floor data is treated as "no floor information" (0),
        # matching the previous per-row `pd.notna(...) else 0` logic.
        nf = np.where(np.isnan(floors), 0, floors).astype(np.intp)
    else:
        nf = np.zeros(n, dtype=np.intp)

    types = np.full(n, "Unclassified", dtype=object)
    weights = np.zeros(n, dtype=float)
    colors = np.full(n, "#95a5a6", dtype=object)
    unmatched = np.ones(n, dtype=bool)

    # Vectorised first-match-wins classification. Rules are applied in order;
    # each rule only claims buildings not already matched by an earlier rule.
    # This reproduces the previous per-building Python loop exactly — including
    # that a floor-constrained rule matches any building that *has* floor data
    # (nf > 0) and falls in the area band, while skipping buildings with no
    # floor data (see test_floor_outside_range_falls_to_area_check /
    # test_floor_rule_skipped_when_no_floor_data) — but runs as numpy mask ops
    # instead of a Python loop over hundreds of thousands of rows, which froze
    # the Grid Builder UI on whole-country footprint sets.
    for rule in rules:
        area_ok = (areas >= rule.area_min_m2) & (areas < rule.area_max_m2)
        if rule.min_floors > 0:
            match = unmatched & area_ok & (nf > 0)
        else:
            match = unmatched & area_ok
        if not match.any():
            continue
        types[match] = rule.name
        weights[match] = areas[match] * rule.weight_per_m2
        colors[match] = rule.color
        unmatched &= ~match

    # Buildings that matched no rule get the fallback weight density.
    weights[unmatched] = areas[unmatched] * fallback_weight_per_m2

    result["building_type"] = types
    result["demand_weight"] = weights
    result["rule_color"] = colors
    return result


def compute_classification_summary(gdf) -> pd.DataFrame:
    """Summarise classified buildings by type.

    Returns DataFrame with columns: building_type, count, total_area_m2,
    total_weight.
    """
    if gdf is None or gdf.empty:
        return pd.DataFrame(
            columns=["building_type", "count", "total_area_m2", "total_weight"]
        )
    return (
        gdf.groupby("building_type")
        .agg(
            count=("building_type", "size"),
            total_area_m2=("footprint_area_m2", "sum"),
            total_weight=("demand_weight", "sum"),
        )
        .reset_index()
        .sort_values("count", ascending=False)
    )


def _nearest_index(lats, lngs, ref_lats, ref_lngs) -> "np.ndarray":
    """Index of the nearest reference point for each point (planar degrees).

    Chunked so the distance matrix stays below ~500 M entries.
    """
    n, m = len(lats), len(ref_lats)
    out = np.empty(n, dtype=np.intp)
    chunk = max(1, min(100_000, 500_000_000 // max(m, 1)))
    for start in range(0, n, chunk):
        end = min(start + chunk, n)
        d = ((lats[start:end, None] - ref_lats[None, :]) ** 2
             + (lngs[start:end, None] - ref_lngs[None, :]) ** 2)
        out[start:end] = np.argmin(d, axis=1)
    return out


def _target_key(target: dict) -> tuple:
    return (target.get("system_name"), target["node_index"])


class ClassifyDistributeWorker(QThread):
    """Classify building footprints and distribute them to buses off the UI thread.

    The Grid Builder's bus-distribution step used to run classification and the
    nearest-bus assignment synchronously on the GUI thread, which froze the
    window for whole-country footprint sets (hundreds of thousands of
    buildings). This worker performs the same computation in the background and
    emits the finished assignments + classification summary for the GUI to
    render.

    Each building first goes to the node of its nearest bus among
    ``reference_buses`` (every bus of the nodes in scope, as
    ``(latitude, longitude, (system_name, node_index))``; defaults to the
    targets' buses), then to the nearest bus of that node. A node's split
    therefore uses only its own buildings, not every building of the domain.
    A target's ``"points"`` give, by bus id, the ``(lat, lng)`` where a bus
    delivers when that is not its own position (a reduced node).

    Emits
    -----
    finished(assignments: list[dict], summary: DataFrame)
        ``assignments`` mirrors the dicts the GUI builds (node_name, node_index,
        bus_id, bus_name, old_fraction, new_fraction, building_count).
    error(str)
        Message if classification/assignment fails.
    progress(int, str)
        Percent + status message.
    """

    finished = Signal(object, object)  # assignments, summary_df
    error = Signal(str)
    progress = Signal(int, str)

    def __init__(
        self,
        buildings_gdf,
        rules: list[BuildingTypeRule],
        fallback_weight_per_m2: float,
        targets: list,
        parent=None,
        reference_buses: list | None = None,
    ):
        super().__init__(parent)
        self._gdf = buildings_gdf
        self._rules = rules
        self._fallback = fallback_weight_per_m2
        self._targets = targets
        self._reference = reference_buses

    def run(self):
        try:
            self.progress.emit(10, "Classifying buildings...")
            classified = classify_buildings(
                self._gdf, self._rules, self._fallback,
            )
            summary = compute_classification_summary(classified)

            self.progress.emit(40, "Assigning buildings to nearest buses...")
            # Centroids are computed once and reused for both axes (the old
            # code evaluated ``.centroid`` twice — once per coordinate).
            centroids = classified.geometry.centroid
            bld_lats = centroids.y.to_numpy()
            bld_lngs = centroids.x.to_numpy()
            bld_weights = classified["demand_weight"].to_numpy()

            # Node of each building: the node of its nearest bus overall.
            ref = self._reference
            if not ref:
                ref = [(b.latitude, b.longitude, _target_key(t))
                       for t in self._targets for b in t["buses"]]
            keys = sorted({k for _, _, k in ref}, key=repr)
            key_id = {k: i for i, k in enumerate(keys)}
            ref_node = np.array([key_id[k] for _, _, k in ref], dtype=np.intp)
            bld_node = (ref_node[_nearest_index(
                bld_lats, bld_lngs,
                np.array([r[0] for r in ref], dtype=float),
                np.array([r[1] for r in ref], dtype=float))]
                if len(ref) and len(bld_lats) else np.full(len(bld_lats), -1))

            assignments: list[dict] = []
            n_targets = max(1, len(self._targets))
            for ti, target in enumerate(self._targets):
                buses = sorted(target["buses"], key=lambda b: b.bus_id)
                n_buses = len(buses)
                if n_buses == 0:
                    continue

                points = target.get("points") or {}
                sites = [(la, lo, i) for i, b in enumerate(buses)
                         for la, lo in points.get(b.bus_id)
                         or [(b.latitude, b.longitude)]]
                bus_of_site = np.array([s[2] for s in sites], dtype=np.intp)

                own = bld_node == key_id.get(_target_key(target), -2)
                nearest = bus_of_site[_nearest_index(
                    bld_lats[own], bld_lngs[own],
                    np.array([s[0] for s in sites], dtype=float),
                    np.array([s[1] for s in sites], dtype=float))]
                # bincount accumulates far faster than np.add.at.
                bus_weights = np.bincount(
                    nearest, weights=bld_weights[own], minlength=n_buses,
                ).astype(float)

                total = bus_weights.sum()
                if total > 0:
                    bus_fractions = bus_weights / total
                else:
                    bus_fractions = np.full(n_buses, 1.0 / n_buses)

                counts = np.bincount(nearest, minlength=n_buses)
                for i, bus in enumerate(buses):
                    assignments.append({
                        "node_name": target["node_name"],
                        "node_index": target["node_index"],
                        "bus_id": bus.bus_id,
                        "bus_name": bus.name,
                        "old_fraction": bus.demand_fraction,
                        "new_fraction": float(bus_fractions[i]),
                        "building_count": int(counts[i]),
                    })

                self.progress.emit(
                    40 + int(55 * (ti + 1) / n_targets),
                    "Assigning buildings to nearest buses...",
                )

            self.progress.emit(100, "")
            self.finished.emit(assignments, summary)
        except Exception as exc:  # noqa: BLE001 - reported to the GUI
            self.error.emit(str(exc))


class ClusteringWorker(QThread):
    """Run spatial clustering on classified buildings in a background thread.

    Emits
    -----
    finished(clustered_gdf, summary_df)
        clustered_gdf has added column ``cluster_id``.
        summary_df has: cluster_id, count, total_demand_kw, centroid_lat,
        centroid_lng, demand_fraction, color.
    error(str)
        Error message if clustering fails.
    progress(int, str)
        Percent + status message.
    """

    finished = Signal(object, object)  # clustered_gdf, summary_df
    error = Signal(str)
    progress = Signal(int, str)

    def __init__(
        self,
        gdf,
        algorithm: str = "dbscan",
        params: Optional[dict] = None,
        parent=None,
    ):
        super().__init__(parent)
        self._gdf = gdf
        self._algorithm = algorithm.lower()
        self._params = params or {}

    # Maximum buildings for direct clustering.  Above this threshold,
    # buildings are pre-aggregated into a spatial grid to avoid O(n²)
    # memory usage in algorithms like Agglomerative/DBSCAN.
    _MAX_DIRECT = 50_000

    def run(self):
        try:
            self.progress.emit(10, "Projecting to UTM...")
            gdf = self._gdf.copy()

            # Project to UTM for metric distances
            utm_crs = gdf.estimate_utm_crs()
            gdf_utm = gdf.to_crs(utm_crs)

            n_buildings = len(gdf_utm)
            use_grid = n_buildings > self._MAX_DIRECT

            if use_grid:
                self.progress.emit(
                    20,
                    f"Pre-aggregating {n_buildings:,} buildings into "
                    f"grid cells (too many for direct clustering)...",
                )
                grid_df, grid_coords = self._grid_aggregate(gdf_utm)
                self.progress.emit(
                    30,
                    f"Clustering {len(grid_df)} grid cells "
                    f"({self._algorithm})...",
                )
                grid_labels = self._cluster_coords(grid_coords)
                # Map grid labels back to individual buildings
                grid_df["cluster_id"] = grid_labels
                cell_to_cluster = dict(
                    zip(grid_df["cell_key"], grid_df["cluster_id"]),
                )
                gdf["cluster_id"] = gdf_utm["_cell_key"].map(cell_to_cluster)
                # Fill any unmapped (shouldn't happen) with cluster 0
                gdf["cluster_id"] = (
                    gdf["cluster_id"].fillna(0).astype(int)
                )
            else:
                coords = np.column_stack([
                    gdf_utm.geometry.centroid.x,
                    gdf_utm.geometry.centroid.y,
                ])
                self.progress.emit(30, f"Running {self._algorithm}...")
                labels = self._cluster_coords(coords)
                gdf["cluster_id"] = labels

            self.progress.emit(80, "Computing cluster statistics...")
            summary = self._compute_summary(gdf)

            self.progress.emit(100, f"Done — {summary['cluster_id'].nunique()} clusters")
            self.finished.emit(gdf, summary)

        except Exception as exc:
            logger.exception("ClusteringWorker error")
            self.error.emit(str(exc))

    def _cluster_coords(self, coords: np.ndarray) -> np.ndarray:
        """Route to the selected clustering algorithm."""
        if self._algorithm == "dbscan":
            return self._run_dbscan(coords)
        elif self._algorithm == "kmeans":
            return self._run_kmeans(coords)
        elif self._algorithm == "agglomerative":
            return self._run_agglomerative(coords)
        else:
            raise ValueError(f"Unknown algorithm: {self._algorithm}")

    @staticmethod
    def _grid_aggregate(gdf_utm) -> tuple:
        """Bin buildings into spatial grid cells and aggregate weights.

        Returns ``(grid_df, coords)`` where *grid_df* has one row per
        occupied cell with columns ``cell_key``, ``count``,
        ``total_weight``, ``cx``, ``cy``; and *coords* is a (N, 2) array
        of cell centroids in UTM.
        """
        cx = gdf_utm.geometry.centroid.x.values
        cy = gdf_utm.geometry.centroid.y.values

        # Choose cell size so we get ~5000-10000 cells
        n = len(gdf_utm)
        x_range = cx.max() - cx.min()
        y_range = cy.max() - cy.min()
        target_cells = min(10_000, max(1_000, n // 50))
        cell_size = max(
            math.sqrt(x_range * y_range / target_cells), 50.0,
        )

        # Assign each building to a grid cell
        ix = ((cx - cx.min()) / cell_size).astype(int)
        iy = ((cy - cy.min()) / cell_size).astype(int)
        keys = ix * 1_000_000 + iy  # unique cell key
        gdf_utm["_cell_key"] = keys

        weights = gdf_utm["demand_weight"].values

        # Aggregate per cell
        cell_data: dict[int, list] = {}  # key → [sum_cx, sum_cy, sum_w, count]
        for k, x, y, w in zip(keys, cx, cy, weights):
            if k not in cell_data:
                cell_data[k] = [0.0, 0.0, 0.0, 0]
            cell_data[k][0] += x
            cell_data[k][1] += y
            cell_data[k][2] += w
            cell_data[k][3] += 1

        rows = []
        for k, (sx, sy, sw, cnt) in cell_data.items():
            rows.append({
                "cell_key": k,
                "count": cnt,
                "total_weight": sw,
                "cx": sx / cnt,
                "cy": sy / cnt,
            })

        grid_df = pd.DataFrame(rows)
        coords = np.column_stack([grid_df["cx"].values, grid_df["cy"].values])
        return grid_df, coords

    def _run_dbscan(self, coords: np.ndarray) -> np.ndarray:
        from sklearn.cluster import DBSCAN
        from sklearn.neighbors import NearestNeighbors

        eps = self._params.get("eps", 500)
        min_samples = self._params.get("min_samples", 5)

        db = DBSCAN(eps=eps, min_samples=min_samples)
        labels = db.fit_predict(coords)

        # Assign noise points (-1) to nearest cluster
        noise_mask = labels == -1
        if noise_mask.any() and not noise_mask.all():
            valid_mask = ~noise_mask
            nn = NearestNeighbors(n_neighbors=1)
            nn.fit(coords[valid_mask])
            _, indices = nn.kneighbors(coords[noise_mask])
            labels[noise_mask] = labels[valid_mask][indices.ravel()]

        # If all noise (no clusters formed), put everything in cluster 0
        if (labels == -1).all():
            labels[:] = 0

        return labels

    def _run_kmeans(self, coords: np.ndarray) -> np.ndarray:
        n_clusters = self._params.get("n_clusters", 3)
        n_clusters = min(n_clusters, len(coords))

        if len(coords) > 10_000:
            from sklearn.cluster import MiniBatchKMeans
            km = MiniBatchKMeans(
                n_clusters=n_clusters, random_state=42, batch_size=1024,
            )
        else:
            from sklearn.cluster import KMeans
            km = KMeans(n_clusters=n_clusters, n_init=10, random_state=42)
        return km.fit_predict(coords)

    def _run_agglomerative(self, coords: np.ndarray) -> np.ndarray:
        from sklearn.cluster import AgglomerativeClustering

        n_clusters = self._params.get("n_clusters", 3)
        n_clusters = min(n_clusters, len(coords))
        linkage = self._params.get("linkage", "ward")

        agg = AgglomerativeClustering(n_clusters=n_clusters, linkage=linkage)
        return agg.fit_predict(coords)

    @staticmethod
    def _compute_summary(gdf) -> pd.DataFrame:
        """Per-cluster statistics with auto-normalized demand fractions.

        Uses coordinate-mean centroids instead of geometric union to
        handle millions of buildings without O(n) memory overhead.
        """
        import geopandas as gpd
        from shapely.geometry import Point

        # Compute centroids in WGS84 using simple coordinate means
        # (fast, O(1) memory per cluster vs union_all which builds
        # a MultiPoint of all geometries).
        centroids = gdf.geometry.centroid
        cx = centroids.x.values
        cy = centroids.y.values
        weights = gdf["demand_weight"].values
        cluster_ids = gdf["cluster_id"].values

        total_weight = weights.sum()

        # Aggregate per cluster using numpy for speed
        unique_ids = np.unique(cluster_ids)
        rows = []
        for cid in unique_ids:
            mask = cluster_ids == cid
            count = int(mask.sum())
            weight = float(weights[mask].sum())
            mean_lng = float(cx[mask].mean())
            mean_lat = float(cy[mask].mean())

            rows.append({
                "cluster_id": int(cid),
                "count": count,
                "total_weight": round(weight, 2),
                "centroid_lat": mean_lat,
                "centroid_lng": mean_lng,
                "demand_fraction": weight / total_weight
                if total_weight > 0
                else 0.0,
                "color": CLUSTER_COLORS[int(cid) % len(CLUSTER_COLORS)],
            })

        df = pd.DataFrame(rows).sort_values("cluster_id").reset_index(drop=True)

        # Auto-normalize fractions to sum exactly 1.0
        frac_sum = df["demand_fraction"].sum()
        if frac_sum > 0:
            df["demand_fraction"] = df["demand_fraction"] / frac_sum

        return df
