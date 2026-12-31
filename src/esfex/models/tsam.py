"""
Time-Series Aggregation Method (TSAM) for representative period selection.

Replaces peak-demand-based representative day selection with data-driven
clustering (k-medoids or k-means) that produces weighted representative
periods, with the period each day of the year belongs to for the master's
seasonal storage (inter-period linking, Kotzur et al. 2018).

References:
    Nahmmacher et al. (2016). Carpe diem: A novel approach to select
    representative days for long-term power system planning models.
    Energy, 112, 430-442.
    Kotzur et al. (2018). Time series aggregation for energy system design:
    modeling seasonal storage. Applied Energy, 213, 123-135.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class TSAMResult:
    """Result of TSAM clustering.

    Attributes:
        period_start_hours: Start hour index (0-based) for each representative
            period within the annual demand array.
        period_weights: Number of original periods each representative period
            stands for (cluster sizes). sum(weights) == total_periods.
        day_period: The representative period (index into
            period_start_hours) of each period of the year, in calendar order
            (365 entries for daily periods). The master's seasonal storage
            runs through the year on it; each period's count in it equals its
            weight.
        num_periods: Number of representative periods (K).
    """

    period_start_hours: list[int]
    period_weights: list[float]
    day_period: list[int]
    num_periods: int
    # Indices of the periods modelled as they are (the critical days): the
    # renewable profiles are rescaled on the other periods only
    # (``rescale_profile_periods``)
    critical_periods: list[int] = field(default_factory=list)


def compute_tsam_periods(
    demand: np.ndarray,
    num_periods: int = 10,
    method: str = "kmedoids",
    period_length_hours: int = 24,
    availability: dict[str, np.ndarray] | None = None,
    ensure_peak_period: bool = True,
) -> TSAMResult:
    """Compute representative periods using time-series aggregation.

    Args:
        demand: Annual demand array (timesteps x nodes). Typically 8760 x N
            or aggregated resolution (e.g. 1460 x N for 6h resolution).
        num_periods: Number of representative periods (K). Must be >= 2.
        method: Clustering method - "kmedoids" or "kmeans".
        period_length_hours: Timesteps per period (24 for daily periods).
        availability: Optional dict of generator availability profiles,
            keyed by name, each (timesteps x nodes). Concatenated as
            additional clustering features.
        ensure_peak_period: When True (default), the medoid of the cluster
            that contains the annual peak demand day is replaced with that
            peak day itself. This guarantees the peak hour is represented
            in the operational dispatch, preventing the LOLE-2046 failure
            mode where vanilla kmedoids/kmeans selects a "typical" shoulder
            day and undershoots the system's actual peak demand. Cluster
            weights are unaffected (only the representative changes).

    Returns:
        TSAMResult with period start hours, weights and the day-to-period map.
    """
    total_timesteps = demand.shape[0]
    num_possible_periods = total_timesteps // period_length_hours

    if num_possible_periods < num_periods:
        logger.warning(
            f"Requested {num_periods} periods but only {num_possible_periods} "
            f"possible. Using {num_possible_periods}."
        )
        num_periods = num_possible_periods

    if num_periods < 2:
        # Degenerate case: single period covers entire year
        return TSAMResult(
            period_start_hours=[0],
            period_weights=[float(num_possible_periods)],
            day_period=[0] * num_possible_periods,
            num_periods=1,
        )

    # --- Build feature matrix: (num_possible_periods, features_per_period) ---
    n_nodes = demand.shape[1]
    features_per_period = period_length_hours * n_nodes

    # Reshape demand into period blocks
    demand_blocks = demand[: num_possible_periods * period_length_hours, :]
    demand_features = demand_blocks.reshape(num_possible_periods, features_per_period)

    # Optionally add availability profiles as features
    if availability:
        avail_features_list = []
        for name, avail in availability.items():
            avail_trimmed = avail[: num_possible_periods * period_length_hours, :]
            avail_block = avail_trimmed.reshape(num_possible_periods, -1)
            avail_features_list.append(avail_block)
        if avail_features_list:
            avail_features = np.hstack(avail_features_list)
            # Normalize availability features to same scale as demand
            avail_std = avail_features.std()
            demand_std = demand_features.std()
            if avail_std > 0 and demand_std > 0:
                scale_factor = demand_std / avail_std
                avail_features = avail_features * scale_factor
            demand_features = np.hstack([demand_features, avail_features])

    # Standardize features (zero mean, unit variance)
    feature_mean = demand_features.mean(axis=0)
    feature_std = demand_features.std(axis=0)
    feature_std[feature_std == 0] = 1.0  # Avoid division by zero
    features_normalized = (demand_features - feature_mean) / feature_std

    # --- Clustering ---
    if method == "kmedoids":
        labels, medoid_indices = _cluster_kmedoids(features_normalized, num_periods)
    elif method == "kmeans":
        labels, medoid_indices = _cluster_kmeans(features_normalized, num_periods)
    else:
        raise ValueError(f"Unknown TSAM method: {method}. Use 'kmedoids' or 'kmeans'.")

    # --- Extreme-period augmentation (Lombardi et al. 2020 style) ---
    # The clustering above optimizes for cluster compactness, which biases the
    # representatives toward the "typical" centre of each cluster. When the
    # annual peak day sits at the tail of one cluster (the LOLE-2046 pattern),
    # vanilla kmedoids/kmeans picks a shoulder day and the operational LP
    # never sees the actual system peak — yielding artificial LOLE.
    # Fix: identify the peak-demand period across the year, find which
    # cluster owns it, and substitute that cluster's medoid with the
    # peak-period index. Weights remain unchanged (labels untouched).
    if ensure_peak_period:
        # Per-period peak demand (max over all hours × nodes within the period).
        period_peaks = demand_blocks.reshape(
            num_possible_periods, period_length_hours, n_nodes
        ).max(axis=(1, 2))
        peak_period_idx = int(np.argmax(period_peaks))
        if peak_period_idx not in medoid_indices:
            peak_label = int(labels[peak_period_idx])
            medoid_indices = list(medoid_indices)
            medoid_indices[peak_label] = peak_period_idx

    # --- Weights: cluster sizes, each day in exactly one cluster ---
    labels, medoid_indices = _own_medoids(labels, medoid_indices, features_normalized)
    weights = [float(np.sum(labels == k)) for k in range(num_periods)]

    # --- Map medoid indices to start hours ---
    period_start_hours = [int(idx * period_length_hours) for idx in medoid_indices]

    logger.info(
        f"TSAM: {num_periods} representative periods selected via {method}. "
        f"Weights: {weights} (sum={sum(weights):.0f})"
    )

    return TSAMResult(
        period_start_hours=period_start_hours,
        period_weights=weights,
        day_period=[int(k) for k in labels],
        num_periods=num_periods,
    )


def with_critical_days(result: TSAMResult, critical_starts: Sequence[int],
                       period_length: int,
                       nearest: Sequence[int] | None = None) -> TSAMResult:
    """*result* with the critical days (first steps, 0-based within the
    year, ``period_length`` steps each) appended as periods of their own.
    Each critical day leaves its cluster and maps to its own period in
    ``day_period``, and so does every day of the year that is more like a
    critical day than like any other modelled day: *nearest*, per day of
    the year, the position of its nearest modelled day among the periods of
    *result* followed by the critical days
    (``esfex.bridge.adapters.master_nearest_days``). Every weight is the
    period's count of days, so the weights that scale the periods' costs and
    energy are the days the seasonal storage runs through. Without *nearest*
    a critical day stands for itself alone, its cluster for one day less."""
    day_period = list(result.day_period)
    k0 = len(result.period_start_hours)
    if nearest is not None:
        if len(nearest) != len(day_period):
            raise ValueError(f"nearest has {len(nearest)} days, the year has {len(day_period)}")
        for day, k in enumerate(nearest):
            if k0 <= int(k) < k0 + len(critical_starts):
                day_period[day] = int(k)
    for j, start in enumerate(critical_starts):
        day = int(start) // max(1, int(period_length))
        if not 0 <= day < len(day_period):
            raise ValueError(f"critical day starting at step {start} is outside the year")
        day_period[day] = k0 + j
    starts = list(result.period_start_hours) + [int(s) for s in critical_starts]
    counts = np.bincount(np.asarray(day_period, dtype=int), minlength=len(starts))
    return TSAMResult(
        period_start_hours=starts,
        period_weights=[float(c) for c in counts],
        day_period=day_period,
        num_periods=len(starts),
        critical_periods=list(range(k0, len(starts))))


def _own_medoids(labels: np.ndarray, medoids: Sequence[int],
                 features: np.ndarray) -> tuple[np.ndarray, list[int]]:
    """*labels* with every representative day in its own cluster, so each
    cluster has at least one day and its size (the period's weight) is the
    number of days the year maps to it. A k-means cluster can come out empty
    (its representative is the day nearest its centroid, labelled to another
    cluster), and two clusters can share a representative: the later one
    takes the nearest day no other cluster represents."""
    labels = np.asarray(labels, dtype=int).copy()
    medoids = [int(m) for m in medoids]
    taken: set[int] = set()
    for k, m in enumerate(medoids):
        if m in taken:
            order = np.argsort(np.linalg.norm(features - features[m], axis=1), kind="stable")
            m = next(int(d) for d in order if int(d) not in taken)
            medoids[k] = m
        taken.add(m)
        labels[m] = k
    return labels, medoids


def _scale_capped(values: np.ndarray, weights: np.ndarray, energy: float,
                  cap: float) -> np.ndarray:
    """*values* scaled by one factor so their *weights*-weighted sum is
    *energy*, each capped at *cap*: the energy a capped value cannot take is
    spread over the uncapped ones, repeated until no further value reaches
    the cap. Every value at the cap and still short: all at the cap."""
    out = values.copy()
    capped = np.zeros(len(values), dtype=bool)
    for _ in range(len(values) + 1):
        free = ~capped
        current = float(weights[free] @ values[free])
        rest = energy - cap * float(weights[capped].sum())
        if current <= 1e-15:
            break
        trial = values[free] * (max(rest, 0.0) / current)
        over = trial > cap
        if not over.any():
            out[free] = trial
            break
        capped[np.flatnonzero(free)[over]] = True
    out[capped] = cap
    return out


def rescale_periods_to_year(
    block: np.ndarray,
    period_starts: Sequence[int],
    weights: Sequence[float],
    period_length: int,
    critical: Iterable[int] = (),
) -> tuple[np.ndarray, np.ndarray]:
    """One year of an availability profile (*block*, steps × columns, or
    1-D) with its representative periods rescaled to the year's energy.

    The periods starting at *period_starts* (``period_length`` steps each)
    stand for the year with *weights* (days of the year each): their
    weighted energy should be the year's. The clustering does not ensure it
    (in one case, 12 TSAM periods: PV +8 %, wind −13 %). Each column is scaled on
    the periods not in *critical* (indices into *period_starts*) by one
    factor so the weighted energy of all periods equals the year's, values
    capped at full availability (1, or the column's own maximum above 1);
    the energy a capped step cannot take is spread over the uncapped ones,
    repeated until no further step reaches the cap (the ``tsam`` library's
    rescaling). The shape of each period is kept (a step at 0 stays 0). The
    critical periods, extreme on purpose, are kept as they are and count
    in the periods' energy. A column with no energy in the year, or none on
    the periods it may scale, is left as it is.

    Returns the rescaled block (a copy) and, per column, the periods'
    weighted mean over the year's mean after rescaling: 1.0 when matched,
    below 1 where the cap kept the periods short, NaN for a column with no
    energy in the year.
    """
    out = np.array(block, dtype=float)
    flat = out.ndim == 1
    if flat:
        out = out[:, None]
    steps, n_cols = out.shape
    crit = {int(k) for k in critical}
    rows = [np.arange(int(s), min(int(s) + int(period_length), steps)) for s in period_starts]
    w = np.asarray(weights, dtype=float)

    def stacked(keys: list[int]) -> tuple[np.ndarray, np.ndarray]:
        idx = [rows[k] for k in keys]
        if not idx:
            return np.zeros(0, dtype=int), np.zeros(0)
        return (np.concatenate(idx),
                np.concatenate([np.full(len(rows[k]), w[k]) for k in keys]))

    free_idx, free_w = stacked([k for k in range(len(rows)) if k not in crit])
    fixed_idx, fixed_w = stacked([k for k in range(len(rows)) if k in crit])
    weighted_steps = float(free_w.sum() + fixed_w.sum())
    annual = out.mean(axis=0)
    ratios = np.full(n_cols, np.nan)
    for c in range(n_cols):
        if annual[c] <= 1e-12 or weighted_steps <= 0:
            continue
        target = annual[c] * weighted_steps
        cap = max(1.0, float(out[:, c].max()))
        out[free_idx, c] = _scale_capped(out[free_idx, c], free_w,
                                         target - float(fixed_w @ out[fixed_idx, c]), cap)
        achieved = float(free_w @ out[free_idx, c] + fixed_w @ out[fixed_idx, c])
        ratios[c] = achieved / target
    return (out[:, 0] if flat else out), ratios


def rescale_profile_periods(
    profile: np.ndarray,
    years: Sequence[tuple[int, Sequence[int], Sequence[float]]],
    period_length: int,
    steps_per_year: int,
    critical: Iterable[int] = (),
) -> tuple[np.ndarray, np.ndarray]:
    """``rescale_periods_to_year`` on each modelled year of a profile (steps
    × columns, or 1-D).

    *years* gives, per modelled year, the first row of its block (rows
    ``first … first + steps_per_year − 1``, wrapping around a shorter
    profile, as the master reads a one-year profile every year), its period
    starts within the year and their weights. Each block is rescaled from
    the original profile, once (a one-year profile serves every year). A
    profile that is not a whole number of years is returned unchanged.

    Returns the rescaled profile (a copy) and the ratios of
    ``rescale_periods_to_year``, one row per entry of *years* (NaN where
    the profile was left unchanged).
    """
    source = np.asarray(profile, dtype=float)
    flat = source.ndim == 1
    src = source[:, None] if flat else source
    n, steps = len(src), int(steps_per_year)
    out = src.copy()
    ratios = np.full((len(years), src.shape[1]), np.nan)
    if n == 0 or steps <= 0 or n % steps:
        return (out[:, 0] if flat else out), ratios
    critical = list(critical)
    done: dict[int, np.ndarray] = {}
    for i, (first, starts, weights) in enumerate(years):
        if not len(starts):
            continue
        b0 = int(first) % n
        if b0 not in done:
            rows = (b0 + np.arange(steps)) % n
            out[rows], done[b0] = rescale_periods_to_year(
                src[rows], starts, weights, period_length, critical)
        ratios[i] = done[b0]
    return (out[:, 0] if flat else out), ratios


def _cluster_kmedoids(
    features: np.ndarray, n_clusters: int
) -> tuple[np.ndarray, list[int]]:
    """K-medoids clustering with sklearn_extra, falling back to manual implementation."""
    try:
        from sklearn_extra.cluster import KMedoids

        kmed = KMedoids(n_clusters=n_clusters, metric="euclidean", random_state=42)
        labels = kmed.fit_predict(features)
        medoid_indices = list(kmed.medoid_indices_)
        return labels, medoid_indices
    except ImportError:
        logger.info("sklearn_extra not available, using manual k-medoids (PAM).")
        return _kmedoids_pam(features, n_clusters)


def _kmedoids_pam(
    features: np.ndarray, n_clusters: int, max_iter: int = 100
) -> tuple[np.ndarray, list[int]]:
    """Simple PAM (Partitioning Around Medoids) implementation.

    Used as fallback when sklearn_extra is not installed.
    """
    n_samples = features.shape[0]

    # Compute pairwise distance matrix
    from scipy.spatial.distance import cdist

    dist_matrix = cdist(features, features, metric="euclidean")

    # Initialize: select medoids greedily (first = point with min total distance)
    total_dists = dist_matrix.sum(axis=1)
    medoids = [int(np.argmin(total_dists))]

    for _ in range(1, n_clusters):
        # Select point that maximally reduces cost
        best_reduction = -np.inf
        best_candidate = -1
        current_dists = np.min(dist_matrix[:, medoids], axis=1)
        for candidate in range(n_samples):
            if candidate in medoids:
                continue
            new_dists = np.minimum(current_dists, dist_matrix[:, candidate])
            reduction = current_dists.sum() - new_dists.sum()
            if reduction > best_reduction:
                best_reduction = reduction
                best_candidate = candidate
        medoids.append(best_candidate)

    # Assign labels and refine (swap step)
    for _ in range(max_iter):
        # Assign each point to nearest medoid
        dists_to_medoids = dist_matrix[:, medoids]
        labels = np.argmin(dists_to_medoids, axis=1)

        # Try to swap each medoid with each non-medoid
        improved = False
        for k in range(n_clusters):
            cluster_mask = labels == k
            cluster_indices = np.where(cluster_mask)[0]
            if len(cluster_indices) == 0:
                continue
            # Find best medoid within cluster
            cluster_dists = dist_matrix[np.ix_(cluster_indices, cluster_indices)]
            intra_sums = cluster_dists.sum(axis=1)
            best_in_cluster = cluster_indices[np.argmin(intra_sums)]
            if best_in_cluster != medoids[k]:
                medoids[k] = int(best_in_cluster)
                improved = True

        if not improved:
            break

    # Final assignment
    dists_to_medoids = dist_matrix[:, medoids]
    labels = np.argmin(dists_to_medoids, axis=1)

    return labels, medoids


def _cluster_kmeans(
    features: np.ndarray, n_clusters: int
) -> tuple[np.ndarray, list[int]]:
    """K-means clustering, selecting closest-to-centroid as representative."""
    from scipy.cluster.vq import kmeans2

    centroids, labels = kmeans2(features, n_clusters, minit="++", seed=42)

    # For each cluster, find the sample closest to the centroid
    from scipy.spatial.distance import cdist

    medoid_indices = []
    for k in range(n_clusters):
        cluster_mask = labels == k
        cluster_indices = np.where(cluster_mask)[0]
        if len(cluster_indices) == 0:
            # Empty cluster: use nearest point to centroid overall
            dists = cdist(features, centroids[k : k + 1]).ravel()
            medoid_indices.append(int(np.argmin(dists)))
        else:
            cluster_features = features[cluster_indices]
            dists = cdist(cluster_features, centroids[k : k + 1]).ravel()
            medoid_indices.append(int(cluster_indices[np.argmin(dists)]))

    return labels, medoid_indices
