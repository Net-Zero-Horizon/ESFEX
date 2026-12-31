"""
master_problem.jl - Capacity Expansion Master Problem

Handles long-term investment decisions for:
- Generator capacity additions and retirements
- Battery storage investments
- Transmission expansion
- Representative day selection and operational validation

The Master Problem uses a two-stage structure:
1. First stage: Investment decisions (common across scenarios)
2. Second stage: Operational costs validated through representative days
"""

using JuMP: @variable, @constraint, @objective, @expression, Model, AffExpr
using JuMP: value, VariableRef, add_to_expression!, objective_value
using JuMP: termination_status, solve_time, optimize!
using JuMP: lower_bound, upper_bound, set_lower_bound, set_upper_bound
using JuMP: set_objective_function, set_objective_sense, MAX_SENSE, MIN_SENSE
using JuMP: objective_function

"""
Capacities (MW, MWh) a solved master reports at or below this are solver
noise and read as 0 (`capacity_value`). An interior-point solve without
crossover leaves such values on capacity it did not mean to build (1e-6 MW at
a bus, a limit left at 3e-7 MW); carried into the next myopic year or the
dispatch as existing units, they gave rows like `gen ≤ 2e-9` that made the
next master numerically fragile (round 36).
"""
const CAPACITY_TOL = 1e-3

"""
    capacity_value(x) -> Float64

`value(x)` of a solved capacity variable or expression, 0 when its magnitude
is at most `CAPACITY_TOL`.
"""
capacity_value(x) = (v = value(x); abs(v) <= CAPACITY_TOL ? 0.0 : v)

"""
    optimize_master!(model; retry = NUMERICAL_RETRY_PARAMS[solver])

Solve a master problem. When a solve ends `NUMERICAL_ERROR`,
`LOCALLY_SOLVED` (Gurobi's `SUBOPTIMAL`: the barrier stalled and returned an
iterate short of its tolerances) or `OTHER_ERROR` (HiGHS's barrier stopped
with "no progress" and returned its last iterate, feasible or not),
and the solver has `retry` parameters (`NUMERICAL_RETRY_PARAMS`: Gurobi's
homogeneous barrier, HiGHS's IPX without crossover), it is solved once
more with them, with a warning, and they are set back afterwards
(`solve_retrying!`). With quadratic line losses, that holds for each of their
solves (`optimize_line_losses!`), which keep the last optimal one when a
later one still ends short of optimal. A barrier run can lose its way
on a large master (a myopic TSAM year: `NUMERICAL_ERROR` after 228
iterations, solved by the homogeneous barrier in 112), and a myopic run stops at the first
year without an optimal plan. Solvers without retry parameters keep the
status of the solve. The dispatch solves the same way, with its own retry
parameters (`optimize_dispatch!`).
A master whose LP method is ESFEX's own (`MasterProblemInput.method_fallback`)
and whose solve still ends `undecided` is then solved with the fallback
method (`optimize_falling_back!`: HiGHS's simplex after its interior points,
HiPO and then IPX; Gurobi's own choice after its barriers).
A solved master that curtails above its annual curtailment limit gets a
warning per system and year (`warn_curtailment_excess`).
"""
function optimize_master!(model::Model; retry = numerical_retry_params(model))
    optimize_retrying!(model, retry, "Master problem")
    # A method the configuration did not ask for must not end the solve
    optimize_falling_back!(model, "Master problem")
    # The annual curtailment limit is soft: report what passes it
    warn_curtailment_excess(model)
    return
end

# =============================================================================
# Target RE Calculation
# =============================================================================

"""
    calculate_target_ratios(input::MasterProblemInput)

RE target (RE-1) of each system and year, `(system, year) => share`: the
system's own target (`master_systems`) in the last year, never above what its
maximum increment reaches from its initial share, and in every year at least
the floor of its minimum increment, up to that target (`declared_re_target`).
A year that asks nothing is 0, and has no `re_target` row. Entries of
`input.re_target_override` replace the computed shares, floor included: the
targets declared for other years, or a myopic year's place on the path
between them.
"""
function calculate_target_ratios(input::MasterProblemInput)::Dict{Tuple{Int,Int}, Float64}
    num_years = length(input.years)
    targets = Dict{Tuple{Int,Int}, Float64}()
    for (s_idx, sys) in enumerate(master_systems(input)), y_idx in 1:num_years
        targets[(s_idx, y_idx)] = declared_re_target(y_idx, num_years, sys)
    end

    merge!(targets, input.re_target_override)
    return targets
end

"""
    declared_re_target(y_idx, num_years, sys) -> Float64

RE share asked of system `sys` in year `y_idx` of `num_years`: in the last
year its target, at most what its maximum increment reaches from its initial
share (year 0, the share before the first year's builds) and 100 %; in every
year at least the floor of its minimum increment, which stops at that target
(`re_increment_floor`).
"""
function declared_re_target(y_idx::Int, num_years::Int, sys::SystemNodeRange)::Float64
    floor = re_increment_floor(sys.initial_re, sys.min_re_increment, y_idx, sys.target_re)
    y_idx == num_years || return floor
    return max(floor, min(sys.target_re, sys.initial_re + y_idx * sys.max_re_increment, 1.0))
end

# =============================================================================
# Representative Day Selection
# =============================================================================

"""
    select_representative_days(demand, year_idx, num_days, min_separation, timesteps_per_day, timesteps_per_year)

Select representative days based on peak gross demand.

Returns vector of starting timestep indices for each representative day.
"""
function select_representative_days(
    demand::Matrix{Float64},
    year_idx::Int,
    num_days::Int,
    min_separation::Int,
    timesteps_per_day::Int,
    timesteps_per_year::Int,
)::Vector{Int}
    year_start = (year_idx - 1) * timesteps_per_year + 1
    year_end = min(year_idx * timesteps_per_year, size(demand, 1))

    if year_end < year_start
        return Int[]
    end

    year_demand = demand[year_start:year_end, :]
    num_timesteps = size(year_demand, 1)
    num_possible_days = num_timesteps ÷ timesteps_per_day

    if num_possible_days < 1
        return Int[]
    end

    daily_peaks = Float64[]
    for d in 1:num_possible_days
        start_t = (d - 1) * timesteps_per_day + 1
        end_t = d * timesteps_per_day
        day_signal = year_demand[start_t:end_t, :]
        push!(daily_peaks, maximum(sum(day_signal, dims=2)))
    end

    # Helper: check if day satisfies minimum separation from all selected
    function is_valid_day(day_idx::Int, selected::Set{Int}, min_sep::Int)::Bool
        for sel_d in selected
            if abs(day_idx - sel_d) < min_sep
                return false
            end
        end
        return true
    end

    # Helper: find day with highest peak in range satisfying constraints
    function find_best_in_range(start_d::Int, end_d::Int, excluded::Set{Int}, min_sep::Int)::Int
        best = -1
        best_peak = -Inf
        for d in start_d:end_d
            if d in excluded
                continue
            end
            if !is_valid_day(d, excluded, min_sep)
                continue
            end
            if daily_peaks[d] > best_peak
                best_peak = daily_peaks[d]
                best = d
            end
        end
        return best
    end

    # Start with global peak day
    selected_days = Int[]
    selected_indices = Set{Int}()

    peak_day = argmax(daily_peaks)
    push!(selected_days, year_start + (peak_day - 1) * timesteps_per_day)
    push!(selected_indices, peak_day)

    # Select remaining days using segment-based approach for temporal diversity
    # (matches Python legacy: divide year into segments, pick best per segment)
    remaining_needed = min(num_days, num_possible_days) - 1

    if remaining_needed > 0
        # Divide year into segments to ensure diversity across seasons
        num_segments = remaining_needed + 1  # +1 because peak day occupies one segment
        segment_size = num_possible_days ÷ num_segments

        for seg in 0:(num_segments - 1)
            if length(selected_days) >= min(num_days, num_possible_days)
                break
            end

            seg_start = seg * segment_size + 1
            seg_end = min((seg + 1) * segment_size, num_possible_days)

            best = find_best_in_range(seg_start, seg_end, selected_indices, min_separation)
            if best > 0
                push!(selected_days, year_start + (best - 1) * timesteps_per_day)
                push!(selected_indices, best)
            end
        end
    end

    return selected_days
end

"""
    select_matching_days(day_means, daily_peaks, num_days, min_separation) -> Vector{Int}

Representative days (1-based day indices, the peak day first) whose mean of
every feature matches its annual mean, so that the year the days stand for
(each `365 / num_days` days, uniform weights) has the year's demand energy
and renewable energy. `day_means[d, f]` is feature `f`'s mean on day `d`
(the system demand, then each renewable availability profile).

The day with the highest `daily_peaks` is always kept (adequacy). The year
is split into `num_days` segments; every segment other than the peak day's
gets one day (temporal diversity), at least `min_separation` days from the
others (a segment with no valid day takes one from anywhere in the year).
The days are chosen to minimise Σ_f (mean on the days / annual mean − 1)²:
greedily segment by segment, then by moving one day, or two days together,
within their segments while that lowers the error. Ties go to the day with the higher peak, so features that
are equal on every day give the peak-based choice.
"""
function select_matching_days(day_means::AbstractMatrix{Float64},
                              daily_peaks::AbstractVector{Float64},
                              num_days::Int, min_separation::Int)::Vector{Int}
    D = size(day_means, 1)
    n = min(num_days, D)
    (D >= 1 && n >= 1) || return Int[]
    annual = vec(sum(day_means; dims = 1)) ./ D
    used = [f for f in axes(day_means, 2) if annual[f] > 1e-12]
    X = day_means[:, used] ./ annual[used]'   # relative daily means, year = 1
    F = length(used)
    sep = max(min_separation, 1)
    # `d` is `sep` days from every chosen day but those in slots i1, i2
    sep_ok(d, chosen, i1, i2) = all(i == i1 || i == i2 || abs(d - chosen[i]) >= sep
                                    for i in eachindex(chosen))
    # Σ_f (mean of the days − 1)² with feature sums S and the day count m
    err(S, m) = sum(abs2(S[f] / m - 1) for f in 1:F; init = 0.0)
    trial = zeros(F)

    peak = argmax(daily_peaks)
    chosen = [peak]
    S = X[peak, :]
    seg = D ÷ n
    segment(s) = ((s - 1) * seg + 1):(s == n ? D : s * seg)
    peak_seg = min((peak - 1) ÷ seg + 1, n)
    ranges = UnitRange{Int}[1:1]   # candidate days of each slot (peak: fixed)

    # Greedy start: segment by segment, the day that brings the running
    # mean closest to the year
    for s in 1:n
        s == peak_seg && continue
        r = segment(s)
        any(d -> sep_ok(d, chosen, 0, 0), r) || (r = 1:D)
        best, best_e = 0, Inf
        for d in r
            sep_ok(d, chosen, 0, 0) || continue
            trial .= S .+ @view X[d, :]
            e = err(trial, length(chosen) + 1)
            if e < best_e - 1e-12 ||
               (abs(e - best_e) <= 1e-12 && daily_peaks[d] > daily_peaks[best])
                best, best_e = d, e
            end
        end
        best == 0 && continue
        push!(chosen, best)
        push!(ranges, r)
        S .+= @view X[best, :]
    end

    # Improve while the error drops (the peak day stays): one day at a
    # time, then two at a time when no single change helps (a seasonal
    # profile can need two days moved together)
    m = length(chosen)
    cur = err(S, m)
    for _ in 1:100
        improved = false
        for i in 2:m
            base = S .- @view X[chosen[i], :]
            for d in ranges[i]
                (d == chosen[i] || !sep_ok(d, chosen, i, i)) && continue
                trial .= base .+ @view X[d, :]
                e = err(trial, m)
                if e < cur - 1e-12
                    chosen[i], cur = d, e
                    S .= trial
                    improved = true
                end
            end
        end
        improved && continue
        for i in 2:m, j in (i + 1):m
            base = S .- @view(X[chosen[i], :]) .- @view(X[chosen[j], :])
            for di in ranges[i]
                sep_ok(di, chosen, i, j) || continue
                for dj in ranges[j]
                    (abs(dj - di) >= sep && sep_ok(dj, chosen, i, j)) || continue
                    trial .= base .+ @view(X[di, :]) .+ @view(X[dj, :])
                    e = err(trial, m)
                    if e < cur - 1e-12
                        chosen[i], chosen[j], cur = di, dj, e
                        S .= trial
                        improved = true
                    end
                end
            end
            improved && break   # back to single moves
        end
        improved || break
    end
    return chosen
end

"""
    horizon_mean_year(demand, num_years, timesteps_per_year) -> Matrix{Float64}

The mean over the years of each step of the year: the full years `demand`
holds, at most `num_years` (less than a year of data is returned as it is).
"""
function horizon_mean_year(demand::AbstractMatrix{Float64}, num_years::Int,
                           timesteps_per_year::Int)::Matrix{Float64}
    n_full = min(size(demand, 1) ÷ timesteps_per_year, max(num_years, 1))
    n_full < 1 && return Matrix{Float64}(demand)
    return sum(demand[(y - 1) * timesteps_per_year .+ (1:timesteps_per_year), :]
               for y in 1:n_full) ./ n_full
end

"""
    horizon_mean_profile(profile, num_years, timesteps_per_year) -> Vector{Float64}

A profile's mean over the `num_years` years of each step of the year, as the
master reads it (step `t` of year `y` is row `(y − 1) × timesteps_per_year
+ t`, wrapping around a shorter profile): a one-year profile is itself, a
multi-year profile is averaged over its yearly blocks.
"""
function horizon_mean_profile(profile::AbstractVector{Float64}, num_years::Int,
                              timesteps_per_year::Int)::Vector{Float64}
    L = length(profile)
    ny = L <= timesteps_per_year ? 1 : max(num_years, 1)
    return [sum(profile[mod1((y - 1) * timesteps_per_year + t, L)] for y in 1:ny) / ny
            for t in 1:timesteps_per_year]
end

# Day-by-day mean of `series` over its first `num_days` days
day_means_of(series::AbstractVector{Float64}, num_days::Int, timesteps_per_day::Int) =
    [sum(@view series[(d - 1) * timesteps_per_day .+ (1:timesteps_per_day)]) /
     timesteps_per_day for d in 1:num_days]

"""
    representative_day_offsets(demand, num_years, num_days, min_separation,
                               timesteps_per_day, timesteps_per_year;
                               profiles=Vector{Float64}[]) -> Vector{Int}

First step (0-based, within a year) of each representative day, chosen ONCE
for the whole horizon by `select_matching_days`: the peak day of the
horizon-mean demand (`horizon_mean_year`), then one day per segment of the
year such that the days' mean system demand and the days' mean of every
renewable availability profile in `profiles` (each averaged over the years,
`horizon_mean_profile`) match their annual means. The master weighs every
day equally, so this keeps the demand energy and the renewable energy of the
modelled year equal to the real year's (peak days alone overrate demand,
and sunny/windy days overrate renewables). Every year then models the same
calendar days with its own demand and profiles (`master_rep_days`), so the
weather sample does not change from one year to the next.
"""
function representative_day_offsets(demand::Matrix{Float64}, num_years::Int, num_days::Int,
                                    min_separation::Int, timesteps_per_day::Int,
                                    timesteps_per_year::Int;
                                    profiles::AbstractVector = Vector{Float64}[])::Vector{Int}
    (size(demand, 1) > 0 && timesteps_per_year > 0) || return Int[]
    mean_year = horizon_mean_year(demand, num_years, timesteps_per_year)
    D = size(mean_year, 1) ÷ timesteps_per_day
    D >= 1 || return Int[]
    total = vec(sum(mean_year; dims = 2))
    feats = [day_means_of(total, D, timesteps_per_day)]
    for p in profiles
        isempty(p) && continue
        push!(feats, day_means_of(horizon_mean_profile(Vector{Float64}(p), num_years,
                                                       timesteps_per_year),
                                  D, timesteps_per_day))
    end
    peaks = [maximum(@view total[(d - 1) * timesteps_per_day .+ (1:timesteps_per_day)])
             for d in 1:D]
    days = select_matching_days(reduce(hcat, feats), peaks, num_days, min_separation)
    return (days .- 1) .* timesteps_per_day
end

"""
    representative_day_ratios(demand, num_years, offsets, timesteps_per_day,
                              timesteps_per_year; profiles=Vector{Float64}[],
                              weights=Float64[]) -> Vector{Float64}

Mean on the representative periods starting at `offsets` (0-based steps
within a year, `timesteps_per_day` steps each, weighted by `weights`, equal
when empty) over the annual mean: the horizon-mean system demand first, then
each of `profiles` (as in `representative_day_offsets`). 1.0 = the modelled
year has the real year's energy; NaN for a series that is zero all year.
"""
function representative_day_ratios(demand::Matrix{Float64}, num_years::Int,
                                   offsets::AbstractVector{<:Integer}, timesteps_per_day::Int,
                                   timesteps_per_year::Int;
                                   profiles::AbstractVector = Vector{Float64}[],
                                   weights::AbstractVector = Float64[])::Vector{Float64}
    series = Vector{Float64}[vec(sum(horizon_mean_year(demand, num_years,
                                                       timesteps_per_year); dims = 2))]
    for p in profiles
        isempty(p) || push!(series, horizon_mean_profile(Vector{Float64}(p), num_years,
                                                         timesteps_per_year))
    end
    w = isempty(weights) ? ones(length(offsets)) : Float64.(weights)
    return map(series) do s
        L = length(s)
        annual = sum(s) / L
        rep = sum(w[k] * sum(s[mod1(o + t, L)] for t in 1:timesteps_per_day)
                  for (k, o) in enumerate(offsets); init = 0.0) /
              (timesteps_per_day * sum(w; init = 0.0))
        annual > 1e-12 ? rep / annual : NaN
    end
end

"""
    master_re_profiles(input) -> Vector{Vector{Float64}}

The distinct availability profiles of `input`'s renewable generators and
candidate technologies, each the mean over the buses where the unit has
capacity (rated power, investment limit), or over all its columns when it
has none there.
"""
master_re_profiles(input::MasterProblemInput)::Vector{Vector{Float64}} =
    first(master_re_profiles_with_capacity(input))

"""
    master_re_profiles_with_capacity(input) -> (profiles, capacities)

`master_re_profiles` and, for each profile, the renewable capacity behind
it (MW): the rated power of the existing units plus the investment limit of
the candidate technologies that share it, over all buses.
"""
function master_re_profiles_with_capacity(input::MasterProblemInput)
    out = Vector{Float64}[]
    caps = Float64[]
    function add!(avail::AbstractMatrix, cap::AbstractVector)
        size(avail, 1) == 0 && return
        cols = [b for b in axes(avail, 2) if b <= length(cap) && cap[b] > 0]
        isempty(cols) && (cols = collect(axes(avail, 2)))
        p = vec(sum(avail[:, cols]; dims = 2)) ./ length(cols)
        k = findfirst(==(p), out)
        if k === nothing
            push!(out, p)
            push!(caps, 0.0)
            k = length(out)
        end
        caps[k] += sum(max.(cap, 0.0); init = 0.0)
    end
    for g in input.generators
        g.type == "Renewable" && add!(g.availability, g.rated_power)
    end
    for t in input.technologies
        t.type == "Renewable" && add!(t.availability, t.invest_max)
    end
    return out, caps
end

"""
    master_rep_day_offsets(input) -> Vector{Int}

The representative days of `input` as steps within a year (0-based):
`input.rep_day_offsets` when given (the runner chooses them once, for every
master of a run), otherwise `representative_day_offsets` of
`input.base_demand` over `input.years` and the renewable profiles of its
generators and candidate technologies (`master_re_profiles`).
"""
function master_rep_day_offsets(input::MasterProblemInput)::Vector{Int}
    isempty(input.rep_day_offsets) || return input.rep_day_offsets
    tres = input.temporal_resolution_hours
    tpy = (isempty(input.hours_per_year) ? 8760 : input.hours_per_year[1]) ÷ tres
    return representative_day_offsets(input.base_demand, length(input.years),
        input.representative_days_per_year, input.min_day_separation, 24 ÷ tres, tpy;
        profiles = master_re_profiles(input))
end

"""
    master_rep_days(input, y_idx; offsets=master_rep_day_offsets(input)) -> Vector{Int}

First master step of each representative day of year `y_idx`: the same
days of the year (`offsets`) in the year's block of `base_demand` (and of
multi-year profiles). Empty when `base_demand` does not reach the year.
"""
function master_rep_days(input::MasterProblemInput, y_idx::Int;
                         offsets::Vector{Int} = master_rep_day_offsets(input))::Vector{Int}
    tpy = input.hours_per_year[y_idx] ÷ input.temporal_resolution_hours
    year_start = (y_idx - 1) * tpy
    year_start < size(input.base_demand, 1) || return Int[]
    return [year_start + o + 1 for o in offsets]
end

# =============================================================================
# Critical days and storage firm hours (round 33)
# =============================================================================

# Storage firm hours when there is no renewable profile to derive them from
const DEFAULT_STORAGE_FIRM_HOURS = 4.0

"""
    re_supply_index(profiles, capacities, num_years, timesteps_per_year)
        -> (index, weights, means)

The renewable supply a system can expect at each step of the year, relative
to its annual mean (the index has mean 1): the horizon mean of each profile
(`horizon_mean_profile`) × its capacity (MW, existing plus candidate
potential, `master_re_profiles_with_capacity`), summed, so each profile
weighs by the renewable energy it can give. Profiles without capacity (or
no capacities at all) weigh by their relative availability, equally.
`weights[p]` is the MW behind profile `p` in the index (0 for a profile
with no energy), `means[p]` its horizon-mean profile. The index is empty
when no profile has energy.
"""
function re_supply_index(profiles::AbstractVector, capacities::AbstractVector,
                         num_years::Int, timesteps_per_year::Int)
    means = Vector{Float64}[]
    weights = Float64[]
    for (k, p) in enumerate(profiles)
        isempty(p) && continue
        m = horizon_mean_profile(Vector{Float64}(p), num_years, timesteps_per_year)
        push!(means, m)
        push!(weights, k <= length(capacities) ? max(Float64(capacities[k]), 0.0) : 0.0)
    end
    avg = [sum(m) / length(m) for m in means]
    if !any(w * a > 1e-12 for (w, a) in zip(weights, avg))
        weights = [a > 1e-12 ? 1.0 / a : 0.0 for a in avg]   # equal relative weights
    end
    energy = sum(w * a for (w, a) in zip(weights, avg); init = 0.0)
    energy > 1e-12 || return Float64[], zeros(length(means)), means
    index = sum(w .* m for (w, m) in zip(weights, means)) ./ energy
    return index, weights, means
end

# Longest run of `true` in `flags` read cyclically (a day's last step is
# followed by its first: the master's days are cyclic), at most its length
function longest_cyclic_run(flags::AbstractVector{Bool})::Int
    n = length(flags)
    all(flags) && return n
    best = run = 0
    for t in 1:(2 * n)
        run = flags[mod1(t, n)] ? run + 1 : 0
        best = max(best, run)
    end
    return min(best, n)
end

# Largest share of the `num_days` days on which `profile` gives at most 1 %
# of its peak at the same step of the day: about 1 for solar (night), low
# for wind
function dark_hour_share(profile::AbstractVector{Float64}, num_days::Int,
                         timesteps_per_day::Int)::Float64
    thr = 0.01 * maximum(profile)
    L = length(profile)
    return maximum(count(profile[mod1((d - 1) * timesteps_per_day + k, L)] <= thr
                         for d in 1:num_days) / num_days for k in 1:timesteps_per_day)
end

"""
    critical_day_plan(demand, num_years, num_critical, min_separation,
                      timesteps_per_day, timesteps_per_year;
                      profiles=Vector{Float64}[], capacities=Float64[],
                      exclude=Int[]) -> (offsets, firm_hours)

The critical days of a development run, chosen ONCE for the horizon like the
representative days: the `num_critical` days with the largest net load,
the day mean of

    demand / annual mean demand − renewable supply index

on the horizon-mean system demand (`horizon_mean_year`) and the horizon-mean
renewable profiles weighted by the capacity behind them (`re_supply_index`,
renewable supply scaled to the annual demand): the days on which renewables
cover the least of the demand. Days already modelled (`exclude`, first steps
0-based) are skipped, and the critical days are `min_separation` days apart
when the year allows it (one dark spell gives one day). `offsets` are the
first steps (0-based, within a year), the most critical first.

`firm_hours` is the length of the critical period storage must cover on
those days (the worst day when `num_critical` is 0), in hours: the longest
stretch of a critical day without solar (the steps where the profiles that
are dark at the same hour on at least 90 % of days, the solar ones, give at
most 1 % of their peak), read cyclically within the day; with no solar
profile, the longest stretch whose renewable supply stays below the demand;
$(DEFAULT_STORAGE_FIRM_HOURS) h without renewable profiles. At least one
step, at most 24 h.
"""
function critical_day_plan(demand::Matrix{Float64}, num_years::Int, num_critical::Int,
                           min_separation::Int, timesteps_per_day::Int,
                           timesteps_per_year::Int;
                           profiles::AbstractVector = Vector{Float64}[],
                           capacities::AbstractVector = Float64[],
                           exclude::AbstractVector = Int[])
    tpd = max(timesteps_per_day, 1)
    step_h = 24.0 / tpd
    (size(demand, 1) > 0 && timesteps_per_year > 0) ||
        return Int[], DEFAULT_STORAGE_FIRM_HOURS
    mean_year = horizon_mean_year(demand, num_years, timesteps_per_year)
    D = min(size(mean_year, 1), timesteps_per_year) ÷ tpd
    D >= 1 || return Int[], DEFAULT_STORAGE_FIRM_HOURS
    L = D * tpd
    total = vec(sum(mean_year; dims = 2))[1:L]
    dbar = sum(total) / L
    d_rel = dbar > 1e-12 ? total ./ dbar : zeros(L)
    s, w, means = re_supply_index(profiles, capacities, num_years, timesteps_per_year)
    s_rel = isempty(s) ? zeros(L) : [s[mod1(t, length(s))] for t in 1:L]
    net = day_means_of(d_rel .- s_rel, D, tpd)

    # The most critical days, apart from the modelled ones and each other
    taken = Set(o ÷ tpd + 1 for o in exclude)
    order = sortperm(net; rev = true)
    chosen = Int[]
    for sep in unique([max(min_separation, 1), 1])
        for d in order
            length(chosen) >= num_critical && break
            (d in taken || d in chosen) && continue
            all(abs(d - c) >= sep for c in chosen) || continue
            push!(chosen, d)
        end
    end

    # The critical period storage must cover on those days
    firm_days = isempty(chosen) ? [order[1]] : chosen
    dark = if isempty(s)
        nothing
    else
        solar = [k for (k, m) in enumerate(means)
                 if w[k] > 0 && maximum(m) > 1e-12 && dark_hour_share(m, D, tpd) >= 0.9]
        if isempty(solar)
            s_rel .< d_rel
        else
            sol = sum(w[k] .* means[k] for k in solar)
            sol_rel = [sol[mod1(t, length(sol))] for t in 1:L]
            sol_rel .<= 0.01 * maximum(sol_rel)
        end
    end
    firm_hours = if dark === nothing
        DEFAULT_STORAGE_FIRM_HOURS
    else
        steps = maximum(longest_cyclic_run(dark[(d - 1) * tpd .+ (1:tpd)]) for d in firm_days)
        clamp(steps * step_h, step_h, 24.0)
    end
    return (chosen .- 1) .* tpd, firm_hours
end

"""
    nearest_modelled_day(demand, num_years, offsets, timesteps_per_day,
                         timesteps_per_year; profiles=Vector{Float64}[],
                         capacities=Float64[]) -> Vector{Int}

For each day of the year, the position in `offsets` (first steps, 0-based
within a year) of the modelled day most like it. A day's shape is its steps
of the two series the critical days are chosen on (`critical_day_plan`): the
horizon-mean system demand over its annual mean and the renewable supply
index (`re_supply_index`, the profiles weighted by the capacity behind
them); the distance between two days is the Euclidean one between their
shapes. A modelled day is its own nearest; of two modelled days equally
near, the first in `offsets`. Empty without modelled days or without data.
"""
function nearest_modelled_day(demand::Matrix{Float64}, num_years::Int,
                              offsets::AbstractVector{<:Integer},
                              timesteps_per_day::Int, timesteps_per_year::Int;
                              profiles::AbstractVector = Vector{Float64}[],
                              capacities::AbstractVector = Float64[])::Vector{Int}
    tpd = max(timesteps_per_day, 1)
    (size(demand, 1) > 0 && timesteps_per_year > 0 && !isempty(offsets)) || return Int[]
    mean_year = horizon_mean_year(demand, num_years, timesteps_per_year)
    D = min(size(mean_year, 1), timesteps_per_year) ÷ tpd
    D >= 1 || return Int[]
    L = D * tpd
    total = vec(sum(mean_year; dims = 2))[1:L]
    dbar = sum(total) / L
    d_rel = dbar > 1e-12 ? total ./ dbar : zeros(L)
    s, _, _ = re_supply_index(profiles, capacities, num_years, timesteps_per_year)
    s_rel = isempty(s) ? zeros(L) : [s[mod1(t, length(s))] for t in 1:L]
    shape(d) = vcat(@view(d_rel[(d - 1) * tpd .+ (1:tpd)]), @view(s_rel[(d - 1) * tpd .+ (1:tpd)]))
    modelled = [clamp(Int(o) ÷ tpd + 1, 1, D) for o in offsets]
    centres = [shape(d) for d in modelled]
    nearest = Vector{Int}(undef, D)
    for d in 1:D
        x = shape(d)
        best, best_dist = 1, Inf
        for (k, c) in enumerate(centres)
            dist = sum(abs2, x .- c)
            if dist < best_dist
                best, best_dist = k, dist
            end
        end
        nearest[d] = best
    end
    for (k, d) in Iterators.reverse(collect(enumerate(modelled)))
        nearest[d] = k                 # a modelled day is its own nearest
    end
    return nearest
end

"""
    representative_day_weights(demand, num_years, offsets, critical_offsets,
                               timesteps_per_day, timesteps_per_year;
                               profiles=Vector{Float64}[], prior=Float64[],
                               capacities=Float64[]) -> Vector{Float64}

Days of the year each modelled day stands for: the representative days (or
TSAM periods) starting at `offsets`, then the critical days starting at
`critical_offsets` (0-based steps within a year). Each critical day stands
for the days of the year that are more like it than like any other modelled
day (`nearest_modelled_day`, the profiles weighted by `capacities`), itself
included: one day when no other day is nearest to it. The representative
days share the rest of the year:
their `prior` weights (cluster sizes; equal when empty), scaled to the days
left, then corrected (least change, a ridge least-squares step with the
weights' sum kept) so that the year the modelled days stand for has the
same mean system demand and mean of every renewable profile in `profiles` as
the representative days alone with their prior weights: adding the critical
days does not change the year's demand or renewable energy. A weight never
falls below a fifth of its prior; the correction is dropped if it does not
lower the mismatch. Without critical days, the prior (or equal) weights.
"""
function representative_day_weights(demand::Matrix{Float64}, num_years::Int,
                                    offsets::AbstractVector{<:Integer},
                                    critical_offsets::AbstractVector{<:Integer},
                                    timesteps_per_day::Int, timesteps_per_year::Int;
                                    profiles::AbstractVector = Vector{Float64}[],
                                    prior::AbstractVector = Float64[],
                                    capacities::AbstractVector = Float64[])::Vector{Float64}
    tpd = max(timesteps_per_day, 1)
    D = timesteps_per_year ÷ tpd
    nr, nc = length(offsets), length(critical_offsets)
    nr >= 1 || return ones(nc)
    p0 = length(prior) == nr ? Float64.(prior) : ones(nr)
    sum(p0) > 0 || (p0 = ones(nr))
    p0 .*= D / sum(p0)                 # the representative days alone: the year
    nc >= 1 || return p0
    # The days of the year nearest to each critical day, itself included
    nearest = nearest_modelled_day(demand, num_years, vcat(offsets, critical_offsets),
                                   tpd, timesteps_per_year; profiles, capacities)
    wc = [max(1.0, Float64(count(==(nr + j), nearest))) for j in 1:nc]
    taken = sum(wc)
    taken < D || return vcat(fill(1e-9, nr), wc)
    p = p0 .* ((D - taken) / D)        # the year's days the critical ones leave

    # Relative day means (annual mean = 1) of each series with energy
    series = Vector{Float64}[vec(sum(horizon_mean_year(demand, num_years,
                                                       timesteps_per_year); dims = 2))]
    for q in profiles
        isempty(q) || push!(series, horizon_mean_profile(Vector{Float64}(q), num_years,
                                                         timesteps_per_year))
    end
    day_rel(sv, o, annual) = sum(sv[mod1(o + t, length(sv))] for t in 1:tpd) / tpd / annual
    rows_r = Vector{Float64}[]
    rows_c = Vector{Float64}[]
    for sv in series
        annual = sum(sv) / length(sv)
        annual > 1e-12 || continue
        push!(rows_r, [day_rel(sv, o, annual) for o in offsets])
        push!(rows_c, [day_rel(sv, o, annual) for o in critical_offsets])
    end
    isempty(rows_r) && return vcat(p, wc)
    A = permutedims(reduce(hcat, rows_r))      # features × representative days
    C = permutedims(reduce(hcat, rows_c))      # features × critical days
    target = A * p0                            # the representative days' year
    resid(wr) = (A * wr .+ C * wc .- target) ./ D
    # δ = p .* z with Σ δ = 0: min ‖resid(p + δ)‖² + λ‖z‖²
    M = (A .* p') ./ D
    r = -resid(p)
    λ = 1e-4
    K = [M' * M + λ * I  p; p'  0.0]
    z = try
        (K \ vcat(M' * r, 0.0))[1:nr]
    catch
        zeros(nr)
    end
    wr = p .* (1 .+ max.(z, -0.8))
    wr .*= (D - taken) / sum(wr)
    if sum(abs2, resid(wr)) >= sum(abs2, resid(p))
        wr = p
    end
    return vcat(wr, wc)
end

"""
    master_day_plan(input) -> (offsets, weights, num_rep)

The days the master models in every year (first steps, 0-based, within a
year) and the days of the year each stands for: the representative days
(`master_rep_day_offsets`), then the critical days. The critical days are
`input.critical_day_offsets` when the representative days are given (the
runner chooses both once for a run), otherwise `input.critical_days` days
chosen by `critical_day_plan`. The weights are `input.rep_day_weights` when
they match, otherwise `representative_day_weights` (the year's days shared
equally by the representative days when there are no critical days).
`num_rep` is the number of representative days.
"""
function master_day_plan(input::MasterProblemInput)
    rep = master_rep_day_offsets(input)
    tres = input.temporal_resolution_hours
    tpd = 24 ÷ tres
    tpy = (isempty(input.hours_per_year) ? 8760 : input.hours_per_year[1]) ÷ tres
    ny = length(input.years)
    crit = if !isempty(input.rep_day_offsets)
        input.critical_day_offsets
    elseif input.critical_days > 0
        profiles, caps = master_re_profiles_with_capacity(input)
        first(critical_day_plan(input.base_demand, ny, input.critical_days,
            input.min_day_separation, tpd, tpy; profiles, capacities = caps, exclude = rep))
    else
        Int[]
    end
    offsets = vcat(rep, crit)
    weights = if length(input.rep_day_weights) == length(offsets)
        input.rep_day_weights
    elseif isempty(crit)
        fill(tpy / tpd / max(length(rep), 1), length(rep))
    else
        profiles, caps = master_re_profiles_with_capacity(input)
        representative_day_weights(input.base_demand, ny, rep, crit, tpd, tpy;
            profiles, capacities = caps)
    end
    return offsets, Float64.(weights), length(rep)
end

"""
    master_storage_firm_hours(input) -> Float64

Hours a battery must sustain its discharge to count as firm power in the
capacity adequacy constraint: `input.storage_firm_hours` when positive,
otherwise derived from the data (`critical_day_plan`: the longest stretch
without solar on the critical days).
"""
function master_storage_firm_hours(input::MasterProblemInput)::Float64
    input.storage_firm_hours > 0 && return input.storage_firm_hours
    tres = input.temporal_resolution_hours
    tpd = 24 ÷ tres
    tpy = (isempty(input.hours_per_year) ? 8760 : input.hours_per_year[1]) ÷ tres
    profiles, caps = master_re_profiles_with_capacity(input)
    return last(critical_day_plan(input.base_demand, length(input.years),
        max(input.critical_days, length(input.critical_day_offsets), 1),
        input.min_day_separation, tpd, tpy;
        profiles, capacities = caps, exclude = master_rep_day_offsets(input)))
end

# =============================================================================
# Investment Period Helpers
# =============================================================================

"""
    inv_period_year(y_idx, years_per_inv_period)

Return the investment period start year for a given year index.
Investment decisions are grouped into periods of `years_per_inv_period` years.
E.g., with years_per_inv_period=5: years 1-5 → period start 1, years 6-10 → 6.
"""
@inline function inv_period_year(y_idx::Int, years_per_inv_period::Int)::Int
    return ((y_idx - 1) ÷ years_per_inv_period) * years_per_inv_period + 1
end

"""
    is_inv_period_start(y_idx, years_per_inv_period)

Return true if y_idx is the first year of an investment period.
"""
@inline function is_inv_period_start(y_idx::Int, years_per_inv_period::Int)::Bool
    return (y_idx - 1) % years_per_inv_period == 0
end

"""
    build_starts(lead, years_per_inv_period, last) -> StepRange{Int, Int}

The years up to `last` in which a candidate that takes `lead` years to build
can enter service: the investment-period starts after year `lead`. No work
starts before the first year, so what it builds enters in year `lead + 1` at
the earliest (the first period start from there on); with `lead` 0, every
period start. Works already under way are existing units with an in-service
year (a negative `initial_age`).

    build_starts(input, lead, years_per_inv_period, last)

The same in the years of `input`, whose first may not be the run's: in a
myopic year the work may have started in the `years_before` it.
"""
build_starts(lead::Int, years_per_inv_period::Int, last::Int) =
    (cld(max(lead, 0), years_per_inv_period) * years_per_inv_period + 1):years_per_inv_period:last
build_starts(input::MasterProblemInput, lead::Int, years_per_inv_period::Int, last::Int) =
    build_starts(lead - input.years_before, years_per_inv_period, last)

"""
    outlay_years(entry, lead) -> UnitRange{Int}

The years in which a build that enters service in year `entry` is paid, in
equal parts: the `lead` years of its construction, `entry − lead` to
`entry − 1`; the year of entry itself with `lead` 0. In a myopic year they
are years before the first modelled one: 0 the last of `years_before`, -1 the
one before it.
"""
outlay_years(entry::Int, lead::Int) = lead > 0 ? (entry - lead:entry - 1) : (entry:entry)

"""
    construction_interest_factor(rate, lead) -> Float64

What a build has cost when it enters service per unit of overnight cost:
each year's equal part (`outlay_years`) with the interest at `rate` until
the year of entry, `(1/L) Σ_{j=1..L} (1 + rate)^j`; 1 with `lead` 0. The
annuities then start in the year of entry, so the discounted cost is that of
the parts paid in their own years (TIMES, a negative `NCAP_ILED`).
"""
construction_interest_factor(rate::Real, lead::Int) =
    lead > 0 ? sum((1.0 + rate)^j for j in 1:lead) / lead : 1.0

"""
    last_builds(by_year, years_per_inv_period) -> Dict

The build variables of the last investment-period start. Whatever the master
can build in some year has one there, also what its construction time keeps
out of the first years (`build_starts`).
"""
function last_builds(by_year::Dict{Int, D}, years_per_inv_period::Int) where {D <: AbstractDict}
    isempty(by_year) && return D()
    return get(by_year, inv_period_year(maximum(keys(by_year)), years_per_inv_period), D())
end

"""
    construction_times(input) -> Vector{Tuple{String, Int}}

What the master can build that takes years to build, with its `lead_time`:
technologies, battery technologies, corridors, converters, reservoirs and
the fuel infrastructure.
"""
function construction_times(input::MasterProblemInput)
    out = Tuple{String, Int}[]
    slow!(name, lead) = lead > 0 && push!(out, (name, lead))
    for t in input.technologies
        slow!(t.name, t.lead_time)
    end
    for t in input.battery_technologies
        slow!(t.name, t.lead_time)
    end
    for (i, j, _) in corridor_rooms(input)
        slow!("corridor $i-$j", corridor_lead_time(input.network, i, j))
    end
    for (_, conv) in master_converters(input.network)
        conv.invest_max_power > 0 && slow!(conv.name, conv.lead_time)
    end
    for gen in input.generators
        any(gen.reservoir_invest_max .> 0) && slow!("reservoir of $(gen.name)", gen.reservoir_lead_time)
    end
    for key in master_fuel_keys(input)
        slow!("$(key[1]) of $(key[2])", master_fuel_lead_time(input, key))
    end
    return unique!(out)
end

# =============================================================================
# Candidate sites
# =============================================================================

"""
    bus_load_fraction(network, b) -> Float64

Share of its node's demand that bus `b` carries in the power balance: its
`demand_fraction` when it is a load bus (role "load" or "mixed"), 0 for a
connection bus.
"""
function bus_load_fraction(network::NetworkConfig, b::Int)::Float64
    bus = network.buses[b]
    return bus.role in ("load", "mixed") ? max(bus.demand_fraction, 0.0) : 0.0
end

"""
    candidate_sites(network, limit; zones=[]) -> CandidateSites

The sites of a candidate whose build limit per bus is `limit` (a node's
limit, on each of its buses). The master decides the candidate once per
site (build, capacity in service, dispatch) and the site's buses take fixed
shares of it.

Without `zones`, one site per node with a bus where the limit is positive.
Its buses share it as they share the node's demand (`bus_load_fraction`),
the rule that lays a node's capacity on its buses for the dispatch, so the
candidate sits with the node's load; even shares when none of the buses
carries demand.

`zones` are sets of nodes decided together (investment zones): the nodes of
a zone with room for the candidate form one site, and each takes the share
of the site that its limit is of the zone's (even shares when a limit is
not finite), split among its buses as above. The site's limit is then the
sum of its nodes' limits and its other data their share-weighted means
(`site_limit`, `site_value`): the rule by which PyPSA aggregates the
generators of a cluster of buses (`p_nom_max` summed, `p_max_pu` and the
costs capacity-weighted). The network is not aggregated: every bus keeps
its lines and receives its share. A node in no zone is a site of its own.

Buses of one node carry the same data for a candidate, so one variable per
bus would be as many copies of one decision: wherever no line between them
is congested, neither the build nor the dispatch of one copy can be told
from another's. Nodes of one uncongested area with like data are in the
same case, which the zones resolve.
"""
function candidate_sites(network::NetworkConfig, limit::AbstractVector{<:Real};
                         zones::AbstractVector{<:AbstractVector{<:Integer}} = Vector{Int}[])
    n_buses = network.num_buses
    buses_of = Dict{Int, Vector{Int}}()
    for b in 1:min(n_buses, length(limit))
        limit[b] > 0 || continue
        push!(get!(buses_of, network.bus_to_node[b], Int[]), b)
    end
    # Per node with room: its limit, its buses and their shares of the node
    node_limit = Dict{Int, Float64}()
    node_buses = Dict{Int, Vector{Int}}()
    node_shares = Dict{Int, Vector{Float64}}()
    for (node, buses) in buses_of
        node_limit[node] = Float64(maximum(limit[b] for b in buses))
        load = [bus_load_fraction(network, b) for b in buses]
        total = sum(load)
        if total > 0
            keep = load .> 0
            node_buses[node] = buses[keep]
            node_shares[node] = load[keep] ./ total
        else
            node_buses[node] = buses
            node_shares[node] = fill(1.0 / length(buses), length(buses))
        end
    end
    # The nodes of each site: those of a zone together, the others alone
    zone_of = Dict{Int, Int}()
    for (z, nodes) in enumerate(zones), node in nodes
        get!(zone_of, Int(node), z) == z ||
            error("Node $node is in two investment zones ($(zone_of[Int(node)]) and $z).")
    end
    groups = Dict{Tuple{Int, Int}, Vector{Int}}()
    for node in sort!(collect(keys(buses_of)))
        key = haskey(zone_of, node) ? (1, zone_of[node]) : (0, node)
        push!(get!(groups, key, Int[]), node)
    end
    list = CandidateSite[]
    site_of_bus = zeros(Int, n_buses)
    share_of_bus = zeros(Float64, n_buses)
    for nodes in sort!(collect(values(groups)); by = first)
        limits = [node_limit[n] for n in nodes]
        total = sum(limits)
        weights = length(nodes) == 1 ? [1.0] :
                  isfinite(total) ? limits ./ total :
                  fill(1.0 / length(nodes), length(nodes))
        buses, shares, bus_nodes = Int[], Float64[], Int[]
        for (node, w) in zip(nodes, weights)
            append!(buses, node_buses[node])
            append!(shares, w .* node_shares[node])
            append!(bus_nodes, fill(node, length(node_buses[node])))
        end
        push!(list, CandidateSite(nodes[1], nodes, buses, shares, bus_nodes))
        for (b, w) in zip(buses, shares)
            site_of_bus[b] = length(list)
            share_of_bus[b] = w
        end
    end
    return CandidateSites(list, site_of_bus, share_of_bus)
end

"""
    master_tech_sites(input) -> Vector{CandidateSites}
    master_bat_tech_sites(input) -> Vector{CandidateSites}

The sites of each candidate technology (wherever its `invest_max` is
positive) and battery technology (wherever it may build power,
`invest_max_power`), by the input's investment zones: `candidate_sites`.
"""
master_tech_sites(input::MasterProblemInput) =
    CandidateSites[candidate_sites(input.network, tech.invest_max;
                                   zones = input.investment_zones)
                   for tech in input.technologies]

master_bat_tech_sites(input::MasterProblemInput) =
    CandidateSites[candidate_sites(input.network, btech.invest_max_power;
                                   zones = input.investment_zones)
                   for btech in input.battery_technologies]

"""
    tech_sites_in_year(vars, input, year_idx) -> Vector{CandidateSites}
    bat_tech_sites_in_year(vars, input, year_idx) -> Vector{CandidateSites}

The sites where each candidate technology (battery technology) can have
capacity in year `year_idx`: its sites, none before the first year it can
enter service (`build_starts`), so the year's days hold no variable of it.
"""
tech_sites_in_year(vars::MasterProblemVariables, input::MasterProblemInput, year_idx::Int) =
    CandidateSites[_sites_from(input, sites, tech.lead_time, vars.years_per_inv_period, year_idx)
                   for (sites, tech) in zip(vars.tech_sites, input.technologies)]

bat_tech_sites_in_year(vars::MasterProblemVariables, input::MasterProblemInput, year_idx::Int) =
    CandidateSites[_sites_from(input, sites, btech.lead_time, vars.years_per_inv_period, year_idx)
                   for (sites, btech) in zip(vars.bat_tech_sites, input.battery_technologies)]

function _sites_from(input::MasterProblemInput, sites::CandidateSites, lead::Int, ypp::Int,
                     year_idx::Int)
    isempty(build_starts(input, lead, ypp, year_idx)) || return sites
    return CandidateSites(CandidateSite[], zero(sites.site_of_bus), zero(sites.share_of_bus))
end

"""
    site_value(site, v) -> Float64
    site_value(f, site) -> Float64

A per-bus property of a candidate at `site`, `v[b]` or `f(b)`: the value its
buses carry, their share-weighted mean when they differ.
"""
site_value(site::CandidateSite, v::AbstractVector) = site_value(b -> v[b], site)

function site_value(f::Function, site::CandidateSite)
    x = f(site.buses[1])
    same = true
    for b in site.buses
        f(b) == x || (same = false; break)
    end
    same && return Float64(x)
    return sum(w * f(b) for (b, w) in zip(site.buses, site.shares))
end

"""
    site_limit(site, limit) -> Float64

Build limit of a candidate at `site` for the per-bus limits `limit` (a
node's limit on each of its buses): the largest build of the site that
leaves every node within its own limit, `min over its nodes of (the node's
limit / the node's share of the site)`. The node's limit for a site of one
node; the sum of the nodes' limits for the limit that sets the shares of a
zone (`candidate_sites`); for another limit of the same candidate (a
battery technology's energy, shared as its power), what the tightest node
allows.
"""
function site_limit(site::CandidateSite, limit::AbstractVector{<:Real})
    length(site.nodes) == 1 && return Float64(maximum(limit[b] for b in site.buses))
    out = Inf
    for node in site.nodes
        at_node = site.bus_nodes .== node
        share = sum(site.shares[at_node])
        share > 0 || continue
        out = min(out, maximum(limit[b] for b in site.buses[at_node]) / share)
    end
    return Float64(out)
end

"""
    site_total(site, per_bus) -> Float64

A site's total of the per-bus values `per_bus` of a candidate (the builds a
solution reports per bus): the sum over its buses.
"""
site_total(site::CandidateSite, per_bus::AbstractVector{<:Real}) =
    sum(Float64(per_bus[b]) for b in site.buses; init = 0.0)

"""
    bus_share(site_quantity, sites, b) -> AffExpr

Bus `b`'s share of a quantity a candidate has per site: `share ×
site_quantity(s)` with `s` the bus's site, 0 for a bus outside every site.
`site_quantity(s)` returns a variable, an expression or a number.
"""
function bus_share(site_quantity::Function, sites::CandidateSites, b::Int)
    s = sites.site_of_bus[b]
    out = AffExpr(0.0)
    s == 0 && return out
    add_to_expression!(out, sites.share_of_bus[b], site_quantity(s))
    return out
end

"""
    spread_on_buses(sites, values, n_buses) -> Vector{Float64}

Per-bus values of the per-site `values` of a candidate (MW or MWh built):
each bus takes its share. A share that comes to `CAPACITY_TOL` or less goes
to the site's bus with the largest share instead, so no bus is left with a
capacity below the tolerance and the site's total is kept.
"""
function spread_on_buses(sites::CandidateSites, values::AbstractVector{<:Real}, n_buses::Int)
    out = zeros(Float64, n_buses)
    for (s, site) in enumerate(sites)
        v = values[s]
        v == 0 && continue
        main = site.buses[argmax(site.shares)]
        for (b, w) in zip(site.buses, site.shares)
            x = w * v
            out[abs(x) <= CAPACITY_TOL ? main : b] += x
        end
    end
    return out
end

"""
    BusShares

Per-bus view of variables a candidate has per site and step: `v[i, b, ts]`
is bus `b`'s share of candidate `i`'s variable at step `ts`, the expression
`share × x[i][site, ts]` (0 for a bus outside every site of the candidate).
The power balance, the reserves and the costs and energy accounts written
per bus read the candidates' dispatch through it; `site_var(v, i, s, ts)` is
the variable itself.

- `sites`: the sites of each candidate
- `x`: per candidate, its variables [site, step − `first` + 1]
- `first`: the step of the first column (0 for a state of charge, else 1)
"""
struct BusShares
    sites::Vector{CandidateSites}
    x::Vector{Matrix{VariableRef}}
    first::Int
end

function Base.getindex(v::BusShares, i::Int, b::Int, ts::Int)
    sites = v.sites[i]
    s = sites.site_of_bus[b]
    s == 0 && return AffExpr(0.0)
    return AffExpr(0.0, v.x[i][s, ts - v.first + 1] => sites.share_of_bus[b])
end

Base.size(v::BusShares, d::Int) = d == 1 ? length(v.x) :
    throw(ArgumentError("a BusShares has one size per candidate, not a dimension $d"))

site_var(v::BusShares, i::Int, s::Int, ts::Int) = v.x[i][s, ts - v.first + 1]

"""
    site_step_variables(model, sites, steps, name) -> Vector{Matrix{VariableRef}}

One variable ≥ 0 per candidate, site and step of `steps`, named
`name[candidate,node,step]` with the site's node.
"""
function site_step_variables(model::Model, sites::Vector{CandidateSites},
                             steps::AbstractUnitRange{Int}, name::String)
    return Matrix{VariableRef}[
        VariableRef[@variable(model, lower_bound = 0,
                        base_name = "$(name)[$(i),$(site.node),$(ts)]")
                    for site in sites[i].list, ts in steps]
        for i in eachindex(sites)]
end

# =============================================================================
# Variable Creation
# =============================================================================

"""
    build_master_variables!(model, input)

Create all Master Problem decision variables.
"""
function build_master_variables!(
    model::Model,
    input::MasterProblemInput
)::MasterProblemVariables
    num_years = length(input.years)
    n_buses = input.network.num_buses
    n_gen = length(input.generators)
    n_bat = length(input.batteries)

    # Investment period grouping from investment_resolution_hours
    years_per_inv_period = max(1, input.investment_resolution_hours ÷ 8760)
    num_inv_periods = cld(num_years, years_per_inv_period)  # ceiling division
    @info "Investment periods: $(num_inv_periods) periods of $(years_per_inv_period) year(s) each"

    # Technology investment variables (per-technology, not per-generator)
    n_tech = length(input.technologies)
    n_bat_tech = length(input.battery_technologies)
    tech_investment = Dict{Int, Dict{Int, Vector{VariableRef}}}()
    bat_tech_power_investment = Dict{Int, Dict{Int, Vector{VariableRef}}}()
    bat_tech_capacity_investment = Dict{Int, Dict{Int, Vector{VariableRef}}}()
    transfer_investment = Dict{Int, Dict{Tuple{Int,Int}, VariableRef}}()
    rooms = corridor_rooms(input)

    # Life extension variables
    gen_life_extension = Dict{Int, Dict{Int, Vector{Union{VariableRef, Nothing}}}}()
    bat_life_extension = Dict{Int, Dict{Int, Vector{Union{VariableRef, Nothing}}}}()

    # Renewable generation over demand per (system, year), the growth cap's
    # link between years (define_re_share!); with no system_node_ranges,
    # system 1 covers all buses
    re_energy_ratio = Dict{Tuple{Int,Int}, Union{VariableRef, AffExpr}}()

    # Slack variables (the RE target's come with the representative days,
    # add_re_target_constraints!)
    slack_re_target = Dict{Tuple{Int,Int,Int}, VariableRef}()
    slack_capacity = Dict{Tuple{Int,Int}, VariableRef}()
    slack_budget = Dict{Int, VariableRef}()

    b2n = input.network.bus_to_node  # bus index → node index mapping

    # Where each candidate is decided
    tech_sites = master_tech_sites(input)
    bat_tech_sites = master_bat_tech_sites(input)

    for y_idx in 1:num_years
        # Only create investment variables at investment period boundaries.
        # Non-start years share the same variables as their period's start year.
        if !is_inv_period_start(y_idx, years_per_inv_period)
            # Skip investment variable creation — cumulative sums iterate
            # only over period-start years via step `years_per_inv_period`.
        else
            # Technology investment per site (per-technology, not
            # per-generator), named by the site's node and the year it
            # enters service; none in a year it cannot (build_starts)
            tech_investment[y_idx] = Dict{Int, Vector{VariableRef}}()
            for t in 1:n_tech
                tech = input.technologies[t]
                y_idx in build_starts(input, tech.lead_time, years_per_inv_period, num_years) || continue
                tech_investment[y_idx][t] = VariableRef[
                    @variable(model,
                        lower_bound = 0,
                        upper_bound = site_limit(site, tech.invest_max),
                        base_name = "tech_inv_y$(y_idx)_t$(t)[$(site.node)]")
                    for site in tech_sites[t]]
            end

            # Battery technology power and energy investment per site
            bat_tech_power_investment[y_idx] = Dict{Int, Vector{VariableRef}}()
            bat_tech_capacity_investment[y_idx] = Dict{Int, Vector{VariableRef}}()
            for bt in 1:n_bat_tech
                btech = input.battery_technologies[bt]
                y_idx in build_starts(input, btech.lead_time, years_per_inv_period, num_years) || continue
                bat_tech_power_investment[y_idx][bt] = VariableRef[
                    @variable(model,
                        lower_bound = 0,
                        upper_bound = site_limit(site, btech.invest_max_power),
                        base_name = "bat_tech_pow_inv_y$(y_idx)_bt$(bt)[$(site.node)]")
                    for site in bat_tech_sites[bt]]
                bat_tech_capacity_investment[y_idx][bt] = VariableRef[
                    @variable(model,
                        lower_bound = 0,
                        upper_bound = site_limit(site, btech.invest_max_capacity),
                        base_name = "bat_tech_cap_inv_y$(y_idx)_bt$(bt)[$(site.node)]")
                    for site in bat_tech_sites[bt]]
            end

            # Transmission investment: one variable per corridor, keyed by
            # its buses low→high, only on corridors that exist as a line or
            # transformer (a candidate corridor may start at 0 MW) and can
            # gain something (`corridor_rooms`: its bound here is what it may
            # still gain, also the bound on its sum over the horizon), none in
            # a year it cannot enter service (`corridor_lead_time`). Capacity
            # bought between buses with no branch never reaches the dispatch;
            # on a pair joined by transformers only it raises their rating
            # (`corridor_build_shares`).
            transfer_investment[y_idx] = Dict{Tuple{Int,Int}, VariableRef}()
            for (i, j, max_inv) in rooms
                y_idx in build_starts(input, corridor_lead_time(input.network, i, j),
                                      years_per_inv_period, num_years) || continue
                transfer_investment[y_idx][(i, j)] = @variable(model,
                    lower_bound = 0,
                    upper_bound = max_inv,
                    base_name = "trans_inv_y$(y_idx)_$(i)_$(j)"
                )
            end
        end  # is_inv_period_start

        # Life extension variables: the MW of a unit past its lifetime the
        # master keeps in service, for the units that may be extended
        # (may_extend_generator, may_extend_battery). The others retire at
        # their lifetime: no variable, no capacity from that year on
        gen_life_extension[y_idx] = Dict{Int, Vector{Union{VariableRef, Nothing}}}()
        for g in 1:n_gen
            gen = input.generators[g]
            gen_life_extension[y_idx][g] = Vector{Union{VariableRef, Nothing}}(nothing, n_buses)
            for n in 1:n_buses
                rated_power = gen.rated_power[n]
                lifetime = gen.life_time[n]
                initial_age = gen.initial_age[n]
                age_at_year = initial_age + y_idx - 1
                degradation_rate = gen.degradation_rate[n]
                if age_at_year >= lifetime && rated_power > 0 && may_extend_generator(input, g)
                    deg_factor = (1.0 - degradation_rate) ^ age_at_year
                    gen_life_extension[y_idx][g][n] = @variable(model,
                        lower_bound = 0,
                        upper_bound = rated_power * deg_factor,
                        base_name = "gen_life_ext_y$(y_idx)_g$(g)_n$(n)"
                    )
                end
            end
        end

        bat_life_extension[y_idx] = Dict{Int, Vector{Union{VariableRef, Nothing}}}()
        for bi in 1:n_bat
            bat = input.batteries[bi]
            bat_life_extension[y_idx][bi] = Vector{Union{VariableRef, Nothing}}(nothing, n_buses)
            for n in 1:n_buses
                base_power = bat.max_discharge_power[n]
                lifetime = bat.life_time[n]
                initial_age = bat.initial_age[n]
                age_at_year = initial_age + y_idx - 1
                if age_at_year >= lifetime && base_power > 0 && may_extend_battery(input, bi)
                    bat_life_extension[y_idx][bi][n] = @variable(model,
                        lower_bound = 0,
                        upper_bound = base_power * battery_degradation_factor(bat, n, y_idx),
                        base_name = "bat_life_ext_y$(y_idx)_b$(bi)_n$(n)"
                    )
                end
            end
        end

        # Renewable generation over demand per system: no upper bound, the
        # renewable energy a system uses may pass its demand (storage
        # losses, exports)
        for s_idx in eachindex(master_systems(input))
            re_energy_ratio[(s_idx, y_idx)] = @variable(model,
                lower_bound = 0,
                base_name = "re_ratio_s$(s_idx)_y$(y_idx)"
            )
        end

        # Slack variables (the budget's only with a budget, has_budget)
        has_budget(input) && (slack_budget[y_idx] = @variable(model,
            lower_bound = 0,
            base_name = "slack_budget_y$(y_idx)"
        ))

        # Slack capacity per NODE (not per bus) — generators on different buses
        # of the same node can serve demand on any bus via internal transmission
        # (none without the planning reserve: there is no adequacy row)
        for ni in (input.planning_reserve ? (1:input.network.num_nodes) : (1:0))
            slack_capacity[(y_idx, ni)] = @variable(model,
                lower_bound = 0,
                base_name = "slack_cap_y$(y_idx)_node$(ni)"
            )
        end
    end

    # Fuel storage, route transport and electrolyzers: build_master_fuel_variables!
    # (master_fuel.jl), part of the returned variables below.

    # Reservoir capacity investment variables (MWh), at the investment-period
    # starts like the other builds; other years keep an empty dict
    reservoir_investment = Dict{Int, Dict{Int, Vector{VariableRef}}}()
    for y_idx in 1:num_years
        reservoir_investment[y_idx] = Dict{Int, Vector{VariableRef}}()
        for g in 1:n_gen
            gen = input.generators[g]
            y_idx in build_starts(input, gen.reservoir_lead_time, years_per_inv_period, num_years) ||
                continue
            if any(gen.reservoir_invest_max .> 0)
                reservoir_investment[y_idx][g] = @variable(model,
                    [b=1:n_buses],
                    lower_bound = 0,
                    upper_bound = gen.reservoir_invest_max[b],
                    base_name = "res_inv_y$(y_idx)_g$(g)"
                )
            end
        end
    end

    # Converter investment (MW) at period starts, for AC/DC and frequency
    # converters that allow it (invest_max_power > 0)
    converter_investment = Dict{Int, Dict{Tuple{String,Int}, VariableRef}}()
    for y_idx in 1:years_per_inv_period:num_years
        converter_investment[y_idx] = Dict{Tuple{String,Int}, VariableRef}()
        for (key, conv) in master_converters(input.network)
            conv.invest_max_power > 0 || continue
            y_idx in build_starts(input, conv.lead_time, years_per_inv_period, num_years) || continue
            converter_investment[y_idx][key] = @variable(model,
                lower_bound = 0, upper_bound = conv.invest_max_power,
                base_name = "conv_inv_y$(y_idx)_$(key[1])$(key[2])")
        end
    end

    return MasterProblemVariables(
        tech_investment,
        bat_tech_power_investment,
        bat_tech_capacity_investment,
        transfer_investment,
        gen_life_extension,
        bat_life_extension,
        re_energy_ratio,
        Dict{Tuple{Int,Int}, Tuple{Model, PowerSystemVariables}}(),
        Dict{Int, Vector{AffExpr}}(),
        slack_re_target,
        slack_capacity,
        slack_budget,
        Dict{Int, Dict{Tuple{Int,Int,Int}, VariableRef}}(),  # inter_period_soc (TSAM)
        Dict{Int, Dict{Tuple{Int,Int,Int}, VariableRef}}(),  # inter_period_bat_tech_soc (TSAM)
        Dict{Int, Dict{Tuple{Int,Int,Int}, VariableRef}}(),  # inter_period_reservoir (TSAM seasonal hydro)
        reservoir_investment,
        years_per_inv_period,
        converter_investment,
        Dict{Tuple{Int,Int,Int}, VariableRef}(),  # co2_budget_violation
        build_master_fuel_variables!(model, input, years_per_inv_period),  # M2 (#89)
        Dict{Tuple, AffExpr}(),  # capacity_state: add_capacity_states!
        tech_sites,
        bat_tech_sites
    )
end

"""
    master_converters(network)

The AC/DC and frequency converters of `network` as `(key, converter)` pairs,
keyed `("acdc", c)` / `("freq", c)` like `converter_investment`.
"""
master_converters(network::NetworkConfig) = vcat(
    [(("acdc", c), conv) for (c, conv) in enumerate(network.acdc_converters)],
    [(("freq", c), conv) for (c, conv) in enumerate(network.freq_converters)])

"""
    tech_site_capacity(vars, input, t, s, year_idx) -> AffExpr

MW of candidate technology `t` at its site `s` in service in year
`year_idx`: each build at an investment-period start up to that year,
degraded by its age, `Σ (1 − degradation_rate)^age × tech_investment`, while
younger than the technology's `life_time`.
"""
tech_site_capacity(vars::MasterProblemVariables, input::MasterProblemInput,
                   t::Int, s::Int, year_idx::Int; state::Bool = true) =
    capacity_in_service(vars, (:tech, year_idx, t, s); state) do
        tech = input.technologies[t]
        site = vars.tech_sites[t][s]
        life = site_value(site, tech.life_time)
        degradation = site_value(site, tech.degradation_rate)
        cap = AffExpr(0.0)
        for y in build_starts(input, tech.lead_time, vars.years_per_inv_period, year_idx)
            age = year_idx - y
            age < life || continue
            add_to_expression!(cap, vars.tech_investment[y][t][s], (1.0 - degradation)^age)
        end
        cap
    end

"""
    tech_capacity_built(vars, input, t, b, year_idx) -> AffExpr

MW of candidate technology `t` at bus `b` in service in year `year_idx`:
the bus's share of its site's (`tech_site_capacity`), 0 at a bus outside
every site of the technology.
"""
tech_capacity_built(vars::MasterProblemVariables, input::MasterProblemInput,
                    t::Int, b::Int, year_idx::Int; state::Bool = true) =
    bus_share(vars.tech_sites[t], b) do s
        tech_site_capacity(vars, input, t, s, year_idx; state)
    end

"""
    bat_tech_degradation_factor(btech, site, age) -> Float64

Share of the power and energy of battery technology `btech` built at `site`
left `age` years after its build year: `(1 − degradation_rate)^age`, the
convention of `battery_degradation_factor` (age 0 in the build year, as an
existing battery of `initial_age` 0 in year 1).
"""
function bat_tech_degradation_factor(btech, site::CandidateSite, age::Real)::Float64
    d = site_value(b -> length(btech.degradation_rate) >= b ? btech.degradation_rate[b] : 0.0,
                   site)
    d > 0 || return 1.0
    return (1.0 - d)^age
end

"""
    bat_tech_site_power(vars, input, bt, s, year_idx) -> AffExpr
    bat_tech_site_energy(vars, input, bt, s, year_idx) -> AffExpr

Discharge power (MW) and energy (MWh) of battery technology `bt` at its site
`s` in service in year `year_idx`: each build at an investment-period start
up to that year, degraded by its age (`bat_tech_degradation_factor`, as the
dispatch ages the battery it becomes), while younger than the technology's
`life_time`. Charge power equals discharge power.
"""
bat_tech_site_power(vars::MasterProblemVariables, input::MasterProblemInput,
                    bt::Int, s::Int, year_idx::Int; state::Bool = true) =
    capacity_in_service(vars, (:bat_tech_power, year_idx, bt, s); state) do
        _bat_tech_built(vars, input, bt, s, year_idx, vars.bat_tech_power_investment)
    end

bat_tech_site_energy(vars::MasterProblemVariables, input::MasterProblemInput,
                     bt::Int, s::Int, year_idx::Int; state::Bool = true) =
    capacity_in_service(vars, (:bat_tech_energy, year_idx, bt, s); state) do
        _bat_tech_built(vars, input, bt, s, year_idx, vars.bat_tech_capacity_investment)
    end

"""
    bat_tech_power_built(vars, input, bt, b, year_idx) -> AffExpr
    bat_tech_energy_built(vars, input, bt, b, year_idx) -> AffExpr

Discharge power (MW) and energy (MWh) of battery technology `bt` at bus `b`
in service in year `year_idx`: the bus's share of its site's
(`bat_tech_site_power`, `bat_tech_site_energy`), 0 at a bus outside every
site of the technology.
"""
bat_tech_power_built(vars::MasterProblemVariables, input::MasterProblemInput,
                     bt::Int, b::Int, year_idx::Int; state::Bool = true) =
    bus_share(vars.bat_tech_sites[bt], b) do s
        bat_tech_site_power(vars, input, bt, s, year_idx; state)
    end

bat_tech_energy_built(vars::MasterProblemVariables, input::MasterProblemInput,
                      bt::Int, b::Int, year_idx::Int; state::Bool = true) =
    bus_share(vars.bat_tech_sites[bt], b) do s
        bat_tech_site_energy(vars, input, bt, s, year_idx; state)
    end

"""
    bat_tech_power_rated(vars, input, bt, b, year_idx) -> AffExpr

Rated (not degraded) discharge power of battery technology `bt` at bus `b`
built up to year `year_idx` and still within its `life_time`, the bus's
share of its site's: what its fixed O&M is charged on, as for an existing
battery.
"""
bat_tech_power_rated(vars::MasterProblemVariables, input::MasterProblemInput,
                     bt::Int, b::Int, year_idx::Int) =
    bus_share(vars.bat_tech_sites[bt], b) do s
        _bat_tech_built(vars, input, bt, s, year_idx, vars.bat_tech_power_investment;
                        degraded = false)
    end

function _bat_tech_built(vars, input, bt, s, year_idx, inv; degraded::Bool = true)
    btech = input.battery_technologies[bt]
    site = vars.bat_tech_sites[bt][s]
    life = site_value(site, btech.life_time)
    cap = AffExpr(0.0)
    for y in build_starts(input, btech.lead_time, vars.years_per_inv_period, year_idx)
        age = year_idx - y
        age < life || continue
        add_to_expression!(cap, inv[y][bt][s],
                           degraded ? bat_tech_degradation_factor(btech, site, age) : 1.0)
    end
    return cap
end

"""
    transfer_capacity_built(vars, from, to, year_idx) -> Union{Nothing, AffExpr}

MW built on the corridor between buses `from` and `to`, in either order, up
to year `year_idx` (transmission builds do not retire), 0 before the first
year one can enter service (`corridor_lead_time`); `nothing` when the
corridor cannot be expanded.
"""
function transfer_capacity_built(vars::MasterProblemVariables, from::Int, to::Int,
                                 year_idx::Int)
    i, j = minmax(from, to)
    haskey(last_builds(vars.transfer_investment, vars.years_per_inv_period), (i, j)) ||
        return nothing
    return capacity_in_service(vars, (:transfer, year_idx, i, j)) do
        cap = AffExpr(0.0)
        for y in 1:vars.years_per_inv_period:year_idx
            v = get(get(vars.transfer_investment, y, Dict{Tuple{Int,Int}, VariableRef}()),
                    (i, j), nothing)
            v === nothing || add_to_expression!(cap, v)
        end
        cap
    end
end

"""
    transfer_expansion_max(vars, from, to, year_idx) -> Float64

The most MW the corridor between buses `from` and `to` can have gained by
year `year_idx`: the largest upper bound of its investment variables at the
investment-period starts, each the corridor's whole room, which also bounds
their sum (`corridor_invest_room`, `add_investment_constraints!`); `Inf` if
one has none, 0 without any. It bounds the last loss segment of the
corridor's lines (`add_dc_constraints!`).
"""
function transfer_expansion_max(vars::MasterProblemVariables, from::Int, to::Int,
                                year_idx::Int)::Float64
    room = 0.0
    for y in 1:vars.years_per_inv_period:year_idx
        inv = get(vars.transfer_investment, y, nothing)
        inv === nothing && continue
        v = corridor_investment(inv, from, to)
        v === nothing && continue
        room = max(room, has_upper_bound(v) ? max(upper_bound(v), 0.0) : Inf)
    end
    return room
end

"""
    corridor_built(input, i, j) -> Float64

MW gained in earlier years of a myopic run (`transfer_built`) by the
corridors that share the limit of the one between buses `i` and `j`
(`corridor_group`).
"""
function corridor_built(input::MasterProblemInput, i::Int, j::Int)::Float64
    group = corridor_group(input.network, i, j)
    return sum((mw for ((a, b), mw) in input.transfer_built
                if corridor_group(input.network, a, b) == group); init = 0.0)
end

"""
    corridor_group(network, i, j) -> Tuple{Bool, Int, Int}

The corridors that share one limit: all those between the nodes of buses `i`
and `j` (`transference_invest_max` is a limit per pair of nodes, however many
voltage levels join them), `(true, m, n)` with the lower node first. Between
two buses of one node, the pair alone: `(false, i, j)`.
"""
function corridor_group(network::NetworkConfig, i::Int, j::Int)::Tuple{Bool, Int, Int}
    m, n = minmax(network.bus_to_node[i], network.bus_to_node[j])
    return m == n ? (false, minmax(i, j)...) : (true, m, n)
end

"""
    corridor_invest_room(input, corridors, i, j) -> Float64

MW the corridor between buses `i` and `j` may gain over the master's
horizon; the master holds an investment variable for it only when this is
positive. An end takes part when the two buses are joined by a branch or a
candidate corridor (`corridors`, both orders of each pair) and the corridor
has a line already or that end's bus allows investment (a candidate from a
development zone allows it at the zone's end only). The corridor's room is
the smallest `transference_invest_max` of the ends that take part, less what
was built in earlier years of a myopic run (`corridor_built`), 0 when none
does: a pair of buses with a line and no room at one end has no variable.
A corridor with a limit of its own (`corridor_invest`, an inter-system link)
takes that one, whatever its ends allow. Lines do not retire, so the room
bounds the sum of the investments, over the years and over the corridors
between the same two nodes (`cumul_trans_*`).
"""
function corridor_invest_room(input::MasterProblemInput, corridors, i::Int, j::Int)::Float64
    (i, j) in corridors || return 0.0
    network = input.network
    own = get(network.corridor_invest, minmax(i, j), nothing)
    limits = own !== nothing ? [own[2]] :
        [network.transference_invest_max[e] for e in (i, j) if i != j &&
         (network.connections[i, j] > 0 || network.transference_invest_max[e] > 0)]
    (isempty(limits) || minimum(limits) <= 0) && return 0.0
    return max(minimum(limits) - corridor_built(input, i, j), 0.0)
end

"""
    corridor_rooms(input) -> Vector{Tuple{Int, Int, Float64}}

The corridors `(i, j)`, `i < j`, the master may expand, with the MW each may
gain over the horizon (`corridor_invest_room`): the pairs of buses joined by a
line or transformer of the network, a candidate of 0 MW included.
"""
function corridor_rooms(input::MasterProblemInput)
    corridors = Set{Tuple{Int,Int}}()
    for (i, j) in TransmissionDC(input.network).lines
        push!(corridors, (i, j), (j, i))
    end
    out = Tuple{Int, Int, Float64}[]
    for i in 1:input.network.num_buses, j in (i + 1):input.network.num_buses
        room = corridor_invest_room(input, corridors, i, j)
        room > 0 && push!(out, (i, j, room))
    end
    return out
end

"""
    corridor_lead_time(network, i, j) -> Int

Years it takes to build on the corridor between buses `i` and `j`: the longer
`transference_lead_time` of its two ends, as it costs the higher
`transference_invest_cost` of the two. A corridor with a cost of its own
(`corridor_invest`, an inter-system link) has a construction time of its own.
"""
function corridor_lead_time(network::NetworkConfig, i::Int, j::Int)::Int
    pair = minmax(i, j)
    haskey(network.corridor_invest, pair) && return get(network.corridor_lead_time, pair, 0)
    lead = network.transference_lead_time
    at(b) = b <= length(lead) ? lead[b] : 0
    return max(at(i), at(j))
end

"""
    reservoir_capacity_built(vars, g, b, year_idx) -> AffExpr

Reservoir capacity (MWh) of generator `g` at bus `b` built at the
investment-period starts up to year `year_idx`. Reservoirs do not retire.
"""
reservoir_capacity_built(vars::MasterProblemVariables, g::Int, b::Int, year_idx::Int) =
    capacity_in_service(vars, (:reservoir, year_idx, g, b)) do
        built = AffExpr(0.0)
        for y in 1:vars.years_per_inv_period:year_idx
            v = get(get(vars.reservoir_investment, y, Dict{Int, Vector{VariableRef}}()), g, nothing)
            v === nothing || add_to_expression!(built, v[b])
        end
        built
    end

"""
    reservoir_in_service(vars, gen, g, b, year_idx) -> Union{Float64, AffExpr}

In-service reservoir capacity (MWh) of generator `gen` (index `g`) at bus `b`
in year `year_idx`: the existing capacity plus, when the reservoir can be
enlarged, the capacity built so far. Every master constraint that scales with
the reservoir size (level bounds, TSAM inter-day levels, head fraction,
initial/end level) uses this one.
"""
function reservoir_in_service(vars::MasterProblemVariables, gen, g::Int, b::Int, year_idx::Int)
    cap = gen.reservoir_capacity[b]
    (cap > 0 && b <= length(gen.reservoir_invest_max) && gen.reservoir_invest_max[b] > 0) ||
        return cap
    return cap + reservoir_capacity_built(vars, g, b, year_idx)
end

"""
    may_extend_generator(input, g) -> Bool
    may_extend_battery(input, bi) -> Bool

Whether the master may keep existing generator `g` / battery `bi` in service
past its `life_time` (`extendable_generators`, `extendable_batteries`; a
unit they do not reach may not). Such a unit has a life-extension variable
for each year past its lifetime; the others retire then, as a PyPSA
component does at `build_year + lifetime`.
"""
may_extend_generator(input, g::Int)::Bool = get(input.extendable_generators, g, false)
may_extend_battery(input, bi::Int)::Bool = get(input.extendable_batteries, bi, false)

"""
    generator_in_year(input, g, b, year_idx) -> Bool
    battery_in_year(input, bi, b, year_idx) -> Bool

Whether existing generator `g` (battery `bi`) at bus `b` takes part in the
operation of year `year_idx`: it has power there and is within its lifetime,
or may be extended past it. A unit past its lifetime that may not be
extended is retired, and the year's days have nothing of it: no output, no
commitment, no reservoir and no state of charge, as the dispatch has none
for a retired unit and PyPSA none for a component outside its
`build_year + lifetime`. The same holds before it enters service (a negative
age, `in_lifetime`). (Its water is not modelled either: a reservoir
without spillage whose plant is retired would otherwise have no way out for
its inflow.) A battery bus with an investment limit of its own stays.
"""
function generator_in_year(input, g::Int, b::Int, year_idx::Int)::Bool
    gen = input.generators[g]
    gen.rated_power[b] > 0 || return false
    age = gen.initial_age[b] + (year_idx - 1)
    return in_lifetime(age, gen.life_time[b]) ||
        (age >= 0 && may_extend_generator(input, g))
end

function battery_in_year(input, bi::Int, b::Int, year_idx::Int)::Bool
    bat = input.batteries[bi]
    length(bat.invest_max_power) >= b && bat.invest_max_power[b] > 0 && return true
    bat.max_discharge_power[b] > 0 || return false
    age = bat.initial_age[b] + (year_idx - 1)
    return in_lifetime(age, bat.life_time[b]) ||
        (age >= 0 && may_extend_battery(input, bi))
end

"""
    battery_degradation_factor(bat, b, year_idx) -> Float64

Share of existing battery `bat`'s rated power and energy at bus `b` left in
year `year_idx`: `(1 − degradation_rate)^age` with
`age = initial_age + year_idx − 1`, as the dispatch's `battery_power_limits`
ages it (year 1 is the dispatch's base year).
"""
function battery_degradation_factor(bat, b::Int, year_idx::Int)::Float64
    d = length(bat.degradation_rate) >= b ? bat.degradation_rate[b] : 0.0
    d > 0 || return 1.0
    return (1.0 - d)^(bat.initial_age[b] + (year_idx - 1))
end

"""
    battery_power_in_service(vars, bat, bi, b, year_idx) -> AffExpr
    battery_energy_in_service(vars, bat, bi, b, year_idx) -> AffExpr

Discharge power (MW) and energy capacity (MWh) of existing battery `bat`
(index `bi`) at bus `b` in service in year `year_idx`: its rated values
degraded by its age (`battery_degradation_factor`, as the dispatch) from the
year it enters service while younger than its `life_time` (`in_lifetime`; 0
before); afterwards the MW the master extends its life
by (`bat_life_extension`, at most the degraded power), the energy at the
battery's own energy-to-power ratio; 0 if not extended. Every master
constraint on an existing battery's size (the day's power and SOC bounds,
the TSAM inter-day SOC, the firm capacity, the reported capacity) uses these.
"""
function battery_power_in_service(vars::MasterProblemVariables, bat, bi::Int, b::Int,
                                  year_idx::Int)
    cap = AffExpr(0.0)
    base_power = bat.max_discharge_power[b]
    base_power > 0 || return cap
    if in_lifetime(bat.initial_age[b] + (year_idx - 1), bat.life_time[b])
        add_to_expression!(cap, base_power * battery_degradation_factor(bat, b, year_idx))
    else
        ext = vars.bat_life_extension[year_idx][bi][b]
        ext === nothing || add_to_expression!(cap, ext)
    end
    return cap
end

function battery_energy_in_service(vars::MasterProblemVariables, bat, bi::Int, b::Int,
                                   year_idx::Int)
    cap = AffExpr(0.0)
    base_cap = bat.capacity[b]
    base_cap > 0 || return cap
    base_power = bat.max_discharge_power[b]
    if in_lifetime(bat.initial_age[b] + (year_idx - 1), bat.life_time[b])
        add_to_expression!(cap, base_cap * battery_degradation_factor(bat, b, year_idx))
    elseif base_power > 0
        ext = vars.bat_life_extension[year_idx][bi][b]
        ext === nothing || add_to_expression!(cap, ext, base_cap / base_power)
    end
    return cap
end

"""
    converter_capacity(vars, conv, key, year_idx)

Converter capacity in year `year_idx`: its rated power plus the MW built at
the investment-period starts up to that year (`converter_built`). As in the
dispatch, a converter does not age or retire.
"""
function converter_capacity(vars::MasterProblemVariables, conv, key::Tuple{String,Int},
                            year_idx::Int)
    cap = converter_built(vars, key, year_idx)
    add_to_expression!(cap, conv.rated_power_mva)
    return cap
end

converter_built(vars::MasterProblemVariables, key::Tuple{String,Int}, year_idx::Int;
                state::Bool = true) =
    capacity_in_service(vars, (:converter, year_idx, key[1], key[2]); state) do
        built = AffExpr(0.0)
        for y in 1:vars.years_per_inv_period:year_idx
            v = get(get(vars.converter_investment, y, Dict{Tuple{String,Int}, VariableRef}()),
                    key, nothing)
            v === nothing || add_to_expression!(built, v)
        end
        built
    end

"""
    master_fuel_capacity(vars, input, year_idx, key) -> AffExpr

`master_fuel_extra_expr` (fuel storage, route transport or electrolyzer
capacity built and in service) through its state variable.
"""
master_fuel_capacity(vars::MasterProblemVariables, input::MasterProblemInput,
                     year_idx::Int, key::Tuple{Symbol,String,Int}) =
    capacity_in_service(vars, (:fuel, year_idx, key)) do
        master_fuel_extra_expr(vars.fuel, input, year_idx, key)
    end

"""
    capacity_in_service(definition, vars, key; state=true) -> AffExpr

The capacity `key` stands for: its state variable when the model has one
(`add_capacity_states!`) and `state` is on, otherwise `definition()`, the
sum over the investment variables (the objective's fixed costs keep the
sum). Always a fresh expression the caller may extend.
"""
function capacity_in_service(definition::Function, vars::MasterProblemVariables, key::Tuple;
                             state::Bool = true)
    s = state ? get(vars.capacity_state, key, nothing) : nothing
    return s === nothing ? definition() : copy(s)
end

"""
    add_capacity_states!(model, vars, input)

One state variable per year for the capacity built and still in service of
each candidate technology and battery technology (power and energy) per
site, expandable corridor, reservoir, converter and fuel build, defined by
one equality, e.g. for a technology at its site `s`

    cap[y, t, s] = Σ_{y' ≤ y, age < life_time} (1 − degradation_rate)^(y − y') × tech_investment[y', t, s]

The hourly rows of the representative days (output, reserve, curtailment,
battery, line, reservoir, converter and fuel limits) then hold `cap[y, …]`
instead of the sum, so each investment variable appears only in these
definitions and in a few yearly rows (build limits, budget, adequacy,
objective) rather than in every hour of every later year: the same LP, with
far fewer nonzeros and no dense investment columns for interior-point
solvers. A capacity with no investment variable (before the first year
its builds can enter service) is the constant 0.
"""
function add_capacity_states!(model::Model, vars::MasterProblemVariables,
                              input::MasterProblemInput)
    function state!(key, expr::AffExpr, name::String)
        if isempty(expr.terms)
            vars.capacity_state[key] = AffExpr(0.0)
            return
        end
        cap = @variable(model, lower_bound = 0, base_name = name)
        @constraint(model, cap == expr, base_name = "def_" * name)
        vars.capacity_state[key] = AffExpr(0.0, cap => 1.0)
    end
    n_buses = input.network.num_buses
    ypp = vars.years_per_inv_period
    corridors = collect(keys(last_builds(vars.transfer_investment, ypp)))
    reservoirs = collect(keys(last_builds(vars.reservoir_investment, ypp)))
    converters = collect(keys(last_builds(vars.converter_investment, ypp)))
    fuel_keys = vars.fuel === nothing ? MasterFuelKey[] : master_fuel_keys(input)
    for y in eachindex(input.years)
        for t in eachindex(input.technologies), (s, site) in enumerate(vars.tech_sites[t])
            state!((:tech, y, t, s), tech_site_capacity(vars, input, t, s, y),
                   "cap_tech_y$(y)_t$(t)_n$(site.node)")
        end
        for bt in eachindex(input.battery_technologies),
                (s, site) in enumerate(vars.bat_tech_sites[bt])
            state!((:bat_tech_power, y, bt, s), bat_tech_site_power(vars, input, bt, s, y),
                   "cap_bt_pow_y$(y)_bt$(bt)_n$(site.node)")
            state!((:bat_tech_energy, y, bt, s), bat_tech_site_energy(vars, input, bt, s, y),
                   "cap_bt_en_y$(y)_bt$(bt)_n$(site.node)")
        end
        for (i, j) in corridors
            state!((:transfer, y, i, j), transfer_capacity_built(vars, i, j, y),
                   "cap_trans_y$(y)_$(i)_$(j)")
        end
        for g in reservoirs, b in 1:n_buses
            state!((:reservoir, y, g, b), reservoir_capacity_built(vars, g, b, y),
                   "cap_res_y$(y)_g$(g)_b$(b)")
        end
        for key in converters
            state!((:converter, y, key[1], key[2]), converter_built(vars, key, y),
                   "cap_conv_y$(y)_$(key[1])$(key[2])")
        end
        for k in fuel_keys
            state!((:fuel, y, k), master_fuel_capacity(vars, input, y, k),
                   "cap_fuel_y$(y)_$(k[1])_$(k[2])_$(k[3])")
        end
    end
    return nothing
end

# =============================================================================
# Constraints
# =============================================================================

"""
    in_service_build_sets(starts, life) -> Vector{Vector{Int}}

The investment-period starts whose builds are in service together: for
each start `y`, the starts `y′ ≤ y` with `y − y′ < life` (a build is age 0
in its build year and retires at age `life`, as CUM-1b; `life ≤ 0` never
retires). A limit on the capacity in service holds on each set. A set within
the next one is left out, since the next one's row implies it, so without a
retirement in the horizon this is the one set of every start.
"""
function in_service_build_sets(starts::AbstractVector{Int}, life::Real)
    L = life > 0 ? Float64(life) : Inf
    sets = [Int[s for s in starts if s <= y && y - s < L] for y in starts]
    kept = Vector{Vector{Int}}()
    for k in eachindex(sets)
        isempty(sets[k]) && continue
        k < length(sets) && issubset(sets[k], sets[k + 1]) && continue
        push!(kept, sets[k])
    end
    return kept
end

"""
    add_in_service_limit!(model, starts, life, limit, built, name)

`Σ built(y) ≤ limit` over each set of `in_service_build_sets(starts, life)`:
the capacity built and still in service is at most `limit`, and a build
that retires frees its room (as GenX's `Max_Cap_MW` and PyPSA-Eur's
`p_nom_max`). The row of the last set is named `name`, the others
`name_y{y}` with `y` the year they hold in.
"""
function add_in_service_limit!(model::Model, starts::AbstractVector{Int}, life::Real,
                               limit::Real, built::Function, name::String)
    sets = in_service_build_sets(starts, life)
    for (k, S) in enumerate(sets)
        @constraint(model, sum(built(y) for y in S) <= limit,
            base_name = k == length(sets) ? name : "$(name)_y$(maximum(S))")
    end
    return nothing
end

"""
    add_investment_constraints!(model, vars, input)

Add the investment limits: technologies and battery technologies on the
capacity built and in service at each of their sites (`add_in_service_limit!`,
the node's limit), reservoirs, converters and transmission corridors (which
do not retire) on the sum of their builds.
"""
function add_investment_constraints!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput
)
    num_years = length(input.years)
    n_buses = input.network.num_buses
    b2n = input.network.bus_to_node
    n_gen = length(input.generators)
    n_bat = length(input.batteries)

    # Technology investment limits per site (the node's limit), on the MW
    # built and in service
    n_tech = length(input.technologies)
    n_bat_tech = length(input.battery_technologies)
    ypp = vars.years_per_inv_period  # shorthand
    for t in 1:n_tech
        tech = input.technologies[t]
        starts = build_starts(input, tech.lead_time, ypp, num_years)
        for (s, site) in enumerate(vars.tech_sites[t])
            add_in_service_limit!(model, starts, site_value(site, tech.life_time),
                site_limit(site, tech.invest_max),
                y -> vars.tech_investment[y][t][s], "cumul_tech_t$(t)_n$(site.node)")
        end
    end

    # Battery technology investment limits per site (power and energy), on
    # what is built and in service
    for bt in 1:n_bat_tech
        btech = input.battery_technologies[bt]
        starts = build_starts(input, btech.lead_time, ypp, num_years)
        for (s, site) in enumerate(vars.bat_tech_sites[bt])
            life = site_value(site, btech.life_time)
            add_in_service_limit!(model, starts, life,
                site_limit(site, btech.invest_max_power),
                y -> vars.bat_tech_power_investment[y][bt][s],
                "cumul_bat_tech_pow_bt$(bt)_n$(site.node)")
            max_cap = site_limit(site, btech.invest_max_capacity)
            max_cap > 0 && add_in_service_limit!(model, starts, life, max_cap,
                y -> vars.bat_tech_capacity_investment[y][bt][s],
                "cumul_bat_tech_cap_bt$(bt)_n$(site.node)")
        end
    end

    # Battery technology duration constraints (energy-to-power ratio)
    # Only at investment period boundaries (same variables are shared within a period)
    for bt in 1:n_bat_tech
        btech = input.battery_technologies[bt]
        min_dur = btech.min_duration_hours
        max_dur = btech.max_duration_hours

        for y_idx in build_starts(input, btech.lead_time, ypp, num_years)
            for (s, site) in enumerate(vars.bat_tech_sites[bt])
                if min_dur > 0
                    @constraint(model,
                        vars.bat_tech_capacity_investment[y_idx][bt][s] >= min_dur * vars.bat_tech_power_investment[y_idx][bt][s],
                        base_name = "bat_tech_min_dur_bt$(bt)_n$(site.node)_y$(y_idx)"
                    )
                end
                if max_dur < Inf && max_dur > 0
                    @constraint(model,
                        vars.bat_tech_capacity_investment[y_idx][bt][s] <= max_dur * vars.bat_tech_power_investment[y_idx][bt][s],
                        base_name = "bat_tech_max_dur_bt$(bt)_n$(site.node)_y$(y_idx)"
                    )
                end
            end
        end
    end

    # Reservoir cumulative investment limits per bus
    for g in 1:n_gen
        gen = input.generators[g]
        starts = build_starts(input, gen.reservoir_lead_time, ypp, num_years)
        isempty(starts) && continue
        for b in 1:n_buses
            max_res = gen.reservoir_invest_max[b]
            if max_res > 0
                cumulative_res = sum(vars.reservoir_investment[y][g][b] for y in starts)
                @constraint(model,
                    cumulative_res <= max_res,
                    base_name = "cumul_res_g$(g)_b$(b)"
                )
            end
        end
    end

    # Transmission cumulative investment limit: lines do not retire, so what
    # the corridors between two nodes gain over the horizon stays within their
    # room (corridor_invest_room), the bound of each period's variable
    builds = Dict{Tuple{Bool,Int,Int}, Vector{Tuple{Tuple{Int,Int}, VariableRef}}}()
    for y in 1:ypp:num_years, (pair, v) in get(vars.transfer_investment, y, Dict{Tuple{Int,Int}, VariableRef}())
        push!(get!(() -> Tuple{Tuple{Int,Int}, VariableRef}[], builds,
                   corridor_group(input.network, pair...)), (pair, v))
    end
    for (group, members) in sort!(collect(builds); by = first)
        length(members) > 1 || continue
        (i, j), _ = first(members)
        @constraint(model, sum(v for (_, v) in members) <= maximum(upper_bound(v) for (_, v) in members),
            base_name = all(m -> first(m) == (i, j), members) ? "cumul_trans_$(i)_$(j)" :
                        "cumul_trans_nodes_$(group[2])_$(group[3])")
    end

    # Converter cumulative investment limit
    for (key, conv) in master_converters(input.network)
        conv.invest_max_power > 0 || continue
        starts = build_starts(input, conv.lead_time, ypp, num_years)
        isempty(starts) && continue
        @constraint(model,
            sum(vars.converter_investment[y][key] for y in starts) <=
                conv.invest_max_power,
            base_name = "cumul_conv_$(key[1])$(key[2])")
    end
end

"""
    corridor_investment(inv, from, to)

Investment variable (or value) of the corridor between buses `from` and
`to`, in either order: a corridor has one, keyed low→high. Returns `nothing`
when the corridor has no investment option.
"""
corridor_investment(inv::AbstractDict, from::Int, to::Int) = get(inv, minmax(from, to), nothing)

"""
    corridor_cost_terms(inv, costs, own = Dict())

`(variable, cost per MW)` of each corridor. A corridor costs the higher of
its two ends' `costs`: an end left at 0, as the grid's end of a development
zone's interconnection, does not make the line cheaper. One in `own`
(`corridor_invest`, an inter-system link) has a cost of its own.
"""
function corridor_cost_terms(inv::AbstractDict, costs::AbstractVector,
                             own::AbstractDict = Dict{Tuple{Int,Int},Tuple{Float64,Float64}}())
    return Tuple{Any, Float64}[
        (var, haskey(own, (i, j)) ? own[(i, j)][1] : max(costs[i], costs[j]))
        for ((i, j), var) in inv]
end

"""
    has_budget(input) -> Bool

Whether the master has an annual budget: `max_annual_investment` is finite.
`Inf` (the configuration's `max_annual_investment: null`) is none: no
`budget_y` row and no `slack_budget` variable, as PyPSA builds a global
constraint only when one is given.
"""
has_budget(input::MasterProblemInput) = isfinite(input.max_annual_investment)

"""
    budget_counts_operation(input) -> Bool

`budget_scope: total` with a budget (`has_budget`): the years' operating cost
counts against it, so the master records it (`year_day_spend`,
`budget_operating_cost`).
"""
budget_counts_operation(input::MasterProblemInput) = input.budget_total && has_budget(input)

"""
    add_budget_constraints!(model, vars, input; operating=nothing)

Annual budget, at each investment-period start: the overnight cost of the
technologies, battery technologies (power and energy), transmission
corridors and reservoirs built that year (`master_investment_terms`, base
costs) stays within `max_annual_investment` plus the slack `slack_budget`.
The budget limits the capital spent in the year, not the annuities the
objective charges: what takes years to build (`lead_time`) is paid in equal
parts over the years before it enters service (`outlay_years`), without interest, and
each of those years has its row. In a myopic year they are years planned
before it: their row, `budget_y1_before{k}` for the year `k` years before,
holds what they left of the budget (`budget_left`). With `operating` (year index =>
expression, `budget_operating_cost`; `budget_scope: total`) the year's
operating cost counts against the same budget. The slack is priced at
`budget_slack_penalty` per unit over the budget (`master_slack_cost`), so
the budget binds unless keeping it would cost more than that, and never
makes the master infeasible. Nothing without a budget (`has_budget`).

The row is written in M\$ (`BUDGET_ROW_UNIT`), and so is its slack:

    Σ cost/10⁶ × build + budget_op_y ≤ max_annual_investment/10⁶ + slack_budget_y

and the year's operating money, which sums every day variable that spends,
is its own variable `budget_op_y` (M\$), defined by the row of that name
(`budget_op_y = operating/10⁶`). In dollars the row held the overnight cost
of a build (up to ~10⁷ \$/MW) beside the day terms (~1 \$/MWh) and a budget
of ~10⁹ \$: HiGHS's interior point (HiPO) stalled on a 26-year master with
it. The feasible set and the optimum are the same.

The money of each year's row is kept in `model.ext[:budget_cost]` for the
result (`budget_spent`), and the capital in it, without the operating money,
in `model.ext[:budget_investment]` (`budget_investment`).
"""
function add_budget_constraints!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput;
    operating::Union{Nothing, AbstractDict} = nothing
)
    has_budget(input) || return nothing
    unit = BUDGET_ROW_UNIT
    annual_cost = Dict{Int, AffExpr}(y => AffExpr(0.0)
        for y in 1:vars.years_per_inv_period:length(input.years))
    for t in master_investment_terms(vars, input)
        t.kind in BUDGET_KINDS || continue
        years = outlay_years(t.year, t.lead)
        for y in years
            add_to_expression!(get!(() -> AffExpr(0.0), annual_cost, y),
                               t.var, t.cost / unit / length(years))
        end
    end
    # The capital alone, before the year's operation joins it
    model.ext[:budget_investment] = Dict{Int, AffExpr}(y => copy(cost) for (y, cost) in annual_cost)
    if operating !== nothing
        for (y_idx, cost) in sort(collect(annual_cost); by = first)
            op = get(operating, y_idx, nothing)
            op === nothing && continue
            spend = @variable(model, base_name = "budget_op_y$(y_idx)")
            definition = AffExpr(0.0)
            add_to_expression!(definition, op, 1.0 / unit)
            add_to_expression!(definition, spend, -1.0)
            @constraint(model, definition == 0.0, base_name = "budget_op_y$(y_idx)")
            add_to_expression!(cost, spend)
        end
    end
    for (y_idx, cost) in sort(collect(annual_cost); by = first)
        # The years planned before the first modelled one have their row, and
        # its slack, only where a build is paid in them
        label = budget_row_name(y_idx)
        y_idx >= 1 || (vars.slack_budget[y_idx] = @variable(model,
            lower_bound = 0, base_name = "slack_" * label))
        @constraint(model,
            cost <= budget_left(input, y_idx) / unit + vars.slack_budget[y_idx],
            base_name = label
        )
    end
    model.ext[:budget_cost] = annual_cost
    return nothing
end

"""
    budget_row_name(y_idx) -> String

The name of a year's budget row; a year planned before the first modelled
one is named by how many years before it is.
"""
budget_row_name(y_idx::Int) =
    y_idx >= 1 ? "budget_y$(y_idx)" : "budget_y1_before$(1 - y_idx)"

"""
    budget_left(input, y_idx) -> Float64

The annual budget of year `y_idx` (\$): `max_annual_investment`; of a year
planned before the first modelled one (0 the last, -1 the one before it),
what it left (`budget_left_before`).
"""
function budget_left(input::MasterProblemInput, y_idx::Int)
    y_idx >= 1 && return input.max_annual_investment
    k = length(input.budget_left_before) + y_idx
    return k >= 1 ? input.budget_left_before[k] : input.max_annual_investment
end

"""
    year_day_spend(model, ps_vars, input, hours, scale, weight, tech_output,
                   tech_spend, fuel_day) -> AffExpr

A representative day's (or TSAM period's) money scaled to the year: its
`day_operating_spend` × `scale` (step length × the days it stands for) and
its fuel block's `master_fuel_day_spend` × `weight` (already per day).
"""
function year_day_spend(model::Model, ps_vars::PowerSystemVariables,
                        input::MasterProblemInput, hours::Int, scale::Float64,
                        weight::Float64, tech_output, tech_spend, fuel_day::AffExpr)
    spend = AffExpr(0.0)
    add_to_expression!(spend,
        day_operating_spend(ps_vars, input, hours; tech_output, tech_spend), scale)
    add_to_expression!(spend, master_fuel_day_spend(model, input, fuel_day), weight)
    return spend
end

"""
    record_year_operating_cost!(model, scenario_idx, y_idx, day_spends)

Keep the year's representative-day (or TSAM-period) operating money, each
day's `year_day_spend`, on the model (`model.ext[:year_operating_cost]`, by
(scenario, year)) for the `budget_scope: total` budget
(`budget_operating_cost`).
"""
function record_year_operating_cost!(model::Model, scenario_idx::Int, y_idx::Int,
                                     day_costs::AbstractVector)
    total = AffExpr(0.0)
    foreach(c -> add_to_expression!(total, c), day_costs)
    get!(() -> Dict{Tuple{Int,Int}, AffExpr}(), model.ext,
         :year_operating_cost)[(scenario_idx, y_idx)] = total
    return nothing
end

"""
    budget_operating_cost(model, vars, input; scenarios=nothing) -> Dict{Int, AffExpr}

Each year's operating money, for the `budget_scope: total` budget
(`add_budget_constraints!`): what the representative days (or TSAM periods)
spend, scaled to the year (`year_day_spend`: fuel, maintenance, start-ups,
converter and line-flow costs, the fuel block's fuel bought and transported
and electrolyzer costs), plus the year's asset costs (`build_annual_asset_cost`:
fixed O&M, life extension, decommissioning). Modelling penalties (unserved
energy, reserve, inertia and N-1 shortfalls, curtailment, RE shortfall, SOC
and spillage, fuel shortfall, slacks), battery degradation and the CO2 price
and CO2-budget violations (a carbon price is a transfer to the state) are
not in it. With stochastic `scenarios`, each scenario's money (its own
multipliers) weighted by its probability.
"""
function budget_operating_cost(model::Model, vars::MasterProblemVariables,
                               input::MasterProblemInput;
                               scenarios = nothing)
    recorded = get(model.ext, :year_operating_cost, Dict{Tuple{Int,Int}, AffExpr}())
    out = Dict{Int, AffExpr}()
    cases = scenarios === nothing ? [(0, 1.0, nothing)] :
        [(k, sc.probability, sc.multipliers) for (k, sc) in enumerate(scenarios)]
    for y_idx in eachindex(input.years), (k, prob, mult) in cases
        cost = get!(out, y_idx, AffExpr(0.0))
        add_to_expression!(cost, build_annual_asset_cost(vars, input, y_idx; mult = mult), prob)
        day = get(recorded, (k, y_idx), nothing)
        day === nothing || add_to_expression!(cost, day, prob)
    end
    return out
end

"""
    add_retirement_cascade_constraints!(model, vars, input)

Add cascade constraints ensuring life extension capacity can only decrease over time.
Once a unit begins retirement, it cannot reverse the decision in later years.
"""
function add_retirement_cascade_constraints!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput
)
    num_years = length(input.years)
    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    n_buses = input.network.num_buses

    for y_idx in 2:num_years
        # Generator life extension cascade: can only decrease over time
        for g in 1:n_gen
            for n in 1:n_buses
                curr = vars.gen_life_extension[y_idx][g][n]
                prev = vars.gen_life_extension[y_idx - 1][g][n]
                if curr !== nothing && prev !== nothing
                    @constraint(model, curr <= prev,
                        base_name = "cascade_gen_g$(g)_n$(n)_y$(y_idx)")
                end
            end
        end

        # Battery life extension cascade
        for bi in 1:n_bat
            for n in 1:n_buses
                curr = vars.bat_life_extension[y_idx][bi][n]
                prev = vars.bat_life_extension[y_idx - 1][bi][n]
                if curr !== nothing && prev !== nothing
                    @constraint(model, curr <= prev,
                        base_name = "cascade_bat_b$(bi)_n$(n)_y$(y_idx)")
                end
            end
        end
    end
end

"""
    master_systems(input) -> Vector{SystemNodeRange}

The systems an RE target holds for: `input.system_node_ranges` (one per
system of a merged run, each with its own target and increments; a NaN one
takes the input's), or one system over all buses with the input's.
"""
function master_systems(input::MasterProblemInput)
    isempty(input.system_node_ranges) && return [SystemNodeRange(
        "global", 1, input.network.num_buses, input.initial_re_penetration,
        input.target_re_penetration, input.min_re_increment, input.max_re_increment)]
    own(v, default) = isnan(v) ? default : v
    return [SystemNodeRange(r.name, r.first_bus, r.num_buses, r.initial_re,
                            own(r.target_re, input.target_re_penetration),
                            own(r.min_re_increment, input.min_re_increment),
                            own(r.max_re_increment, input.max_re_increment))
            for r in input.system_node_ranges]
end

"""
    system_node(input, s) -> Int

A node of system `s` (`master_systems`), whose penalties are the system's.
"""
system_node(input::MasterProblemInput, s::Int) =
    input.network.bus_to_node[master_systems(input)[s].first_bus]

"""
    system_day_demand(input, year_idx, start_hour, hours) -> Vector{Float64}

Demand of each system (`master_systems`) over a representative day or TSAM
period starting at master step `start_hour`: its buses' shares
(`demand_fraction`) of their node's demand, with the year's demand growth,
summed over the steps (MW × steps; the caller scales it to the year).
"""
function system_day_demand(input::MasterProblemInput, year_idx::Int,
                           start_hour::Int, hours::Int)
    D = input.base_demand
    rows = size(D, 1)
    growth = (1.0 + input.demand_growth)^(year_idx - 1)
    systems = master_systems(input)
    out = zeros(length(systems))
    for (s, sr) in enumerate(systems), b in sr.first_bus:(sr.first_bus + sr.num_buses - 1)
        node = input.network.bus_to_node[b]
        frac = input.network.buses[b].demand_fraction
        for t in 1:hours
            out[s] += D[rows > 0 ? mod1(start_hour + t - 1, rows) : 1, node] * frac
        end
    end
    return out .* growth
end

"""
    system_day_output(ps_vars, tech_output, input, hours, keep) -> Vector{AffExpr}

Output of each system (`master_systems`) over a representative day or TSAM
period, summed over its steps: its existing generators and candidate
technologies `u` with `keep(u)`, at the system's buses. Battery discharge is
not generation.

    system_day_renewable(…) = system_day_output(…, is_renewable_unit)
    system_day_generation(…) = system_day_output(…, all units)

are the numerator and, with the system's net imports
(`system_net_imports`), the denominator of the RE share
(`is_renewable_unit`), as the dispatch has them.
"""
function system_day_output(ps_vars::PowerSystemVariables, tech_output,
                           input::MasterProblemInput, hours::Int, keep)
    systems = master_systems(input)
    out = [AffExpr(0.0) for _ in systems]
    for (s, sr) in enumerate(systems)
        buses = sr.first_bus:(sr.first_bus + sr.num_buses - 1)
        for (g, gen) in enumerate(input.generators)
            keep(gen) || continue
            for b in ps_vars.buses_of_gen[g]
                b in buses || continue
                for t in 1:hours
                    add_to_expression!(out[s], ps_vars.gen_output[g, b, t])
                end
            end
        end
        tech_output === nothing && continue
        for (tc, tech) in enumerate(input.technologies)
            keep(tech) || continue
            for b in buses, t in 1:hours
                add_to_expression!(out[s], tech_output[tc, b, t])
            end
        end
    end
    return out
end

system_day_renewable(ps_vars::PowerSystemVariables, tech_output,
                     input::MasterProblemInput, hours::Int) =
    system_day_output(ps_vars, tech_output, input, hours, is_renewable_unit)

system_day_generation(ps_vars::PowerSystemVariables, tech_output,
                      input::MasterProblemInput, hours::Int) =
    system_day_output(ps_vars, tech_output, input, hours, _ -> true)

"""
    master_bus_systems(input) -> Vector{Int}

System (`master_systems`) of each bus; 0 for a bus outside every system.
"""
function master_bus_systems(input::MasterProblemInput)
    out = zeros(Int, input.network.num_buses)
    for (s, sr) in enumerate(master_systems(input))
        out[sr.first_bus:(sr.first_bus + sr.num_buses - 1)] .= s
    end
    return out
end

"""
    system_day_curtailment(ps_vars, tech_output, tech_cap, input, start_hour, hours)
        -> Vector{AffExpr}

Curtailment of each system (`master_systems`) over a representative day or
TSAM period starting at master step `start_hour`, summed over its steps
(MW × steps), as the curtailment limit counts it: that of the existing
variable renewables at its nodes (`add_curtailment_constraints!`) and of the
candidate variable renewable technologies at its buses, their capacity
`tech_cap(tc, b)` (a number or an expression) × availability less their
output.
"""
function system_day_curtailment(ps_vars::PowerSystemVariables, tech_output, tech_cap,
                                input::MasterProblemInput, start_hour::Int, hours::Int)
    sys = master_bus_systems(input)
    out = [AffExpr(0.0) for _ in master_systems(input)]
    node_sys = zeros(Int, input.network.num_nodes)
    for (b, n) in enumerate(input.network.bus_to_node)
        n <= length(node_sys) && sys[b] > 0 && (node_sys[n] = sys[b])
    end
    for n in eachindex(node_sys)
        node_sys[n] > 0 || continue
        for t in 1:hours
            add_to_expression!(out[node_sys[n]], node_hour_term(ps_vars.curtailment, n, t))
        end
    end
    tech_output === nothing && return out
    for (tc, tech) in enumerate(input.technologies)
        is_variable_renewable(tech, 1) || continue
        for b in 1:input.network.num_buses
            sys[b] > 0 || continue
            cap = tech_cap(tc, b)
            for t in 1:hours
                add_to_expression!(out[sys[b]],
                    tech_availability_at(tech, start_hour + t - 1, b), cap)
                add_to_expression!(out[sys[b]], -1.0, tech_output[tc, b, t])
            end
        end
    end
    return out
end

"""
    CurtailmentYear()

A year's representative days or TSAM periods for its curtailment limit
(`add_curtailment_limit!`): per period (`add_period_curtailment!`) the
curtailment (`system_day_curtailment`), renewable generation
(`system_day_renewable`) and the curtailment the RE growth cap forces
(`re_cap_exempt_energy`) of each system (MW × steps), and the period's
`scale` (the year its steps stand for: the step length × the days of the
year the day or TSAM period stands for).
"""
struct CurtailmentYear
    periods::Vector{Tuple{Vector{AffExpr}, Vector{AffExpr}, Vector{Float64}, Float64}}
end
CurtailmentYear() =
    CurtailmentYear(Tuple{Vector{AffExpr}, Vector{AffExpr}, Vector{Float64}, Float64}[])

add_period_curtailment!(year::CurtailmentYear, curt::Vector{AffExpr}, re::Vector{AffExpr},
                        exempt::Vector{Float64}, scale::Float64) =
    push!(year.periods, (curt, re, exempt, scale))

"""
    curtailment_year_sums(year) -> (curt, re, exempt, smax)

Each system's curtailment, renewable generation and exemption over the
periods of `year`, each period × its scale over the largest one `smax`:
the year's (MWh/year) / `smax`. Representative days all stand for as many
days, so for them it is the plain sum over the days.
"""
function curtailment_year_sums(year::CurtailmentYear)
    isempty(year.periods) && return (AffExpr[], AffExpr[], Float64[], 1.0)
    smax = maximum(p[4] for p in year.periods)
    n = length(year.periods[1][1])
    curt = [AffExpr(0.0) for _ in 1:n]
    re = [AffExpr(0.0) for _ in 1:n]
    exempt = zeros(n)
    for (c, r, e, w) in year.periods, s in 1:n
        add_to_expression!(curt[s], c[s], w / smax)
        add_to_expression!(re[s], r[s], w / smax)
        exempt[s] += e[s] * w / smax
    end
    return curt, re, exempt, smax
end

# A year curtails above a system's limit when its excess passes
# CURTAILMENT_LIMIT_ATOL (MWh/year) + CURTAILMENT_LIMIT_RTOL × the system's
# renewable generation of the year (`curtailment_tolerance`): solver
# tolerances leave a few MWh/year on a limit of TWh/year
const CURTAILMENT_LIMIT_RTOL = 1e-6
const CURTAILMENT_LIMIT_ATOL = 1e-3

"""
    curtailment_tolerance(re) -> Float64

Curtailment (MWh/year) above a system's limit that still counts as within
it, for its renewable generation `re` (MWh/year): `CURTAILMENT_LIMIT_ATOL` +
`CURTAILMENT_LIMIT_RTOL` × `re`.
"""
curtailment_tolerance(re::Real) = CURTAILMENT_LIMIT_ATOL + CURTAILMENT_LIMIT_RTOL * max(re, 0.0)

# MWh per unit of the allowance some of a year's periods take from the rest
# of the year in their curtailment limit (`add_curtailment_limit!`'s `share`)
const CURTAILMENT_SHARE_UNIT = 1.0e3

"""
Floor of the price (\$ per MWh/year) of curtailment above a master's annual
curtailment limit (`curtailment_excess_penalty`).
"""
const CURTAILMENT_EXCESS_PENALTY = 1.0e4

"""
How many times the dearest per-MWh price the curtailment excess must beat
(`curtailment_excess_penalty`): 100, the floor's margin over the default RE
shortfall price.
"""
const CURTAILMENT_EXCESS_FACTOR = 100.0

"""
    curtailment_excess_penalty(input, n=1) -> Float64

Price (\$ per MWh/year) of curtailment above a master's annual curtailment
limit (`add_curtailment_limit!`): `CURTAILMENT_EXCESS_PENALTY` (10⁴ \$/MWh),
and at least `CURTAILMENT_EXCESS_FACTOR` × the RE shortfall price
(`re_shortfall_penalty`) and the curtailment cost, with a stochastic
scenario's multipliers. A fixed price was beaten by a shortfall price above
it: the master then curtailed above the limit to meet its RE target. Well
above them and what avoiding a MWh of curtailment usually costs (the
limit's dual), the master pays it only where nothing else can hold the
limit. `n`: a node of the system whose prices apply.
"""
curtailment_excess_penalty(input::MasterProblemInput, n::Int = 1) =
    max(CURTAILMENT_EXCESS_PENALTY,
        CURTAILMENT_EXCESS_FACTOR * max(re_shortfall_penalty(input, n),
            node_penalty(input, :curtailment_cost, input.curtailment_cost, n)))

"""
    curtailment_ratio(input, system::SystemNodeRange) -> Float64

The system's `max_curtailment_ratio`; 1 and above is no limit.
"""
curtailment_ratio(input::MasterProblemInput, system::SystemNodeRange) =
    node_penalty(input, :max_curtailment_ratio, input.max_curtailment_ratio,
                 input.network.bus_to_node[system.first_bus])

"""
    limits_curtailment(input) -> Bool

Whether any system has an annual curtailment limit.
"""
limits_curtailment(input::MasterProblemInput) =
    any(curtailment_ratio(input, s) < 1.0 for s in master_systems(input))

"""
    add_curtailment_limit!(model, input, year, y_idx; scenario_idx=0) -> AffExpr

The curtailment limit (CURT-1) of year `y_idx`, per system: its curtailment
of existing and candidate variable renewables over the year is at most
`max_curtailment_ratio` × its renewable generation over the year, plus what
the RE growth cap forces it to curtail (RE-3c, `re_cap_exempt_energy`), plus
an excess `Z_σ` (MWh/year) priced at `curtailment_excess_penalty`:

    Σ_p w_p C_σ,p ≤ κ × Σ_p w_p E_σ,p + Σ_p w_p X_σ,p + Z_σ  (max_curtailment_s{σ}_y{y})

over the year's representative days or TSAM periods `p` with weights `w_p`
(`year`, `curtailment_year_sums`: divided by the largest weight). Single
days may curtail more. The excess keeps a master feasible when existing
renewables must curtail more than the limit allows; `optimize_master!` warns
about any (`warn_curtailment_excess`). Only a system with renewable
generation to measure it on has one, and none when
`max_curtailment_ratio` ≥ 1. Returns the excess's cost, an operating cost
of the year.

`share`: `year` holds some of the year's periods only (a day subproblem of
the Benders decomposition), and `share(σ)` is the variable of the allowance
(GWh/year, `CURTAILMENT_SHARE_UNIT`) these periods take from the year's
other ones, added to the right-hand side, or nothing for a system whose
limit is not shared out. The rows of all the year's periods then add up to
the row above, with the sum of their excesses for `Z_σ`.
"""
function add_curtailment_limit!(model::Model, input::MasterProblemInput,
                                year::CurtailmentYear, y_idx::Int; scenario_idx::Int = 0,
                                share = nothing)
    cost = AffExpr(0.0)
    limits_curtailment(input) || return cost
    curt, re, exempt, smax = curtailment_year_sums(year)
    tag = scenario_idx > 0 ? "_sc$(scenario_idx)" : ""
    record = get!(() -> CurtailmentExcess[], model.ext, :curtailment_excess)
    systems = master_systems(input)
    for s in eachindex(curt)
        ratio = curtailment_ratio(input, systems[s])
        ratio >= 1.0 && continue
        moved = share === nothing ? nothing : share(s)
        # Some of the year's periods hold their share of the limit whatever
        # they generate: the year's other periods have the rest of it
        isempty(re[s].terms) && moved === nothing && continue
        price = curtailment_excess_penalty(input, system_node(input, s))
        excess = @variable(model, lower_bound = 0,
            base_name = "curtailment_excess$(tag)_s$(s)_y$(y_idx)")
        allowed = ratio * re[s] + exempt[s] + excess / smax
        moved === nothing ||
            add_to_expression!(allowed, CURTAILMENT_SHARE_UNIT / smax, moved)
        @constraint(model, curt[s] <= allowed,
            base_name = "max_curtailment$(tag)_s$(s)_y$(y_idx)")
        add_to_expression!(cost, price, excess)
        push!(record, CurtailmentExcess(scenario_idx, systems[s].name, input.years[y_idx],
                                        ratio, excess, re[s], smax, price))
    end
    return cost
end

# A system-year's curtailment above its limit (`add_curtailment_limit!`):
# scenario (0 outside a stochastic master), system name, year, the limit's
# ratio, the excess (MWh/year), the renewable generation (MWh/year / smax)
# and the excess's price ($/MWh, curtailment_excess_penalty)
struct CurtailmentExcess
    scenario::Int
    system::String
    year::Int
    ratio::Float64
    excess::VariableRef
    re::AffExpr
    smax::Float64
    price::Float64
end

# One entry of `curtailment_excess`
const CurtailmentExcessEntry = NamedTuple{
    (:scenario, :system, :year, :ratio, :excess_mwh, :re_mwh, :price),
    Tuple{Int, String, Int, Float64, Float64, Float64, Float64}}

"""
    curtailment_excess(model) -> Vector{CurtailmentExcessEntry}

Curtailment above the annual limit in a solved master
(`add_curtailment_limit!`): per scenario (0 outside a stochastic master),
system and year whose excess passes the limit's tolerance
(`curtailment_tolerance` of its renewable generation), the system's name,
the year, the limit's ratio, the excess and the renewable generation
(MWh/year), and the excess's price (\$/MWh, `curtailment_excess_penalty`).
"""
function curtailment_excess(model::Model)
    out = CurtailmentExcessEntry[]
    has_values(model) || return out
    for e in get(model.ext, :curtailment_excess, CurtailmentExcess[])
        z = value(e.excess)
        re_mwh = value(e.re) * e.smax
        z > curtailment_tolerance(re_mwh) || continue
        push!(out, (scenario = e.scenario, system = e.system, year = e.year,
                    ratio = e.ratio, excess_mwh = z, re_mwh = re_mwh, price = e.price))
    end
    return out
end

"""
    curtailment_excess_mwh(model) -> Float64

Total curtailment (MWh/year, over systems, years and scenarios) a solved
master puts above its annual limits (`curtailment_excess`); 0 within them.
"""
curtailment_excess_mwh(model::Model) =
    sum(e.excess_mwh for e in curtailment_excess(model); init = 0.0)

"""
    excess_grew(before, after) -> Bool

Whether a re-solve curtails more above the annual limits (`after`, MWh/year)
than the plan before it (`before`), beyond the solver's noise.
"""
excess_grew(before::Real, after::Real) = after > before * (1 + 1e-6) + 1e-3

"""
    warn_curtailment_excess(model)
    warn_curtailment_excess(entries)

A warning for each system and year of a solved master that curtails more
than its annual limit allows (`curtailment_excess`, or its `entries`: those
of the subproblems of a Benders run, `benders_year_excess`), with the excess and the
renewable generation the limit is measured on.
"""
warn_curtailment_excess(model::Model) = warn_curtailment_excess(curtailment_excess(model))

function warn_curtailment_excess(entries::AbstractVector)
    for e in entries
        sc = e.scenario > 0 ? ", scenario $(e.scenario)" : ""
        @warn "Master problem: system $(e.system), year $(e.year)$(sc) curtails " *
              "$(round(e.excess_mwh / 1e3; sigdigits = 4)) GWh/yr above its annual " *
              "curtailment limit (max_curtailment_ratio = $(e.ratio) of " *
              "$(round(e.re_mwh / 1e3; sigdigits = 4)) GWh/yr of renewable " *
              "generation), at $(round(Int, e.price)) \$/MWh: " *
              "the plan could not keep within it"
    end
    return
end

"""
    hold_curtailment_excess!(model)

Bound each curtailment excess of a solved master (`add_curtailment_limit!`)
by its value plus the limit's tolerance (`curtailment_tolerance`). MGA and
SPORES explore their alternatives under this: they curtail above a limit
only as far as the cost-optimal plan has to, as under a hard limit, rather
than buy curtailment above it with the cost slack.
"""
function hold_curtailment_excess!(model::Model)
    excess = get(model.ext, :curtailment_excess, CurtailmentExcess[])
    # Every value is read before the first bound is set: a change to the
    # model discards its solution (OptimizeNotCalled on the next value).
    bounds = [max(value(e.excess), 0.0) + curtailment_tolerance(value(e.re) * e.smax)
              for e in excess]
    for (e, ub) in zip(excess, bounds)
        set_upper_bound(e.excess, ub)
    end
    return
end

"""
    re_shortfall_penalty(input, n=1) -> Float64

Price of a MWh of renewable energy missing from an RE target: the
configured `fre_penetration_loss_penalty` (`penalties.fre_penetration_loss`,
a stochastic scenario's × `penalty_fre_penetration`), or the dispatch's
default (`DEFAULT_RE_SHORTFALL_PENALTY`) when it is not positive. `n`: a node
of the system that misses its target.
"""
re_shortfall_penalty(input::MasterProblemInput, n::Int = 1) =
    re_shortfall_penalty(node_penalty(input, :fre_penetration_loss,
                                      input.fre_penetration_loss_penalty, n))

"""
    re_cap_penalty(input, n=1) -> Float64

Price of a MWh of renewable energy a system uses above its growth cap
(`add_re_growth_cap!`): the value of lost load (`loss_of_load_penalty`), and
at least the RE shortfall price (`re_shortfall_penalty`). Renewable energy
above the cap costs as much as load shed, so the master curtails it
instead (existing renewables beyond the curtailment limit,
`re_cap_exemption`); the slack only keeps the master feasible where
renewable output cannot be curtailed (a reservoir's minimum release, say).
"""
re_cap_penalty(input::MasterProblemInput, n::Int = 1) =
    max(node_penalty(input, :loss_of_load, input.loss_of_load_penalty, n),
        re_shortfall_penalty(input, n))

"""
    re_share_anchor(input, s) -> Float64

Renewable generation over demand of system `s` in the year before the
first modelled year, from which year 1's growth cap is measured:
`input.re_share_anchor[s]` when given (a myopic year: what the previous
year achieved), otherwise the system's initial share (usable renewable
energy over demand); clamped to [0, 1].
"""
function re_share_anchor(input::MasterProblemInput, s::Int)
    a = s <= length(input.re_share_anchor) ? input.re_share_anchor[s] :
        master_systems(input)[s].initial_re
    return clamp(Float64(a), 0.0, 1.0)
end

"""
    re_increment_floor(initial_re, min_inc, y_idx, highest = 0.0) -> Float64

Least RE share the minimum increment asks of year `y_idx` (RE-3):
`initial_re + y_idx × min_inc`, with `initial_re` clamped to [0, 1], up to
the `highest` target of the system: an increment leads to a target, it does
not ask for more. Without a target (0) it stops at 100 %; without a minimum
increment it is 0.
"""
function re_increment_floor(initial_re::Real, min_inc::Real, y_idx::Int, highest::Real = 0.0)
    min_inc > 0 || return 0.0
    return min(clamp(Float64(initial_re), 0.0, 1.0) + y_idx * Float64(min_inc),
               highest > 0 ? Float64(highest) : 1.0)
end

"""
    existing_vre_available(input, y_idx, start_hour, hours) -> Vector{Float64}

Energy (MW × steps) the existing variable renewables (`is_variable_renewable`)
of each system (`master_systems`) can produce over a representative day or
TSAM period starting at master step `start_hour`: the power they have in
service in year `y_idx` within their lifetime (rated × degradation, as the
day model) × availability × scheduled outages. Life-extended units and candidate technologies
are investment decisions and do not count.
"""
function existing_vre_available(input::MasterProblemInput, y_idx::Int,
                                start_hour::Int, hours::Int)
    systems = master_systems(input)
    out = zeros(length(systems))
    for (s, sr) in enumerate(systems), (g, gen) in enumerate(input.generators)
        gen.type == "Renewable" || continue
        rows = size(gen.availability, 1)
        for b in sr.first_bus:(sr.first_bus + sr.num_buses - 1)
            b <= length(gen.rated_power) && gen.rated_power[b] > 0 || continue
            is_variable_renewable(gen, b) || continue
            age = gen.initial_age[b] + (y_idx - 1)
            in_lifetime(age, gen.life_time[b]) || continue
            power = gen.rated_power[b] * (1.0 - gen.degradation_rate[b])^age
            node = input.network.bus_to_node[b]
            for t in 1:hours
                h = start_hour + t - 1
                avail = rows == 0 ? share_in_service(gen.availability, b) :
                        gen.availability[mod1(h, rows), b]
                out[s] += power * avail *
                          master_outage_factor(input.gen_outage_factors, g, node, h)
            end
        end
    end
    return out
end

"""
    re_cap_exemption(input, targets, y_idx, periods, prev_floor) -> (θ, floor)

Curtailment the RE growth cap forces on existing renewables (round 24).
When a system's existing variable renewables, curtailed at most
`max_curtailment_ratio`, would give it a higher RE share than its growth cap
allows, the excess is curtailed: it does not count toward the share and pays
`curtailment_cost` like any curtailment, but not the curtailment limit
(`re_cap_exempt_energy`). Without this the excess could only go to the
cap's slack at the value of lost load (`re_cap_penalty`). Building
renewables above the cap still does not pay: only the existing units'
energy is exempt.

`periods` are the year's representative days (or TSAM periods) as
`(start_hour, hours, scale)`, `scale` taking a step to the year. With `A`
the existing variable renewables' available energy and `D` the demand of
system `s` over them, both scaled to the year (the cap's base), and `k` the
cap's estimate (the previous year's share plus `max_re_increment`, at most
1), the system may curtail beyond the limit the share

    θ[s] = max(0, 1 − (1 + max_curtailment_ratio) × k × D / A)

of each period's available energy, so that the existing units can be held
at the cap. The previous year's share is `re_share_anchor` in year 1 (a
myopic year: the share last year achieved); later, the higher of the
year's target (`targets`) and `prev_floor[s]`, the least
share its existing renewables left it, `min(A / ((1 + ratio) × D), k)`,
returned as `floor` for the next year. θ is 0 without a growth cap
(`max_re_increment` ≥ 1) or curtailment limit (`max_curtailment_ratio` ≥ 1).
"""
function re_cap_exemption(input::MasterProblemInput,
                          targets::Dict{Tuple{Int,Int}, Float64}, y_idx::Int,
                          periods, prev_floor)
    systems = master_systems(input)
    n_sys = length(systems)
    avail = zeros(n_sys)
    demand = zeros(n_sys)
    for (start_hour, hours, scale) in periods
        hours >= 1 || continue
        avail .+= scale .* existing_vre_available(input, y_idx, start_hour, hours)
        demand .+= scale .* system_day_demand(input, y_idx, start_hour, hours)
    end
    θ = zeros(n_sys)
    floor = zeros(n_sys)
    for s in 1:n_sys
        ratio = curtailment_ratio(input, systems[s])
        max_inc = systems[s].max_re_increment
        active = max_inc < 1.0 && ratio < 1.0
        prev = prev_floor === nothing || y_idx == 1 ? re_share_anchor(input, s) :
            max(targets[(s, y_idx - 1)], prev_floor[s])
        k = min(prev + max(max_inc, 0.0), 1.0)
        demand[s] > 0 || continue
        floor[s] = min(avail[s] / ((1.0 + max(ratio, 0.0)) * demand[s]), k)
        if active && avail[s] > 0
            θ[s] = max(0.0, 1.0 - (1.0 + ratio) * k * demand[s] / avail[s])
        end
    end
    return θ, floor
end

"""
    re_cap_exempt_energy(input, θ, y_idx, start_hour, hours) -> Vector{Float64}

The curtailment the RE growth cap forces on a representative day or TSAM
period (`re_cap_exemption`), per system: `θ[s]` × the energy its existing
variable renewables can produce over the period (`existing_vre_available`,
MW × steps). The year's curtailment limit allows it on top of
`max_curtailment_ratio` (`add_curtailment_limit!`); the curtailment itself
pays `curtailment_cost` as any.
"""
function re_cap_exempt_energy(input::MasterProblemInput, θ::Vector{Float64},
                              y_idx::Int, start_hour::Int, hours::Int)
    n_sys = length(master_systems(input))
    any(>(0.0), θ) || return zeros(n_sys)
    avail = existing_vre_available(input, y_idx, start_hour, hours)
    return [s <= length(θ) ? max(θ[s], 0.0) * avail[s] : 0.0 for s in 1:n_sys]
end

"""
    re_cap_prev_allowance(prev, demand) -> AffExpr

Renewable generation (MWh/year) the previous year's renewable share of
demand allows a system this year before the growth cap's increment
(`add_re_growth_cap!`), with `demand` this year's (MWh/year):

- `prev` a number, the share itself (year 1: `re_share_anchor`; a myopic
  year: last year's renewable generation over its demand): `prev × demand`;
- `prev = (E, D_prev)`, last year's renewable generation `E` (an expression,
  or `D_prev ×` a copy of `re_energy_ratio`) and demand: `E × demand /
  D_prev`.

Both are exact: the demand is data.
"""
re_cap_prev_allowance(prev::Real, demand::Float64) = Float64(prev) * demand
re_cap_prev_allowance(prev::Tuple, demand::Float64) = (demand / prev[2]) * prev[1]

"""
    add_re_growth_cap!(model, input, s, y_idx, energy, demand, allowance;
                       scenario_idx=0) -> AffExpr

Maximum annual increment (RE-3) of system `s`'s renewable generation
(`is_renewable_unit`) as a share of its demand in year `y_idx`. With
`energy` the system's renewable generation (MWh/year, after curtailment),
`demand` its demand (MWh/year) and `allowance` the renewable generation the
share of the year before allows (`re_cap_prev_allowance`):

    energy ≤ allowance + Δmax × demand + over        (re_max_increment)

The demand is data, as the base of GenX's energy share requirement and of
the renewable shares of PyPSA-Earth and Switch: on total generation, which
the model decides, energy burnt in the lines' loss relaxation raised the
cap, so the master lost energy it did not need to. `over` (MWh/year,
`slack_re_cap…`) is priced at `re_cap_penalty`; the returned cost goes with
the year's operating cost. Existing renewables above the cap are curtailed
instead, beyond the curtailment limit (`re_cap_exemption`), so the slack is
a last resort. Nothing when `max_re_increment` ≥ 1.

The row is written in GWh (`RE_CAP_ROW_UNIT`), and so is its slack; the
year's renewable generation, which sums every renewable day variable, is
its own variable `re_cap_energy` (GWh), defined by the row of that name
(`re_cap_energy = energy/10³`), and kept in `model.ext[:re_cap_energy]` for
the next year's allowance. In MWh the row summed two years' day variables
against a demand of ~10⁶ MWh: HiGHS's interior point (HiPO) stalled on a
26-year master with it. The feasible set and the optimum are the same.
"""
function add_re_growth_cap!(model::Model, input::MasterProblemInput, s::Int, y_idx::Int,
                            energy, demand::Real, allowance; scenario_idx::Int = 0)
    cost = AffExpr(0.0)
    max_inc = master_systems(input)[s].max_re_increment
    max_inc < 1.0 || return cost
    unit = RE_CAP_ROW_UNIT
    tag = scenario_idx > 0 ? "_sc$(scenario_idx)" : ""
    held = @variable(model, base_name = "re_cap_energy$(tag)_s$(s)_y$(y_idx)")
    definition = AffExpr(0.0)
    add_to_expression!(definition, energy, 1.0 / unit)
    add_to_expression!(definition, held, -1.0)
    @constraint(model, definition == 0.0, base_name = "re_cap_energy$(tag)_s$(s)_y$(y_idx)")
    get!(() -> Dict{Tuple{Int,Int,Int}, VariableRef}(), model.ext,
         :re_cap_energy)[(scenario_idx, s, y_idx)] = held
    over = @variable(model, lower_bound = 0, base_name = "slack_re_cap$(tag)_s$(s)_y$(y_idx)")
    row = AffExpr(0.0)
    add_to_expression!(row, held)
    add_to_expression!(row, allowance, -1.0 / unit)
    @constraint(model, row <= max_inc * demand / unit + over,
        base_name = "re_max_increment$(tag)_s$(s)_y$(y_idx)")
    get!(() -> Dict{Tuple{Int,Int,Int}, VariableRef}(), model.ext,
         :re_cap_slack)[(scenario_idx, s, y_idx)] = over
    add_to_expression!(cost, re_cap_penalty(input, system_node(input, s)) * unit, over)
    return cost
end

"""
    re_cap_held_energy(model, scenario_idx, s, y_idx) -> Union{AffExpr, Nothing}

System `s`'s renewable generation in year `y_idx` (MWh/year) as its growth
cap holds it, `RE_CAP_ROW_UNIT` × `re_cap_energy` (`add_re_growth_cap!`),
or nothing where that year has no cap. The next year's allowance reads it,
so its row holds one variable per year and not two years' day variables.
"""
function re_cap_held_energy(model::Model, scenario_idx::Int, s::Int, y_idx::Int)
    held = get(get(model.ext, :re_cap_energy, Dict{Tuple{Int,Int,Int}, VariableRef}()),
               (scenario_idx, s, y_idx), nothing)
    return held === nothing ? nothing : RE_CAP_ROW_UNIT * held
end

"""
    add_re_target_constraints!(model, vars, input, y_idx, targets, re_energy,
                               re_supply, re_demand; scenario_idx=0) -> AffExpr

Annual RE bounds of each system in year `y_idx`. With `re_energy[σ]` the
system's renewable generation, `re_supply[σ]` its total generation
(`system_day_generation`) and net imports (`system_net_imports`), and
`re_demand[σ]` its demand over the
representative days (or TSAM periods), each scaled to the year as its cost
is (MWh/year), and `slack_re_target[(scenario_idx, σ, y_idx)]` the renewable
energy missing (MWh/year):

    re_energy[σ] + slack ≥ targets[(σ, y)] × re_supply[σ]   (re_target)

the RE-1 target or the RE-3 minimum-increment floor, whichever is higher
(`calculate_target_ratios`), on the RE share (renewable over total
generation and net imports: at 100 % no fossil unit of a system on its own
runs); no row and no slack where that share is 0 (no target and no minimum
increment). And the growth cap on the renewable share of demand
(`add_re_growth_cap!`), measured from the same scenario's year before
(year 1: `re_share_anchor`; `re_cap_prev_allowance`). The target is annual: a sunny day may make up for
a cloudy one, as over a dispatch window. Returns the cost of the slacks
(`re_shortfall_penalty` and `re_cap_penalty` per MWh), which the caller adds
to the year's operating cost (discounted and, in a stochastic master,
weighted by the scenario's probability like it). The renewable generation,
the supply and the demand are kept in `model.ext[:master_re]` for the actual
share (`define_re_share!`, `master_re_shares`). A system without demand
gets no constraint.
"""
function add_re_target_constraints!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput,
    y_idx::Int,
    targets::Dict{Tuple{Int,Int}, Float64},
    re_energy::Vector{AffExpr},
    re_supply::Vector{AffExpr},
    re_demand::Vector{Float64};
    scenario_idx::Int = 0
)::AffExpr
    cost = AffExpr(0.0)
    record = get!(() -> Dict{Tuple{Int,Int,Int}, Tuple{AffExpr, AffExpr, Float64}}(),
                  model.ext, :master_re)
    for s in eachindex(master_systems(input))
        demand = re_demand[s]
        demand > 0 || continue
        add_to_expression!(cost, add_re_target_row!(model, vars, input, s, y_idx, targets,
            re_energy[s], re_supply[s]; scenario_idx))
        prev = get(record, (scenario_idx, s, y_idx - 1), nothing)
        # Last year's renewable generation as its own cap holds it, where it has one
        held = re_cap_held_energy(model, scenario_idx, s, y_idx - 1)
        allowance = re_cap_prev_allowance(
            prev === nothing ? re_share_anchor(input, s) :
                (something(held, prev[1]), prev[3]), demand)
        add_to_expression!(cost, add_re_growth_cap!(model, input, s, y_idx, re_energy[s],
                                                    demand, allowance; scenario_idx))
        record[(scenario_idx, s, y_idx)] = (re_energy[s], re_supply[s], demand)
    end
    return cost
end

"""
    add_re_target_row!(model, vars, input, s, y_idx, targets, energy, supply;
                       scenario_idx=0) -> AffExpr

The RE target row of system `s` in year `y_idx` (`add_re_target_constraints!`):
`energy + slack ≥ targets[(s, y_idx)] × supply`, with the slack kept in
`vars.slack_re_target`. A share of 0 asks nothing (no target, no minimum
increment): no row and no slack, as a policy that is switched off. Returns
the slack's cost (`re_shortfall_penalty` per MWh). The row holds every
generation variable of the year.
"""
function add_re_target_row!(model::Model, vars::MasterProblemVariables,
                            input::MasterProblemInput, s::Int, y_idx::Int,
                            targets::Dict{Tuple{Int,Int}, Float64},
                            energy::AffExpr, supply::AffExpr; scenario_idx::Int = 0)
    cost = AffExpr(0.0)
    required = targets[(s, y_idx)]
    required > 0 || return cost
    tag = scenario_idx > 0 ? "_sc$(scenario_idx)" : ""
    slack = @variable(model, lower_bound = 0, base_name = "slack_re$(tag)_s$(s)_y$(y_idx)")
    vars.slack_re_target[(scenario_idx, s, y_idx)] = slack
    @constraint(model, energy + slack >= required * supply,
        base_name = "re_target$(tag)_s$(s)_y$(y_idx)")
    add_to_expression!(cost,
        re_shortfall_penalty(input, system_node(input, s)), slack)
    return cost
end

"""
    define_re_share!(model, vars, input)

Define `re_energy_ratio[σ, y]` for each system and year from the
representative days / TSAM periods (`model.ext[:master_re]`): its renewable
generation over its demand, both scaled to the year; in a stochastic master
the probability-weighted generation over the weighted demand. It carries a
year's renewable generation to the next year's growth cap
(`re_cap_prev_allowance`, the Benders copies); the RE share itself is
renewable over total generation and net imports (`master_re_shares`). A
system-year without
demand gets 0, and so does every one in a master without representative
days, which has no operation.

The ratio is an expression of the day variables, not a variable with a
defining row: `demand × ratio == energy` put the year's demand (MWh, ~10⁷
for a national system) in the matrix next to the day weights, the widest
coefficient range of the master (round 36). The placeholder variables
`build_master_variables!` made are deleted.
"""
function define_re_share!(model::Model, vars::MasterProblemVariables,
                          input::MasterProblemInput)
    record = get(model.ext, :master_re,
                 Dict{Tuple{Int,Int,Int}, Tuple{AffExpr, AffExpr, Float64}}())
    scenarios = get(model.ext, :master_scenarios, nothing)
    energy = Dict{Tuple{Int,Int}, AffExpr}()
    demand = Dict{Tuple{Int,Int}, Float64}()
    for ((k, s, y), (e, _, d)) in record
        p = k == 0 || scenarios === nothing ? 1.0 : scenarios[k].probability
        add_to_expression!(get!(() -> AffExpr(0.0), energy, (s, y)), e, p)
        demand[(s, y)] = get(demand, (s, y), 0.0) + p * d
    end
    placeholders = VariableRef[]
    for key in collect(keys(vars.re_energy_ratio))
        v = vars.re_energy_ratio[key]
        v isa VariableRef && push!(placeholders, v)
        d = get(demand, key, 0.0)
        vars.re_energy_ratio[key] = d > 0 ? energy[key] / d : AffExpr(0.0)
    end
    isempty(placeholders) || delete(model, placeholders)
    return nothing
end

"""
    adequacy_peak_steps(input, y_idx, ni) -> Vector{Int}

Master steps (rows of `base_demand`) of year `y_idx` in the top 10 % of
node `ni`'s demand (at or above its 90th percentile): the peak period in
which the firm capacity of a dispatchable unit is its mean availability.
"""
function adequacy_peak_steps(input::MasterProblemInput, y_idx::Int, ni::Int)
    D = input.base_demand
    tpy = input.hours_per_year[y_idx] ÷ input.temporal_resolution_hours
    y0, y1 = (y_idx - 1) * tpy + 1, min(y_idx * tpy, size(D, 1))
    rows = y1 >= y0 ? (y0:y1) : (1:size(D, 1))
    isempty(rows) && return Int[]
    d = size(D, 2) >= ni ? D[rows, ni] : vec(maximum(D[rows, :], dims = 2))
    threshold = sort(d)[max(1, ceil(Int, 0.9 * length(d)))]
    return collect(rows)[d .>= threshold]
end

"""
    firm_capacity_credit(availability, b, peak_steps; variable) -> Float64

Share of a unit's capacity at bus `b` that counts as firm in the capacity
adequacy constraint: for a variable renewable (`variable`, see
`is_variable_renewable`), the minimum of its availability profile (its
capacity credit: 0 for solar); for any other unit (thermal, biomass,
reservoir hydro, storage), its mean availability over the node's peak
period `peak_steps` (`adequacy_peak_steps`), so derates, outages and
seasons the profile holds count, × its scheduled-outage factor `outage(t)`
at each peak step (`master_outage_factor`). Without a profile or outage, the
share of the unit in service despite the hazards (`share_in_service`), which
a profile holds already.
"""
function firm_capacity_credit(availability::AbstractMatrix, b::Int, peak_steps;
                              variable::Bool, outage = t -> 1.0)
    share = b > size(availability, 2) ? 1.0 : share_in_service(availability, b)
    (size(availability, 1) == 0 || b > size(availability, 2)) &&
        return isempty(peak_steps) || variable ? share :
               share * sum(outage(t) for t in peak_steps) / length(peak_steps)
    variable && return minimum(@view availability[:, b])
    isempty(peak_steps) && return share
    n = size(availability, 1)
    return sum(availability[mod1(t, n), b] * outage(t) for t in peak_steps) / length(peak_steps)
end

"""
    usable_energy_ratio(bat, b) -> Float64

Energy a battery (or battery technology) delivers at bus `b` from a full
charge, per MWh of its energy capacity: (soc_max − soc_min) × discharge
efficiency.
"""
usable_energy_ratio(bat::Union{BatteryConfig, BatteryTechnologyConfig}, b::Int)::Float64 =
    max(bat.soc_max[b] - bat.soc_min[b], 0.0) * bat.discharge_efficiency[b]

"""
    add_capacity_adequacy_constraints!(model, vars, input)

Add capacity adequacy constraints ensuring total capacity meets peak demand.

This is a simplified planning constraint that requires, per node:
  local_capacity + imports - exports >= peak_demand * reserve_margin

Capacity counts at its firm share (`firm_capacity_credit`): variable
renewables at their capacity credit, every other generator, technology and
storage unit at its mean availability over the node's peak period, which
holds the share of it in service despite the hazards. A battery (existing,
life-extended or built from a battery technology) counts at most the power
its usable energy sustains over the critical period, min(power, usable
energy / H) with H = `master_storage_firm_hours` and usable energy = energy
× (soc_max − soc_min) × discharge efficiency (`usable_energy_ratio`): a
short battery cannot carry a long low-renewable night at full power.

Imports between two nodes are limited to the transfer capacity between
their buses: the branches of the network the master's days use
(`corridor_capacities`: lines, or the links of the adjacency matrix, and
transformers) plus the cumulative transfer investment. A node may therefore
rely on a neighbour's surplus instead of building locally. Nodal peaks are
taken as coincident (conservative). With a slack variable to allow
infeasibility at a penalty cost.

With `input.planning_reserve = false` (the system's `planning_reserve`) the
master has no adequacy rule: no row and no shortfall variable. Its
representative and critical days still serve the demand.

The limit was read from the adjacency matrix, which holds the lines only: a
transformer between buses of two nodes carried power in the plan's days and
counted for nothing here, so the node behind it paid the shortfall or the
plan built transfer capacity it did not need.
"""
function add_capacity_adequacy_constraints!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput
)
    input.planning_reserve || return nothing
    num_years = length(input.years)
    n_buses = input.network.num_buses
    n_gen = length(input.generators)
    n_bat = length(input.batteries)

    # Reserve margin (require extra capacity above peak, configurable)
    reserve_margin = input.reserve_margin
    # Hours a battery must sustain its output to count as firm
    firm_h = n_bat + length(input.battery_technologies) > 0 ?
        master_storage_firm_hours(input) : DEFAULT_STORAGE_FIRM_HOURS

    n_nodes = input.network.num_nodes
    b2n = input.network.bus_to_node
    # MW of the existing branches between two buses, as in the master's days
    branch_capacity = corridor_capacities(input.network)
    existing(i, j) = get(branch_capacity, minmax(i, j), 0.0)
    # Node pairs joined by existing branches or by a transfer-investment option
    node_pairs = Set{Tuple{Int,Int}}()
    for i in 1:n_buses, j in 1:n_buses
        m, n = b2n[i], b2n[j]
        m == n && continue
        if existing(i, j) > 0 ||
           any(corridor_investment(inv, i, j) !== nothing for inv in values(vars.transfer_investment))
            push!(node_pairs, (m, n))
        end
    end

    # Calculate peak demand for each year at each node
    for y_idx in 1:num_years
        node_capacity = Dict{Int, AffExpr}()
        node_peak = Dict{Int, Float64}()
        # Get year-specific demand slice (with demand growth)
        growth_factor = (1.0 + input.demand_growth)^(y_idx - 1)
        timesteps_per_year_y = input.hours_per_year[y_idx] ÷ input.temporal_resolution_hours
        year_start = (y_idx - 1) * timesteps_per_year_y + 1
        year_end = min(y_idx * timesteps_per_year_y, size(input.base_demand, 1))

        # Battery technology investments: the power built and in service at
        # each site, firm up to its usable energy over the firm hours:
        # firm ≤ power, firm ≤ usable energy / H
        bat_tech_firm = Dict{Tuple{Int,Int}, VariableRef}()
        year_tech_sites = tech_sites_in_year(vars, input, y_idx)
        year_bat_tech_sites = bat_tech_sites_in_year(vars, input, y_idx)
        for (bt, btech) in enumerate(input.battery_technologies),
                (s, site) in enumerate(year_bat_tech_sites[bt])
            firm = @variable(model, lower_bound = 0,
                base_name = "bat_tech_firm_y$(y_idx)_bt$(bt)_n$(site.node)")
            @constraint(model, firm <= bat_tech_site_power(vars, input, bt, s, y_idx),
                base_name = "bat_tech_firm_power_y$(y_idx)_bt$(bt)_n$(site.node)")
            @constraint(model, firm_h * firm <=
                site_value(b -> usable_energy_ratio(btech, b), site) *
                    bat_tech_site_energy(vars, input, bt, s, y_idx),
                base_name = "bat_tech_firm_energy_y$(y_idx)_bt$(bt)_n$(site.node)")
            bat_tech_firm[(bt, s)] = firm
        end

        # Capacity adequacy per NODE (aggregate all buses on same node)
        # Generators on different buses of the same node can serve demand
        # on any bus via internal transmission lines
        for ni in 1:input.network.num_nodes
            # Peak demand for this node
            if size(input.base_demand, 2) >= ni && year_end >= year_start
                peak_demand = maximum(input.base_demand[year_start:year_end, ni]) * growth_factor * reserve_margin
            elseif size(input.base_demand, 2) >= ni
                peak_demand = maximum(input.base_demand[:, ni]) * growth_factor * reserve_margin
            else
                peak_demand = maximum(input.base_demand) * growth_factor * reserve_margin
            end

            # Build cumulative capacity expression across ALL buses on this node
            total_capacity = AffExpr(0.0)
            peak = adequacy_peak_steps(input, y_idx, ni)

            for n in 1:n_buses
                # Skip buses not on this node
                input.network.bus_to_node[n] != ni && continue

                # Generator capacity: unified retirement with degradation,
                # at its firm share (firm_capacity_credit)
                for g in 1:n_gen
                    gen = input.generators[g]
                    rated_power = gen.rated_power[n]
                    lifetime = gen.life_time[n]
                    initial_age = gen.initial_age[n]
                    age_at_year = initial_age + y_idx - 1
                    degradation_rate = gen.degradation_rate[n]

                    capacity_credit = firm_capacity_credit(gen.availability, n, peak;
                        variable = is_variable_renewable(gen, n),
                        outage = t -> master_outage_factor(input.gen_outage_factors, g, ni, t))

                    # Existing: active within its lifetime, with degradation
                    if in_lifetime(age_at_year, lifetime) && rated_power > 0
                        deg_factor = (1.0 - degradation_rate) ^ age_at_year
                        add_to_expression!(total_capacity, rated_power * deg_factor * capacity_credit)
                    elseif rated_power > 0
                        # Past lifetime: capacity from life extension variable (if any)
                        life_ext_var = vars.gen_life_extension[y_idx][g][n]
                        if life_ext_var !== nothing
                            add_to_expression!(total_capacity, life_ext_var, capacity_credit)
                        end
                    end

                end

                # Battery power in service (degraded, life-extended; existing
                # only), firm up to its usable energy over the firm hours
                for b in 1:n_bat
                    bat = input.batteries[b]
                    base_power = bat.max_discharge_power[n]

                    credit = firm_capacity_credit(bat.availability, n, peak; variable = false,
                        outage = t -> master_outage_factor(input.bat_outage_factors, b, 0, t))
                    # Firm share of its power: min(1, usable energy / H / power);
                    # degradation and life extension keep its energy-to-power ratio
                    firm_share = base_power > 0 ? min(1.0,
                        usable_energy_ratio(bat, n) * bat.capacity[n] / base_power / firm_h) : 0.0
                    base_power > 0 && add_to_expression!(total_capacity,
                        battery_power_in_service(vars, bat, b, n, y_idx), firm_share * credit)
                end

            end

            # Technology investments: the capacity in service of each site
            # (degraded), the share at this node's buses at their firm share
            for (t, tech) in enumerate(input.technologies),
                    (s, site) in enumerate(year_tech_sites[t])
                credit = 0.0
                for (n, w) in zip(site.buses, site.shares)
                    b2n[n] == ni || continue
                    credit += w * firm_capacity_credit(tech.availability, n, peak;
                        variable = is_variable_renewable(tech, n))
                end
                credit == 0 || add_to_expression!(total_capacity, credit,
                    tech_site_capacity(vars, input, t, s, y_idx; state = false))
            end

            # Battery technology investments: the site's firm power
            # (`bat_tech_firm`), the share at this node's buses
            for (bt, btech) in enumerate(input.battery_technologies),
                    (s, site) in enumerate(year_bat_tech_sites[bt])
                credit = 0.0
                for (n, w) in zip(site.buses, site.shares)
                    b2n[n] == ni || continue
                    credit += w * firm_capacity_credit(btech.availability, n, peak;
                        variable = false)
                end
                credit == 0 || add_to_expression!(total_capacity, credit, bat_tech_firm[(bt, s)])
            end

            node_capacity[ni] = total_capacity
            node_peak[ni] = peak_demand
        end

        # Peak-hour transfers: bounded by the inter-node transfer capacity
        imports = Dict{Tuple{Int,Int}, VariableRef}()
        for (m, n) in node_pairs
            cap = AffExpr(0.0)
            for i in 1:n_buses, j in 1:n_buses
                (b2n[i] == m && b2n[j] == n) || continue
                add_to_expression!(cap, existing(i, j))
                for y in 1:vars.years_per_inv_period:y_idx
                    haskey(vars.transfer_investment, y) || continue
                    built = corridor_investment(vars.transfer_investment[y], i, j)
                    built === nothing || add_to_expression!(cap, built)
                end
            end
            # Nothing joins them yet: a candidate corridor being built
            isempty(cap.terms) && cap.constant <= 0 && continue
            imports[(m, n)] = @variable(model, lower_bound = 0,
                base_name = "cap_import_y$(y_idx)_$(m)_$(n)")
            @constraint(model, imports[(m, n)] <= cap,
                base_name = "cap_import_max_y$(y_idx)_$(m)_$(n)")
        end

        for ni in 1:n_nodes
            haskey(node_capacity, ni) || continue
            net_import = AffExpr(0.0)
            for ((m, n), v) in imports
                n == ni && add_to_expression!(net_import, v)
                m == ni && add_to_expression!(net_import, -1.0, v)
            end
            # Capacity adequacy constraint: capacity + net imports + slack >= peak
            @constraint(model,
                node_capacity[ni] + net_import + vars.slack_capacity[(y_idx, ni)] >= node_peak[ni],
                base_name = "cap_adequacy_y$(y_idx)_node$(ni)"
            )
        end
    end
end

# =============================================================================
# Cumulative Capacity Calculation
# =============================================================================

"""
    build_cumulative_capacity_expressions(vars, input, year_idx)

Build expressions for cumulative capacity up to and including year_idx.

Returns Dict with:
- "gen" => Dict{gen_idx, Vector{AffExpr}} per node
- "bat_power" => Dict{bat_idx, Vector{AffExpr}} per node
- "bat_capacity" => Dict{bat_idx, Vector{AffExpr}} per node
- "tech", "bat_tech_power", "bat_tech_capacity" => the candidates' capacity
  built and in service (`tech_capacity_built`, `bat_tech_power_built`,
  `bat_tech_energy_built`) per node
"""
function build_cumulative_capacity_expressions(
    vars::MasterProblemVariables,
    input::MasterProblemInput,
    year_idx::Int
)::Dict{String, Any}
    n_buses = input.network.num_buses
    b2n = input.network.bus_to_node
    n_gen = length(input.generators)
    n_bat = length(input.batteries)

    result = Dict{String, Any}()

    # Generator capacity: unified retirement with degradation
    gen_cap = Dict{Int, Vector{AffExpr}}()
    for g in 1:n_gen
        gen = input.generators[g]
        gen_cap[g] = Vector{AffExpr}(undef, n_buses)

        for n in 1:n_buses
            rated_power = gen.rated_power[n]
            lifetime = gen.life_time[n]
            initial_age = gen.initial_age[n]
            age_at_year = initial_age + (year_idx - 1)
            degradation_rate = gen.degradation_rate[n]

            cap = AffExpr(0.0)

            # Existing: active within its lifetime, with degradation
            if in_lifetime(age_at_year, lifetime) && rated_power > 0
                deg_factor = (1.0 - degradation_rate) ^ age_at_year
                add_to_expression!(cap, rated_power * deg_factor)
            elseif rated_power > 0
                # Past lifetime: capacity from life extension variable (if any)
                life_ext_var = vars.gen_life_extension[year_idx][g][n]
                if life_ext_var !== nothing
                    add_to_expression!(cap, life_ext_var)
                end
            end

            gen_cap[g][n] = cap
        end
    end
    result["gen"] = gen_cap

    # Battery power and energy capacity in service (unified retirement)
    result["bat_power"] = Dict{Int, Vector{AffExpr}}(
        b => [battery_power_in_service(vars, input.batteries[b], b, n, year_idx)
              for n in 1:n_buses]
        for b in 1:n_bat)
    result["bat_capacity"] = Dict{Int, Vector{AffExpr}}(
        b => [battery_energy_in_service(vars, input.batteries[b], b, n, year_idx)
              for n in 1:n_buses]
        for b in 1:n_bat)

    # Technology and battery technology capacity built and in service
    # (sums over the investment variables: the objective's fixed O&M)
    result["tech"] = Dict{Int, Vector{AffExpr}}(
        t => [tech_capacity_built(vars, input, t, n, year_idx; state = false)
              for n in 1:n_buses]
        for t in eachindex(input.technologies))
    result["bat_tech_power"] = Dict{Int, Vector{AffExpr}}(
        bt => [bat_tech_power_built(vars, input, bt, n, year_idx; state = false)
               for n in 1:n_buses]
        for bt in eachindex(input.battery_technologies))
    result["bat_tech_capacity"] = Dict{Int, Vector{AffExpr}}(
        bt => [bat_tech_energy_built(vars, input, bt, n, year_idx; state = false)
               for n in 1:n_buses]
        for bt in eachindex(input.battery_technologies))

    return result
end

# =============================================================================
# Objective Function
# =============================================================================

"""
Economic lifetime (years) of a build whose input gives none: transmission
corridors, and reservoirs, electrolyzers and fuel infrastructure without a
positive lifetime. It sets the build's annuity (`capital_recovery_factor`)
and the years it pays it.
"""
const DEFAULT_ASSET_LIFETIME = 40.0

"""
Dollars per unit of the annual budget's row (`add_budget_constraints!`):
the row, its slack `slack_budget` and the year's operating money
`budget_op_y` are in M\$.
"""
const BUDGET_ROW_UNIT = 1.0e6

"""
MWh per unit of the RE growth cap's row (`add_re_growth_cap!`): the row,
its slack and the year's renewable generation `re_cap_energy` are in GWh.
"""
const RE_CAP_ROW_UNIT = 1.0e3

"""
Investment kinds the annual budget covers (`add_budget_constraints!`):
converters and the fuel builds are outside it.
"""
const BUDGET_KINDS = (:tech, :bat_power, :bat_energy, :transfer, :reservoir)

"""
    capital_recovery_factor(rate, life) -> Float64

Share of an overnight cost paid each year so that `life` equal payments are
worth it at discount rate `rate`: `r(1+r)^L / ((1+r)^L − 1)`, or `1/L`
(straight line) when `rate` is 0. A non-positive `life` takes
`DEFAULT_ASSET_LIFETIME`.
"""
function capital_recovery_factor(rate::Real, life::Real)
    L = life > 0 ? Float64(life) : DEFAULT_ASSET_LIFETIME
    abs(rate) < 1e-12 && return 1.0 / L
    g = (1.0 + rate)^L
    return rate * g / (g - 1.0)
end

"""
    annuity_years(build_year, life, num_years) -> UnitRange{Int}

Years of the horizon (indices `1:num_years`) in which a build of year
`build_year` is in service and pays its annuity: from the build year while
its age is below `life` (`DEFAULT_ASSET_LIFETIME` when not positive), as
`tech_capacity_built` keeps it in service.
"""
function annuity_years(build_year::Int, life::Real, num_years::Int)
    L = life > 0 ? life : DEFAULT_ASSET_LIFETIME
    return build_year:min(num_years, build_year + ceil(Int, L) - 1)
end

"""
    annuity_npv_factor(rate, life, build_year, num_years) -> Float64

Discounted annuities per unit of overnight cost of a build of year
`build_year`: `capital_recovery_factor(rate, life)` × Σ 1/(1+rate)^(y−1) over
its `annuity_years`, each year discounted like that year's other costs. A
build whose life fits in the horizon pays `(1+rate)/(1+rate)^(build_year−1)`
per unit (its first payment falls in the build year); one built near the
end pays only for the years left.
"""
annuity_npv_factor(rate::Real, life::Real, build_year::Int, num_years::Int) =
    capital_recovery_factor(rate, life) *
    sum(1.0 / (1.0 + rate)^(y - 1) for y in annuity_years(build_year, life, num_years);
        init = 0.0)

"""
    master_investment_terms(vars, input; mult=nothing) -> Vector{NamedTuple}

Every investment variable of the master as `(kind, year, var, cost, life,
lead)`: the year it enters service (an investment-period start), its
overnight cost per unit built, its economic lifetime and its construction
time (years, its `lead_time`):
- `:tech`: technology MW per site, `invest_cost`, `life_time`;
- `:bat_power` / `:bat_energy`: battery-technology MW / MWh per site,
  `invest_cost_power` / `invest_cost_capacity`, `life_time`;
- `:transfer`: corridor MW, the higher `transference_invest_cost` of its two
  ends (`corridor_cost_terms`, once per corridor), `DEFAULT_ASSET_LIFETIME`,
  `corridor_lead_time`;
- `:converter`: converter MW, `invest_cost`, `life_time`;
- `:reservoir`: reservoir MWh, `reservoir_invest_cost`, the generator's
  `life_time` and `reservoir_lead_time`;
- `:fuel`: fuel storage, route transport and electrolyzer builds
  (`master_fuel_investment_terms`).
A stochastic scenario's `mult` scales the costs: technologies by
`invest_cost_renewables` / `invest_cost_conventional`, battery technologies
by `invest_cost_storage` × `bat_invest_cost_power` / `bat_invest_cost_capacity`,
transmission by `invest_cost_transmission`, converters by
`converter_invest_cost`, the fuel builds by theirs.
"""
function master_investment_terms(vars::MasterProblemVariables, input::MasterProblemInput;
                                 mult::Union{Nothing, ScenarioMultipliers} = nothing)
    n_buses = input.network.num_buses
    m_re = mult === nothing ? 1.0 : mult.invest_cost_renewables
    m_conv = mult === nothing ? 1.0 : mult.invest_cost_conventional
    m_sto = mult === nothing ? 1.0 : mult.invest_cost_storage
    m_bat_p = mult === nothing ? m_sto : m_sto * mult.bat_invest_cost_power
    m_bat_e = mult === nothing ? m_sto : m_sto * mult.bat_invest_cost_capacity
    m_tx = mult === nothing ? 1.0 : mult.invest_cost_transmission
    m_cvt = mult === nothing ? 1.0 : mult.converter_invest_cost

    terms = NamedTuple{(:kind, :year, :var, :cost, :life, :lead),
                       Tuple{Symbol, Int, VariableRef, Float64, Float64, Int}}[]
    term!(kind, y, v, cost, life, lead = 0) = push!(terms,
        (kind = kind, year = y, var = v, cost = Float64(cost), life = Float64(life),
         lead = lead))
    for y in 1:vars.years_per_inv_period:length(input.years)
        year_tech_sites = tech_sites_in_year(vars, input, y)
        for (t, tech) in enumerate(input.technologies)
            m_t = tech.type == "Renewable" ? m_re : m_conv
            for (s, site) in enumerate(year_tech_sites[t])
                term!(:tech, y, vars.tech_investment[y][t][s],
                      site_value(site, tech.invest_cost) * m_t,
                      site_value(site, tech.life_time), tech.lead_time)
            end
        end
        year_bat_tech_sites = bat_tech_sites_in_year(vars, input, y)
        for (bt, btech) in enumerate(input.battery_technologies),
                (s, site) in enumerate(year_bat_tech_sites[bt])
            life = site_value(site, btech.life_time)
            term!(:bat_power, y, vars.bat_tech_power_investment[y][bt][s],
                  site_value(site, btech.invest_cost_power) * m_bat_p, life, btech.lead_time)
            term!(:bat_energy, y, vars.bat_tech_capacity_investment[y][bt][s],
                  site_value(site, btech.invest_cost_capacity) * m_bat_e, life, btech.lead_time)
        end
        corridors = vars.transfer_investment[y]
        for ((i, j), (v, cost)) in zip(keys(corridors),
                corridor_cost_terms(corridors, input.network.transference_invest_cost,
                                    input.network.corridor_invest))
            term!(:transfer, y, v, cost * m_tx, DEFAULT_ASSET_LIFETIME,
                  corridor_lead_time(input.network, i, j))
        end
        for (key, conv) in master_converters(input.network)
            v = get(vars.converter_investment[y], key, nothing)
            v === nothing || term!(:converter, y, v, conv.invest_cost * m_cvt, conv.life_time,
                                   conv.lead_time)
        end
        for (g, gen) in enumerate(input.generators)
            haskey(vars.reservoir_investment[y], g) || continue
            for n in 1:n_buses
                gen.reservoir_invest_max[n] > 0 || continue
                term!(:reservoir, y, vars.reservoir_investment[y][g][n],
                      gen.reservoir_invest_cost[n], gen.life_time[n],
                      gen.reservoir_lead_time)
            end
        end
    end
    # M2 (#89): fuel storage, route transport and electrolyzer builds
    for (y, v, cost, life, lead) in master_fuel_investment_terms(vars, input; mult = mult)
        term!(:fuel, y, v, cost, life, lead)
    end
    return terms
end

"""
    build_investment_cost_expression(vars, input; mult=nothing, discount_rate=input.discount_rate)

Discounted investment cost of the plan, as annuities: each unit (MW, MWh)
built pays `capital_recovery_factor(discount_rate, life)` × its overnight
cost in every year of the horizon it is in service (`annuity_years`),
discounted to the base year like the other annual costs
(`annuity_npv_factor`). Nothing is charged after the horizon, so a build
near its end pays only for the years it serves, as in GenX and PyPSA,
instead of its whole overnight cost with no residual value. What takes years
to build (`lead_time`) costs its overnight cost with the interest during its
construction (`construction_interest_factor`). The terms and
the stochastic multipliers are `master_investment_terms`'; `discount_rate`
is the scenario's in a stochastic master.
"""
function build_investment_cost_expression(
    vars::MasterProblemVariables,
    input::MasterProblemInput;
    mult::Union{Nothing, ScenarioMultipliers} = nothing,
    discount_rate::Float64 = input.discount_rate
)::AffExpr
    num_years = length(input.years)
    inv_cost = AffExpr(0.0)
    for t in master_investment_terms(vars, input; mult = mult)
        t.cost == 0 && continue
        add_to_expression!(inv_cost, t.var,
            t.cost * construction_interest_factor(discount_rate, t.lead) *
            annuity_npv_factor(discount_rate, t.life, t.year, num_years))
    end
    return inv_cost
end

"""
    adequacy_slack_penalty(input, y_idx, ni) -> Float64

Price per MW of capacity adequacy shortfall at node `ni` in year `y_idx`
(`slack_capacity`): the loss-of-load penalty (VOLL, per MWh) × the hours of
the node's peak period, the steps `adequacy_peak_steps` takes as the peak
(the top 10 % of the year's demand) × the step length. A MW missing at the
peak would leave load unserved in each of those hours, so the slack costs
more than any firm capacity and binds unless no build can close the gap.
"""
adequacy_slack_penalty(input::MasterProblemInput, y_idx::Int, ni::Int) =
    node_penalty(input, :loss_of_load, input.loss_of_load_penalty, ni) * length(adequacy_peak_steps(input, y_idx, ni)) *
    max(1, input.temporal_resolution_hours)

"""
    master_slack_cost(vars, input; discount_rate=input.discount_rate) -> AffExpr

Cost of the first-stage slacks, each year discounted like its other costs:
the investment over the annual budget at `budget_slack_penalty` per unit and
the capacity adequacy shortfall at `adequacy_slack_penalty` per MW. (The RE
target's shortfall is an operating cost of the year, `add_re_target_constraints!`.)
"""
function master_slack_cost(vars::MasterProblemVariables, input::MasterProblemInput;
                           discount_rate::Float64 = input.discount_rate)
    cost = AffExpr(0.0)
    # The budget slack is in M$ (BUDGET_ROW_UNIT)
    over_budget = input.budget_slack_penalty * BUDGET_ROW_UNIT
    for y_idx in eachindex(input.years)
        df = 1.0 / (1.0 + discount_rate)^(y_idx - 1)
        v = get(vars.slack_budget, y_idx, nothing)
        v === nothing || add_to_expression!(cost, v, over_budget * df)
        for ni in 1:input.network.num_nodes
            v = get(vars.slack_capacity, (y_idx, ni), nothing)
            v === nothing && continue
            add_to_expression!(cost, v, adequacy_slack_penalty(input, y_idx, ni) * df)
        end
    end
    # The budgets of the years planned before (add_budget_constraints!)
    for y_idx in sort!(filter(<(1), collect(keys(vars.slack_budget))))
        add_to_expression!(cost, vars.slack_budget[y_idx],
            over_budget / (1.0 + discount_rate)^(y_idx - 1))
    end
    return cost
end

"""
    build_annual_asset_cost(vars, input, y_idx; mult=nothing, by_unit=nothing)

Undiscounted per-year cost of existing assets: life extension of units past
their lifetime, (incremental, LP-linear) decommissioning, the fixed cost
(\$/MW/year) of the converter capacity built so far and the fixed O&M
(\$/MW/year) of the capacity in service:
- generators and technologies: the power `build_cumulative_capacity_expressions`
  gives (existing units within their lifetime, degraded; life-extended MW;
  technology MW built, degraded and not yet retired), the capacity the
  dispatch receives;
- batteries: rated (not degraded) discharge power of existing ones within
  their lifetime, life-extended MW, and the rated battery-technology power
  built and not yet retired.
A stochastic scenario's `mult` scales the generator and battery
decommissioning costs, and `gen_fixed_cost` scales every fixed O&M.
Units the NPV iteration retired (`input.npv_retired_units`) pay their
decommissioning in the first year.

With a dict `by_unit`, each existing unit's share (fixed O&M, life
extension, decommissioning) is also added to `by_unit[(:gen | :bat, i, bus)]`,
for its NPV (`extract_unit_operation`).
"""
function build_annual_asset_cost(
    vars::MasterProblemVariables,
    input::MasterProblemInput,
    y_idx::Int;
    mult::Union{Nothing, ScenarioMultipliers} = nothing,
    by_unit::Union{Nothing, AbstractDict} = nothing
)::AffExpr
    n_buses = input.network.num_buses
    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    m_gen_decomm = mult === nothing ? 1.0 : mult.gen_decommissioning_cost
    m_bat_decomm = mult === nothing ? 1.0 : mult.bat_decommissioning_cost
    m_fixed = mult === nothing ? 1.0 : mult.gen_fixed_cost
    annual_cost = AffExpr(0.0)
    # A term of existing unit `key`: also its own share when asked for
    function charge!(key, args...)
        add_to_expression!(annual_cost, args...)
        by_unit === nothing ||
            add_to_expression!(get!(() -> AffExpr(0.0), by_unit, key), args...)
    end

    # Life extension costs (annual): cost to keep units past lifetime
    for g in 1:n_gen
        gen = input.generators[g]
        for n in 1:n_buses
            life_ext_var = vars.gen_life_extension[y_idx][g][n]
            if life_ext_var !== nothing
                ext_cost = gen.invest_cost[n] * input.life_extension_cost_factor
                charge!((:gen, g, n), life_ext_var, ext_cost)
            end
        end
    end
    for b in 1:n_bat
        bat = input.batteries[b]
        for n in 1:n_buses
            life_ext_var = vars.bat_life_extension[y_idx][b][n]
            if life_ext_var !== nothing
                ext_cost = bat.invest_cost_power[n] * input.life_extension_cost_factor
                charge!((:bat, b, n), life_ext_var, ext_cost)
            end
        end
    end

    # Generator and technology fixed O&M on the power in service this year
    if any(any(>(0), u.fixed_cost) for u in input.generators) ||
       any(any(>(0), u.fixed_cost) for u in input.technologies)
        caps = build_cumulative_capacity_expressions(vars, input, y_idx)
        for (key, units) in (("gen", input.generators), ("tech", input.technologies))
            for (i, u) in enumerate(units), n in 1:n_buses
                fc = u.fixed_cost[n] * m_fixed
                fc > 0 || continue
                if key == "gen"
                    charge!((:gen, i, n), caps[key][i][n], fc)
                else
                    add_to_expression!(annual_cost, caps[key][i][n], fc)
                end
            end
        end
    end

    # Battery fixed cost on the discharge power in service this year
    for b in 1:n_bat
        bat = input.batteries[b]
        for n in 1:n_buses
            fc = bat.fixed_cost[n] * m_fixed
            (fc > 0 && bat.max_discharge_power[n] > 0) || continue
            if in_lifetime(bat.initial_age[n] + (y_idx - 1), bat.life_time[n])
                charge!((:bat, b, n), fc * bat.max_discharge_power[n])
            else
                lev = vars.bat_life_extension[y_idx][b][n]
                lev === nothing || charge!((:bat, b, n), lev, fc)
            end
        end
    end
    for (bt, btech) in enumerate(input.battery_technologies), n in 1:n_buses
        fc = btech.fixed_cost[n] * m_fixed
        fc > 0 || continue
        add_to_expression!(annual_cost, bat_tech_power_rated(vars, input, bt, n, y_idx), fc)
    end

    # Fixed cost of the converter capacity built up to this year
    for (key, conv) in master_converters(input.network)
        conv.fixed_cost > 0 || continue
        add_to_expression!(annual_cost, conv.fixed_cost,
                           converter_built(vars, key, y_idx; state = false))
    end

    # Decommissioning costs (incremental, LP-linear)
    for g in 1:n_gen
        gen = input.generators[g]
        for n in 1:n_buses
            rated_power = gen.rated_power[n]
            decomm_cost = gen.decommissioning_cost[n] * m_gen_decomm
            if rated_power <= 0 || decomm_cost <= 0
                continue
            end
            lifetime = gen.life_time[n]
            initial_age = gen.initial_age[n]
            # Year index when retirement first occurs
            retirement_y = max(1, ceil(Int, lifetime - initial_age + 1))

            if y_idx == retirement_y
                # First retirement year: decommission full capacity minus life ext
                age = initial_age + y_idx - 1
                deg = (1.0 - gen.degradation_rate[n]) ^ age
                full_cap = rated_power * deg
                charge!((:gen, g, n), full_cap * decomm_cost)
                lev = vars.gen_life_extension[y_idx][g][n]
                if lev !== nothing
                    charge!((:gen, g, n), lev, -decomm_cost)
                end
            elseif y_idx > retirement_y
                # Subsequent years: incremental decommissioning of life-extended capacity
                prev = vars.gen_life_extension[y_idx - 1][g][n]
                curr = vars.gen_life_extension[y_idx][g][n]
                if prev !== nothing
                    charge!((:gen, g, n), prev, decomm_cost)
                    if curr !== nothing
                        charge!((:gen, g, n), curr, -decomm_cost)
                    end
                end
            end
        end
    end
    # Battery decommissioning
    for b in 1:n_bat
        bat = input.batteries[b]
        for n in 1:n_buses
            base_power = bat.max_discharge_power[n]
            decomm_cost = bat.decommissioning_cost[n] * m_bat_decomm
            if base_power <= 0 || decomm_cost <= 0
                continue
            end
            lifetime = bat.life_time[n]
            initial_age = bat.initial_age[n]
            retirement_y = max(1, ceil(Int, lifetime - initial_age + 1))

            if y_idx == retirement_y
                # Its degraded power then (the most life extension keeps)
                charge!((:bat, b, n),
                        base_power * battery_degradation_factor(bat, n, y_idx) * decomm_cost)
                lev = vars.bat_life_extension[y_idx][b][n]
                if lev !== nothing
                    charge!((:bat, b, n), lev, -decomm_cost)
                end
            elseif y_idx > retirement_y
                prev = vars.bat_life_extension[y_idx - 1][b][n]
                curr = vars.bat_life_extension[y_idx][b][n]
                if prev !== nothing
                    charge!((:bat, b, n), prev, decomm_cost)
                    if curr !== nothing
                        charge!((:bat, b, n), curr, -decomm_cost)
                    end
                end
            end
        end
    end
    # Units the NPV iteration retired: decommissioned in the first year
    if y_idx == 1
        for ru in input.npv_retired_units
            ru.decommissioned_mw > 0 || continue
            if ru.unit_type == "generator"
                dc = input.generators[ru.unit_idx].decommissioning_cost[ru.bus] * m_gen_decomm
                dc > 0 && charge!((:gen, ru.unit_idx, ru.bus), ru.decommissioned_mw * dc)
            else
                dc = input.batteries[ru.unit_idx].decommissioning_cost[ru.bus] * m_bat_decomm
                dc > 0 && charge!((:bat, ru.unit_idx, ru.bus), ru.decommissioned_mw * dc)
            end
        end
    end

    # M2 (#89): electrolyzer fixed cost (existing + built)
    add_to_expression!(annual_cost, master_fuel_annual_cost(vars, input, y_idx; mult = mult))

    return annual_cost
end

"""
    build_master_objective!(model, vars, input)

Build the objective function: the discounted investment annuities
(`build_investment_cost_expression`), the existing assets' annual costs,
the representative days' operating cost (RE-target shortfall and CO2-budget
violations included) and the budget and adequacy slacks (`master_slack_cost`).
"""
function build_master_objective!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput
)
    num_years = length(input.years)
    n_buses = input.network.num_buses
    b2n = input.network.bus_to_node
    n_gen = length(input.generators)
    n_bat = length(input.batteries)

    total_cost = build_investment_cost_expression(vars, input)

    # Per-year costs: life extension, decommissioning, operational (every year, not just period starts)
    for y_idx in 1:num_years
        discount_factor = 1.0 / ((1.0 + input.discount_rate)^(y_idx - 1))
        annual_cost = build_annual_asset_cost(vars, input, y_idx)

        # Add discounted per-year costs
        add_to_expression!(total_cost, annual_cost, discount_factor)

        # Operational costs (second stage) - added from subproblems
        if haskey(vars.operational_costs, y_idx)
            for day_cost in vars.operational_costs[y_idx]
                add_to_expression!(total_cost, day_cost, discount_factor)
            end
        end
    end

    # Budget and adequacy slacks (the RE shortfall is in the operating cost)
    add_to_expression!(total_cost, master_slack_cost(vars, input))

    @objective(model, Min, total_cost)

    return total_cost  # Return for MGA near-optimal constraint
end

# =============================================================================
# Representative Days Operational Validation (CRITICAL for correct RE targets)
# =============================================================================

"""
    create_day_ps_vars!(model, input, year_idx, day_idx, hours, demand)

Create PowerSystemVariables for a representative day.
Uses power_system.jl's PowerSystemVariables type directly instead of a separate struct.
`demand` is the day's demand `[hours × nodes]`: it tells where the default
static reserve ratio gives a node a requirement (`static_reserve_variables`).
"""
function create_day_ps_vars!(
    model::Model,
    input::MasterProblemInput,
    year_idx::Int,
    day_idx::Int,
    hours::Int,
    demand::AbstractMatrix,
)::PowerSystemVariables
    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    n_buses = input.network.num_buses
    n_nodes = input.network.num_nodes
    prefix = "op_y$(year_idx)_d$(day_idx)"

    # Pre-compute lookup maps: which buses each generator/battery is active at
    # this year (existing generators only have their rated power; what the
    # master builds is candidate technologies, see
    # add_day_operational_constraints!). A unit retired by this year is not
    # in them (generator_in_year), so the day has no variable or row of it.
    buses_of_gen = [Int[] for _ in 1:n_gen]
    gens_at_bus = [Int[] for _ in 1:n_buses]
    for g in 1:n_gen
        for b in 1:n_buses
            if generator_in_year(input, g, b, year_idx)
                push!(buses_of_gen[g], b)
                push!(gens_at_bus[b], g)
            end
        end
    end

    buses_of_bat = [Int[] for _ in 1:n_bat]
    bats_at_bus = [Int[] for _ in 1:n_buses]
    for bi in 1:n_bat
        for b in 1:n_buses
            if battery_in_year(input, bi, b, year_idx)
                push!(buses_of_bat[bi], b)
                push!(bats_at_bus[b], bi)
            end
        end
    end

    # Generator output — SparseAxisArray (only active gen-bus pairs)
    gen_output = @variable(model,
        [g=1:n_gen, b=buses_of_gen[g], t=1:hours],
        lower_bound = 0, base_name = "$(prefix)_gen")

    # Curtailment [node, hour] (per-node, matching PowerSystemVariables
    # convention), at the nodes with an existing variable renewable; the
    # candidate technologies' curtailment is their own (system_day_curtailment)
    curtailment = curtailment_variables(model, input.generators, gens_at_bus,
                                        input.network.bus_to_node, n_nodes, hours,
                                        "$(prefix)_curt")

    # Battery variables — SparseAxisArray (only active bat-bus pairs)
    bat_charge = @variable(model,
        [bi=1:n_bat, b=buses_of_bat[bi], t=1:hours],
        lower_bound = 0, base_name = "$(prefix)_bat_ch")

    bat_discharge = @variable(model,
        [bi=1:n_bat, b=buses_of_bat[bi], t=1:hours],
        lower_bound = 0, base_name = "$(prefix)_bat_dch")

    # bat_soc uses hours+1 convention (soc[1]=initial, soc[t+1]=after hour t)
    bat_soc = @variable(model,
        [bi=1:n_bat, b=buses_of_bat[bi], t=1:(hours+1)],
        lower_bound = 0, base_name = "$(prefix)_bat_soc")

    # Bus pair → line indices (populated by add_dc_constraints!)
    pair_lines = Dict{Tuple{Int,Int}, Vector{Int}}()

    # Reserve variables [node, hour], only where a node requires the reserve
    reserve_static, reserve_static_loss = static_reserve_variables(
        model, input.reserve_static_requirement, input.reserve_static_default_ratio,
        demand, n_nodes, hours, "$(prefix)_rs")
    reserve_dynamic, reserve_dynamic_loss = dynamic_reserve_variables(
        model, input.reserve_dynamic_requirement, n_nodes, hours, "$(prefix)_rd")

    # Load shedding [bus, hour]: a variable only at the buses with demand in
    # the day, 0 at the others (`ShedMatrix`)
    has_demand = [bus_load_fraction(input.network, b) > 0 &&
                  any(>(0), view(demand, :, input.network.bus_to_node[b])) for b in 1:n_buses]
    shed_variables(name) = Union{VariableRef, Float64}[
        has_demand[b] ? @variable(model, lower_bound = 0, base_name = "$(prefix)_$(name)[$b,$t]") : 0.0
        for b in 1:n_buses, t in 1:hours]
    load_shed = shed_variables("ll")

    # Inertia loss variable (only if inertia limit is configured)
    loss_of_inertia_var = if input.inertia_limit > 0
        @variable(model, [t=1:hours], lower_bound=0,
            base_name = "$(prefix)_inertia_loss")
    else
        nothing
    end

    # Sectoral loss of load variables (M2)
    loss_of_load_sectoral = Dict{String, ShedMatrix}(
        sector => shed_variables("lol_$(sector)") for sector in keys(input.sectoral_criticality))

    # Segment variables for PWL cost decomposition (bidding curves)
    gen_seg_output = Dict{Tuple{Int,Int}, Any}()
    for (g, bus_curves) in input.gen_cost_curves
        for (b, segs) in bus_curves
            if !isempty(segs) && b in buses_of_gen[g]
                n_seg = length(segs)
                sv = @variable(model, [k=1:n_seg, t=1:hours],
                               lower_bound=0, base_name="$(prefix)_gseg_$(g)_$(b)")
                gen_seg_output[(g, b)] = sv
                for t in 1:hours
                    @constraint(model, gen_output[g, b, t] ==
                        sum(sv[k, t] for k in 1:n_seg),
                        base_name = "gseg_sum_g$(g)_b$(b)_t$(t)_y$(year_idx)_d$(day_idx)")
                end
            end
        end
    end

    bat_seg_discharge = Dict{Tuple{Int,Int}, Any}()
    for (bi, bus_curves) in input.bat_cost_curves
        for (b, segs) in bus_curves
            if !isempty(segs) && b in buses_of_bat[bi]
                n_seg = length(segs)
                sv = @variable(model, [k=1:n_seg, t=1:hours],
                               lower_bound=0, base_name="$(prefix)_bseg_$(bi)_$(b)")
                bat_seg_discharge[(bi, b)] = sv
                for t in 1:hours
                    @constraint(model, bat_discharge[bi, b, t] ==
                        sum(sv[k, t] for k in 1:n_seg),
                        base_name = "bseg_sum_bi$(bi)_b$(b)_t$(t)_y$(year_idx)_d$(day_idx)")
                end
            end
        end
    end

    # Reservoir hydro variables for the representative day, only for the
    # reservoirs (reservoir_variables). add_reservoir_constraints! enforces the
    # water balance + cyclic level so hydro is energy-limited in the master
    # (not treated as firm MW).
    reservoir_level, reservoir_spillage, reservoir_pump =
        reservoir_variables(model, input.generators, buses_of_gen, hours, "$(prefix)_res")

    # No unit status (a day commits units by `add_day_commitment!`, with its
    # own variables) and no RE target shortfall: the target is annual
    # (`add_re_target_constraints!`; Benders, its own slack per year)
    return PowerSystemVariables(
        gen_output, nothing, nothing, nothing,
        curtailment,
        bat_charge, bat_discharge, bat_soc,
        pair_lines,
        reserve_static, reserve_dynamic, reserve_static_loss, reserve_dynamic_loss,
        load_shed,
        buses_of_gen, gens_at_bus, buses_of_bat, bats_at_bus;
        loss_of_inertia = loss_of_inertia_var,
        loss_of_load_sectoral = loss_of_load_sectoral,
        gen_seg_output = gen_seg_output,
        bat_seg_discharge = bat_seg_discharge,
        reservoir_level = reservoir_level,
        reservoir_spillage = reservoir_spillage,
        reservoir_pump = reservoir_pump,
        # M2 (#89): electrolyzers of the fuel block (load in the bus balance)
        electrolyzer_power = master_electrolyzer_power_vars(model, input, prefix, hours)
    )
end

"""
    generators_for_day(generators, start_hour, hours)

The generators as a representative day (or TSAM period) starting at master
step `start_hour` sees them. The day model reads `availability[t, b]` and
`reservoir_inflow[t, b]` by its own step `t = 1..hours`, so both profiles are
cut to rows `start_hour : start_hour + hours - 1` (wrapping around a shorter
profile). A generator with neither profile is returned as is.
"""
function generators_for_day(generators::AbstractVector, start_hour::Int, hours::Int)
    rows(m) = size(m, 1) == 0 ? m :
        m[[mod1(start_hour + t - 1, size(m, 1)) for t in 1:hours], :]
    return map(generators) do gen
        size(gen.availability, 1) == 0 && size(gen.reservoir_inflow, 1) == 0 && return gen
        GeneratorConfig(
            gen.name, gen.type, gen.fuel,
            gen.rated_power, gen.min_power,
            gen.efficiency_rated, gen.efficiency_min,
            gen.ramp_up, gen.ramp_down,
            gen.min_up_time, gen.min_down_time,
            gen.start_up_cost, gen.fuel_cost,
            gen.fixed_cost, gen.maintenance_cost,
            gen.inertia, gen.invest_cost,
            rows(gen.availability), gen.reservable,
            gen.life_time, gen.initial_age,
            gen.degradation_rate, gen.decommissioning_cost,
            gen.frequency_hz, gen.current_type,
            gen.reservoir_capacity, gen.reservoir_initial_level,
            gen.reservoir_min_level, gen.reservoir_max_level,
            rows(gen.reservoir_inflow), gen.reservoir_turbine_efficiency,
            gen.reservoir_evaporation_rate, gen.reservoir_pump_capacity,
            gen.reservoir_pump_efficiency, gen.reservoir_spillage_allowed,
            gen.reservoir_invest_cost, gen.reservoir_invest_max,
            gen.risk_coefficient,
            gen.reservoir_min_release,
            gen.cascade_downstream, gen.cascade_delay_hours,
            gen.reservoir_head_min_factor, gen.num_units, gen.reservoir_lead_time
        )
    end
end

"""
    master_outage_factor(factors, unit, node, h) -> Float64

Scheduled-outage availability factor of unit `unit` in master step `h`
(`gen_outage_factors` / `bat_outage_factors` of `MasterProblemInput`): the
product of the unit's whole-unit factor `(unit, 0)` and, for a node `> 0`,
the factor of its windows at that node `(unit, node)`. 1.0 without a window
or past the end of a factor series.
"""
function master_outage_factor(factors::AbstractDict, unit::Int, node::Int, h::Int)
    isempty(factors) && return 1.0
    f = 1.0
    for key in (node > 0 ? ((unit, 0), (unit, node)) : ((unit, 0),))
        v = get(factors, key, nothing)
        v === nothing || h > length(v) || h < 1 || (f *= v[h])
    end
    return f
end

has_outage(factors::AbstractDict, unit::Int) =
    !isempty(factors) && any(k -> k[1] == unit, keys(factors))

"""
    with_day_outages(units, factors, nodes_of_bus, start_hour, hours)

`units` (a day's generators or batteries, their availability already cut to
the day) with their scheduled outages folded in: each step `t` of a unit
with a window is × `master_outage_factor` at master step `start_hour + t - 1`,
as the dispatch multiplies its availability by `compile_outage_factor`. A
unit without a profile gets one (its share in service before the outage).
"""
function with_day_outages(units::AbstractVector, factors::AbstractDict,
                          nodes_of_bus::AbstractVector{Int}, start_hour::Int, hours::Int)
    isempty(factors) && return units
    return map(enumerate(units)) do (i, u)
        has_outage(factors, i) || return u
        m = u.availability
        nb = length(nodes_of_bus)
        a = size(m, 1) == 0 ? [share_in_service(m, b) for _ in 1:hours, b in 1:nb] :
            Matrix{Float64}(m)
        for t in 1:min(hours, size(a, 1)), b in 1:min(nb, size(a, 2))
            a[t, b] *= master_outage_factor(factors, i, nodes_of_bus[b], start_hour + t - 1)
        end
        with_fields(u; availability = a)
    end
end

"""
    generators_for_day(input::MasterProblemInput, start_hour, hours)
    batteries_for_day(input::MasterProblemInput, start_hour, hours)

The master's existing generators (batteries) as a representative day or
TSAM period starting at master step `start_hour` sees them: their profiles
cut to the day and their scheduled outages folded in (`with_day_outages`).
"""
generators_for_day(input::MasterProblemInput, start_hour::Int, hours::Int) =
    with_day_outages(generators_for_day(input.generators, start_hour, hours),
                     input.gen_outage_factors, input.network.bus_to_node, start_hour, hours)

batteries_for_day(input::MasterProblemInput, start_hour::Int, hours::Int) =
    with_day_outages(batteries_for_day(input.batteries, start_hour, hours),
                     input.bat_outage_factors, zeros(Int, input.network.num_buses),
                     start_hour, hours)

"""
    batteries_for_day(batteries, start_hour, hours)

The batteries (or battery technologies) as a representative day starting at
master step `start_hour` sees them: an availability profile is cut to rows
`start_hour : start_hour + hours - 1` (wrapping around a shorter profile),
as `generators_for_day` does. A unit without a profile is returned as is.
"""
function batteries_for_day(batteries::AbstractVector, start_hour::Int, hours::Int)
    return map(batteries) do bat
        m = bat.availability
        size(m, 1) == 0 && return bat
        with_fields(bat; availability =
            m[[mod1(start_hour + t - 1, size(m, 1)) for t in 1:hours], :])
    end
end

"""
    tech_availability_at(tech, hour, b) -> Float64

Availability of technology `tech` at bus `b` in master step `hour`
(wrapping around a shorter profile; its share in service without one,
`share_in_service`): the capacity
factor of a renewable, the derates and outages of a dispatchable unit, as
the generator it becomes in the dispatch gets them.
"""
function tech_availability_at(tech, hour::Int, b::Int)
    m = tech.availability
    return size(m, 1) == 0 ? share_in_service(m, b) : m[mod1(hour, size(m, 1)), b]
end

"""
    master_unit_reserve_terms(input, start_hour, b, ts)
        -> Vector{Tuple{Symbol, Int, Float64, Float64}}

The candidate units that hold reserve at bus `b`, step `ts` of a master
day or TSAM period starting at master step `start_hour`, by the dispatch's
rules for the units they become (`add_reserve_constraints!`), as
`(kind, index, a, d)`:

- `(:tech, t, a, d)`: a reservable, dispatchable technology (not a variable
  renewable, see `is_variable_renewable`). Headroom
  `a × cap − output` with `a` its availability; dynamic capability
  `d × cap`, `d = dynamic_reserve_contribution`.
- `(:bat_tech, bt, a, d)`: a reservable battery technology. Headroom
  `a × P − discharge + charge` with `P` the discharge power built and `a` its
  availability, the discharge part within its stored energy
  (`master_unit_headroom`); dynamic capability `d × P`,
  `d = a × dynamic_reserve_contribution`.

`a` and `d` are the coefficients of the capacity built (master investment
expressions, Benders subproblem constants) in the system's reserve headroom
and dynamic-capability constraints.
"""
function master_unit_reserve_terms(input::MasterProblemInput, start_hour::Int,
                                   b::Int, ts::Int)
    out = Tuple{Symbol, Int, Float64, Float64}[]
    contribution = input.dynamic_reserve_contribution
    hour = start_hour + ts - 1
    at_hour(m) = size(m, 1) == 0 ? share_in_service(m, b) : m[mod1(hour, size(m, 1)), b]
    for (t, tech) in enumerate(input.technologies)
        (tech.reservable && !is_variable_renewable(tech, b)) || continue
        push!(out, (:tech, t, tech_availability_at(tech, hour, b), contribution))
    end
    for (bt, btech) in enumerate(input.battery_technologies)
        btech.reservable || continue
        a = at_hour(btech.availability)
        push!(out, (:bat_tech, bt, a, contribution * a))
    end
    return out
end

"""
    master_unit_headroom(input, start_hour, tech_output, tech_cap,
                         bt_dis, bt_ch, bt_pow;
                         model, bt_soc, bt_site_power, bt_site_energy, suffix) -> Function

`extra_headroom` for `add_reserve_constraints!` in a master day: `(b, ts) ->
(headroom, dynamic)` of the candidate units at bus `b`
(`master_unit_reserve_terms`), or `nothing` when none holds reserve.
`tech_cap(t, b)` and `bt_pow(bt, b)` give the capacity built; `tech_output`,
`bt_dis` and `bt_ch` are the day's dispatch variables (`nothing` without
technologies / battery technologies).

With `model` and the day's states of charge `bt_soc` (`add_battery_tech_day!`),
a battery technology holds reserve as the dispatch's batteries do
(`battery_upward_reserve!`): per site, the charge it can cut `c` plus the
discharge it can add `r` (`bat_tech_res…[bt,node,step]`,
`bat_tech_res_cut…[bt,node,step]`, the site's `BackedReserve`) with

    c ≤ charge
    r + discharge ≤ a × P
    r · τ / η_d + c · (η_c · min(τ, Δt) + max(τ − Δt, 0) / η_d) ≤ soc[ts] − soc_min × E

`P = bt_site_power(bt, s)` and `E = bt_site_energy(bt, s)` the power and
energy built at the site, `a` its availability, `soc[ts]` the level the
step's schedule ends at and `τ` the longest `reserve_duration` of the site's
nodes; a bus holds its share of both. A site with `τ = 0` holds
`a × P − discharge + charge`.
"""
function master_unit_headroom(input::MasterProblemInput, start_hour::Int, tech_output,
                              tech_cap::Function, bt_dis, bt_ch, bt_pow::Function;
                              model::Union{Model, Nothing} = nothing, bt_soc = nothing,
                              bt_site_power::Union{Function, Nothing} = nothing,
                              bt_site_energy::Union{Function, Nothing} = nothing,
                              suffix::String = "")
    energy_backed = model !== nothing && bt_soc !== nothing &&
        bt_site_power !== nothing && bt_site_energy !== nothing
    b2n = input.network.bus_to_node
    tres = input.temporal_resolution_hours > 0 ? input.temporal_resolution_hours : 1
    held = Dict{Tuple{Int,Int,Int}, BackedReserve}()
    # The reserve a battery technology holds at a bus and step within its
    # stored energy: the bus's share of its site's; nothing where it needs
    # no energy
    site_reserve!(headroom, bt::Int, b::Int, ts::Int) = begin
        energy_backed || return false
        sites = bt_dis.sites[bt]
        s = sites.site_of_bus[b]
        s == 0 && return false
        site = sites.list[s]
        btech = input.battery_technologies[bt]
        tau = maximum(reserve_duration_at(input, b2n[bb]) for bb in site.buses)
        η_d = site_value(site, btech.discharge_efficiency)
        η_c = site_value(site, btech.charge_efficiency)
        (tau > 0 && η_d > 0 && η_c > 0) || return false
        unit = get!(held, (bt, s, ts)) do
            hour = start_hour + ts - 1
            m = btech.availability
            a = site_value(bb -> size(m, 1) == 0 ? share_in_service(m, bb) :
                                 m[mod1(hour, size(m, 1)), bb], site)
            floor = site_value(site, btech.soc_min) * bt_site_energy(bt, s)
            tag = "bt$(bt)_n$(site.node)_ts$(ts)$(suffix)"
            e_r, e_c = battery_reserve_energy(tau, tres, η_c, η_d)
            BackedReserve(a * bt_site_power(bt, s), 1.0 * site_var(bt_dis, bt, s, ts),
                1.0 * site_var(bt_ch, bt, s, ts), site_var(bt_soc, bt, s, ts) - floor, e_r, e_c,
                ("bat_tech_res$(suffix)[$(bt),$(site.node),$(ts)]",
                 "bat_tech_res_cut$(suffix)[$(bt),$(site.node),$(ts)]",
                 "bt_reserve_power_$(tag)", "bt_reserve_cut_$(tag)", "bt_reserve_energy_$(tag)"), nothing)
        end
        share = Float64(sites.share_of_bus[b])
        for held_part in hold_reserve!(model, unit)
            add_to_expression!(headroom, share, held_part)
        end
        return true
    end
    return (b, ts) -> begin
        headroom = AffExpr(0.0)
        dynamic = AffExpr(0.0)
        any_unit = false
        for (kind, i, a, d) in master_unit_reserve_terms(input, start_hour, b, ts)
            if kind === :tech
                tech_output === nothing && continue
                cap = tech_cap(i, b)
                add_to_expression!(headroom, cap, a)
                add_to_expression!(headroom, -1.0, tech_output[i, b, ts])
                add_to_expression!(dynamic, cap, d)
            else
                bt_dis === nothing && continue
                P = bt_pow(i, b)
                if !site_reserve!(headroom, i, b, ts)
                    add_to_expression!(headroom, P, a)
                    add_to_expression!(headroom, -1.0, bt_dis[i, b, ts])
                    add_to_expression!(headroom, 1.0, bt_ch[i, b, ts])
                end
                add_to_expression!(dynamic, P, d)
            end
            any_unit = true
        end
        return any_unit ? (headroom, dynamic) : nothing
    end
end

"""
    add_tech_day!(model, input, sites, cap, start_hour, hours;
                  suffix="", var_suffix=suffix)
        -> (output, caps, curve_cost)

The candidate technologies' dispatch on one representative day or TSAM
period starting at master step `start_hour`: one output variable per
technology, site and step, at most the site's capacity `cap(t, s)` (an
expression of the master's variables) × its availability (every technology's profile, also a
dispatchable one's derates and outages, as the dispatch applies it), and the
offer-curve segments of the technologies that have a curve
(`add_tech_curve_segments!`).

Returns the output as a per-bus view (`BusShares`), the capacities
`caps[(t, s)]` and the unscaled fuel cost of the offer curves. Constraint
names end in `suffix`, variable names in `var_suffix`.
"""
function add_tech_day!(model::Model, input::MasterProblemInput,
                       sites::Vector{CandidateSites}, cap::Function,
                       start_hour::Int, hours::Int;
                       suffix::String = "", var_suffix::String = suffix)
    output = BusShares(sites,
        site_step_variables(model, sites, 1:hours, "tech_out$(var_suffix)"), 1)
    caps = Dict{Tuple{Int,Int}, Any}()
    curve_cost = AffExpr(0.0)
    for (t, tech) in enumerate(input.technologies), (s, site) in enumerate(sites[t])
        site_cap = cap(t, s)
        caps[(t, s)] = site_cap
        avails = [site_value(b -> tech_availability_at(tech, start_hour + ts - 1, b), site)
                  for ts in 1:hours]
        for ts in 1:hours
            @constraint(model, site_var(output, t, s, ts) <= site_cap * avails[ts],
                base_name = "tech_cap_t$(t)_n$(site.node)_ts$(ts)$(suffix)")
        end
        add_tech_curve_segments!(model, input, output, t, s, site_cap, avails, curve_cost;
            suffix)
    end
    return output, caps, curve_cost
end

"""
    add_battery_tech_day!(model, input, sites, pow_cap, en_cap, start_hour, hours;
                          suffix="", soc_change=nothing)
        -> (discharge, charge, soc)

The candidate battery technologies' operation on one representative day or
TSAM period, as the dispatch runs the batteries they build, one battery per
technology and site: charge plus discharge within the power built ×
availability (one converter, `add_shared_power_limit!`), ramp limits
(BatteryConfig), SOC between `soc_min` and
`soc_max` of the energy built (`max_DoD`). The day ends at the level it
starts with, which the model chooses for each day (`soc_initial` is the
dispatch's, at the start of a year). A battery with an entry `(bt, s)` in
`soc_change`, the change of its SOC over a TSAM period linked to the others
(`add_tsam_periods_validation!`), ends that much above its start instead.
`pow_cap(bt, s)` and `en_cap(bt, s)` give the capacity built at site `s`, an
expression of the master's variables. Constraint names end in `suffix`,
variable names in `var_suffix`. The three results are per-bus views
(`BusShares`).
"""
function add_battery_tech_day!(model::Model, input::MasterProblemInput,
                               sites::Vector{CandidateSites},
                               pow_cap::Function, en_cap::Function,
                               start_hour::Int, hours::Int;
                               suffix::String = "", var_suffix::String = suffix,
                               soc_change::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing)
    tres = input.temporal_resolution_hours
    vsfx = var_suffix
    dis = BusShares(sites, site_step_variables(model, sites, 1:hours, "bat_tech_dis$(vsfx)"), 1)
    ch = BusShares(sites, site_step_variables(model, sites, 1:hours, "bat_tech_ch$(vsfx)"), 1)
    soc = BusShares(sites, site_step_variables(model, sites, 0:hours, "bat_tech_soc$(vsfx)"), 0)
    day_techs = batteries_for_day(input.battery_technologies, start_hour, hours)
    for (bt, btech) in enumerate(day_techs), (s, site) in enumerate(sites[bt])
        P = pow_cap(bt, s)
        E = en_cap(bt, s)
        tag = "bt$(bt)_n$(site.node)"
        d(ts) = site_var(dis, bt, s, ts)
        c_(ts) = site_var(ch, bt, s, ts)
        e(ts) = site_var(soc, bt, s, ts)
        power_avail(ts) = site_value(b -> storage_availability(btech.availability, ts, b), site)
        for ts in 1:hours
            avail = power_avail(ts)
            # Charge and discharge within the power built, through one
            # converter (add_shared_power_limit!)
            add_shared_power_limit!(model, c_(ts), d(ts), 1.0, P * avail;
                base_name = "bt_pow_cap_$(tag)_ts$(ts)$(suffix)")
        end
        # SOC between soc_min and soc_max of the energy built, as the
        # dispatch runs the batteries it builds (max_DoD). The start of the
        # day is its end, or held by the inter-day state (add_inter_day_state!)
        lo_frac = site_value(site, btech.soc_min)
        hi_frac = max(site_value(site, btech.soc_max), lo_frac)
        for ts in 1:hours
            @constraint(model, e(ts) <= hi_frac * E,
                base_name = "bt_soc_cap_$(tag)_ts$(ts)$(suffix)")
            lo_frac > 0 && @constraint(model, e(ts) >= lo_frac * E,
                base_name = "bt_soc_min_$(tag)_ts$(ts)$(suffix)")
        end
        for (flow, fname) in ((c_, "bt_charge"), (d, "bt_discharge"))
            add_storage_ramp_constraints!(model, flow,
                P, NaN, site_value(site, btech.ramp_up),
                site_value(site, btech.ramp_down), tres, hours, power_avail;
                name = "$(fname)_$(tag)", suffix = suffix)
        end
        ch_eff = site_value(site, btech.charge_efficiency)
        dis_eff = site_value(site, btech.discharge_efficiency)
        # Skip SOC dynamics if efficiency is zero (tech not at this node)
        if dis_eff <= 0.0 || ch_eff <= 0.0
            for ts in 0:hours
                @constraint(model, e(ts) <= 0,
                    base_name = "bt_soc_zero_$(tag)_ts$(ts)$(suffix)")
            end
            for ts in 1:hours
                @constraint(model, d(ts) <= 0,
                    base_name = "bt_dis_zero_$(tag)_ts$(ts)$(suffix)")
                @constraint(model, c_(ts) <= 0,
                    base_name = "bt_ch_zero_$(tag)_ts$(ts)$(suffix)")
            end
        else
            # SOC in MWh; charge/discharge in MW over a step of tres hours
            for ts in 1:hours
                @constraint(model,
                    e(ts) == e(ts - 1)
                        + tres * (ch_eff * c_(ts) - (1.0/dis_eff) * d(ts)),
                    base_name = "bt_soc_dyn_$(tag)_ts$(ts)$(suffix)")
            end
            if soc_change !== nothing && haskey(soc_change, (bt, s))
                @constraint(model, e(hours) == e(0) + soc_change[(bt, s)],
                    base_name = "bt_soc_link_$(tag)$(suffix)")
            else
                # The day closes on itself, at the level that suits it
                @constraint(model, e(hours) == e(0),
                    base_name = "bt_soc_cyc_$(tag)$(suffix)")
            end
        end
    end
    return dis, ch, soc
end

"""
    add_day_operational_constraints!(model, ps_vars, vars, input, year_idx, day_idx, demand, start_hour)

Add operational constraints for a representative day by delegating to power_system.jl
and transmission_dc.jl functions. Only master-specific logic (capacity precomputation,
technology dispatch, RE enforcement, sectoral LoL) remains here.

Returns `(tech_output, tech_day_cost, tech_spend)`: the candidate
technologies' dispatch and their operating cost that `day_operational_cost`
does not see (the offer-curve fuel cost of technologies with a
`fuel_cost_curve`, the curtailment penalty of candidate renewables, the
battery technologies' maintenance and throughput degradation, converter,
line-flow and start-up costs), unscaled like `day_operational_cost`; the
callers scale both to the year the same way. `tech_spend` is the money part
of `tech_day_cost` (no penalty, no degradation), for `day_operating_spend`. With `curtailment`, the
day's per-system curtailment, renewable output and RE-3c exemption are
added to the year's with `period_scale` for its annual curtailment limit,
which the caller adds (`add_curtailment_limit!`).

CRITICAL: This links investment decisions to operational feasibility.
"""
function add_day_operational_constraints!(
    model::Model,
    ps_vars::PowerSystemVariables,
    vars::MasterProblemVariables,
    input::MasterProblemInput,
    year_idx::Int,
    day_idx::Int,
    demand::Matrix{Float64},
    start_hour::Int;
    # TSAM inter-period SOC linking overrides (optional)
    initial_soc_overrides::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing,
    final_soc_targets::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing,
    # The same for the candidate battery technologies: (technology, site) =>
    # the change of the SOC over the period (add_battery_tech_day!)
    bat_tech_soc_change::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing,
    # TSAM inter-period reservoir-level linking overrides (optional, seasonal hydro)
    initial_reservoir_overrides::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing,
    final_reservoir_targets::Union{Nothing, Dict{Tuple{Int,Int}, Any}} = nothing,
    # Inter-system DC-OPF: external flow contributions at border buses
    # (bus, hour) => AffExpr to add to flow_sum in KCL
    external_injections::Union{Nothing, Dict{Tuple{Int,Int}, AffExpr}} = nothing,
    # Share of the existing renewables' energy each system may curtail
    # beyond the curtailment limit to stay under its RE growth cap
    # (re_cap_exemption)
    re_cap_exempt::Vector{Float64} = Float64[],
    # The year's curtailment limit: the day's terms are added to it with
    # the day's weight in the year (add_curtailment_limit!)
    curtailment::Union{Nothing, CurtailmentYear} = nothing,
    period_scale::Float64 = 1.0
)
    hours = size(demand, 1)
    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    n_buses = input.network.num_buses
    b2n = input.network.bus_to_node

    # Apply demand growth
    growth_factor = (1.0 + input.demand_growth)^(year_idx - 1)

    # =========================================================================
    # Precompute total capacity per generator/battery per bus for this year
    # These are AffExpr (may contain investment variables) passed to power_system.jl
    # =========================================================================
    total_cap_gen = Dict{Tuple{Int,Int}, Any}()
    for g in 1:n_gen
        gen = input.generators[g]
        for b in ps_vars.buses_of_gen[g]
            cap = AffExpr(0.0)
            rated_power = gen.rated_power[b]
            lifetime = gen.life_time[b]
            initial_age = gen.initial_age[b]
            age_at_year = initial_age + (year_idx - 1)
            degradation_rate = gen.degradation_rate[b]

            if in_lifetime(age_at_year, lifetime) && rated_power > 0
                deg_factor = (1.0 - degradation_rate) ^ age_at_year
                add_to_expression!(cap, rated_power * deg_factor)
            elseif rated_power > 0
                life_ext_var = vars.gen_life_extension[year_idx][g][b]
                if life_ext_var !== nothing
                    add_to_expression!(cap, life_ext_var)
                end
            end

            total_cap_gen[(g, b)] = cap
        end
    end

    total_cap_bat_power = Dict{Tuple{Int,Int}, Any}()
    total_cap_bat_energy = Dict{Tuple{Int,Int}, Any}()
    for bi in 1:n_bat
        bat = input.batteries[bi]
        for b in ps_vars.buses_of_bat[bi]
            total_cap_bat_power[(bi, b)] = battery_power_in_service(vars, bat, bi, b, year_idx)
            total_cap_bat_energy[(bi, b)] = battery_energy_in_service(vars, bat, bi, b, year_idx)
        end
    end

    # =========================================================================
    # Technology Generation Variables (per-technology investment dispatch)
    # Technologies are master-only concepts — not in power_system.jl
    # =========================================================================
    n_tech = length(input.technologies)
    n_bat_tech = length(input.battery_technologies)
    # Where each can have capacity this year (none before it can enter service)
    year_tech_sites = tech_sites_in_year(vars, input, year_idx)
    year_bat_tech_sites = bat_tech_sites_in_year(vars, input, year_idx)

    tech_output = nothing
    # Capacity of each technology in service this year, per site
    tech_caps = Dict{Tuple{Int,Int}, Any}()
    # Fuel cost of technologies with an offer curve (day_operational_cost
    # charges the others their flat fuel_cost)
    tech_curve_cost = AffExpr(0.0)
    if n_tech > 0
        tech_output, tech_caps, tech_curve_cost = add_tech_day!(model, input,
            year_tech_sites, (t, s) -> tech_site_capacity(vars, input, t, s, year_idx),
            start_hour, hours; suffix = "_y$(year_idx)_d$(day_idx)")
    end
    # A bus's share of its site's capacity (for the reserves)
    tech_cap(t, b) = bus_share(s -> tech_caps[(t, s)], year_tech_sites[t], b)

    bat_tech_discharge = nothing
    bat_tech_charge = nothing
    bat_tech_soc = nothing
    # Power built and still in service this year at a bus (for the reserves)
    bt_pow(bt, b) = bat_tech_power_built(vars, input, bt, b, year_idx)
    if n_bat_tech > 0
        bat_tech_discharge, bat_tech_charge, bat_tech_soc = add_battery_tech_day!(
            model, input, year_bat_tech_sites,
            (bt, s) -> bat_tech_site_power(vars, input, bt, s, year_idx),
            (bt, s) -> bat_tech_site_energy(vars, input, bt, s, year_idx),
            start_hour, hours; suffix = "_y$(year_idx)_d$(day_idx)",
            soc_change = bat_tech_soc_change)
    end
    # The day's candidate units, for its operation in the results
    # (record_master_day!, extract_master_operation)
    get!(() -> Dict{Tuple{Int,Int}, Any}(), model.ext, :master_day_candidates)[(year_idx, day_idx)] =
        (tech_output = tech_output, tech_cap = tech_cap,
         bat_tech_discharge = bat_tech_discharge, bat_tech_charge = bat_tech_charge,
         bat_tech_soc = bat_tech_soc)

    # =========================================================================
    # Build day input NamedTuple for power_system.jl / transmission_dc.jl
    # =========================================================================
    n_nodes = input.network.num_nodes
    demand_slice = Matrix{Float64}(undef, hours, n_nodes)
    for t in 1:hours, n in 1:n_nodes
        demand_slice[t, n] = demand[t, n] * growth_factor
    end

    # The day model reads availability and inflow by its own step t = 1..hours
    day_generators = generators_for_day(input, start_hour, hours)

    day_input = (
        generators = day_generators,
        batteries = batteries_for_day(input, start_hour, hours),
        network = input.network,
        demand = demand_slice,
        temporal = (hours = hours, resolution_hours = input.temporal_resolution_hours),
        year = input.base_year + year_idx - 1,
        base_year = input.base_year,
        mode = "economic_dispatch",
        # The day's rows and variables built by the dispatch's functions carry
        # its year and day, as the master's own (name_suffix)
        name_suffix = "_y$(year_idx)_d$(day_idx)",
        reserve_static_requirement = input.reserve_static_requirement,
        reserve_static_default_ratio = input.reserve_static_default_ratio,
        reserve_dynamic_requirement = input.reserve_dynamic_requirement,
        reserve_duration = input.reserve_duration,
        dynamic_reserve_contribution = input.dynamic_reserve_contribution,
        # Reserves are pooled per system (one per original system of a merged run)
        reserve_node_groups = system_node_groups(input.co2_budget_groups, n_nodes),
        inertia_limit = input.inertia_limit,
        inertia_limit_hourly = Float64[],
        rooftop_generation = nothing,
        re_penetration_target = 0.0,
        soc_end_tolerance = 0.0,
        min_cycling_ratio = 0.0,
        min_cycling_period_days = 1.0,
        loss_model = input.loss_model,
        pwl_loss_tolerance_mw = input.pwl_loss_tolerance_mw,
        gen_cost_curves = input.gen_cost_curves,
        bat_cost_curves = input.bat_cost_curves,
        # Rolling-horizon seam slots are not applicable inside the master's
        # representative-day subproblems (each day is solved fresh, with no
        # seam to a prior day). Provide empty Dicts so the shared
        # power_system.jl constraint builders fall back to their no-boundary
        # paths instead of erroring on a missing field.
        generator_output_prev = Dict{Int, Dict{Int, Float64}}(),
        reservoir_level_prev = Dict{Int, Dict{Int, Float64}}(),
    )

    # =========================================================================
    # DELEGATE to power_system.jl constraint functions
    # =========================================================================
    add_generator_constraints!(model, ps_vars, day_input;
        capacity_override=total_cap_gen)
    add_battery_constraints!(model, ps_vars, day_input;
        capacity_override_power=total_cap_bat_power,
        capacity_override_energy=total_cap_bat_energy,
        initial_soc_overrides=initial_soc_overrides,
        final_soc_targets=final_soc_targets)
    # Reservoir water balance / cyclic level — gives hydro an energy budget in
    # the master (previously omitted, so hydro was over-credited as firm MW).
    # When TSAM seasonal linking is active the cyclic closure is replaced by the
    # period's free start and end (overrides below). No-op with no reservoir.
    # The reservoirs' level bounds include the capacity built so far
    res_cap = Dict{Tuple{Int,Int}, Any}()
    for (g, gen) in enumerate(input.generators), b in 1:n_buses
        gen.reservoir_capacity[b] > 0 && gen.reservoir_invest_max[b] > 0 || continue
        res_cap[(g, b)] = reservoir_in_service(vars, gen, g, b, year_idx)
    end
    add_reservoir_constraints!(model, ps_vars, day_input;
        initial_reservoir_overrides=initial_reservoir_overrides,
        final_reservoir_targets=final_reservoir_targets,
        capacity_override=res_cap, close_day=true)
    # The units the master builds hold reserve as they will in the dispatch
    add_reserve_constraints!(model, ps_vars, day_input;
        capacity_override=total_cap_gen,
        battery_capacity_override=total_cap_bat_power,
        demand_scale=1.0,  # demand already scaled in demand_slice
        extra_headroom=master_unit_headroom(input, start_hour, tech_output,
            tech_cap, bat_tech_discharge, bat_tech_charge, bt_pow;
            model = model, bt_soc = bat_tech_soc,
            bt_site_power = (bt, s) -> bat_tech_site_power(vars, input, bt, s, year_idx),
            bt_site_energy = (bt, s) -> bat_tech_site_energy(vars, input, bt, s, year_idx),
            suffix = "_y$(year_idx)_d$(day_idx)"))
    add_inertia_constraints!(model, ps_vars, day_input)
    # AC/DC and frequency converters as the dispatch models them, at their
    # rated power plus the converter capacity the master builds
    conv_cap = Dict{Tuple{String,Int}, AffExpr}(
        key => converter_capacity(vars, conv, key, year_idx)
        for (key, conv) in master_converters(input.network))
    add_converter_constraints!(model, ps_vars, day_input; capacity_override=conv_cap)

    # =========================================================================
    # Build extra injection function for balance (master-specific terms)
    # =========================================================================
    extra_fn = (bus, t) -> begin
        expr = AffExpr(0.0)
        # Technology generation
        if tech_output !== nothing
            for tc in 1:n_tech
                add_to_expression!(expr, tech_output[tc, bus, t])
            end
        end
        # Battery technology net discharge
        if bat_tech_discharge !== nothing
            for btc in 1:n_bat_tech
                add_to_expression!(expr, bat_tech_discharge[btc, bus, t])
                add_to_expression!(expr, -1.0, bat_tech_charge[btc, bus, t])
            end
        end
        # Inter-system external injections
        if external_injections !== nothing && haskey(external_injections, (bus, t))
            add_to_expression!(expr, external_injections[(bus, t)])
        end
        return expr
    end

    # =========================================================================
    # DELEGATE to transmission_dc.jl / power_system.jl for power balance
    # =========================================================================
    # The DC network of input.network, as in the dispatch (has_dc_network):
    # its lines (or adjacency links) and its transformers
    line_flow_cost = AffExpr(0.0)
    if has_dc_network(input.network)
        transmission = TransmissionDC(input.network; loss_model = input.loss_model,
                                      loss_tolerance_mw = input.pwl_loss_tolerance_mw)
        # Line capacity: base plus the line's share of the MW built on its
        # corridor so far (`corridor_build_shares`: the corridor's lines
        # split what is built on it; transmission.lines includes transformers)
        line_cap_override = Dict{Int, Any}()
        expandable = Set{Int}()
        expansion = Dict{Int, Float64}()
        shares = corridor_build_shares(transmission, input.network)
        for (l, (from, to)) in enumerate(transmission.lines)
            cap = AffExpr(transmission.line_capacities[l])
            built = transfer_capacity_built(vars, from, to, year_idx)
            # A corridor whose investment limit is 0 is not expandable
            extra = transfer_expansion_max(vars, from, to, year_idx)
            if built !== nothing && extra > 0 && shares[l] > 0
                push!(expandable, l)
                expansion[l] = extra * shares[l]
                add_to_expression!(cap, shares[l], built)
            end
            line_cap_override[l] = cap
        end
        add_dc_constraints!(model, transmission, ps_vars, day_input;
            extra_injections_fn=extra_fn, expandable_lines=expandable,
            expansion_max=expansion)
        add_line_capacity_constraints!(model, transmission, ps_vars, day_input;
            capacity_override=line_cap_override)
        line_flow_cost = add_line_flow_cost!(model, transmission, ps_vars, input, hours;
            suffix = "_y$(year_idx)_d$(day_idx)")
    else
        add_demand_constraints!(model, ps_vars, day_input;
            extra_injections_fn=extra_fn)
    end

    # =========================================================================
    # DELEGATE curtailment to power_system.jl
    # =========================================================================
    add_curtailment_constraints!(model, ps_vars, day_input;
        capacity_override=total_cap_gen)

    # =========================================================================
    # Sectoral split of the load shed (M2) — master-specific
    # =========================================================================
    remainder_premium = add_day_sectoral_shed_constraints!(model, ps_vars, input,
        demand_slice, start_hour, growth_factor; label = "y$(year_idx)_d$(day_idx)")

    # The RE target is annual (add_re_target_constraints!): the caller adds
    # the day's system_day_renewable, system_day_generation and
    # system_day_demand to the year's (add_day_re!).

    # =========================================================================
    # Curtailment of the candidate technologies: its cost, and the annual
    # curtailment limit (master-specific: the day's curtailment and renewable
    # output per system go to the year's, add_curtailment_limit!)
    # =========================================================================
    tech_day_cost = AffExpr(0.0)
    # Unclassified sectoral remainder above plain VOLL (as the dispatch prices it)
    add_to_expression!(tech_day_cost, remainder_premium)

    # The candidates' curtailment (variable renewables only, as the
    # dispatch's), cap × avail − output, pays curtailment_cost like the
    # existing units' (day_operational_cost), with or without a
    # curtailment limit: the dispatch charges it on what the master builds
    if tech_output !== nothing && input.curtailment_cost > 0   # the highest of a merged run's systems
        for (tc, tech) in enumerate(input.technologies)
            is_variable_renewable(tech, 1) || continue
            for (s, site) in enumerate(year_tech_sites[tc])
                price = node_penalty(input, :curtailment_cost, input.curtailment_cost, site.node)
                for ts in 1:hours
                    avail = site_value(
                        b -> tech_availability_at(tech, start_hour + ts - 1, b), site)
                    add_to_expression!(tech_day_cost, avail * price, tech_caps[(tc, s)])
                    add_to_expression!(tech_day_cost, -price, site_var(tech_output, tc, s, ts))
                end
            end
        end
    end
    if limits_curtailment(input)
        curtailment === nothing ||
            add_period_curtailment!(curtailment,
                system_day_curtailment(ps_vars, tech_output, tech_cap,
                                       input, start_hour, hours),
                system_day_renewable(ps_vars, tech_output, input, hours),
                re_cap_exempt_energy(input, re_cap_exempt, year_idx, start_hour, hours),
                period_scale)
    end

    add_to_expression!(tech_day_cost, tech_curve_cost)
    add_to_expression!(tech_day_cost,
        battery_tech_operating_cost(input, bat_tech_charge, bat_tech_discharge, hours))
    # Converter variable cost, flow cost of lines with a per-MW·km cost and
    # (LP-relaxed) start-ups, as the dispatch charges them
    converter_cost = add_converter_objective_terms(ps_vars, day_input)
    startup_cost = add_day_commitment!(model, ps_vars, input, total_cap_gen, year_idx, hours;
        suffix = "_y$(year_idx)_d$(day_idx)")
    add_to_expression!(tech_day_cost, converter_cost)
    add_to_expression!(tech_day_cost, line_flow_cost)
    add_to_expression!(tech_day_cost, startup_cost)

    # The money of those (day_operating_spend): no curtailment penalty, no
    # sectoral shed premium, no battery degradation
    tech_spend = AffExpr(0.0)
    for c in (tech_curve_cost, converter_cost, line_flow_cost, startup_cost,
              battery_tech_operating_cost(input, bat_tech_charge, bat_tech_discharge, hours;
                                          degradation = false))
        add_to_expression!(tech_spend, c)
    end

    # The caller scales tech_day_cost with the day cost (calculate_day_operational_cost_tsam)
    return tech_output, tech_day_cost, tech_spend
end

"""
    add_line_flow_cost!(model, transmission, ps_vars, input, hours; suffix="") -> AffExpr

Unscaled cost of the flow on the lines that charge one per MWh (their
`flow_cost`, e.g. distance × cost per MW·km of an inter-system link):
`flow_cost × |flow|` per line and step, with `|flow|` an auxiliary variable
above `±flow` (the objective keeps it tight). Each line pays its own cost,
as in the dispatch (`add_line_flow_costs!`), with its names
(`line_flow_abs_l{l}_t{t}{suffix}`, rows `…_pos`, `…_neg`); transformers pay
none.
"""
function add_line_flow_cost!(model::Model, transmission::TransmissionDC,
                             ps_vars::PowerSystemVariables,
                             input::MasterProblemInput, hours::Int; suffix::String = "")
    cost = AffExpr(0.0)
    for (l, c) in enumerate(line_flow_costs(transmission, input.network))
        c > 0 || continue
        for t in 1:hours
            pf = ps_vars.power_flow_by_line[l][t]
            nm = "line_flow_abs_l$(l)_t$(t)$(suffix)"
            a = @variable(model, lower_bound = 0, base_name = nm)
            @constraint(model, a >= pf, base_name = "$(nm)_pos")
            @constraint(model, a >= -pf, base_name = "$(nm)_neg")
            add_to_expression!(cost, c, a)
        end
    end
    return cost
end

"""
    line_flow_costs(transmission, network) -> Vector{Float64}

`flow_cost` of each branch of `transmission`, in its order: the network's
transmission lines (self-loops dropped, as `TransmissionDC` does), then the
transformers at 0.
"""
function line_flow_costs(transmission::TransmissionDC, network::NetworkConfig)
    costs = zeros(length(transmission.lines))
    isempty(network.transmission_lines) && return costs
    l = 0
    for tl in network.transmission_lines
        tl.from_node == tl.to_node && continue
        l += 1
        l <= length(costs) || break
        costs[l] = tl.flow_cost
    end
    return costs
end

"""
    add_day_commitment!(model, ps_vars, input, total_cap_gen, year_idx, hours;
                        suffix="") -> AffExpr

LP-relaxed unit commitment of a representative day, when the dispatch
commits units (`input.unit_commitment`). Each thermal (or reservoir) unit
with a start-up cost or a minimum power gets an online capacity `u[t]`
(MW, at most the unit's capacity this year):

    gen_output[t] ≤ u[t],   gen_output[t] ≥ min_power × u[t],
    startup[t] ≥ u[t] − u[t−1]   (cyclic over the day)

Variables `uc_online_g{g}_b{b}{suffix}[t]`, `uc_startup_g{g}_b{b}{suffix}[t]`;
rows `uc_online_max_*`, `uc_out_max_*`, `uc_out_min_*`, `uc_startup_def_*`
(`…_g{g}_b{b}_t{t}{suffix}`).

A start of the whole unit (startup = its rated power) costs `start_up_cost`,
so a MW started costs `start_up_cost / rated`, with `rated` the unit's
degraded rated power this year as the dispatch sees it. Minimum up and down
times are not modelled.

Returns the start-up cost divided by the step length: the caller scales
the day cost by the step length and the day's weight, and a start-up is an
event, not energy. Each unit's share is kept in
`model.ext[:master_startup][ps_vars][(g, b)]`, for its NPV.
"""
function add_day_commitment!(model::Model, ps_vars::PowerSystemVariables,
                             input::MasterProblemInput, total_cap_gen::AbstractDict,
                             year_idx::Int, hours::Int; suffix::String = "")
    cost = AffExpr(0.0)
    input.unit_commitment || return cost
    tres = max(1.0, input.temporal_resolution_hours)
    for (g, gen) in enumerate(input.generators)
        # Committed units only, as in the dispatch (no variable renewable)
        for b in committed_buses(gen, ps_vars.buses_of_gen[g])
            suc = gen.start_up_cost[b]
            pmin = gen.min_power[b]
            rated = gen.rated_power[b] *
                (1.0 - gen.degradation_rate[b])^(gen.initial_age[b] + year_idx - 1)
            (rated > 0 && (suc > 0 || pmin > 0)) || continue
            cap = total_cap_gen[(g, b)]
            u = @variable(model, [1:hours], lower_bound = 0,
                          base_name = "uc_online_g$(g)_b$(b)$(suffix)")
            su = @variable(model, [1:hours], lower_bound = 0,
                           base_name = "uc_startup_g$(g)_b$(b)$(suffix)")
            unit_cost = AffExpr(0.0)
            for t in 1:hours
                out = ps_vars.gen_output[g, b, t]
                idx = "_g$(g)_b$(b)_t$(t)$(suffix)"
                @constraint(model, u[t] <= cap, base_name = "uc_online_max$(idx)")
                @constraint(model, out <= u[t], base_name = "uc_out_max$(idx)")
                pmin > 0 && @constraint(model, out >= pmin * u[t],
                                        base_name = "uc_out_min$(idx)")
                @constraint(model, su[t] >= u[t] - u[t == 1 ? hours : t - 1],
                            base_name = "uc_startup_def$(idx)")
                if suc > 0
                    add_to_expression!(cost, suc / rated / tres, su[t])
                    add_to_expression!(unit_cost, suc / rated / tres, su[t])
                end
            end
            if suc > 0
                by_day = get!(() -> IdDict{Any, Dict{Tuple{Int,Int}, AffExpr}}(),
                              model.ext, :master_startup)
                get!(() -> Dict{Tuple{Int,Int}, AffExpr}(), by_day, ps_vars)[(g, b)] = unit_cost
            end
        end
    end
    return cost
end

"""
    battery_tech_operating_cost(input, charge, discharge, hours; degradation=true) -> AffExpr

Unscaled operating cost of the candidate battery technologies over `hours`
steps, as the dispatch charges the batteries they become: `maintenance_cost`
on charge and discharge, `throughput_degradation_cost` on discharge (left
out with `degradation = false`).
`charge`/`discharge` are indexed [technology, bus, step]; `nothing` when the
system has no battery technology.
"""
function battery_tech_operating_cost(input::MasterProblemInput, charge, discharge, hours::Int;
                                     degradation::Bool = true)
    cost = AffExpr(0.0)
    (charge === nothing || discharge === nothing) && return cost
    for (bt, btech) in enumerate(input.battery_technologies), b in 1:input.network.num_buses
        mc = btech.maintenance_cost[b]
        dc = degradation ? btech.throughput_degradation_cost[b] : 0.0
        (mc != 0 || dc != 0) || continue
        for ts in 1:hours
            add_to_expression!(cost, mc, charge[bt, b, ts])
            add_to_expression!(cost, mc + dc, discharge[bt, b, ts])
        end
    end
    return cost
end

"""
    add_day_sectoral_shed_constraints!(model, ps_vars, input, demand_slice,
                                       start_hour, growth_factor; label=nothing)

Split each bus's load shed of a representative day into per-sector shed plus
an unclassified remainder, as the dispatch does (SEC-1, SEC-2):

- each sector sheds at most its own demand at the bus
  (`sectoral_demand[t, parent node] × demand_fraction × growth`);
- `load_shed − Σ sector shed` lies in [0, bus demand not covered by any sector].

The sectoral shed is part of `load_shed`, not an extra injection: the bus can
shed at most its demand (PB-1b). `day_operational_cost` charges `load_shed` at
VOLL and adds the criticality premium on the sectoral part. `label` names the
constraints; `nothing` leaves them unnamed (Benders subproblems).

Returns the unscaled premium of the unclassified remainder above VOLL
(the node's `loss_of_load`): `VOLL × (m − 1) × (load_shed − Σ sector shed)`, with `m` the remainder's
multiplier (`sector_remainder_multiplier`, the dispatch's rule); the caller
adds it to the day's cost.
"""
function add_day_sectoral_shed_constraints!(model, ps_vars, input, demand_slice,
                                            start_hour::Int, growth_factor::Float64;
                                            label::Union{Nothing, String} = nothing)
    premium = AffExpr(0.0)
    lol = ps_vars.loss_of_load_sectoral
    (lol === nothing || isempty(lol)) && return premium
    hours = size(demand_slice, 1)
    for t in 1:hours, b in 1:input.network.num_buses
        ps_vars.load_shed[b, t] isa VariableRef || continue   # no demand at the bus
        parent = input.network.bus_to_node[b]
        frac = input.network.buses[b].demand_fraction
        sector_shed = AffExpr(0.0)
        sector_demand = 0.0
        sec_vals = Dict{String, Float64}()
        for (sector, lol_vars) in lol
            sec_val = 0.0
            sec_dem = get(input.sectoral_demand, sector, nothing)
            if sec_dem !== nothing && size(sec_dem, 1) > 0 && parent <= size(sec_dem, 2)
                hour_in_year = mod1(start_hour + t - 1, size(sec_dem, 1))
                sec_val = max(0.0, sec_dem[hour_in_year, parent] * frac * growth_factor)
            end
            sec_vals[sector] = sec_val
            sector_demand += sec_val
            add_to_expression!(sector_shed, lol_vars[b, t])
            @constraint(model, lol_vars[b, t] <= sec_val,
                base_name = label === nothing ? "" : "lol_sec_ub_$(sector)_$(label)_n$(b)_t$(t)")
        end
        residual_cap = max(0.0, demand_slice[t, parent] * frac - sector_demand)
        @constraint(model, ps_vars.load_shed[b, t] - sector_shed >= 0.0,
            base_name = label === nothing ? "" : "lol_sec_sum_$(label)_n$(b)_t$(t)")
        @constraint(model, ps_vars.load_shed[b, t] - sector_shed <= residual_cap,
            base_name = label === nothing ? "" : "lol_sec_residual_$(label)_n$(b)_t$(t)")
        m = sector_remainder_multiplier(keys(lol), input.sectoral_criticality,
                                        s -> sec_vals[s])
        if m != 1.0
            voll = node_penalty(input, :loss_of_load, input.loss_of_load_penalty, parent)
            add_to_expression!(premium, voll * (m - 1.0), ps_vars.load_shed[b, t])
            add_to_expression!(premium, -voll * (m - 1.0), sector_shed)
        end
    end
    return premium
end

"""
    co2_cost_per_mwh(input, unit, b)

Carbon cost of one MWh produced by `unit` (generator or technology) at bus `b`
(\$/t × t/MWh_e, see `co2_per_mwh`), as the dispatch charges it: the price of
the bus's system.
"""
co2_cost_per_mwh(input::MasterProblemInput, unit, b::Int) =
    node_penalty(input, :co2_cost, input.co2_cost, input.network.bus_to_node[b]) *
    co2_per_mwh(input, unit, b)

"""
    tech_curve_segments(input, tc, b)

Offer-curve segments of candidate technology `tc` at bus `b`, or `nothing`
when it has no curve there and is priced at its flat `fuel_cost`, the same
rule the generators follow. A single segment (a flat curve) prices the
output at its own marginal cost.
"""
function tech_curve_segments(input::MasterProblemInput, tc::Int, b::Int)
    bus_curves = get(input.tech_cost_curves, tc, nothing)
    bus_curves === nothing && return nothing
    segs = get(bus_curves, b, nothing)
    return (segs === nothing || isempty(segs)) ? nothing : segs
end

"""
    site_curve_segments(input, tc, site)

Offer curve of candidate technology `tc` at `site`, or `nothing` when it is
priced at its flat `fuel_cost` there. The curve its buses carry; when they
differ (a zone over nodes with different curves), every bus's segments at
the bus's share of the site, cheapest first: the offer of the site's
capacity as it lies on its buses. A site with a curve at some of its buses
only is an error (its buses without one would be priced twice).
"""
function site_curve_segments(input::MasterProblemInput, tc::Int, site::CandidateSite)
    curves = [tech_curve_segments(input, tc, b) for b in site.buses]
    all(isnothing, curves) && return nothing
    any(isnothing, curves) &&
        error("Technology $(input.technologies[tc].name) has an offer curve at some of " *
              "the buses of the site of node $(site.node) only; give it to all of them " *
              "or to none.")
    same(a, b) = length(a) == length(b) &&
        all(x.fraction == y.fraction && x.marginal_cost == y.marginal_cost
            for (x, y) in zip(a, b))
    all(c -> same(c, curves[1]), curves) && return curves[1]
    merged = Dict{Float64, Float64}()
    for (c, w) in zip(curves, site.shares), seg in c
        merged[seg.marginal_cost] = get(merged, seg.marginal_cost, 0.0) + w * seg.fraction
    end
    return [CostSegment(merged[cost], cost) for cost in sort!(collect(keys(merged)))]
end

"""
    add_tech_curve_segments!(model, input, tech_output, tc, s, cap, avails, cost;
                             suffix="")

Price candidate technology `tc`'s output at its site `s` with its offer
curve, as the dispatch prices the generator it becomes: the output is split
into one variable per segment, segment k is capped at
`fraction_k × cap × avails[ts]` and its marginal cost is added to `cost`.
`tech_output` is the day's output (`BusShares`); `cap` is the site's
capacity in service (an expression of the master's variables). No-op
without a curve (`site_curve_segments`).
"""
function add_tech_curve_segments!(model::Model, input::MasterProblemInput,
                                  tech_output::BusShares, tc::Int, s::Int, cap,
                                  avails::Vector{Float64},
                                  cost::AffExpr; suffix::String = "")
    site = tech_output.sites[tc][s]
    segs = site_curve_segments(input, tc, site)
    segs === nothing && return nothing
    n_seg = length(segs)
    sv = @variable(model, [k=1:n_seg, ts=1:length(avails)], lower_bound = 0,
                   base_name = "tech_seg_t$(tc)_n$(site.node)$(suffix)")
    for ts in eachindex(avails)
        @constraint(model, site_var(tech_output, tc, s, ts) == sum(sv[k, ts] for k in 1:n_seg),
                    base_name = "tech_seg_sum_t$(tc)_n$(site.node)_ts$(ts)$(suffix)")
        for k in 1:n_seg
            @constraint(model, sv[k, ts] <= segs[k].fraction * avails[ts] * cap,
                        base_name = "tech_seg_cap_t$(tc)_n$(site.node)_k$(k)_ts$(ts)$(suffix)")
            add_to_expression!(cost, segs[k].marginal_cost, sv[k, ts])
        end
    end
    return sv
end

"""
    day_operational_cost(ps_vars, input, hours; tech_output=nothing)

Unscaled operating cost of one representative day or TSAM period: fuel,
maintenance and CO2, load shedding, curtailment, battery maintenance (on
charge and discharge) and throughput, and the reserve and inertia
shortfalls. The callers scale it to a year. Fixed O&M is not an operating
cost: it is charged per year on the capacity in service
(`build_annual_asset_cost`).
"""
function day_operational_cost(
    ps_vars::PowerSystemVariables,
    input::MasterProblemInput,
    hours::Int;
    tech_output::Union{Nothing, Any} = nothing
)::AffExpr
    n_gen = length(input.generators)
    n_buses = input.network.num_buses
    n_nodes = input.network.num_nodes

    cost = AffExpr(0.0)
    b2n = input.network.bus_to_node
    price(name, value, n) = node_penalty(input, name, value, n)
    voll(b) = price(:loss_of_load, input.loss_of_load_penalty, b2n[b])

    for t in 1:hours
        for g in 1:n_gen
            for n in ps_vars.buses_of_gen[g]
                add_gen_step_cost!(cost, ps_vars, input, g, n, t)
            end
        end

        if tech_output !== nothing
            n_tech = length(input.technologies)
            for tc in 1:n_tech
                tech = input.technologies[tc]
                for b in 1:n_buses
                    co2 = co2_cost_per_mwh(input, tech, b)
                    # With an offer curve the fuel is priced per segment
                    # (add_tech_curve_segments!, in tech_day_cost)
                    fuel = tech_curve_segments(input, tc, b) === nothing ? tech.fuel_cost[b] : 0.0
                    total_cost = fuel + tech.maintenance_cost[b] + co2
                    if total_cost > 0
                        add_to_expression!(cost, tech_output[tc, b, t], total_cost)
                    end
                end
            end
        end

        for b in 1:n_buses
            add_to_expression!(cost, ps_vars.load_shed[b, t], voll(b))
        end

        # Curtailment penalty (existing renewable generators).
        # Tech-investment curtailment is penalised separately in
        # add_day_operational_constraints! where the tech_output expression
        # and per-year cumul_cap are accessible. Without this term the master
        # has no incentive to size tech to actual absorption capacity —
        # excess renewable is spilled "for free", so master overbuilds and
        # operational reveals the gap (curtailment 40-65% from year 2042 on
        # despite the configured max_curtailment_ratio = 5%).
        for n in 1:n_nodes
            add_to_expression!(cost, node_hour_term(ps_vars.curtailment, n, t),
                price(:curtailment_cost, input.curtailment_cost, n))
        end

        # Sectoral shed is part of load_shed (add_day_sectoral_shed_constraints!),
        # which is already charged VOLL above: add the criticality premium
        # VOLL × (κ − 1), so a sector's MWh costs VOLL × κ. The unclassified
        # remainder's premium (weighted mean criticality) comes from
        # add_day_sectoral_shed_constraints!.
        if ps_vars.loss_of_load_sectoral !== nothing && !isempty(ps_vars.loss_of_load_sectoral)
            for (sector, lol_vars) in ps_vars.loss_of_load_sectoral
                criticality = get(input.sectoral_criticality, sector, 1.0)
                for n in 1:n_buses
                    add_to_expression!(cost, lol_vars[n, t], voll(n) * (criticality - 1.0))
                end
            end
        end
    end

    n_bat = length(input.batteries)
    for t in 1:hours
        for b in 1:n_bat
            for n in ps_vars.buses_of_bat[b]
                add_bat_step_cost!(cost, ps_vars, input, b, n, t)
            end
        end
    end

    for t in 1:hours
        for n in 1:n_nodes
            add_to_expression!(cost, node_hour_term(ps_vars.reserve_static_loss, n, t),
                price(:loss_of_reserve_static, input.loss_of_reserve_static, n))
            add_to_expression!(cost, node_hour_term(ps_vars.reserve_dynamic_loss, n, t),
                price(:loss_of_reserve_dynamic, input.loss_of_reserve_dynamic, n))
        end
    end

    if ps_vars.loss_of_inertia !== nothing
        for t in 1:hours
            add_to_expression!(cost, ps_vars.loss_of_inertia[t],
                input.loss_of_inertia_penalty)
        end
    end

    return cost
end

"""
    add_gen_step_cost!(cost, ps_vars, input, g, n, t)

Add existing generator `g`'s operating cost at bus `n` in step `t` (per
step, not × Δt) to `cost`: its fuel (`fuel_cost`, or its offer curve's
segments), maintenance and CO2 price per MWh (no CO2 price with
`co2_price = false`). `day_operational_cost` and the
unit's NPV (`add_unit_day_operation!`) both use it.
"""
function add_gen_step_cost!(cost::AffExpr, ps_vars::PowerSystemVariables,
                            input::MasterProblemInput, g::Int, n::Int, t::Int;
                            co2_price::Bool = true)
    gen = input.generators[g]
    co2 = co2_price ? co2_cost_per_mwh(input, gen, n) : 0.0
    maint_cost = gen.maintenance_cost[n]
    if haskey(ps_vars.gen_seg_output, (g, n))
        # PWL fuel cost via segments
        segs = input.gen_cost_curves[g][n]
        seg_vars = ps_vars.gen_seg_output[(g, n)]
        for k in 1:length(segs)
            add_to_expression!(cost, segs[k].marginal_cost, seg_vars[k, t])
        end
        add_to_expression!(cost, ps_vars.gen_output[g, n, t],
                          maint_cost + co2)
    else
        fuel_cost = gen.fuel_cost[n]
        add_to_expression!(cost, ps_vars.gen_output[g, n, t],
                          fuel_cost + maint_cost + co2)
    end
    return cost
end

"""
    add_bat_step_cost!(cost, ps_vars, input, b, n, t)

Add existing battery `b`'s operating cost at bus `n` in step `t` (per step)
to `cost`: maintenance per MWh charged and discharged, as in the dispatch,
and its throughput cost (or offer curve) on the discharge.
"""
function add_bat_step_cost!(cost::AffExpr, ps_vars::PowerSystemVariables,
                            input::MasterProblemInput, b::Int, n::Int, t::Int)
    bat = input.batteries[b]
    mc = bat.maintenance_cost[n]
    if mc != 0
        add_to_expression!(cost, mc, ps_vars.bat_charge[b, n, t])
        add_to_expression!(cost, mc, ps_vars.bat_discharge[b, n, t])
    end
    if haskey(ps_vars.bat_seg_discharge, (b, n))
        segs = input.bat_cost_curves[b][n]
        seg_vars = ps_vars.bat_seg_discharge[(b, n)]
        for k in 1:length(segs)
            add_to_expression!(cost, segs[k].marginal_cost, seg_vars[k, t])
        end
    else
        add_to_expression!(cost, ps_vars.bat_discharge[b, n, t],
                          bat.throughput_degradation_cost[n])
    end
    return cost
end

"""
    day_operating_spend(ps_vars, input, hours; tech_output=nothing, tech_spend=nothing) -> AffExpr

The money a representative day (or TSAM period) spends, unscaled like
`day_operational_cost`, for the `budget_scope: total` budget: the existing
generators' fuel (or offer-curve segments) and maintenance, the candidate
technologies' fuel and maintenance, the existing batteries' maintenance, and
`tech_spend` (`add_day_operational_constraints!`: offer curves of
technologies, battery-technology maintenance, converter, line-flow and
start-up costs), the categories of the dispatch's operating budget
(`OPERATING_BUDGET_COSTS`). No modelling penalty (unserved energy, reserve,
inertia, curtailment, RE shortfall), no battery degradation and no CO2 price
(a transfer to the state, not a cost of operation).
"""
function day_operating_spend(ps_vars::PowerSystemVariables, input::MasterProblemInput,
                             hours::Int; tech_output = nothing, tech_spend = nothing)
    spend = AffExpr(0.0)
    n_buses = input.network.num_buses
    for t in 1:hours
        for g in eachindex(input.generators), n in ps_vars.buses_of_gen[g]
            add_gen_step_cost!(spend, ps_vars, input, g, n, t; co2_price = false)
        end
        if tech_output !== nothing
            for (tc, tech) in enumerate(input.technologies), b in 1:n_buses
                fuel = tech_curve_segments(input, tc, b) === nothing ? tech.fuel_cost[b] : 0.0
                c = fuel + tech.maintenance_cost[b]
                c != 0 && add_to_expression!(spend, c, tech_output[tc, b, t])
            end
        end
        for b in eachindex(input.batteries), n in ps_vars.buses_of_bat[b]
            mc = input.batteries[b].maintenance_cost[n]
            mc != 0 || continue
            add_to_expression!(spend, mc, ps_vars.bat_charge[b, n, t])
            add_to_expression!(spend, mc, ps_vars.bat_discharge[b, n, t])
        end
    end
    tech_spend === nothing || add_to_expression!(spend, tech_spend)
    return spend
end

"""
    master_fuel_day_spend(model, input, fuel_day) -> AffExpr

The money of a day's fuel block (`add_master_fuel_day!`, whose cost is
`fuel_day`): the fuel bought and transported and the electrolyzers' variable
and water cost, less the coupled units' flat `fuel_cost` (which
`day_operating_spend` counts and the fuel balance replaces). The fuel
shortfall, excess and unmet non-electric demand penalties are left out.
"""
function master_fuel_day_spend(model::Model, input::MasterProblemInput, fuel_day::AffExpr)
    spend = AffExpr(0.0)
    has_master_fuel(input) || return spend
    add_to_expression!(spend, fuel_day)
    terms = model.ext[:master_fuel_last_day][2]
    for k in (:pe_loss_cost, :pe_excess_cost)
        add_to_expression!(spend, -1.0, terms[k])
    end
    return spend
end

"""
    warn_fewer_rep_days(input, ndays)

Warn when only `ndays` representative days could be selected, fewer than
`representative_days_per_year` (the minimum separation or the data leave
no more); each then stands for more days of the year (`master_day_plan`).
"""
function warn_fewer_rep_days(input::MasterProblemInput, ndays::Integer)
    ndays < input.representative_days_per_year || return nothing
    @warn "Only $(ndays) of the $(input.representative_days_per_year) representative " *
          "days requested could be selected (min_day_separation = " *
          "$(input.min_day_separation)); each stands for 1/$(ndays) of the year"
    return nothing
end

"""
    day_co2_by_group(ps_vars, tech_output, input, hours) -> Vector{AffExpr}

CO2 of a representative day or TSAM period per budget group of
`input.co2_budget_groups`: Σ over steps of output (MW) × `co2_per_mwh`
(t/MWh) of the generators and candidate technologies at the group's nodes.
Per step: the caller scales it by the step length and the day's weight.
"""
function day_co2_by_group(ps_vars::PowerSystemVariables, tech_output,
                          input::MasterProblemInput, hours::Int)
    b2n = input.network.bus_to_node
    out = [AffExpr(0.0) for _ in input.co2_budget_groups]
    for (k, grp) in enumerate(input.co2_budget_groups)
        has_co2_budget(grp) || continue
        in_group = Set(grp.nodes)
        for (g, gen) in enumerate(input.generators), b in ps_vars.buses_of_gen[g]
            b2n[b] in in_group || continue
            f = co2_per_mwh(input, gen, b)
            f == 0.0 && continue
            for t in 1:hours
                add_to_expression!(out[k], f, ps_vars.gen_output[g, b, t])
            end
        end
        tech_output === nothing && continue
        for (tc, tech) in enumerate(input.technologies), b in 1:input.network.num_buses
            b2n[b] in in_group || continue
            f = co2_per_mwh(input, tech, b)
            f == 0.0 && continue
            for t in 1:hours
                add_to_expression!(out[k], f, tech_output[tc, b, t])
            end
        end
    end
    return out
end

"""
    add_co2_budget_constraints!(model, vars, input, y_idx, annual_co2; scenario_idx=0) -> AffExpr

One annual CO2 budget constraint per budget group (one per system), as in
the dispatch: the year's emissions `annual_co2[k]` (t) stay within the
group's budget plus a violation slack. Returns the cost of the slacks at
each group's own violation penalty, to add to the year's operating cost.

`share`: `annual_co2` is that of some of the year's days only (a day
subproblem of the Benders decomposition), and `share(k)` is the variable of
the fraction of group `k`'s budget those days may emit, or nothing for a
budget that is not shared out.
"""
function add_co2_budget_constraints!(model::Model, vars::MasterProblemVariables,
                                     input::MasterProblemInput, y_idx::Int,
                                     annual_co2::Vector{AffExpr}; scenario_idx::Int = 0,
                                     share = nothing)
    cost = AffExpr(0.0)
    for (k, grp) in enumerate(input.co2_budget_groups)
        has_co2_budget(grp) || continue
        tag = scenario_idx > 0 ? "_s$(scenario_idx)" : ""
        viol = @variable(model, lower_bound = 0,
            base_name = "co2_budget_violation$(tag)_y$(y_idx)_$(grp.name)")
        vars.co2_budget_violation[(scenario_idx, y_idx, k)] = viol
        part = share === nothing ? nothing : share(k)
        @constraint(model, annual_co2[k] <= grp.budget * something(part, 1.0) + viol,
            base_name = "co2_budget$(tag)_y$(y_idx)_$(grp.name)")
        add_to_expression!(cost, grp.violation_penalty, viol)
    end
    return cost
end

"""
    add_representative_days_validation!(model, vars, input, targets)

Add operational validation through representative days.
This is CRITICAL for linking investment decisions to actual generation feasibility.

Every year models the same days of the year (`master_day_plan`): the
representative days, then the critical days (lowest renewable supply
against demand), each scaled to the year by the days it stands for.
"""
function add_representative_days_validation!(
    model::Model,
    vars::MasterProblemVariables,
    base_input::MasterProblemInput,
    targets::Dict{Tuple{Int,Int}, Float64};
    scenario::Union{Nothing, Scenario} = nothing,
    scenario_idx::Int = 0
)
    num_years = length(base_input.years)
    timesteps_per_day = 24 ÷ base_input.temporal_resolution_hours
    day_offset = 1000 * scenario_idx   # keeps day names distinct per scenario
    # The same days of the year for every year (and every scenario): the
    # representative days, then the critical days, with the days of the
    # year each stands for
    offsets, day_weights, n_rep = master_day_plan(base_input)
    tres = max(1.0, base_input.temporal_resolution_hours)
    # Least RE share the existing renewables leave each system the year
    # before (re_cap_exemption)
    prev_floor = nothing

    for y_idx in 1:num_years
        # The year's fuel prices; a stochastic scenario operates on its own
        # demand and costs
        input = year_master_input(base_input, y_idx)
        scenario === nothing ||
            (input = scenario_master_input(input, scenario.multipliers, y_idx))

        rep_days = master_rep_days(input, y_idx; offsets)

        if isempty(rep_days)
            @warn "No representative days selected for year $(input.years[y_idx])"
            continue
        end
        # Each day stands for `day_weights` days of the year
        y_idx == 1 && scenario_idx <= 1 && warn_fewer_rep_days(input, n_rep)
        periods = [(h, min(h + timesteps_per_day - 1, size(input.base_demand, 1)) - h + 1,
                    tres * day_weights[k]) for (k, h) in enumerate(rep_days)]
        cap_exempt, prev_floor = re_cap_exemption(input, targets, y_idx, periods, prev_floor)

        year = add_year_days!(model, vars, input, y_idx, rep_days, day_weights, n_rep,
                              cap_exempt; scenario_idx, day_offset)

        budget_counts_operation(input) &&
            record_year_operating_cost!(model, scenario_idx, y_idx, year.day_spends)
        push!(vars.operational_costs[y_idx],
            add_curtailment_limit!(model, input, year.curtailment, y_idx; scenario_idx))
        push!(vars.operational_costs[y_idx],
            add_co2_budget_constraints!(model, vars, input, y_idx, year.co2;
                scenario_idx=scenario_idx))
        push!(vars.operational_costs[y_idx],
            add_re_target_constraints!(model, vars, input, y_idx, targets,
                year.re_energy, year.re_supply, year.re_demand;
                scenario_idx=scenario_idx))
    end
end

"""
    add_year_days!(model, vars, input, y_idx, rep_days, day_weights, n_rep, cap_exempt;
                   scenario_idx=0, day_offset=0) -> NamedTuple

The days of year `y_idx` in `model`: one block per day (first steps
`rep_days`, the first `n_rep` representative and the rest critical, each
standing for `day_weights` days of the year), with its operation
(`add_day_operational_constraints!`), its fuel block (`add_master_fuel_day!`)
and its cost scaled to the year, which starts `vars.operational_costs[y_idx]`.
`input` is the year's (`year_master_input`), `cap_exempt` its
`re_cap_exemption`.

Returns what the year's own rows are written on, each scaled to the year:
`co2` (per budget group), `re_energy`, `re_supply` and `re_demand` (per
system), `curtailment` (`CurtailmentYear`) and `day_spends` (the days' money,
for `budget_scope: total`).

The monolithic master calls it for every year
(`add_representative_days_validation!`); a Benders subproblem for its day
of the year, on copies of the master's capacities (`create_benders_subproblem`).
"""
function add_year_days!(model::Model, vars::MasterProblemVariables,
                        input::MasterProblemInput, y_idx::Int, rep_days::Vector{Int},
                        day_weights::Vector{Float64}, n_rep::Int,
                        cap_exempt::Vector{Float64};
                        scenario_idx::Int = 0, day_offset::Int = 0)
    timesteps_per_day = 24 ÷ input.temporal_resolution_hours
    tres = max(1.0, input.temporal_resolution_hours)
    vars.operational_costs[y_idx] = AffExpr[]
    day_spends = AffExpr[]   # the days' money, for budget_scope: total
    annual_co2 = [AffExpr(0.0) for _ in input.co2_budget_groups]
    # Each system's renewable generation, supply (its generation and net
    # imports) and demand, scaled to the year
    re_energy = [AffExpr(0.0) for _ in master_systems(input)]
    re_supply = [AffExpr(0.0) for _ in re_energy]
    re_demand = zeros(length(re_energy))
    curt_year = CurtailmentYear()

    for (day_idx, start_hour) in enumerate(rep_days)
        end_hour = min(start_hour + timesteps_per_day - 1, size(input.base_demand, 1))
        hours = end_hour - start_hour + 1
        hours < 1 && continue

        day_demand = input.base_demand[start_hour:end_hour, :]
        # Step length × the days of the year this day stands for
        weight = day_weights[day_idx]
        scale = tres * weight

        # Create PowerSystemVariables for this day
        ps_vars = create_day_ps_vars!(model, input, y_idx, day_idx + day_offset, hours,
                                      day_demand)

        # Add operational constraints via delegation to power_system.jl
        tech_output, tech_day_cost, tech_spend = add_day_operational_constraints!(
            model, ps_vars, vars, input, y_idx, day_idx + day_offset, day_demand, start_hour;
            re_cap_exempt = cap_exempt, curtailment = curt_year,
            period_scale = scale
        )

        # Operational cost scaled to the year (candidate technologies' too)
        day_cost = calculate_day_operational_cost_tsam(ps_vars, input, y_idx, hours, weight;
            tech_output=tech_output, tech_day_cost=tech_day_cost)
        # M2 (#89): fuel balance, fuel infrastructure and electrolyzers
        fuel_day = add_master_fuel_day!(model, ps_vars, input, y_idx,
            start_hour, hours, tech_output;
            extra = k -> master_fuel_capacity(vars, input, y_idx, k))
        add_to_expression!(day_cost, fuel_day, weight)
        push!(vars.operational_costs[y_idx], day_cost)
        budget_counts_operation(input) && push!(day_spends,
            year_day_spend(model, ps_vars, input, hours, scale, weight,
                           tech_output, tech_spend, fuel_day))
        record_master_day!(model, scenario_idx, y_idx, ps_vars, input, hours, scale;
            day_idx = day_idx + day_offset, start_hour = start_hour, demand = day_demand,
            kind = day_idx <= n_rep ? "representative" : "critical")

        # The day's CO2, renewable output and demand, scaled to the
        # year like its cost
        for (k, e) in enumerate(day_co2_by_group(ps_vars, tech_output, input, hours))
            add_to_expression!(annual_co2[k], e, scale)
        end
        add_day_re!(re_energy, re_supply, re_demand, ps_vars, tech_output, input, y_idx,
                    start_hour, hours, scale)
    end
    return (co2 = annual_co2, re_energy = re_energy, re_supply = re_supply,
            re_demand = re_demand, curtailment = curt_year, day_spends = day_spends)
end

"""
    add_day_re!(re_energy, re_supply, re_demand, ps_vars, tech_output, input,
                y_idx, start_hour, hours, scale)

Add a representative day's (or TSAM period's) renewable generation
(`system_day_renewable`), supply (`system_day_generation` and
`system_net_imports`) and demand (`system_day_demand`) per system, × `scale` (step length × the days
it stands for), to the year's.
"""
function add_day_re!(re_energy::Vector{AffExpr}, re_supply::Vector{AffExpr},
                     re_demand::Vector{Float64},
                     ps_vars::PowerSystemVariables, tech_output,
                     input::MasterProblemInput, y_idx::Int, start_hour::Int,
                     hours::Int, scale::Float64)
    for (s, e) in enumerate(system_day_renewable(ps_vars, tech_output, input, hours))
        add_to_expression!(re_energy[s], e, scale)
    end
    for (s, e) in enumerate(system_day_generation(ps_vars, tech_output, input, hours))
        add_to_expression!(re_supply[s], e, scale)
    end
    for (s, e) in enumerate(system_net_imports(ps_vars, master_bus_systems(input),
                                               length(re_supply), 1:hours))
        add_to_expression!(re_supply[s], scale, e)
    end
    re_demand .+= scale .* system_day_demand(input, y_idx, start_hour, hours)
    return nothing
end

# =============================================================================
# TSAM (Time-Series Aggregation Method)
# =============================================================================

"""
    calculate_day_operational_cost_tsam(day_vars, input, year_idx, hours, weight;
                                        tech_output=nothing, tech_day_cost=nothing)

Calculate operational cost for a TSAM representative period with period weight.
Uses weight-based scaling instead of 365/N uniform scaling; `tech_day_cost`
is scaled with it.
"""
function calculate_day_operational_cost_tsam(
    ps_vars::PowerSystemVariables,
    input::MasterProblemInput,
    year_idx::Int,
    hours::Int,
    weight::Float64;
    tech_output::Union{Nothing, Any} = nothing,
    tech_day_cost::Union{Nothing, AffExpr} = nothing
)::AffExpr
    tres = max(1.0, input.temporal_resolution_hours)
    cost = day_operational_cost(ps_vars, input, hours; tech_output)
    tech_day_cost === nothing || add_to_expression!(cost, tech_day_cost)
    return cost * tres * weight
end

"""
    tsam_day_map(input, y_idx) -> Vector{Int}

The TSAM period (1..K) of each day of year `y_idx` (`input.tsam_day_period`),
checked: one entry per day of the year (`hours_per_year` steps at the
temporal resolution, in periods of a day), every entry a period, and each
period's count of days equal to its weight (the days its cost, energy
balance, RE target and curtailment stand for). Without a map, a single
period stands for every day of the year. Anything else raises: the seasonal
storage would run through a different year than the one the costs and
balances count, which gives the master free energy.
"""
function tsam_day_map(input::MasterProblemInput, y_idx::Int)::Vector{Int}
    weights = input.tsam_period_weights[y_idx]
    K = length(weights)
    year = input.years[y_idx]
    tres = max(1, input.temporal_resolution_hours)
    tpd = max(1, 24 ÷ tres)
    hpy = y_idx <= length(input.hours_per_year) ? input.hours_per_year[y_idx] : HOURS_STD_YEAR
    D = (hpy ÷ tres) ÷ tpd
    map = y_idx <= length(input.tsam_day_period) ? input.tsam_day_period[y_idx] : Int[]
    if isempty(map)
        K == 1 || error("TSAM inter-period linking in $year needs tsam_day_period, the " *
                        "period of each of the year's $D days ($K periods)")
        map = fill(1, D)
    end
    length(map) == D || error("tsam_day_period for $year has $(length(map)) days; " *
                              "the year has $D")
    bad = findfirst(k -> !(1 <= k <= K), map)
    bad === nothing || error("tsam_day_period for $year: day $bad is in period " *
                             "$(map[bad]), not one of the $K periods")
    counts = zeros(Int, K)
    for k in map
        counts[k] += 1
    end
    for k in 1:K
        abs(counts[k] - weights[k]) <= 1e-6 * max(1.0, abs(weights[k])) ||
            error("TSAM period $k of $year stands for $(weights[k]) days (its weight) " *
                  "but tsam_day_period gives it $(counts[k]): the seasonal storage would " *
                  "run through a different year than the costs and energy balance count")
    end
    return map
end

"""
    add_inter_day_state!(model, day_period, Δ, u, l, ρ, lo, hi, name)
        -> Vector{VariableRef}

The inter-day state of one storage over the year (Kotzur et al. 2018,
superposition of inter- and intra-period states): `S[d]`, the level at the
start of day `d` (1..D, year-cyclic), moves by the intra-period change of
the day's period `k = day_period[d]`,

    S[d+1] = ρ[k]·S[d] + Δ[k]

and the level within the day, `S[d]` plus the period's level relative to its
start, stays in `[lo, hi]`: `S[d] + u[k] ≤ hi` and `ρ[k]·S[d] + l[k] ≥ lo`,
with `u[k]` (`l[k]`) the period's highest (lowest) level relative to its
start and `ρ[k]` the decay of a level over the period (1 without losses;
with losses both rows are sufficient, as the decay of `S[d]` within the day
lies between 1 and `ρ[k]`). `lo` and `hi` may hold capacity built by the
master. Three rows per day, whatever the number of periods.
"""
function add_inter_day_state!(model::Model, day_period::Vector{Int}, Δ, u, l, ρ, lo, hi,
                              name::String)::Vector{VariableRef}
    D = length(day_period)
    S = [@variable(model, lower_bound = 0, base_name = "$(name)_d$(d - 1)") for d in 1:D]
    for d in 1:D
        k = day_period[d]
        @constraint(model, S[mod1(d + 1, D)] == ρ[k] * S[d] + Δ[k],
                    base_name = "$(name)_chain_d$(d - 1)")
        @constraint(model, S[d] + u[k] <= hi, base_name = "$(name)_max_d$(d - 1)")
        @constraint(model, ρ[k] * S[d] + l[k] >= lo, base_name = "$(name)_min_d$(d - 1)")
    end
    return S
end

"""
    add_intra_period_range!(model, rel, hours, name, tag) -> (u, l)

The highest and lowest level of a linked storage within a period, relative to
its start (Kotzur et al. 2018): `u ≥ rel(t) ≥ l` with `u ≥ 0 ≥ l`, for the
relative level `rel(t)` at the end of each step `t`. `(u, l)` go to
`add_inter_day_state!`. Variables `{name}_max{tag}`, `{name}_min{tag}`; rows
`{name}_hi{tag}_t{t}`, `{name}_lo{tag}_t{t}`.
"""
function add_intra_period_range!(model::Model, rel::Function, hours::Int,
                                 name::String, tag::String)
    u = @variable(model, lower_bound = 0, base_name = "$(name)_max$(tag)")
    l = @variable(model, upper_bound = 0, base_name = "$(name)_min$(tag)")
    for t in 1:hours
        level = rel(t)
        @constraint(model, level <= u, base_name = "$(name)_hi$(tag)_t$(t)")
        @constraint(model, level >= l, base_name = "$(name)_lo$(tag)_t$(t)")
    end
    return 1.0 * u, 1.0 * l
end

"""
    add_tsam_periods_validation!(model, vars, input, targets)

Add operational validation using TSAM representative periods with seasonal
storage. Replaces add_representative_days_validation! when use_tsam=true.

Each period's costs, energy balance, CO2, RE target and curtailment count
× its weight (the days it stands for). With `tsam_inter_period_linking`,
reservoirs and the batteries and battery technologies with
`inter_period_linking` (the others close each period on themselves) carry
energy across the year by the superposition of Kotzur et al. (2018, Applied
Energy 213:123-135): each period keeps its own storage trajectory
from a free start level (the intra-period state: its change Δ and its
highest and lowest level relative to the start), and an
inter-day state runs through every day of the year on the period of that
day (`tsam_day_map`, `add_inter_day_state!`), stored in
`vars.inter_period_soc`, `vars.inter_period_bat_tech_soc` and
`vars.inter_period_reservoir`. Each period thus counts in the storage exactly
as often as in the costs and balances.
"""
function add_tsam_periods_validation!(
    model::Model,
    vars::MasterProblemVariables,
    base_input::MasterProblemInput,
    targets::Dict{Tuple{Int,Int}, Float64};
    scenario::Union{Nothing, Scenario} = nothing,
    scenario_idx::Int = 0
)
    num_years = length(base_input.years)
    n_bat = length(base_input.batteries)
    n_buses = base_input.network.num_buses
    timesteps_per_day = 24 ÷ base_input.temporal_resolution_hours
    # Distinct names per stochastic scenario (each has its own periods and states)
    day_offset = 1000 * scenario_idx
    stag = scenario_idx > 0 ? "_s$(scenario_idx)" : ""
    prev_floor = nothing   # re_cap_exemption

    for y_idx in 1:num_years
        input = year_master_input(base_input, y_idx)
        scenario === nothing ||
            (input = scenario_master_input(input, scenario.multipliers, y_idx))
        period_starts = input.tsam_period_start_hours[y_idx]
        period_weights = input.tsam_period_weights[y_idx]
        K = length(period_starts)

        if K < 1
            @warn "No TSAM periods for year $(input.years[y_idx])"
            continue
        end
        tres_p = max(1.0, input.temporal_resolution_hours)
        periods = [(h, min(h + timesteps_per_day - 1, size(input.base_demand, 1)) - h + 1,
                    tres_p * period_weights[k]) for (k, h) in enumerate(period_starts)]
        cap_exempt, prev_floor = re_cap_exemption(input, targets, y_idx, periods, prev_floor)

        vars.operational_costs[y_idx] = AffExpr[]
        day_spends = AffExpr[]   # the days' money, for budget_scope: total
        annual_co2 = [AffExpr(0.0) for _ in input.co2_budget_groups]
        re_energy = [AffExpr(0.0) for _ in master_systems(input)]
        re_supply = [AffExpr(0.0) for _ in re_energy]
        re_demand = zeros(length(re_energy))
        curt_year = CurtailmentYear()

        # --- Seasonal storage: what is linked this year ---
        # Batteries with energy in service this year (the capacity the
        # period's SOC bounds use) at the buses the day model has them;
        # battery technologies at the sites that can hold energy this year;
        # reservoirs at the buses of their generator. A battery or technology
        # without `inter_period_linking` closes each period on itself
        day_period = Int[]
        bat_caps = Dict{Tuple{Int,Int}, AffExpr}()
        bt_caps = Dict{Tuple{Int,Int}, AffExpr}()
        res_keys = Tuple{Int,Int}[]
        if input.tsam_inter_period_linking
            for b in 1:n_bat, n in 1:n_buses
                input.batteries[b].inter_period_linking &&
                    battery_in_year(input, b, n, y_idx) || continue
                cap = battery_energy_in_service(vars, input.batteries[b], b, n, y_idx)
                iszero(cap) || (bat_caps[(b, n)] = cap)
            end
            for (bt, btech) in enumerate(input.battery_technologies),
                    (s, site) in enumerate(vars.bat_tech_sites[bt])
                btech.inter_period_linking &&
                    site_value(site, btech.charge_efficiency) > 0 &&
                    site_value(site, btech.discharge_efficiency) > 0 || continue
                cap = bat_tech_site_energy(vars, input, bt, s, y_idx)
                iszero(cap) || (bt_caps[(bt, s)] = cap)
            end
            for (g, gen) in enumerate(input.generators), n in 1:n_buses
                gen.reservoir_capacity[n] > 0 && generator_in_year(input, g, n, y_idx) &&
                    push!(res_keys, (g, n))
            end
            isempty(bat_caps) && isempty(bt_caps) && isempty(res_keys) ||
                (day_period = tsam_day_map(input, y_idx))
        end
        bat_keys = sort!(collect(keys(bat_caps)))
        bt_keys = sort!(collect(keys(bt_caps)))
        bt_tag(bt, s) = "$(stag)_y$(y_idx)_bt$(bt)_n$(vars.bat_tech_sites[bt][s].node)"
        # Per linked storage and period: start level, intra-period change Δ,
        # highest (u) and lowest (l) level relative to the start, decay ρ
        intra() = (s0 = Any[nothing for _ in 1:K], Δ = [AffExpr(0.0) for _ in 1:K],
                   u = [AffExpr(0.0) for _ in 1:K], l = [AffExpr(0.0) for _ in 1:K],
                   ρ = ones(K))
        bat_intra = Dict(key => intra() for key in bat_keys)
        bt_intra = Dict(key => intra() for key in bt_keys)
        res_intra = Dict(key => intra() for key in res_keys)

        # --- Each period ---
        for (k, start_hour) in enumerate(period_starts)
            weight = period_weights[k]
            end_hour = min(start_hour + timesteps_per_day - 1, size(input.base_demand, 1))
            hours = end_hour - start_hour + 1
            if hours < 1
                continue
            end

            day_demand = input.base_demand[start_hour:end_hour, :]

            # Create PowerSystemVariables for this period
            ps_vars = create_day_ps_vars!(model, input, y_idx, k + day_offset, hours, day_demand)

            # A linked storage starts the period at a free level s0 and ends
            # it at s0 + Δ (a reservoir: its start level after the period's
            # evaporation, ρ·s0, + Δ) instead of being cyclic
            tech_output = nothing
            soc_initial = isempty(bat_keys) ? nothing : Dict{Tuple{Int,Int}, Any}()
            soc_final = isempty(bat_keys) ? nothing : Dict{Tuple{Int,Int}, Any}()
            for (b, n) in bat_keys
                st = bat_intra[(b, n)]
                tag = "$(stag)_y$(y_idx)_b$(b)_n$(n)_p$(k)"
                st.s0[k] = @variable(model, lower_bound = 0, base_name = "soc_start$(tag)")
                st.Δ[k] = 1.0 * @variable(model, base_name = "soc_delta$(tag)")
                soc_initial[(b, n)] = st.s0[k]
                soc_final[(b, n)] = st.s0[k] + st.Δ[k]
            end
            # A battery technology's start level is its own SOC variable at
            # step 0, which no other row holds
            bt_change = isempty(bt_keys) ? nothing : Dict{Tuple{Int,Int}, Any}()
            for (bt, s) in bt_keys
                st = bt_intra[(bt, s)]
                st.Δ[k] = 1.0 * @variable(model, base_name = "bt_soc_delta$(bt_tag(bt, s))_p$(k)")
                bt_change[(bt, s)] = st.Δ[k]
            end
            res_initial = isempty(res_keys) ? nothing : Dict{Tuple{Int,Int}, Any}()
            res_final = isempty(res_keys) ? nothing : Dict{Tuple{Int,Int}, Any}()
            for (g, n) in res_keys
                st = res_intra[(g, n)]
                tag = "$(stag)_y$(y_idx)_g$(g)_n$(n)_p$(k)"
                # The period's evaporation: an hourly rate over its hours
                st.ρ[k] = (1.0 - input.generators[g].reservoir_evaporation_rate[n])^(
                    hours * max(1.0, input.temporal_resolution_hours))
                st.s0[k] = @variable(model, lower_bound = 0, base_name = "reslvl_start$(tag)")
                st.Δ[k] = 1.0 * @variable(model, base_name = "reslvl_delta$(tag)")
                res_initial[(g, n)] = st.s0[k]
                res_final[(g, n)] = st.ρ[k] * st.s0[k] + st.Δ[k]
            end

            tech_output, tech_day_cost, tech_spend = add_day_operational_constraints!(
                model, ps_vars, vars, input, y_idx, k + day_offset,
                day_demand, start_hour;
                initial_soc_overrides=soc_initial,
                final_soc_targets=soc_final,
                bat_tech_soc_change=bt_change,
                initial_reservoir_overrides=res_initial,
                final_reservoir_targets=res_final,
                re_cap_exempt=cap_exempt,
                curtailment=curt_year,
                period_scale=max(1.0, input.temporal_resolution_hours) * weight
            )

            # The period's highest and lowest level relative to its start
            # (a reservoir: relative to its start level decayed by the
            # evaporation so far, i.e. the trajectory of a reservoir started
            # empty)
            for (b, n) in bat_keys
                st = bat_intra[(b, n)]
                tag = "$(stag)_y$(y_idx)_b$(b)_n$(n)_p$(k)"
                st.u[k], st.l[k] = add_intra_period_range!(model,
                    t -> ps_vars.bat_soc[b, n, t + 1] - st.s0[k], hours, "soc_intra", tag)
            end
            if !isempty(bt_keys)
                bt_soc = model.ext[:master_day_candidates][(y_idx, k + day_offset)].bat_tech_soc
                for (bt, s) in bt_keys
                    st = bt_intra[(bt, s)]
                    e0 = site_var(bt_soc, bt, s, 0)
                    st.u[k], st.l[k] = add_intra_period_range!(model,
                        t -> site_var(bt_soc, bt, s, t) - e0, hours, "bt_soc_intra",
                        "$(bt_tag(bt, s))_p$(k)")
                end
            end
            for (g, n) in res_keys
                st = res_intra[(g, n)]
                tag = "$(stag)_y$(y_idx)_g$(g)_n$(n)_p$(k)"
                # Share of the level left after a step (the rate is per hour)
                keep = (1.0 - input.generators[g].reservoir_evaporation_rate[n])^max(
                    1.0, input.temporal_resolution_hours)
                st.u[k], st.l[k] = add_intra_period_range!(model,
                    t -> ps_vars.reservoir_level[g, n, t + 1] - keep^t * st.s0[k], hours,
                    "reslvl_intra", tag)
            end

            # Weighted operational cost (candidate technologies' too)
            day_cost = calculate_day_operational_cost_tsam(
                ps_vars, input, y_idx, hours, weight;
                tech_output=tech_output, tech_day_cost=tech_day_cost
            )
            # M2 (#89): fuel balance, fuel infrastructure and electrolyzers
            # (cyclic tanks per period; the day's cost is in $, × weight)
            fuel_day = add_master_fuel_day!(model, ps_vars, input, y_idx,
                start_hour, hours, tech_output;
                extra = key -> master_fuel_capacity(vars, input, y_idx, key))
            add_to_expression!(day_cost, fuel_day, weight)
            push!(vars.operational_costs[y_idx], day_cost)
            budget_counts_operation(input) && push!(day_spends,
                year_day_spend(model, ps_vars, input, hours,
                               max(1.0, input.temporal_resolution_hours) * weight, weight,
                               tech_output, tech_spend, fuel_day))
            record_master_day!(model, scenario_idx, y_idx, ps_vars, input, hours,
                max(1.0, input.temporal_resolution_hours) * weight;
                day_idx = k + day_offset, start_hour = start_hour, demand = day_demand,
                kind = "period")

            # The period's CO2, renewable output and demand, weighted to
            # the year like its cost
            tres = max(1.0, input.temporal_resolution_hours)
            for (i, e) in enumerate(day_co2_by_group(ps_vars, tech_output, input, hours))
                add_to_expression!(annual_co2[i], e, tres * weight)
            end
            add_day_re!(re_energy, re_supply, re_demand, ps_vars, tech_output, input, y_idx,
                        start_hour, hours, tres * weight)
        end

        # --- The inter-day state of each linked storage over the year ---
        if !isempty(bat_keys)
            vars.inter_period_soc[y_idx] = Dict{Tuple{Int,Int,Int}, VariableRef}()
            for (b, n) in bat_keys
                st = bat_intra[(b, n)]
                # Between soc_min and soc_max of the energy in service, as
                # each period's own SOC (max_DoD)
                bat = input.batteries[b]
                lo_frac = bat.soc_min[n]
                hi_frac = max(n <= length(bat.soc_max) ? bat.soc_max[n] : 1.0, lo_frac)
                S = add_inter_day_state!(model, day_period, st.Δ, st.u, st.l, st.ρ,
                    lo_frac * bat_caps[(b, n)], hi_frac * bat_caps[(b, n)],
                    "soc_inter$(stag)_y$(y_idx)_b$(b)_n$(n)")
                for (d, v) in enumerate(S)
                    vars.inter_period_soc[y_idx][(b, n, d - 1)] = v
                end
            end
        end
        if !isempty(bt_keys)
            vars.inter_period_bat_tech_soc[y_idx] = Dict{Tuple{Int,Int,Int}, VariableRef}()
            for (bt, s) in bt_keys
                st = bt_intra[(bt, s)]
                # Between soc_min and soc_max of the energy built, as each
                # period's own SOC (add_battery_tech_day!)
                btech = input.battery_technologies[bt]
                site = vars.bat_tech_sites[bt][s]
                lo_frac = site_value(site, btech.soc_min)
                hi_frac = max(site_value(site, btech.soc_max), lo_frac)
                S = add_inter_day_state!(model, day_period, st.Δ, st.u, st.l, st.ρ,
                    lo_frac * bt_caps[(bt, s)], hi_frac * bt_caps[(bt, s)],
                    "bt_soc_inter$(bt_tag(bt, s))")
                for (d, v) in enumerate(S)
                    vars.inter_period_bat_tech_soc[y_idx][(bt, s, d - 1)] = v
                end
            end
        end
        if !isempty(res_keys)
            vars.inter_period_reservoir[y_idx] = Dict{Tuple{Int,Int,Int}, VariableRef}()
            for (g, n) in res_keys
                gen = input.generators[g]
                st = res_intra[(g, n)]
                # The in-service capacity (existing + built so far), as the
                # period's level bounds
                res_cap = reservoir_in_service(vars, gen, g, n, y_idx)
                name = "reslvl_inter$(stag)_y$(y_idx)_g$(g)_n$(n)"
                S = add_inter_day_state!(model, day_period, st.Δ, st.u, st.l, st.ρ,
                    gen.reservoir_min_level[n] * res_cap, gen.reservoir_max_level[n] * res_cap,
                    name)
                for (d, v) in enumerate(S)
                    vars.inter_period_reservoir[y_idx][(g, n, d - 1)] = v
                end
                # Head-dependent power reads the period's own level: the
                # period starts no higher than the reservoir on any of its
                # days, so it never sees more head than the year gives it
                hmf = n <= length(gen.reservoir_head_min_factor) ?
                    gen.reservoir_head_min_factor[n] : 1.0
                span = (gen.reservoir_max_level[n] - gen.reservoir_min_level[n]) *
                       gen.reservoir_capacity[n]
                if hmf < 1.0 && span > 0
                    for (d, k) in enumerate(day_period)
                        st.s0[k] === nothing && continue
                        @constraint(model, st.s0[k] <= S[d], base_name = "$(name)_head_d$(d - 1)")
                    end
                end
            end
        end

        budget_counts_operation(input) && record_year_operating_cost!(model, scenario_idx, y_idx, day_spends)
        push!(vars.operational_costs[y_idx],
            add_curtailment_limit!(model, input, curt_year, y_idx; scenario_idx))
        push!(vars.operational_costs[y_idx],
            add_co2_budget_constraints!(model, vars, input, y_idx, annual_co2;
                scenario_idx=scenario_idx))
        push!(vars.operational_costs[y_idx],
            add_re_target_constraints!(model, vars, input, y_idx, targets,
                re_energy, re_supply, re_demand; scenario_idx=scenario_idx))
    end
end

# =============================================================================
# Main API
# =============================================================================

"""
    create_master_problem(input; use_representative_days=true)

Create the Master Problem optimization model.

# Arguments
- `input::MasterProblemInput`: Master problem configuration
- `use_representative_days::Bool`: Whether to add representative day subproblems
                                   CRITICAL: Must be true for correct RE target enforcement!
- `capacity_states::Bool`: hourly rows reference per-year capacity state
                           variables (`add_capacity_states!`, default) instead
                           of the investment sums; the same LP either way
- `defer_budget::Bool`: with `input.budget_total`, leave the budget out (the
                        stochastic master adds it once its scenarios'
                        operating costs exist)
- `line_limits_on_demand::Bool`: leave out the limits of the branches
                        Kirchhoff's voltage law ties; the first solve starts
                        with those of the branches a plan of two days loads
                        most (`expect_congestion!`), and each solve writes
                        those a flow passes and solves again
                        (`optimize_on_demand!`, default). `false` writes
                        every limit with the model; the optimum is the same

# Returns
- `model::Model`: JuMP model
- `vars::MasterProblemVariables`: Variable container
- `targets::Dict{Tuple{Int,Int}, Float64}`: RE targets by (system, year)
"""
function create_master_problem(
    input::MasterProblemInput;
    use_representative_days::Bool = true,
    custom_constraints = nothing,
    capacity_states::Bool = true,
    defer_budget::Bool = false,
    line_limits_on_demand::Bool = true
)
    # Create model with optimizer
    model = solver_model(create_optimizer(
        solver_name=input.solver_name,
        threads=input.threads,
        time_limit=input.time_limit,
        gap=input.gap,
        verbose=input.verbose,
        solver_options=input.solver_options
    ); add_bridges = needs_bridges(input.solver_name))
    # The line limits wait for a flow to pass them (`add_line_capacity_constraints!`)
    line_limits_on_demand && (model.ext[:line_limits] = LineLimits())
    # What solves the master when the method of its solver options does not
    # decide it (`optimize_master!`)
    isempty(input.method_fallback) || (model.ext[:method_fallback] = input.method_fallback)

    # Calculate RE targets
    targets = calculate_target_ratios(input)

    # Create variables
    vars = build_master_variables!(model, input)
    # Capacity in service per year, referenced by the hourly rows
    capacity_states && add_capacity_states!(model, vars, input)

    # Add constraints
    add_investment_constraints!(model, vars, input)
    # budget_scope: total needs the years' operating cost (below)
    input.budget_total || add_budget_constraints!(model, vars, input)
    # Retirement cascade constraints - ensures once retired, stays retired
    add_retirement_cascade_constraints!(model, vars, input)
    add_capacity_adequacy_constraints!(model, vars, input)

    # CRITICAL: Add representative days / TSAM periods validation
    # This links investment decisions to operational feasibility and RE targets
    if use_representative_days
        if input.use_tsam
            add_tsam_periods_validation!(model, vars, input, targets)
        else
            add_representative_days_validation!(model, vars, input, targets)
        end
    end

    # The annual RE target, minimum-increment floor and growth cap come with
    # the representative days / TSAM periods (add_re_target_constraints!),
    # which hold the renewable and total generation (define_re_share!)
    define_re_share!(model, vars, input)

    # Investment and operating cost of each year against one budget
    # (budget_scope: total); a stochastic master adds it over its scenarios
    if budget_counts_operation(input) && !defer_budget
        add_budget_constraints!(model, vars, input;
            operating = budget_operating_cost(model, vars, input))
    end

    # User-defined investment constraints (declarative config + plugin overlays).
    apply_user_constraints!(model, vars, input, custom_constraints)

    # Build objective (now includes operational costs from representative days)
    build_master_objective!(model, vars, input)

    use_representative_days && expect_congestion!(model, input; custom_constraints)

    return model, vars, targets
end

"""
    expect_congestion!(model, input; custom_constraints=nothing)

Have the first solve of the master `model` start with the line limits of the
branches a plan of two days loads most (`congested_branches`). A plan of fewer
than `EXPECTED_MIN_DAYS` days a year goes without: it is little larger than
the one of two days.
"""
function expect_congestion!(model::Model, input::MasterProblemInput; custom_constraints = nothing)
    limits = get(model.ext, :line_limits, nothing)
    limits isa LineLimits || return
    length(limits.suffixes) >= EXPECTED_MIN_DAYS * length(input.years) || return
    limits.expected = () -> congested_branches(input; custom_constraints)
    return
end

"""
    congested_branches(input; custom_constraints=nothing) -> Vector{Int}

The branches the plan of `input` is expected to load to their limits
(`expected_branches`), from the same plan with two days a year, one
representative and one critical, without line losses or line limits. Empty
when that plan has no solution, or when it fails (a user's constraint hook
that counts on the days of the whole plan): the rounds find the branches then.
"""
function congested_branches(input::MasterProblemInput; custom_constraints = nothing)::Vector{Int}
    @info "Line limits: solving the plan with two days a year, for the branches it loads most" _group = :line_limits
    t0 = time()
    two_days = with_fields(input; representative_days_per_year = 1, critical_days = 1,
        rep_day_offsets = Int[], critical_day_offsets = Int[], rep_day_weights = Float64[],
        use_tsam = false, loss_model = "none", verbose = false)
    # Its warnings are those of the plan itself
    loads = try
        Base.CoreLogging.with_logger(Base.CoreLogging.NullLogger()) do
            model, _, _ = create_master_problem(two_days; custom_constraints)
            limits = pop!(model.ext, :line_limits)      # one solve, without rounds
            optimize_master!(model)
            has_values(model) && has_dispatch(termination_status(model), primal_status(model)) ||
                return nothing
            branch_loads(limits, SolvedValues(model))
        end
    catch e
        e isa InterruptException && rethrow()
        @warn "Line limits: the plan with two days a year failed, the plan starts without " *
              "line limits: $(sprint(showerror, e))"
        return Int[]
    end
    # Its solver's memory, which Julia does not count, before the plan's own solve
    GC.gc()
    seconds = round(Int, time() - t0)
    if loads === nothing
        @info "Line limits: the plan with two days a year has no solution ($(seconds) s); the " *
              "plan starts without line limits" _group = :line_limits
        return Int[]
    end
    lines = expected_branches(loads)
    over = count(>(1 + LINE_LIMIT_RTOL), first.(loads))
    @info "Line limits: $(over) branch(es) over their limit in the plan with two days a year " *
          "($(seconds) s); the model starts with the limits of the $(length(lines)) most " *
          "loaded of $(length(loads))" _group = :line_limits
    return lines
end

"""
    extract_master_solution(model, vars, input; unit_operation=false, solution=nothing)

Extract solution values from solved Master Problem. `solution` is the
[`SolvedValues`](@ref) of the model when the caller has read it already. With
`unit_operation = true` the result also holds each existing unit's
generation and costs (`extract_unit_operation`), for `calculate_unit_npv`.
"""
function extract_master_solution(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput;
    unit_operation::Bool = false,
    solution = nothing
)::MasterProblemResult
    # Every variable's value, read from the solver once
    val = solution === nothing ? SolvedValues(model) : solution
    num_years = length(input.years)
    n_buses = input.network.num_buses
    b2n = input.network.bus_to_node
    n_gen = length(input.generators)
    n_bat = length(input.batteries)

    # Extract investment decisions
    n_tech = length(input.technologies)
    n_bat_tech = length(input.battery_technologies)
    tech_inv = Dict{Int, Dict{Int, Vector{Float64}}}()
    bat_tech_pow_inv = Dict{Int, Dict{Int, Vector{Float64}}}()
    bat_tech_cap_inv = Dict{Int, Dict{Int, Vector{Float64}}}()
    trans_inv = Dict{Int, Dict{Tuple{Int,Int}, Float64}}()

    gen_life = Dict{Int, Dict{Int, Vector{Float64}}}()
    bat_life = Dict{Int, Dict{Int, Vector{Float64}}}()

    total_inv_by_year = zeros(num_years)
    total_op_by_year = zeros(num_years)
    re_by_year = zeros(num_years)

    cumul_gen = Dict{Int, Dict{Int, Vector{Float64}}}()
    cumul_bat = Dict{Int, Dict{Int, Vector{Float64}}}()
    cumul_bat_power = Dict{Int, Dict{Int, Vector{Float64}}}()
    cumul_tech = Dict{Int, Dict{Int, Vector{Float64}}}()
    cumul_bat_tech_pow = Dict{Int, Dict{Int, Vector{Float64}}}()
    cumul_bat_tech_cap = Dict{Int, Dict{Int, Vector{Float64}}}()

    for y_idx in 1:num_years
        tech_inv[y_idx] = Dict{Int, Vector{Float64}}()
        bat_tech_pow_inv[y_idx] = Dict{Int, Vector{Float64}}()
        bat_tech_cap_inv[y_idx] = Dict{Int, Vector{Float64}}()
        trans_inv[y_idx] = Dict{Tuple{Int,Int}, Float64}()
        gen_life[y_idx] = Dict{Int, Vector{Float64}}()
        bat_life[y_idx] = Dict{Int, Vector{Float64}}()
        cumul_gen[y_idx] = Dict{Int, Vector{Float64}}()
        cumul_bat[y_idx] = Dict{Int, Vector{Float64}}()
        cumul_bat_power[y_idx] = Dict{Int, Vector{Float64}}()
        cumul_tech[y_idx] = Dict{Int, Vector{Float64}}()
        cumul_bat_tech_pow[y_idx] = Dict{Int, Vector{Float64}}()
        cumul_bat_tech_cap[y_idx] = Dict{Int, Vector{Float64}}()

        # Existing generator cumulative capacity (no investments, existing + life extension only)
        for g in 1:n_gen
            gen = input.generators[g]
            cumul_gen[y_idx][g] = zeros(n_buses)
            for n in 1:n_buses
                age_at_year = gen.initial_age[n] + (y_idx - 1)
                deg_rate = gen.degradation_rate[n]
                if in_lifetime(age_at_year, gen.life_time[n]) && gen.rated_power[n] > 0
                    cumul_gen[y_idx][g][n] = gen.rated_power[n] * (1.0 - deg_rate) ^ age_at_year
                elseif gen.rated_power[n] > 0
                    life_ext_var = vars.gen_life_extension[y_idx][g][n]
                    if life_ext_var !== nothing
                        cumul_gen[y_idx][g][n] += capacity_value(life_ext_var)
                    end
                end
            end
            # Share not retired: 1 within the lifetime (and before the unit
            # enters service: nothing is retired); past it, the share of
            # the (degraded) capacity the master keeps by life extension
            gen_life[y_idx][g] = zeros(n_buses)
            for n in 1:n_buses
                age_at_year = gen.initial_age[n] + (y_idx - 1)
                ext = vars.gen_life_extension[y_idx][g][n]
                gen_life[y_idx][g][n] = if age_at_year < gen.life_time[n]
                    1.0
                elseif ext === nothing
                    0.0
                else
                    ub = gen.rated_power[n] * (1.0 - gen.degradation_rate[n]) ^ age_at_year
                    ub > 0 ? clamp(capacity_value(ext) / ub, 0.0, 1.0) : 0.0
                end
            end
        end

        # Existing battery cumulative capacity (no investments, existing + life extension only)
        for b in 1:n_bat
            bat = input.batteries[b]
            cumul_bat[y_idx][b] = zeros(n_buses)
            cumul_bat_power[y_idx][b] = zeros(n_buses)
            for n in 1:n_buses
                age_at_year = bat.initial_age[n] + (y_idx - 1)
                if in_lifetime(age_at_year, bat.life_time[n])
                    deg = battery_degradation_factor(bat, n, y_idx)
                    if bat.capacity[n] > 0
                        cumul_bat[y_idx][b][n] = bat.capacity[n] * deg
                    end
                    if bat.max_discharge_power[n] > 0
                        cumul_bat_power[y_idx][b][n] = bat.max_discharge_power[n] * deg
                    end
                elseif bat.max_discharge_power[n] > 0
                    life_ext_var = vars.bat_life_extension[y_idx][b][n]
                    if life_ext_var !== nothing
                        life_ext_val = capacity_value(life_ext_var)
                        cumul_bat_power[y_idx][b][n] += life_ext_val
                        if bat.max_discharge_power[n] > 0
                            ratio = bat.capacity[n] / bat.max_discharge_power[n]
                            cumul_bat[y_idx][b][n] += life_ext_val * ratio
                        end
                    end
                end
            end
            # Share not retired, as for generators: past the lifetime, the
            # share of the degraded power the master keeps
            bat_life[y_idx][b] = zeros(n_buses)
            for n in 1:n_buses
                age_at_year = bat.initial_age[n] + (y_idx - 1)
                ext = vars.bat_life_extension[y_idx][b][n]
                ub = bat.max_discharge_power[n] * battery_degradation_factor(bat, n, y_idx)
                bat_life[y_idx][b][n] = if age_at_year < bat.life_time[n]
                    1.0
                elseif ext === nothing || ub <= 0
                    0.0
                else
                    clamp(capacity_value(ext) / ub, 0.0, 1.0)
                end
            end
        end

        # Technology investment extraction: the value of each site, laid
        # on its buses by their shares (spread_on_buses)
        yp = inv_period_year(y_idx, vars.years_per_inv_period)
        for t in 1:n_tech
            tech = input.technologies[t]
            sites = vars.tech_sites[t]
            # Investment value: only non-zero at period start, zero otherwise
            if y_idx == yp && haskey(vars.tech_investment[yp], t)
                tech_inv[y_idx][t] = spread_on_buses(sites,
                    capacity_value.(vars.tech_investment[yp][t]), n_buses)
            else
                tech_inv[y_idx][t] = zeros(n_buses)
            end
            # Cumulative with degradation and retirement (sum over period starts only)
            cumul = zeros(length(sites))
            for (s, site) in enumerate(sites)
                life = site_value(site, tech.life_time)
                degradation = site_value(site, tech.degradation_rate)
                for y in build_starts(input, tech.lead_time, vars.years_per_inv_period, y_idx)
                    inv_age = y_idx - y
                    inv_age < life || continue
                    cumul[s] += capacity_value(vars.tech_investment[y][t][s]) *
                                (1.0 - degradation) ^ inv_age
                end
            end
            cumul_tech[y_idx][t] = spread_on_buses(sites, cumul, n_buses)
        end

        # Battery technology investment extraction
        for bt in 1:n_bat_tech
            btech = input.battery_technologies[bt]
            sites = vars.bat_tech_sites[bt]
            if y_idx == yp && haskey(vars.bat_tech_power_investment[yp], bt)
                bat_tech_pow_inv[y_idx][bt] = spread_on_buses(sites,
                    capacity_value.(vars.bat_tech_power_investment[yp][bt]), n_buses)
                bat_tech_cap_inv[y_idx][bt] = spread_on_buses(sites,
                    capacity_value.(vars.bat_tech_capacity_investment[yp][bt]), n_buses)
            else
                bat_tech_pow_inv[y_idx][bt] = zeros(n_buses)
                bat_tech_cap_inv[y_idx][bt] = zeros(n_buses)
            end
            cumul_pow = zeros(length(sites))
            cumul_cap = zeros(length(sites))
            for (s, site) in enumerate(sites)
                life = site_value(site, btech.life_time)
                for y in build_starts(input, btech.lead_time, vars.years_per_inv_period, y_idx)
                    inv_age = y_idx - y
                    inv_age < life || continue
                    deg = bat_tech_degradation_factor(btech, site, inv_age)
                    cumul_pow[s] += capacity_value(vars.bat_tech_power_investment[y][bt][s]) * deg
                    cumul_cap[s] += capacity_value(vars.bat_tech_capacity_investment[y][bt][s]) * deg
                end
            end
            cumul_bat_tech_pow[y_idx][bt] = spread_on_buses(sites, cumul_pow, n_buses)
            cumul_bat_tech_cap[y_idx][bt] = spread_on_buses(sites, cumul_cap, n_buses)
        end

        # Transmission investment
        if haskey(vars.transfer_investment, yp)
            for ((i, j), var) in vars.transfer_investment[yp]
                if y_idx == yp
                    trans_inv[y_idx][(i, j)] = capacity_value(var)
                else
                    trans_inv[y_idx][(i, j)] = 0.0
                end
            end
        end

    end

    # Achieved RE share per year and system
    re_by_year, re_by_system = master_re_shares(input,
        master_re_energy(model, vars, input; val = val))

    # Extract reservoir investment
    res_inv = Dict{Int, Dict{Int, Vector{Float64}}}()
    for y_idx in 1:num_years
        res_inv[y_idx] = Dict{Int, Vector{Float64}}()
        for g in 1:n_gen
            if haskey(vars.reservoir_investment[y_idx], g)
                res_inv[y_idx][g] = [capacity_value(vars.reservoir_investment[y_idx][g][n]) for n in 1:n_buses]
            end
        end
    end

    # Converter investment: MW built in each period-start year
    conv_inv = Dict{Int, Dict{Tuple{String,Int}, Float64}}()
    for y_idx in 1:num_years
        conv_inv[y_idx] = Dict{Tuple{String,Int}, Float64}()
        for (key, var) in get(vars.converter_investment, y_idx, Dict{Tuple{String,Int}, VariableRef}())
            conv_inv[y_idx][key] = capacity_value(var)
        end
    end

    # Overnight cost spent in each year (outlay_years), and the annuities each
    # year pays, interest during construction included (base costs and
    # discount rate)
    annuity_by_year = zeros(num_years)
    total_inv_before = zeros(input.years_before)
    streams = Dict{Tuple{Int, Float64}, Float64}()
    for t in master_investment_terms(vars, input)
        t.cost == 0 && continue
        built = value(t.var) * t.cost
        years = outlay_years(t.year, t.lead)
        for y in years
            if y >= 1
                total_inv_by_year[y] += built / length(years)
            else
                total_inv_before[end + y] += built / length(years)
            end
        end
        crf = capital_recovery_factor(input.discount_rate, t.life) *
              construction_interest_factor(input.discount_rate, t.lead)
        for y in annuity_years(t.year, t.life, num_years)
            annuity_by_year[y] += built * crf
        end
        abs(built) > 1e-12 &&
            (streams[(t.year, t.life)] = get(streams, (t.year, t.life), 0.0) + built * crf)
    end

    # Operating cost of each year's representative days (or TSAM periods),
    # scaled to the year and undiscounted; the expected cost over the
    # scenarios in a stochastic master. Benders replaces it with its
    # subproblems' costs.
    for (y_idx, costs) in vars.operational_costs
        1 <= y_idx <= num_years || continue
        total_op_by_year[y_idx] = sum(val(c) for c in costs; init = 0.0)
    end

    return MasterProblemResult(
        termination_status(model),
        objective_value(model),
        solve_time(model),
        tech_inv,
        bat_tech_pow_inv,
        bat_tech_cap_inv,
        trans_inv,
        gen_life,
        bat_life,
        total_inv_by_year,
        total_op_by_year,
        re_by_year,
        re_by_system,
        cumul_gen,
        cumul_bat,
        cumul_bat_power,
        cumul_tech,
        cumul_bat_tech_pow,
        cumul_bat_tech_cap,
        res_inv,
        conv_inv,
        extract_master_fuel_solution(vars, input),  # M2 (#89)
        unit_operation ? extract_unit_operation(model, vars, input) : UnitOperation[],
        annuity_by_year,
        sort!([(y, life, a) for ((y, life), a) in streams]),
        master_re_demand_shares(vars, input),
        total_inv_before,
        Dict{Int, Float64}(y => val(cost) * BUDGET_ROW_UNIT
            for (y, cost) in get(model.ext, :budget_cost, Dict{Int, AffExpr}())),
        Dict{Int, Float64}(y => val(cost) * BUDGET_ROW_UNIT
            for (y, cost) in get(model.ext, :budget_investment, Dict{Int, AffExpr}()))
    )
end

"""
    master_re_demand_shares(vars, input) -> Dict{String, Vector{Float64}}

Each system's renewable generation over its demand per year, by system name
(`master_systems`): the value of `re_energy_ratio`, the share the growth
cap is measured on (`add_re_growth_cap!`). 0 where the master has none.
"""
function master_re_demand_shares(vars::MasterProblemVariables, input::MasterProblemInput)
    systems = master_systems(input)
    num_years = length(input.years)
    out = Dict{String, Vector{Float64}}(sr.name => zeros(num_years) for sr in systems)
    for ((s, y), v) in vars.re_energy_ratio
        1 <= s <= length(systems) && 1 <= y <= num_years || continue
        out[systems[s].name][y] = value(v)
    end
    return out
end

"""
    annuity_costs(result, num_years) -> Vector{Float64}

`result.annuity_cost_by_year`, or zeros for a result built without it.
"""
annuity_costs(result::MasterProblemResult, num_years::Int) =
    length(result.annuity_cost_by_year) == num_years ? result.annuity_cost_by_year :
                                                       zeros(num_years)

"""
    master_re_energy(model, vars, input; val = value) -> Dict{Tuple{Int,Int}, Tuple{Float64, Float64}}

Renewable generation and supply (total generation and net imports, MWh/year)
per (system, year) in the solved
master, from its representative days (`model.ext[:master_re]`, kept by
`add_re_target_constraints!`); the probability-weighted mean over the
scenarios in a stochastic master. Without representative days a system's
year counts its ratio `re_energy_ratio` over a unit supply: the Benders
master's variable, 0 in a master built without them.
"""
function master_re_energy(model::Model, vars::MasterProblemVariables,
                          input::MasterProblemInput; val = value)
    out = Dict{Tuple{Int,Int}, Tuple{Float64, Float64}}()
    record = get(model.ext, :master_re, nothing)
    if record === nothing || isempty(record)
        for ((s, y), v) in vars.re_energy_ratio
            out[(s, y)] = (value(v), 1.0)
        end
        return out
    end
    scenarios = get(model.ext, :master_scenarios, nothing)
    for ((k, s, y), (energy, supply, _)) in record
        p = k == 0 || scenarios === nothing ? 1.0 : scenarios[k].probability
        e0, g0 = get(out, (s, y), (0.0, 0.0))
        out[(s, y)] = (e0 + p * val(energy), g0 + p * val(supply))
    end
    return out
end

"""
    master_re_shares(input, re_energy) -> (by_year, by_system)

Achieved RE share from the renewable generation and supply per (system,
year) `re_energy` (`master_re_energy`): per year over all systems
(Σ renewable / Σ supply, which is their total generation: what one system
takes another sends) and per system name, where one that sends out more than
its fossil generation passes 100 %. A year without supply reports 0.
"""
function master_re_shares(input::MasterProblemInput,
                          re_energy::AbstractDict{Tuple{Int,Int}, Tuple{Float64, Float64}})
    num_years = length(input.years)
    systems = master_systems(input)
    share(e, d) = d > 0 ? e / d : 0.0
    by_year = zeros(num_years)
    by_system = Dict{String, Vector{Float64}}(sr.name => zeros(num_years) for sr in systems)
    for y in 1:num_years
        e_tot, d_tot = 0.0, 0.0
        for (s, sr) in enumerate(systems)
            e, d = get(re_energy, (s, y), (0.0, 0.0))
            by_system[sr.name][y] = share(e, d)
            e_tot += e
            d_tot += d
        end
        by_year[y] = share(e_tot, d_tot)
    end
    return by_year, by_system
end

"""
    master_conflict(model; limit=20) -> Vector{String}

A set of constraints and bounds that cannot hold together (an irreducible
infeasible subsystem) of a master the solver found infeasible, at most
`limit` of them, printed as constraints. Empty when the solver cannot
compute one (HiGHS and Gurobi can) or finds none, so the caller can always
report it.
"""
function master_conflict(model::Model; limit::Int = 20)::Vector{String}
    out = String[]
    try
        JuMP.compute_conflict!(model)
        MOI.get(model, MOI.ConflictStatus()) == MOI.CONFLICT_FOUND || return out
        for (F, S) in JuMP.list_of_constraint_types(model),
                c in JuMP.all_constraints(model, F, S)
            MOI.get(model, MOI.ConstraintConflictStatus(), c) == MOI.NOT_IN_CONFLICT && continue
            push!(out, string(c))
            length(out) >= limit && return out
        end
    catch e
        @debug "No conflict from the solver" exception = e
    end
    return out
end

# =============================================================================
# Stochastic Programming Support
# =============================================================================

"""
    create_stochastic_master_problem(input::StochasticMasterInput; custom_constraints=nothing)

Two-stage stochastic Master Problem. Investment is first-stage, common to
all scenarios. Each scenario has its own representative-day (or TSAM)
operation, built on its own demand and costs (`scenario_master_input`), so
the plan must serve every scenario and pays each one's operating cost
weighted by its probability.
"""
function create_stochastic_master_problem(input::StochasticMasterInput;
                                          custom_constraints = nothing)
    base_input = input.base_input

    if !input.use_stochastic || isempty(input.scenarios)
        model, vars, targets = create_master_problem(base_input;
            use_representative_days=true, custom_constraints=custom_constraints)
        return model, vars, targets, input.scenarios
    end

    # Investment structure only; the operation is added per scenario below.
    model, vars, targets = create_master_problem(base_input;
        use_representative_days=false, custom_constraints=custom_constraints,
        defer_budget=true)

    scenario_costs = Dict{Int, Vector{AffExpr}}[]
    first_soc = nothing
    first_bt_soc = nothing
    first_res = nothing
    for (k, scenario) in enumerate(input.scenarios)
        empty!(vars.operational_costs)
        if base_input.use_tsam
            add_tsam_periods_validation!(model, vars, base_input, targets;
                scenario=scenario, scenario_idx=k)
        else
            add_representative_days_validation!(model, vars, base_input, targets;
                scenario=scenario, scenario_idx=k)
        end
        push!(scenario_costs, copy(vars.operational_costs))
        if k == 1
            # Report the first scenario's seasonal chains (each scenario owns its own)
            first_soc = copy(vars.inter_period_soc)
            first_bt_soc = copy(vars.inter_period_bat_tech_soc)
            first_res = copy(vars.inter_period_reservoir)
        end
    end
    merge!(empty!(vars.inter_period_soc), first_soc)
    merge!(empty!(vars.inter_period_bat_tech_soc), first_bt_soc)
    merge!(empty!(vars.inter_period_reservoir), first_res)

    # Expected operating cost per year, for anything that reads operational_costs
    empty!(vars.operational_costs)
    for (k, scenario) in enumerate(input.scenarios), (y_idx, costs) in scenario_costs[k]
        expected = get!(vars.operational_costs, y_idx, [AffExpr(0.0)])[1]
        for c in costs
            add_to_expression!(expected, c, scenario.probability)
        end
    end

    if budget_counts_operation(base_input)
        add_budget_constraints!(model, vars, base_input;
            operating = budget_operating_cost(model, vars, base_input;
                                              scenarios = input.scenarios))
    end

    build_stochastic_objective!(model, vars, base_input, input.scenarios, scenario_costs)
    # Each scenario's weight in the units' NPV (extract_unit_operation) and
    # in the reported RE share
    model.ext[:master_scenarios] = input.scenarios
    define_re_share!(model, vars, base_input)
    expect_congestion!(model, base_input; custom_constraints)

    return model, vars, targets, input.scenarios
end

"""
    with_fields(x; kw...)

Copy of the immutable struct `x` with the given fields replaced.
"""
function with_fields(x::T; kw...) where T
    return T((haskey(kw, f) ? kw[f] : getfield(x, f) for f in fieldnames(T))...)
end

"""
    year_master_input(input, year_idx) -> MasterProblemInput

The master input of year `year_idx`: each generator and candidate technology
burning a fuel of the fuels block pays its `fuel_cost` grown at that fuel's
`price_growth_rate` from `fuel_price_base_year` (`fuel_price_factor`), as
the dispatch charges it that year. A unit with no fuel there keeps its
`fuel_cost`; offer curves (`fuel_cost_curve`) stay as given. `input` itself
when no fuel grows. A stochastic scenario builds on it
(`scenario_master_input`), so its `fuel_price_growth` multiplies the grown
price.
"""
function year_master_input(input::MasterProblemInput, year_idx::Int)::MasterProblemInput
    own = get(input.node_data.fuels, :price_growth_rate, Dict{String, Vector{Float64}}())
    any(!iszero, values(input.fuel_price_growth)) || any(v -> any(!iszero, v), values(own)) ||
        return input
    factor(u, b) = fuel_price_factor(unit_fuel_growth(input, u, b), input.years[year_idx],
                                     input.fuel_price_base_year)
    grown(u) = !haskey(own, u.fuel) && iszero(get(input.fuel_price_growth, u.fuel, 0.0)) ? u :
        with_fields(u; fuel_cost = [c * factor(u, b) for (b, c) in enumerate(u.fuel_cost)])
    return with_fields(input;
        generators = GeneratorConfig[grown(g) for g in input.generators],
        technologies = TechnologyConfig[grown(t) for t in input.technologies])
end

"""
    unit_fuel_growth(input, unit, b) -> Float64

`price_growth_rate` of the fuel of `unit` (generator or technology) at bus
`b`, in the fuels block of the bus's system; 0 for a fuel not in it.
"""
unit_fuel_growth(input::MasterProblemInput, unit, b::Int) =
    node_fuel(input.node_data, :price_growth_rate, unit.fuel,
              get(input.fuel_price_growth, unit.fuel, 0.0), input.network.bus_to_node[b])

"""
    scenario_master_input(input, mult, year_idx)

The master input a stochastic scenario operates on in year `year_idx`:
- demand × `demand_growth`^(year_idx − 1) (an annual factor: 1.02 = +2 %/year)
- fuel cost × `fuel_cost` × `fuel_price_growth`^(year_idx − 1), for generators
  (piecewise fuel-cost curves included) and candidate technologies
- maintenance cost × `maintenance_cost` (generators, batteries, technologies);
  batteries and battery technologies also × `bat_maintenance_cost`
- start-up cost × `gen_start_up_cost` (generators)
- CO2 cost × `carbon_price`
- flow cost of lines with a per-MW·km cost × `transmission_cost_per_mw_km`
- converter variable cost × `converter_variable_cost`
- penalties: loss of load (and the sectoral penalties derived from it) ×
  `penalty_loss_of_load`, static and dynamic reserve shortfall ×
  `penalty_loss_of_reserve`, curtailment × `penalty_curtailment`, RE
  penetration shortfall × `penalty_fre_penetration`, CO2 budget violation ×
  `penalty_co2_budget_violation`
Investment-cost, decommissioning, fixed O&M (`gen_fixed_cost`, a per-year
cost of the capacity in service, `build_annual_asset_cost`) and discount
multipliers act on the objective instead.
"""
function scenario_master_input(
    input::MasterProblemInput,
    mult::ScenarioMultipliers,
    year_idx::Int
)::MasterProblemInput
    fuel = mult.fuel_cost * mult.fuel_price_growth^(year_idx - 1)
    maint = mult.maintenance_cost
    bat_maint = maint * mult.bat_maintenance_cost
    gens = [with_fields(g; fuel_cost=g.fuel_cost .* fuel,
                        maintenance_cost=g.maintenance_cost .* maint,
                        start_up_cost=g.start_up_cost .* mult.gen_start_up_cost)
            for g in input.generators]
    bats = [with_fields(b; maintenance_cost=b.maintenance_cost .* bat_maint)
            for b in input.batteries]
    techs = [with_fields(t; fuel_cost=t.fuel_cost .* fuel,
                         maintenance_cost=t.maintenance_cost .* maint)
             for t in input.technologies]
    btechs = [with_fields(bt; maintenance_cost=bt.maintenance_cost .* bat_maint)
              for bt in input.battery_technologies]
    m_conv = mult.converter_variable_cost
    network = with_fields(input.network;
        transmission_lines=TransmissionLineData[
            with_fields(l; flow_cost=l.flow_cost * mult.transmission_cost_per_mw_km)
            for l in input.network.transmission_lines],
        acdc_converters=ACDCConverterData[with_fields(c; variable_cost=c.variable_cost * m_conv)
                         for c in input.network.acdc_converters],
        freq_converters=FrequencyConverterData[with_fields(c; variable_cost=c.variable_cost * m_conv)
                         for c in input.network.freq_converters])
    co2_groups = [CO2BudgetGroup(grp.name, grp.nodes, grp.budget,
                                 grp.violation_penalty * mult.penalty_co2_budget_violation)
                  for grp in input.co2_budget_groups]
    # A generator or technology with a fuel-cost curve is charged its
    # segments, not fuel_cost
    scale_curves(curves) = Dict{Int, Dict{Int, Vector{CostSegment}}}(
        u => Dict{Int, Vector{CostSegment}}(
            n => [CostSegment(s.fraction, s.marginal_cost * fuel) for s in segs]
            for (n, segs) in bus_curves)
        for (u, bus_curves) in curves)
    return with_fields(input;
        network=network,
        # M2 (#89): fuel prices × the same factor as the units' fuel_cost
        primary_energy=scale_master_fuel(input.primary_energy, mult, fuel),
        generators=gens, batteries=bats,
        technologies=techs, battery_technologies=btechs,
        gen_cost_curves=scale_curves(input.gen_cost_curves),
        tech_cost_curves=scale_curves(input.tech_cost_curves),
        co2_budget_groups=co2_groups,
        base_demand=input.base_demand .* mult.demand_growth^(year_idx - 1),
        co2_cost=input.co2_cost * mult.carbon_price,
        loss_of_load_penalty=input.loss_of_load_penalty * mult.penalty_loss_of_load,
        loss_of_reserve_static=input.loss_of_reserve_static * mult.penalty_loss_of_reserve,
        loss_of_reserve_dynamic=input.loss_of_reserve_dynamic * mult.penalty_loss_of_reserve,
        curtailment_cost=input.curtailment_cost * mult.penalty_curtailment,
        fre_penetration_loss_penalty=input.fre_penetration_loss_penalty *
                                     mult.penalty_fre_penetration,
        node_data=scale_node_penalties(input.node_data, Dict(
            :co2_cost => mult.carbon_price, :loss_of_load => mult.penalty_loss_of_load,
            :loss_of_reserve_static => mult.penalty_loss_of_reserve,
            :loss_of_reserve_dynamic => mult.penalty_loss_of_reserve,
            :curtailment_cost => mult.penalty_curtailment,
            :fre_penetration_loss => mult.penalty_fre_penetration)))
end

"""
    build_stochastic_objective!(model, vars, input, scenarios, scenario_costs)

Expected total cost over the scenarios: for each one, its investment cost
(with its investment-cost multipliers), the existing-asset costs and its own
operating cost, all discounted at its discount rate and weighted by its
probability. `scenario_costs[k]` holds scenario k's operating cost per year.
"""
function build_stochastic_objective!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput,
    scenarios::Vector{Scenario},
    scenario_costs::Vector{Dict{Int, Vector{AffExpr}}}
)
    num_years = length(input.years)
    total_cost = AffExpr(0.0)

    for (k, scenario) in enumerate(scenarios)
        prob = scenario.probability
        mult = scenario.multipliers
        rate = input.discount_rate * mult.discount_rate

        add_to_expression!(total_cost,
            build_investment_cost_expression(vars, input; mult=mult, discount_rate=rate),
            prob)

        for y_idx in 1:num_years
            df = 1.0 / ((1.0 + rate)^(y_idx - 1))
            add_to_expression!(total_cost,
                build_annual_asset_cost(vars, input, y_idx; mult=mult), prob * df)
            for day_cost in get(scenario_costs[k], y_idx, AffExpr[])
                add_to_expression!(total_cost, day_cost, prob * df)
            end
        end
    end

    # Budget and adequacy slacks: first stage, at the base discount rate.
    # Each scenario's RE shortfall is in its operating cost.
    add_to_expression!(total_cost, master_slack_cost(vars, input))

    @objective(model, Min, total_cost)

    return total_cost  # Return for MGA near-optimal constraint
end

# =============================================================================
# NPV-based retirement of existing units
# =============================================================================

"""
    record_master_day!(model, scenario_idx, year_idx, ps_vars, input, hours, scale;
                       day_idx = 0, start_hour = 0, demand = nothing, kind = "")

Keep a representative day's (or TSAM period's) operation variables on the
model (`model.ext[:master_days]`), with the input it runs on (a stochastic
scenario's) and `scale`, the factor that takes its per-step MW to the year
(step length × the days it stands for), for the units' NPV and the
operation in the results (`extract_master_operation`). `day_idx` is the
day's name in the model (`op_y{year}_d{day_idx}`), with its candidate units
(`model.ext[:master_day_candidates]`); `start_hour` its first master step,
`demand` its demand `[step × node]` and `kind` `"representative"`,
`"critical"` or `"period"` (TSAM).
"""
function record_master_day!(model::Model, scenario_idx::Int, year_idx::Int,
                            ps_vars::PowerSystemVariables, input::MasterProblemInput,
                            hours::Int, scale::Float64;
                            day_idx::Int = 0, start_hour::Int = 0,
                            demand = nothing, kind::String = "")
    candidates = get(get(model.ext, :master_day_candidates, Dict{Tuple{Int,Int}, Any}()),
                     (year_idx, day_idx), nothing)
    push!(get!(() -> Any[], model.ext, :master_days),
          (scenario_idx = scenario_idx, year_idx = year_idx, ps_vars = ps_vars,
           input = input, hours = hours, scale = scale, day_idx = day_idx,
           start_hour = start_hour, demand = demand, kind = kind,
           candidates = candidates))
    return nothing
end

"""
    extract_master_operation(model, input; solution = nothing) -> Vector

The solved master's operation on the days it models (`record_master_day!`),
per scenario (0 = deterministic) and year: one `NamedTuple` each, in the
order the days were built, with

- `scenario_idx`, `year` (the calendar year) and `days`: per day its
  `start_hour` (first master step, 1-based, counted from the first step of
  the horizon), `hours` (steps), `weight` (days of the year it stands for:
  `scale` / step length) and `kind`;
- per unit, `[node × step]` matrices of the days' steps one after another:
  `generation` (existing generators by index, candidate technologies by
  index in `technology_generation`), `battery_charge`, `battery_discharge`,
  `battery_soc` (existing batteries; `battery_technology_*` for the battery
  technologies), `reservoir_level`, `reservoir_spillage`, `reservoir_pump`
  (generators with a reservoir); MW, MWh for the SOC and MWh-eq for the
  level, which is the one at the start of each step, as in the dispatch;
- `curtailment`, `loss_load` and `demand`, `[node × step]` MW:
  curtailment of the existing variable renewables and of the candidate
  ones (capacity × availability less output, as the curtailment limit
  counts it), load shed and the demand the master served.

Nodes are the master network's (`bus_to_node`): a value on several buses of
a node is their sum. Empty when the model has no recorded day or no values
(Benders' master has none: its days are subproblems).
"""
function extract_master_operation(model::Model, input::MasterProblemInput; solution = nothing)
    days = get(model.ext, :master_days, Any[])
    (isempty(days) || !has_values(model)) && return Any[]
    val = solution === nothing ? SolvedValues(model) : solution
    groups = Dict{Tuple{Int,Int}, Vector{Any}}()
    order = Tuple{Int,Int}[]
    for d in days
        key = (d.scenario_idx, d.year_idx)
        haskey(groups, key) || (groups[key] = Any[]; push!(order, key))
        push!(groups[key], master_day_operation(d, val))
    end
    out = Any[]
    for key in order
        ops = groups[key]
        steps = sum(op.hours for op in ops)
        nn = input.network.num_nodes
        # A unit's matrix over the year's days, zero on a day without it
        function join(field)
            units = sort!(unique(vcat([collect(keys(getfield(op, field))) for op in ops]...)))
            res = Dict{Int, Matrix{Float64}}()
            for u in units
                m = zeros(nn, steps)
                c = 0
                for op in ops
                    part = get(getfield(op, field), u, nothing)
                    part === nothing || (m[:, (c + 1):(c + op.hours)] .= part)
                    c += op.hours
                end
                res[u] = m
            end
            return res
        end
        series(field) = reduce(hcat, [getfield(op, field) for op in ops])
        push!(out, (
            scenario_idx = key[1],
            year = input.years[key[2]],
            days = [(start_hour = op.start_hour, hours = op.hours, weight = op.weight,
                     kind = op.kind) for op in ops],
            generation = join(:generation),
            technology_generation = join(:technology_generation),
            battery_charge = join(:battery_charge),
            battery_discharge = join(:battery_discharge),
            battery_soc = join(:battery_soc),
            battery_technology_charge = join(:battery_technology_charge),
            battery_technology_discharge = join(:battery_technology_discharge),
            battery_technology_soc = join(:battery_technology_soc),
            reservoir_level = join(:reservoir_level),
            reservoir_spillage = join(:reservoir_spillage),
            reservoir_pump = join(:reservoir_pump),
            curtailment = series(:curtailment),
            loss_load = series(:loss_load),
            demand = series(:demand),
        ))
    end
    return out
end

"""
    master_day_operation(d, val) -> NamedTuple

One recorded day's (`record_master_day!`) solved operation, per unit and
node `[node × step]` (see `extract_master_operation`).
"""
function master_day_operation(d, val)
    input = d.input
    ps = d.ps_vars
    H = d.hours
    nn = input.network.num_nodes
    node = input.network.bus_to_node
    nb = input.network.num_buses
    tres = max(1.0, input.temporal_resolution_hours)
    # Per-unit matrices of a (unit, bus, step) SparseAxisArray, summed over
    # the buses of each node; steps past H (the SOC's and the level's end
    # state) are left out, so index t is the state at the start of step t
    function per_unit(A)
        res = Dict{Int, Matrix{Float64}}()
        A === nothing && return res
        for ((u, b, t), v) in A.data
            t <= H || continue
            m = get!(() -> zeros(nn, H), res, u)
            m[node[b], t] += val(v)
        end
        return res
    end
    generation = per_unit(ps.gen_output)
    battery_charge = per_unit(ps.bat_charge)
    battery_discharge = per_unit(ps.bat_discharge)
    battery_soc = per_unit(ps.bat_soc)
    reservoir_level = per_unit(ps.reservoir_level)
    reservoir_spillage = per_unit(ps.reservoir_spillage)
    reservoir_pump = per_unit(ps.reservoir_pump)

    curtailment = zeros(nn, H)
    if ps.curtailment !== nothing
        for ((n, t), v) in ps.curtailment.data
            curtailment[n, t] += val(v)
        end
    end
    loss_load = zeros(nn, H)
    for b in 1:nb, t in 1:H
        loss_load[node[b], t] += val(ps.load_shed[b, t])
    end
    demand = zeros(nn, H)
    if d.demand !== nothing
        k = min(nn, size(d.demand, 2))
        demand[1:k, :] .= permutedims(d.demand[:, 1:k])
    end

    # Candidate units: per site, shared among its buses (BusShares)
    function per_candidate(v)
        res = Dict{Int, Matrix{Float64}}()
        v === nothing && return res
        for i in 1:size(v, 1)
            sites = v.sites[i]
            isempty(sites) && continue
            x = val.(v.x[i])
            m = zeros(nn, H)
            for b in 1:nb
                s = sites.site_of_bus[b]
                s == 0 && continue
                for t in 1:H
                    m[node[b], t] += sites.share_of_bus[b] * x[s, t]
                end
            end
            res[i] = m
        end
        return res
    end
    c = d.candidates
    technology_generation = Dict{Int, Matrix{Float64}}()
    battery_technology_charge = Dict{Int, Matrix{Float64}}()
    battery_technology_discharge = Dict{Int, Matrix{Float64}}()
    battery_technology_soc = Dict{Int, Matrix{Float64}}()
    if c !== nothing
        technology_generation = per_candidate(c.tech_output)
        battery_technology_charge = per_candidate(c.bat_tech_charge)
        battery_technology_discharge = per_candidate(c.bat_tech_discharge)
        # The SOC variables run over steps 0..H: the start of step t is t - 1
        battery_technology_soc = per_candidate(c.bat_tech_soc)
        # Candidate variable renewables' curtailment: capacity × availability
        # less output, as system_day_curtailment counts it
        if c.tech_output !== nothing
            for (tc, tech) in enumerate(input.technologies)
                is_variable_renewable(tech, 1) || continue
                out_m = get(technology_generation, tc, nothing)
                for b in 1:nb
                    cap = val(c.tech_cap(tc, b))
                    cap > 0 || continue
                    for t in 1:H
                        curtailment[node[b], t] +=
                            tech_availability_at(tech, d.start_hour + t - 1, b) * cap
                    end
                end
                out_m === nothing || (curtailment .-= out_m)
            end
        end
    end
    return (start_hour = d.start_hour, hours = H, weight = d.scale / tres, kind = d.kind,
            generation = generation, technology_generation = technology_generation,
            battery_charge = battery_charge, battery_discharge = battery_discharge,
            battery_soc = battery_soc,
            battery_technology_charge = battery_technology_charge,
            battery_technology_discharge = battery_technology_discharge,
            battery_technology_soc = battery_technology_soc,
            reservoir_level = reservoir_level, reservoir_spillage = reservoir_spillage,
            reservoir_pump = reservoir_pump,
            curtailment = curtailment, loss_load = loss_load, demand = demand)
end

"""
    add_unit_day_operation!(op, ps_vars, input, year_idx, hours, scale, startup)

Add one solved representative day's operation of each existing generator
and battery to `op` (`UnitOperation`), scaled to the year by `scale`: the
generator's MWh and what the master charges it for them
(`add_gen_step_cost!`; with primary energy on, the fuel it burns at
`master_fuel_unit_price` instead of its `fuel_cost`; its LP-relaxed
start-ups, `startup`), the battery's `add_bat_step_cost!`.
"""
function add_unit_day_operation!(op::UnitOperation, ps_vars::PowerSystemVariables,
                                 input::MasterProblemInput, year_idx::Int, hours::Int,
                                 scale::Float64, startup)
    for (g, gen) in enumerate(input.generators), n in ps_vars.buses_of_gen[g]
        key = (:gen, g, n, year_idx)
        out = 0.0
        cost = AffExpr(0.0)
        for t in 1:hours
            out += value(ps_vars.gen_output[g, n, t])
            add_gen_step_cost!(cost, ps_vars, input, g, n, t)
        end
        c = value(cost)
        # The fuel part (flat fuel_cost or offer curve; tank fuel below) and
        # its yearly growth: a scenario's fuel_price_growth, times the
        # price_growth_rate of the flat fuel_cost's fuel (year_master_input)
        # or of the tank fuel
        fpg = op.multipliers === nothing ? 1.0 : op.multipliers.fuel_price_growth
        has_curve = haskey(ps_vars.gen_seg_output, (g, n))
        fuel = has_curve ? c - (gen.maintenance_cost[n] + co2_cost_per_mwh(input, gen, n)) * out :
                           gen.fuel_cost[n] * out
        fuel_price = master_fuel_unit_price(input, g, n, year_idx)
        if fuel_price !== nothing
            has_curve || (c -= gen.fuel_cost[n] * out; fuel = 0.0)
            c += fuel_price * out
        end
        tank = fuel_price === nothing ? 0.0 : fuel_price * out
        if startup !== nothing && haskey(startup, (g, n))
            c += value(startup[(g, n)])
        end
        op.energy[key] = get(op.energy, key, 0.0) + scale * out
        op.operating_cost[key] = get(op.operating_cost, key, 0.0) + scale * c
        op.fuel_cost[key] = get(op.fuel_cost, key, 0.0) + scale * (fuel + tank)
        if fuel + tank > 0
            growth = tank > 0 ? master_fuel_unit_growth(input, g, n) * fpg : fpg
            flat = has_curve ? fpg : fpg * (1.0 + unit_fuel_growth(input, gen, n))
            op.fuel_growth[key] = (fuel * flat + tank * growth) / (fuel + tank)
        end
    end
    for b in eachindex(input.batteries), n in ps_vars.buses_of_bat[b]
        key = (:bat, b, n, year_idx)
        cost = AffExpr(0.0)
        for t in 1:hours
            add_bat_step_cost!(cost, ps_vars, input, b, n, t)
        end
        op.operating_cost[key] = get(op.operating_cost, key, 0.0) + scale * value(cost)
    end
    return op
end

"""
    add_unit_asset_costs!(op, vars, input, mult)

Add each existing unit's share of the solved `build_annual_asset_cost` of
every year (fixed O&M, life extension, decommissioning; `mult` for a
stochastic scenario) to `op.asset_cost`.
"""
function add_unit_asset_costs!(op::UnitOperation, vars::MasterProblemVariables,
                               input::MasterProblemInput,
                               mult::Union{Nothing, ScenarioMultipliers})
    for y_idx in eachindex(input.years)
        by_unit = Dict{Tuple{Symbol,Int,Int}, AffExpr}()
        build_annual_asset_cost(vars, input, y_idx; mult = mult, by_unit = by_unit)
        for ((kind, i, n), e) in by_unit
            op.asset_cost[(kind, i, n, y_idx)] = value(e)
        end
    end
    return op
end

"""
    extract_unit_operation(model, vars, input) -> Vector{UnitOperation}

Each existing unit's operation and costs in the solved master
(`create_master_problem` or `create_stochastic_master_problem`): one
`UnitOperation` per scenario (one for a deterministic master), from the
representative days the model recorded (`record_master_day!`) and its
annual asset costs.
"""
function extract_unit_operation(model::Model, vars::MasterProblemVariables,
                                input::MasterProblemInput)::Vector{UnitOperation}
    days = get(model.ext, :master_days, Any[])
    startup = get(model.ext, :master_startup, nothing)
    scenarios = get(model.ext, :master_scenarios, nothing)
    cases = scenarios === nothing ? [(0, 1.0, nothing)] :
        [(k, sc.probability, sc.multipliers) for (k, sc) in enumerate(scenarios)]
    ops = UnitOperation[]
    for (k, prob, mult) in cases
        rate = mult === nothing ? input.discount_rate : input.discount_rate * mult.discount_rate
        op = UnitOperation(prob, rate; multipliers = mult)
        for d in days
            d.scenario_idx == k || continue
            add_unit_day_operation!(op, d.ps_vars, d.input, d.year_idx, d.hours, d.scale,
                startup === nothing ? nothing : get(startup, d.ps_vars, nothing))
        end
        add_unit_asset_costs!(op, vars, input, mult)
        push!(ops, op)
    end
    return ops
end

# Capacity in service per modelled year of existing unit (kind, index, bus)
# in the plan: generators MW (degraded, life-extended), batteries discharge MW
function unit_capacity_by_year(result::MasterProblemResult, kind::Symbol, i::Int, n::Int,
                               num_years::Int)
    caps = kind === :gen ? result.cumulative_gen_capacity : result.cumulative_bat_power
    return [haskey(caps, y) && haskey(caps[y], i) && n <= length(caps[y][i]) ?
            caps[y][i][n] : 0.0 for y in 1:num_years]
end

"""
    calculate_unit_npv(result, input, unit_type, unit_idx, node; npv_threshold=0.0)

NPV of keeping existing unit `unit_idx` ("generator" or "battery") at bus
`node` (the master's location) in the solved plan `result`, extracted with
`unit_operation = true`. Over the modelled years, discounted as the master
discounts them (year 1 undiscounted):

    generator: Σ_y df_y × (E_y × base_lcoe − C_y − A_y)
    battery:   Σ_y df_y × (r × invest_cost_power × P_y − C_y − A_y)

with `E_y` the MWh the master dispatched it (its representative days
scaled to the year), `C_y` the operating cost the master charges for them,
`A_y` its fixed O&M, life extension and decommissioning in the plan
(`UnitOperation`), `P_y` its discharge power in service and
`r = npv_annual_return_rate`. Degradation and the end of life are in the
plan's capacity and dispatch. A stochastic master's NPV is the
probability-weighted mean over its scenarios (each with its discount rate).

With `extra_years > 0` (a myopic year's master, whose horizon is that year)
the NPV also covers the next `extra_years` years while the unit is still in
service: the last modelled year's operation held at its level, scaled by
the unit's capacity degradation, its fuel part also by the fuel's yearly
growth (`UnitOperation.fuel_growth`); fixed O&M on the degraded capacity
(battery: on its rated power, as the master charges it, and the revenue on
its degraded power); no life extension, so
it retires at the end of its `life_time` and pays its decommissioning then;
discounted on from the last modelled year (`extra_unit_npv`). An
approximation: the later years' dispatch is not modelled.

`recommend_retirement` when the NPV is below `npv_threshold` (never for a
unit that enters service later in the horizon: retiring takes a unit out from
the first year, and its construction is already decided);
`remaining_lifetime` is the number of years it is in service (modelled and
extra).
"""
function calculate_unit_npv(
    result::MasterProblemResult,
    input::MasterProblemInput,
    unit_type::String,
    unit_idx::Int,
    node::Int;
    npv_threshold::Float64 = 0.0,
    extra_years::Int = 0
)::UnitNPV
    unit_type in ("generator", "battery") || error("Unknown unit type: $unit_type")
    isempty(result.unit_operation) && error(
        "calculate_unit_npv needs the units' operation: extract the result with " *
        "extract_master_solution(model, vars, input; unit_operation = true)")
    num_years = length(input.years)
    kind = unit_type == "generator" ? :gen : :bat
    caps = unit_capacity_by_year(result, kind, unit_idx, node, num_years)
    npv = 0.0
    for op in result.unit_operation
        v = 0.0
        for y in 1:num_years
            key = (kind, unit_idx, node, y)
            revenue = kind === :gen ? get(op.energy, key, 0.0) * input.base_lcoe :
                input.npv_annual_return_rate *
                input.batteries[unit_idx].invest_cost_power[node] * caps[y]
            v += (revenue - get(op.operating_cost, key, 0.0) - get(op.asset_cost, key, 0.0)) /
                 (1.0 + op.discount_rate)^(y - 1)
        end
        extra_years > 0 &&
            (v += extra_unit_npv(op, input, kind, unit_idx, node, caps[end], extra_years)[1])
        npv += op.probability * v
    end
    in_service = Float64(count(>(1e-6), caps))
    unit = kind === :gen ? input.generators[unit_idx] : input.batteries[unit_idx]
    extra_years > 0 && (in_service += extra_unit_npv(result.unit_operation[1], input, kind,
        unit_idx, node, caps[end], extra_years)[2])
    return UnitNPV(unit_type, unit_idx, node, input.system_name, npv, in_service,
                   npv < npv_threshold && unit.initial_age[node] >= 0)
end

"""
    extra_unit_npv(op, input, kind, i, n, cap_last, extra_years) -> (npv, years)

The NPV (discounted like the master, from its first year) of existing unit
`(kind, i, n)` over the `extra_years` years after the last modelled one,
and how many of them it is in service, for `calculate_unit_npv`. The last
modelled year's operation (`op`) is held at its level and scaled by the
capacity degradation (and its fuel part by `op.fuel_growth` per year); fixed
O&M on the capacity in service (a battery: on its rated power, as the
master charges it); no life extension: in its first year past
`life_time` (or the first extra year, for a unit the master life-extended)
it retires and pays its decommissioning on the capacity it had.
`cap_last` is its capacity in service in the last modelled year.
"""
function extra_unit_npv(op::UnitOperation, input::MasterProblemInput, kind::Symbol,
                        i::Int, n::Int, cap_last::Float64, extra_years::Int)
    Y = length(input.years)
    cap_last > 1e-6 || return 0.0, 0
    mult = op.multipliers
    m_fixed = mult === nothing ? 1.0 : mult.gen_fixed_cost
    df(y) = 1.0 / (1.0 + op.discount_rate)^(y - 1)
    key = (kind, i, n, Y)
    unit = kind === :gen ? input.generators[i] : input.batteries[i]
    deg = unit.degradation_rate[n]
    age_last = unit.initial_age[n] + (Y - 1)
    within = age_last < unit.life_time[n]
    E = get(op.energy, key, 0.0)
    C = get(op.operating_cost, key, 0.0)
    F = get(op.fuel_cost, key, 0.0)
    growth = get(op.fuel_growth, key, 1.0)
    v, years = 0.0, 0
    for k in 1:extra_years
        age = age_last + k
        if within && age < unit.life_time[n]
            ratio = (1.0 - deg)^k
            if kind === :gen
                cap = om_cap = unit.rated_power[n] * (1.0 - deg)^age
                revenue = E * ratio * input.base_lcoe
                cost = (C - F) * ratio + F * ratio * growth^k
            else
                # Fixed O&M on its rated power, as the master charges it
                cap, om_cap = cap_last * ratio, unit.max_discharge_power[n]
                revenue = input.npv_annual_return_rate * unit.invest_cost_power[n] * cap
                cost = C * ratio
            end
            v += (revenue - cost - unit.fixed_cost[n] * m_fixed * om_cap) * df(Y + k)
            years += 1
        else
            # End of life: decommissioned on the capacity it had
            m_dec = mult === nothing ? 1.0 :
                (kind === :gen ? mult.gen_decommissioning_cost : mult.bat_decommissioning_cost)
            cap = !within ? cap_last :
                kind === :gen ? unit.rated_power[n] * (1.0 - deg)^age : cap_last * (1.0 - deg)^k
            v -= unit.decommissioning_cost[n] * m_dec * cap * df(Y + k)
            break
        end
    end
    return v, years
end

"""
    unit_npvs(result, input; npv_threshold=0.0, extra_years=0) -> Vector{UnitNPV}

`calculate_unit_npv` of every existing generator and battery location in
service in some year of the plan.
"""
function unit_npvs(result::MasterProblemResult, input::MasterProblemInput;
                   npv_threshold::Float64 = 0.0, extra_years::Int = 0)::Vector{UnitNPV}
    out = UnitNPV[]
    num_years = length(input.years)
    for (g, gen) in enumerate(input.generators), n in eachindex(gen.rated_power)
        gen.rated_power[n] > 0 || continue
        any(>(1e-6), unit_capacity_by_year(result, :gen, g, n, num_years)) || continue
        push!(out, calculate_unit_npv(result, input, "generator", g, n;
                                      npv_threshold = npv_threshold, extra_years = extra_years))
    end
    for (b, bat) in enumerate(input.batteries), n in eachindex(bat.max_discharge_power)
        bat.max_discharge_power[n] > 0 || continue
        any(>(1e-6), unit_capacity_by_year(result, :bat, b, n, num_years)) || continue
        push!(out, calculate_unit_npv(result, input, "battery", b, n;
                                      npv_threshold = npv_threshold, extra_years = extra_years))
    end
    return out
end

"""
    get_units_with_negative_npv(result, input; npv_threshold=0.0, extra_years=0) -> Vector{UnitNPV}

The units of `unit_npvs` whose NPV is below `npv_threshold`.
"""
function get_units_with_negative_npv(
    result::MasterProblemResult,
    input::MasterProblemInput;
    npv_threshold::Float64 = 0.0,
    extra_years::Int = 0
)::Vector{UnitNPV}
    return filter(u -> u.recommend_retirement,
                  unit_npvs(result, input; npv_threshold = npv_threshold,
                            extra_years = extra_years))
end

"""
    npv_round_reference_cost(result, input, units; extra_years=0) -> Float64

The total cost a master re-solve that retires `units` (`UnitNPV`) is
compared with, in the objective's units: the objective of the solved plan
`result` (for `input`, extracted with `unit_operation`), less the units' NPV
over the `extra_years` past the master's horizon (`extra_unit_npv`,
probability-weighted over the scenarios; `extra_years` as for
`calculate_unit_npv`).

The objective holds every cost of an existing unit over the modelled years
(its operation, and in `build_annual_asset_cost` its fixed O&M on the
capacity in service, life extension and decommissioning, at the end of its
life or, retired, in the first year), so the costs a retired unit avoids
are in the re-solve's objective. It stops at the master's horizon: a
myopic year's master models that year only, so the units' later years (what
keeping them earns and costs there, as their NPV values them) are counted
here. With `extra_years = 0` it is `result.objective`.
"""
function npv_round_reference_cost(result::MasterProblemResult, input::MasterProblemInput,
                                  units::AbstractVector{UnitNPV};
                                  extra_years::Int = 0)::Float64
    cost = result.objective
    extra_years > 0 || return cost
    Y = length(input.years)
    for u in units
        kind = u.unit_type == "generator" ? :gen : :bat
        cap_last = unit_capacity_by_year(result, kind, u.unit_idx, u.node, Y)[end]
        for op in result.unit_operation
            cost -= op.probability *
                    extra_unit_npv(op, input, kind, u.unit_idx, u.node, cap_last, extra_years)[1]
        end
    end
    return cost
end

"""
    cost_grew(before, after) -> Bool

Whether a re-solve's total cost (`after`) is above `before` beyond the
solver's noise (relative 1e-6).
"""
cost_grew(before::Real, after::Real) = after > before + 1e-6 * abs(before)

# Copy of `v` with entry `n` set to 0
_zero_at(v::AbstractVector, n::Int) = (w = copy(v); n <= length(w) && (w[n] = 0.0); w)

"""
    retire_units(input, units; decommission=true) -> MasterProblemInput

`input` with each unit of `units` (`UnitNPV`) retired for the whole
horizon at its bus: its capacity there is 0 (so no dispatch, no life
extension, no fixed O&M and no end-of-life decommissioning), and with
`decommission` it pays its decommissioning cost once, in the first year, on
its (degraded) capacity then, as the master charges a unit retiring at the
end of its life (`npv_retired_units`, `build_annual_asset_cost`). A myopic
year passes `decommission = false` for the units an earlier year retired.
"""
function retire_units(input::MasterProblemInput, units::AbstractVector{UnitNPV};
                      decommission::Bool = true)::MasterProblemInput
    isempty(units) && return input
    gens = copy(input.generators)
    bats = copy(input.batteries)
    retired = copy(input.npv_retired_units)
    for u in units
        n = u.node
        if u.unit_type == "generator"
            gen = gens[u.unit_idx]
            mw = gen.rated_power[n] * (1.0 - gen.degradation_rate[n])^gen.initial_age[n]
            gens[u.unit_idx] = with_fields(gen;
                rated_power = _zero_at(gen.rated_power, n),
                reservoir_invest_max = _zero_at(gen.reservoir_invest_max, n))
        elseif u.unit_type == "battery"
            bat = bats[u.unit_idx]
            mw = bat.max_discharge_power[n] * battery_degradation_factor(bat, n, 1)
            bats[u.unit_idx] = with_fields(bat;
                max_discharge_power = _zero_at(bat.max_discharge_power, n),
                max_charge_power = _zero_at(bat.max_charge_power, n),
                capacity = _zero_at(bat.capacity, n))
        else
            error("Unknown unit type: $(u.unit_type)")
        end
        push!(retired, RetiredUnit(u.unit_type, u.unit_idx, n, decommission ? mw : 0.0))
    end
    return with_fields(input; generators = gens, batteries = bats,
                       npv_retired_units = retired)
end

"""
    solve_with_npv_iteration(input; max_iterations=5, npv_threshold=0.0,
                             use_representative_days=true, solver=:monolithic,
                             extra_years=0, benders_kwargs...) -> NPVIterationResult

Solve the master and retire the existing units that do not pay for
themselves: compute each unit's NPV in the solved plan
(`calculate_unit_npv`), retire those below `npv_threshold` for the whole
horizon (`retire_units`), re-solve, and repeat until no new unit falls below
it or after `max_iterations` rounds of retirements. A retired unit stays
retired. `solver = :benders` solves each master by Benders decomposition
(`run_benders_decomposition` with `benders_kwargs`, always on the days of
the monolithic master); `extra_years` is passed to `calculate_unit_npv` (a
myopic year's master).

Each master is solved with `optimize_master!` (a retry with the solver's
numerical parameters, a warning for curtailment above the annual limits).
When a re-solve is not optimal, curtails more above the annual curtailment
limit than the plan before (`curtailment_excess_mwh`, of the model or of
the Benders run: retiring the store that held the limit; the limit was a
hard constraint, under which such a re-solve was infeasible), or costs more in total than the plan before
(`cost_grew` of its objective over `npv_round_reference_cost`: retiring the
units saved less than it cost elsewhere), the round that led to it is
undone: the result is the last optimal plan with the retirements made up to
it, and a warning names the units of the undone round and the reason.

`iterations` counts the master solves; `npv_history` holds, per solve, the
NPV of every unit evaluated (`"generator_g_bus"` / `"battery_b_bus"`);
`forced_retirements` the units retired, in order; `final_result` the last
optimal plan. Errors when the first solve is not optimal.
"""
function solve_with_npv_iteration(
    input::MasterProblemInput;
    max_iterations::Int = 5,
    npv_threshold::Float64 = 0.0,
    use_representative_days::Bool = true,
    solver::Symbol = :monolithic,
    extra_years::Int = 0,
    benders_kwargs...
)::NPVIterationResult
    optimal(st) = st in (MOI.OPTIMAL, MOI.LOCALLY_SOLVED)
    limited = nothing       # the branches whose limits the last plan has
    # (plan or nothing when not optimal, termination status, curtailment
    # above the annual limits in MWh/yr)
    function solve_once(inp)
        if solver === :benders
            run = run_benders_decomposition(inp; record_unit_operation = true,
                                            benders_kwargs...)
            sol = run.solution
            return (optimal(sol.status) ? sol : nothing), sol.status,
                   run.curtailment_excess_mwh
        end
        model, vars, _ = create_master_problem(inp; use_representative_days = use_representative_days)
        limited === nothing || carry_line_limits!(model, limited)
        optimize_master!(model)
        limited = model.ext[:line_limits].written
        st = termination_status(model)
        optimal(st) || return nothing, st, 0.0
        return extract_master_solution(model, vars, inp; unit_operation = true), st,
               curtailment_excess_mwh(model)
    end
    describe(units) = join(["$(u.unit_type) $(u.unit_idx) at bus $(u.node) " *
                            "(NPV $(round(u.npv, sigdigits = 4)))" for u in units], ", ")

    retired = UnitNPV[]
    history = Dict{String, Float64}[]
    current = input
    previous = nothing
    last_round = 0
    iter = 0
    prev_excess = 0.0
    prev_cost = 0.0
    while true
        iter += 1
        result, status, excess = solve_once(current)
        why = if result === nothing
            previous === nothing &&
                error("NPV retirement: the first master solve is not optimal ($(status))")
            "is not optimal ($(status))"
        elseif previous !== nothing && excess_grew(prev_excess, excess)
            "curtails $(round(excess / 1e3; sigdigits = 4)) GWh/yr above the annual " *
            "curtailment limit (the plan before: $(round(prev_excess / 1e3; sigdigits = 4)))"
        elseif previous !== nothing && cost_grew(prev_cost, result.objective)
            "raises the plan's total cost to \$$(round(result.objective; sigdigits = 8)) " *
            "(the plan before: \$$(round(prev_cost; sigdigits = 8)))"
        else
            nothing
        end
        if why !== nothing
            # Undo the last round: the previous plan still has its units
            undone = retired[end - last_round + 1:end]
            @warn "NPV retirement: the master re-solve after retiring " * describe(undone) *
                  " $(why); keeping these units and the last optimal plan"
            return NPVIterationResult(iter, false, previous,
                                      retired[1:end - last_round], history)
        end
        prev_excess = excess
        npvs = unit_npvs(result, current; npv_threshold = npv_threshold,
                         extra_years = extra_years)
        push!(history, Dict("$(u.unit_type)_$(u.unit_idx)_$(u.node)" => u.npv for u in npvs))
        flagged = filter(u -> u.recommend_retirement, npvs)
        if isempty(flagged)
            @info "NPV retirement: no unit below the threshold after solve $(iter)"
            return NPVIterationResult(iter, true, result, retired, history)
        end
        if iter > max_iterations
            @info "NPV retirement: $(length(flagged)) unit(s) still below the " *
                  "threshold after $(max_iterations) round(s); stopping"
            return NPVIterationResult(iter, false, result, retired, history)
        end
        @info "NPV retirement round $(iter): retiring $(length(flagged)) unit(s): " *
              describe(flagged)
        append!(retired, flagged)
        last_round = length(flagged)
        prev_cost = npv_round_reference_cost(result, current, flagged; extra_years = extra_years)
        current = retire_units(current, flagged)
        previous = result
    end
end

# =============================================================================
# Infeasibility Diagnostics
# =============================================================================

"""
    diagnose_infeasibility(model::Model, vars::MasterProblemVariables, input::MasterProblemInput)

Diagnose model infeasibility by checking slack variable values.

Returns Dict with constraint category => violation amount.
"""
function diagnose_infeasibility(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput
)::Dict{String, Float64}
    violations = Dict{String, Float64}()

    num_years = length(input.years)
    n_buses = input.network.num_buses

    # Check if model is solved
    status = termination_status(model)
    if status == MOI.OPTIMAL || status == MOI.LOCALLY_SOLVED
        # Check slack values
        total_re_slack = 0.0
        total_budget_slack = 0.0
        total_capacity_slack = 0.0

        # Renewable energy missing from the RE targets (MWh/year), per
        # system and year (summed over the scenarios of a stochastic master)
        for ((_, s, y_idx), v) in vars.slack_re_target
            re_slack_val = value(v)
            if re_slack_val > 1e-6
                total_re_slack += re_slack_val
                key = "re_target_s$(s)_y$(y_idx)"
                violations[key] = get(violations, key, 0.0) + re_slack_val
            end
        end
        # Renewable energy over the RE growth cap (MWh/year; the slack is in
        # GWh, RE_CAP_ROW_UNIT)
        total_re_cap_slack = 0.0
        for ((_, s, y_idx), v) in get(model.ext, :re_cap_slack, Dict{Tuple{Int,Int,Int}, VariableRef}())
            val = value(v) * RE_CAP_ROW_UNIT
            if val > 1e-6
                total_re_cap_slack += val
                key = "re_max_increment_s$(s)_y$(y_idx)"
                violations[key] = get(violations, key, 0.0) + val
            end
        end

        for (y_idx, v) in vars.slack_budget   # none without a budget
            # \$ (the slack is in M\$, BUDGET_ROW_UNIT)
            budget_slack_val = value(v) * BUDGET_ROW_UNIT
            if budget_slack_val > 1.0   # \$: below a dollar is the solver's tolerance
                total_budget_slack += budget_slack_val
                violations[budget_row_name(y_idx)] = budget_slack_val
            end
        end

        for y_idx in 1:num_years
            for ni in 1:input.network.num_nodes
                haskey(vars.slack_capacity, (y_idx, ni)) || continue
                cap_slack_val = value(vars.slack_capacity[(y_idx, ni)])
                if cap_slack_val > 1e-6
                    total_capacity_slack += cap_slack_val
                    violations["capacity_y$(y_idx)_node$(ni)"] = cap_slack_val
                end
            end
        end

        violations["total_re_slack"] = total_re_slack
        violations["total_re_cap_slack"] = total_re_cap_slack
        violations["total_budget_slack"] = total_budget_slack
        violations["total_capacity_slack"] = total_capacity_slack
    else
        violations["model_status"] = -1.0
        violations["status_code"] = Float64(Int(status))
    end

    return violations
end

"""
    under_construction(result, input, y_idx) -> Vector{String}

What the plan has under construction in year `y_idx`, for its report: the
amount of each technology, of the lines, of each converter, reservoir and
fuel build that enters service in a later year and is paid for in this one
(`outlay_years`).
"""
function under_construction(result::MasterProblemResult, input::MasterProblemInput, y_idx::Int)
    out = String[]
    later(lead) = (y_idx + 1):min(y_idx + lead, length(input.years))
    function report!(name, amount, unit, entry)
        amount > 0.1 && push!(out, "$name $(round(amount, digits=1)) $unit " *
                                   "(in service in $(input.years[entry]))")
    end
    for (configs, built, unit) in (
            (input.technologies, result.tech_investment, "MW"),
            (input.battery_technologies, result.bat_tech_power_investment, "MW"),
            (input.battery_technologies, result.bat_tech_capacity_investment, "MWh"))
        for (i, cfg) in enumerate(configs), entry in later(cfg.lead_time)
            report!(cfg.name, sum(get(built[entry], i, 0.0)), unit, entry)
        end
    end
    for entry in (y_idx + 1):length(input.years)
        lines = get(result.transfer_investment, entry, Dict{Tuple{Int,Int}, Float64}())
        report!("Lines", sum(mw for ((i, j), mw) in lines
                             if entry in later(corridor_lead_time(input.network, i, j)); init = 0.0),
                "MW", entry)
    end
    for (key, conv) in master_converters(input.network), entry in later(conv.lead_time)
        report!(conv.name, get(get(result.converter_investment, entry,
                                   Dict{Tuple{String,Int}, Float64}()), key, 0.0), "MW", entry)
    end
    for (g, gen) in enumerate(input.generators), entry in later(gen.reservoir_lead_time)
        report!("Reservoir of $(gen.name)",
                sum(get(get(result.reservoir_investment, entry, Dict{Int, Vector{Float64}}()),
                        g, 0.0)), "MWh", entry)
    end
    # Those of a fuel with the same construction time together
    fuel_builds = [(key[1], key[2], master_fuel_lead_time(input, key)) => key[3]
                   for key in master_fuel_keys(input)]
    for (kind, name, lead) in unique(first.(fuel_builds))
        sites = [i for (group, i) in fuel_builds if group == (kind, name, lead)]
        by_year = get(result.fuel_investment, string(kind), nothing)
        by_year === nothing && continue
        label, unit = kind === :storage ? ("Storage of $name", "units") :
                      kind === :transport ? ("Routes of $name", "units/day") :
                                            ("Electrolyzer $name", "MW")
        builds = kind === :electrolyzer ? parse(Int, name) : name
        for entry in later(lead)
            haskey(by_year, entry) &&
                report!(label, sum(by_year[entry][builds][sites]), unit, entry)
        end
    end
    return out
end

"""
    log_solution_summary(result::MasterProblemResult, input::MasterProblemInput; ev_demand::Union{Dict{Int, Float64}, Nothing}=nothing)

Generate a formatted solution summary string with detailed debug information.

Args:
    result: MasterProblemResult with optimization results
    input: MasterProblemInput with problem configuration
    ev_demand: Optional dict mapping year_idx => total EV demand (MWh) for that year
"""
function log_solution_summary(
    result::MasterProblemResult,
    input::MasterProblemInput;
    ev_demand::Union{Dict{Int, Float64}, Nothing}=nothing
)::String
    lines = String[]
    num_years = length(input.years)
    n_buses = input.network.num_buses
    b2n = input.network.bus_to_node
    n_gen = length(input.generators)
    n_bat = length(input.batteries)
    system_name = input.system_name
    musd(x) = round(x / 1e6, digits = 2)   # \$ shown in millions ("\$X M")

    push!(lines, "=" ^ 100)
    push!(lines, "MASTER PROBLEM SOLUTION SUMMARY - SYSTEM: $(uppercase(system_name))")
    push!(lines, "=" ^ 100)

    # ==========================================================================
    # Basic Status
    # ==========================================================================
    push!(lines, "\n[STATUS - $(system_name)]")
    push!(lines, "  Termination Status: $(result.status)")
    push!(lines, "  Total Objective (NPV): \$$(musd(result.objective)) M")
    push!(lines, "  Solve Time: $(round(result.solve_time, digits=1)) s")

    # ==========================================================================
    # DEMAND AND RE TARGET SUMMARY TABLE (Years in rows, Demand/Target in columns)
    # ==========================================================================
    push!(lines, "\n" * "=" ^ 100)
    push!(lines, "[DEMAND AND RE TARGET SUMMARY - $(system_name)]")
    push!(lines, "-" ^ 100)

    targets = calculate_target_ratios(input)
    base_demand_total = sum(input.base_demand)
    hours = size(input.base_demand, 1)

    # Table header
    push!(lines, "┌─────────┬──────────────────┬──────────────────┬──────────────────┬────────────┬────────────┬────────────┐")
    push!(lines, "│  Year   │  Base Demand     │  EV Demand       │  Total Demand    │ Target RE% │Achieved RE%│   Diff     │")
    push!(lines, "│         │     (GWh)        │     (GWh)        │     (GWh)        │            │            │            │")
    push!(lines, "├─────────┼──────────────────┼──────────────────┼──────────────────┼────────────┼────────────┼────────────┤")

    for y_idx in 1:num_years
        year = input.years[y_idx]
        growth_factor = (1 + input.demand_growth) ^ (y_idx - 1)
        base_dem_gwh = base_demand_total * growth_factor / 1000.0  # Convert MWh to GWh

        # EV demand for this year (if provided)
        ev_dem_gwh = if ev_demand !== nothing && haskey(ev_demand, y_idx)
            ev_demand[y_idx] / 1000.0
        else
            0.0
        end

        total_dem_gwh = base_dem_gwh + ev_dem_gwh

        target_pct = targets[(1, y_idx)] * 100
        achieved_pct = result.re_penetration_by_year[y_idx] * 100
        # A year without a target has nothing to compare with
        asked = target_pct > 0
        target_str = asked ? "$(round(target_pct, digits=1))" : "-"
        diff_pct = achieved_pct - target_pct
        diff_str = !asked ? "-" :
            diff_pct >= 0 ? "+$(round(diff_pct, digits=1))" : "$(round(diff_pct, digits=1))"

        push!(lines, "│ $(rpad(year, 7)) │ $(lpad(round(base_dem_gwh, digits=1), 16)) │ $(lpad(round(ev_dem_gwh, digits=1), 16)) │ $(lpad(round(total_dem_gwh, digits=1), 16)) │ $(lpad(target_str, 10)) │ $(lpad(round(achieved_pct, digits=1), 10)) │ $(lpad(diff_str, 10)) │")
    end
    push!(lines, "└─────────┴──────────────────┴──────────────────┴──────────────────┴────────────┴────────────┴────────────┘")

    # ==========================================================================
    # Installed Capacity (Initial) - TABLE FORMAT (Nodes in rows, Technologies in columns)
    # ==========================================================================
    push!(lines, "\n" * "=" ^ 100)
    push!(lines, "[INITIAL INSTALLED CAPACITY - $(system_name)]")
    push!(lines, "-" ^ 100)

    # Collect all technology names
    gen_names = [input.generators[g].name for g in 1:n_gen]
    bat_names = [input.batteries[b].name for b in 1:n_bat]

    if n_gen > 0 || n_bat > 0
        col_width = max(12, maximum(vcat(length.(gen_names), length.(bat_names), [8])) + 2)

        # Header row for generators
        push!(lines, "\n  GENERATORS (MW):")
        header = "    " * rpad("Node", 10)
        for name in gen_names
            header *= rpad(name, col_width)
        end
        header *= rpad("TOTAL", col_width)
        push!(lines, header)
        push!(lines, "    " * "-" ^ (10 + col_width * (n_gen + 1)))

        # Data rows for generators
        node_totals = zeros(n_buses)
        for n in 1:n_buses
            row = "    " * rpad("Node $n", 10)
            node_total = 0.0
            for g in 1:n_gen
                gen = input.generators[g]
                val = n <= length(gen.rated_power) ? gen.rated_power[n] : 0.0
                node_total += val
                row *= rpad(val > 0 ? "$(round(val, digits=1))" : "-", col_width)
            end
            node_totals[n] = node_total
            row *= rpad("$(round(node_total, digits=1))", col_width)
            push!(lines, row)
        end

        # Total row for generators
        push!(lines, "    " * "-" ^ (10 + col_width * (n_gen + 1)))
        total_row = "    " * rpad("TOTAL", 10)
        for g in 1:n_gen
            total_row *= rpad("$(round(sum(input.generators[g].rated_power), digits=1))", col_width)
        end
        total_row *= rpad("$(round(sum(node_totals), digits=1))", col_width)
        push!(lines, total_row)

        # Battery table
        if n_bat > 0
            push!(lines, "\n  BATTERIES (MW / MWh):")
            header = "    " * rpad("Node", 10)
            for name in bat_names
                header *= rpad(name * " MW", col_width)
                header *= rpad(name * " MWh", col_width)
            end
            push!(lines, header)
            push!(lines, "    " * "-" ^ (10 + col_width * 2 * n_bat))

            for n in 1:n_buses
                row = "    " * rpad("Node $n", 10)
                for b in 1:n_bat
                    bat = input.batteries[b]
                    pow = n <= length(bat.max_discharge_power) ? bat.max_discharge_power[n] : 0.0
                    cap = n <= length(bat.capacity) ? bat.capacity[n] : 0.0
                    row *= rpad(pow > 0 ? "$(round(pow, digits=1))" : "-", col_width)
                    row *= rpad(cap > 0 ? "$(round(cap, digits=1))" : "-", col_width)
                end
                push!(lines, row)
            end

            # Total row for batteries
            push!(lines, "    " * "-" ^ (10 + col_width * 2 * n_bat))
            total_row = "    " * rpad("TOTAL", 10)
            for b in 1:n_bat
                total_row *= rpad("$(round(sum(input.batteries[b].max_discharge_power), digits=1))", col_width)
                total_row *= rpad("$(round(sum(input.batteries[b].capacity), digits=1))", col_width)
            end
            push!(lines, total_row)
        end
    end

    # Summary
    renewable_capacity = n_gen > 0 ? sum(sum(input.generators[g].rated_power) for g in 1:n_gen if input.generators[g].type == "Renewable"; init=0.0) : 0.0
    conventional_capacity = n_gen > 0 ? sum(sum(input.generators[g].rated_power) for g in 1:n_gen if input.generators[g].type != "Renewable"; init=0.0) : 0.0
    total_bat_power = n_bat > 0 ? sum(sum(input.batteries[b].max_discharge_power) for b in 1:n_bat) : 0.0
    total_bat_energy = n_bat > 0 ? sum(sum(input.batteries[b].capacity) for b in 1:n_bat) : 0.0

    push!(lines, "\n  SUMMARY:")
    push!(lines, "    Renewable: $(round(renewable_capacity, digits=1)) MW")
    push!(lines, "    Conventional: $(round(conventional_capacity, digits=1)) MW")
    push!(lines, "    Battery: $(round(total_bat_power, digits=1)) MW / $(round(total_bat_energy, digits=1)) MWh")

    # ==========================================================================
    # Cumulative Capacity by Year (including investments)
    # ==========================================================================
    push!(lines, "\n" * "=" ^ 100)
    push!(lines, "[CUMULATIVE RENEWABLE CAPACITY BY YEAR - $(system_name)]")
    push!(lines, "-" ^ 100)
    push!(lines, "  Year    Existing RE      RE Invested      Total RE (MW)")
    push!(lines, "-" ^ 60)

    n_tech = length(input.technologies)
    for y_idx in 1:num_years
        year = input.years[y_idx]
        existing_re = 0.0
        invested_re = 0.0

        for g in 1:n_gen
            gen = input.generators[g]
            if gen.type == "Renewable"
                existing_re += sum(gen.rated_power)
            end
        end

        # Cumulative technology investment up to this year
        for t in 1:n_tech
            tech = input.technologies[t]
            if tech.type == "Renewable"
                for prev_y in 1:y_idx
                    if haskey(result.tech_investment, prev_y) && haskey(result.tech_investment[prev_y], t)
                        invested_re += sum(result.tech_investment[prev_y][t])
                    end
                end
            end
        end

        total_re = existing_re + invested_re
        push!(lines, "  $(rpad(year, 6))  $(rpad(round(existing_re, digits=1), 15))  $(rpad(round(invested_re, digits=1), 15))  $(round(total_re, digits=1))")
    end

    # ==========================================================================
    # Investment Details by Year - TABLE FORMAT (Nodes in rows, Technologies in columns)
    # ==========================================================================
    push!(lines, "\n" * "=" ^ 100)
    push!(lines, "[INVESTMENT DETAILS BY YEAR - $(system_name)]")
    push!(lines, "-" ^ 100)

    annuities = annuity_costs(result, num_years)
    for y_idx in 1:num_years
        year = input.years[y_idx]
        total_inv = result.total_investment_by_year[y_idx]
        push!(lines, "\n  Year $(year): Total Investment = \$$(musd(total_inv)) M " *
                     "(overnight; annuities paid this year: \$$(musd(annuities[y_idx])) M)")

        # What is being built this year for a later one
        building = under_construction(result, input, y_idx)
        isempty(building) || push!(lines, "    Under construction: " * join(building, ", "))
        # What enters this year and was paid for in the years planned before
        before = y_idx == 1 ? sum(result.total_investment_before; init = 0.0) : 0.0
        before > 0 && push!(lines, "    Paid during construction, in the years before: " *
                                   "\$$(musd(before)) M (overnight)")

        # Collect all technologies with investments this year
        tech_names = String[]
        tech_indices = Int[]
        for t in 1:n_tech
            if haskey(result.tech_investment[y_idx], t) && sum(result.tech_investment[y_idx][t]) > 0.1
                push!(tech_names, input.technologies[t].name)
                push!(tech_indices, t)
            end
        end

        bat_tech_names = String[]
        bat_tech_indices = Int[]
        n_bat_tech = length(input.battery_technologies)
        for bt in 1:n_bat_tech
            has_pow = haskey(result.bat_tech_power_investment[y_idx], bt) && sum(result.bat_tech_power_investment[y_idx][bt]) > 0.1
            has_cap = haskey(result.bat_tech_capacity_investment[y_idx], bt) && sum(result.bat_tech_capacity_investment[y_idx][bt]) > 0.1
            if has_pow || has_cap
                push!(bat_tech_names, input.battery_technologies[bt].name)
                push!(bat_tech_indices, bt)
            end
        end

        if isempty(tech_names) && isempty(bat_tech_names)
            push!(lines, isempty(building) ? "    No investments this year" :
                                             "    Nothing enters service this year")
            continue
        end

        # Build header with technology names (columns)
        all_tech_labels = vcat(tech_names, [n * " (MW)" for n in bat_tech_names], [n * " (MWh)" for n in bat_tech_names])
        col_width = max(12, maximum(length.(all_tech_labels)) + 2)

        # Header row
        header = "    " * rpad("Node", 10)
        for name in tech_names
            header *= rpad(name, col_width)
        end
        for name in bat_tech_names
            header *= rpad(name * " (MW)", col_width)
        end
        for name in bat_tech_names
            header *= rpad(name * " (MWh)", col_width)
        end
        push!(lines, header)
        push!(lines, "    " * "-" ^ (10 + col_width * (length(tech_names) + 2 * length(bat_tech_names))))

        # Data rows (one per node)
        for n in 1:n_buses
            row = "    " * rpad("Node $n", 10)

            # Technology investments for this node
            for t in tech_indices
                tech_inv = result.tech_investment[y_idx][t]
                val = length(tech_inv) >= n ? tech_inv[n] : 0.0
                row *= rpad(val > 0.1 ? "$(round(val, digits=1))" : "-", col_width)
            end

            # Battery technology power investments for this node
            for bt in bat_tech_indices
                bat_pow = result.bat_tech_power_investment[y_idx][bt]
                val = length(bat_pow) >= n ? bat_pow[n] : 0.0
                row *= rpad(val > 0.1 ? "$(round(val, digits=1))" : "-", col_width)
            end

            # Battery technology capacity investments for this node
            for bt in bat_tech_indices
                bat_cap = result.bat_tech_capacity_investment[y_idx][bt]
                val = length(bat_cap) >= n ? bat_cap[n] : 0.0
                row *= rpad(val > 0.1 ? "$(round(val, digits=1))" : "-", col_width)
            end

            push!(lines, row)
        end

        # Total row
        total_row = "    " * rpad("TOTAL", 10)
        for t in tech_indices
            total_row *= rpad("$(round(sum(result.tech_investment[y_idx][t]), digits=1))", col_width)
        end
        for bt in bat_tech_indices
            total_row *= rpad("$(round(sum(result.bat_tech_power_investment[y_idx][bt]), digits=1))", col_width)
        end
        for bt in bat_tech_indices
            total_row *= rpad("$(round(sum(result.bat_tech_capacity_investment[y_idx][bt]), digits=1))", col_width)
        end
        push!(lines, "    " * "-" ^ (10 + col_width * (length(tech_names) + 2 * length(bat_tech_names))))
        push!(lines, total_row)
    end

    # ==========================================================================
    # Operational Cost by Year
    # ==========================================================================
    push!(lines, "\n" * "=" ^ 100)
    push!(lines, "[OPERATIONAL COST BY YEAR - $(system_name)]")
    push!(lines, "-" ^ 100)
    push!(lines, "  Year    Operational Cost     Cumulative NPV")
    push!(lines, "-" ^ 50)
    cumulative_npv = 0.0
    for y_idx in 1:num_years
        year = input.years[y_idx]
        op_cost = result.total_operational_cost_by_year[y_idx]
        discount_factor = 1.0 / ((1.0 + input.discount_rate) ^ (y_idx - 1))
        discounted = op_cost * discount_factor
        cumulative_npv += discounted + annuities[y_idx] * discount_factor
        push!(lines, "  $(rpad(year, 6))  \$$(rpad(musd(op_cost), 18))M  \$$(musd(cumulative_npv))M")
    end

    # ==========================================================================
    # Retirement Summary (unified: capacity expires at lifetime)
    # ==========================================================================
    push!(lines, "\n" * "=" ^ 100)
    push!(lines, "[RETIREMENT STATUS - $(system_name)]")
    push!(lines, "-" ^ 100)

    # Collect generators with capacity that will retire during the horizon
    retirement_gens = Set{Int}()
    for g in 1:n_gen
        gen = input.generators[g]
        for n in 1:n_buses
            if gen.rated_power[n] > 0
                initial_age = gen.initial_age[n]
                lifetime = gen.life_time[n]
                # Check if unit retires during the planning horizon
                for y_idx in 1:num_years
                    age = initial_age + (y_idx - 1)
                    if age >= lifetime
                        push!(retirement_gens, g)
                        break
                    end
                end
            end
        end
    end

    if isempty(retirement_gens)
        push!(lines, "  No retirements during planning horizon")
    else
        # Collect tech names
        tech_names = String[]
        tech_indices = Int[]
        for g in sort(collect(retirement_gens))
            push!(tech_names, input.generators[g].name)
            push!(tech_indices, g)
        end

        col_width = max(15, maximum(length.(tech_names)) + 2)

        # Header
        header = "    " * rpad("Year", 10)
        for name in tech_names
            header *= rpad(name, col_width)
        end
        push!(lines, header)
        push!(lines, "    " * "-" ^ (10 + col_width * length(tech_names)))

        # One row per year showing status
        for y_idx in 1:num_years
            year = input.years[y_idx]
            row = "    " * rpad("$(year)", 10)
            for g in tech_indices
                gen = input.generators[g]
                # Sum capacity across nodes for this tech
                active_cap = 0.0
                retired_cap = 0.0
                coming_cap = 0.0
                for n in 1:n_buses
                    if gen.rated_power[n] > 0
                        age = gen.initial_age[n] + (y_idx - 1)
                        if age < 0
                            coming_cap += gen.rated_power[n]
                        elseif age < gen.life_time[n]
                            deg = (1.0 - gen.degradation_rate[n]) ^ age
                            active_cap += gen.rated_power[n] * deg
                        else
                            retired_cap += gen.rated_power[n]
                        end
                    end
                end
                if retired_cap > 0 && active_cap == 0
                    row *= rpad("RETIRED", col_width)
                elseif retired_cap > 0
                    row *= rpad("PARTIAL", col_width)
                elseif coming_cap > 0 && active_cap == 0
                    row *= rpad("NOT BUILT", col_width)
                else
                    row *= rpad("ACTIVE", col_width)
                end
            end
            push!(lines, row)
        end
    end

    # ==========================================================================
    # Investment Retirement Summary
    # ==========================================================================
    push!(lines, "\n" * "-" ^ 100)
    push!(lines, "[INVESTMENT RETIREMENT STATUS - $(system_name)]")
    push!(lines, "-" ^ 100)

    # Collect investments that will retire during the horizon
    investment_retirements = Vector{NamedTuple{(:tech, :inv_year, :retire_year, :capacity, :type), Tuple{String, Int, Int, Float64, String}}}()

    # Technology investments
    for t in 1:n_tech
        tech = input.technologies[t]
        for inv_year_idx in 1:num_years
            inv_year = input.years[inv_year_idx]
            for n in 1:n_buses
                if haskey(result.tech_investment[inv_year_idx], t)
                    inv_cap = result.tech_investment[inv_year_idx][t][n]
                    if inv_cap > 0.01  # Threshold to avoid numerical noise
                        lifetime = tech.life_time[n]
                        retire_year_idx = inv_year_idx + Int(floor(lifetime))
                        if retire_year_idx <= num_years
                            retire_year = input.years[retire_year_idx]
                            push!(investment_retirements, (
                                tech = tech.name,
                                inv_year = inv_year,
                                retire_year = retire_year,
                                capacity = inv_cap,
                                type = "technology"
                            ))
                        end
                    end
                end
            end
        end
    end

    # Battery technology investments
    n_bat_tech = length(input.battery_technologies)
    for bt in 1:n_bat_tech
        bat_tech = input.battery_technologies[bt]
        for inv_year_idx in 1:num_years
            inv_year = input.years[inv_year_idx]
            for n in 1:n_buses
                if haskey(result.bat_tech_capacity_investment[inv_year_idx], bt)
                    inv_cap = result.bat_tech_capacity_investment[inv_year_idx][bt][n]
                    if inv_cap > 0.01  # Threshold to avoid numerical noise
                        lifetime = bat_tech.life_time[n]
                        retire_year_idx = inv_year_idx + Int(floor(lifetime))
                        if retire_year_idx <= num_years
                            retire_year = input.years[retire_year_idx]
                            push!(investment_retirements, (
                                tech = bat_tech.name,
                                inv_year = inv_year,
                                retire_year = retire_year,
                                capacity = inv_cap,
                                type = "battery_technology"
                            ))
                        end
                    end
                end
            end
        end
    end

    if isempty(investment_retirements)
        push!(lines, "  No investment retirements during planning horizon")
        push!(lines, "  (Investments made will outlive the simulation period)")
    else
        # Sort by retirement year
        sort!(investment_retirements, by = x -> (x.retire_year, x.inv_year))

        # Header
        push!(lines, "    " * rpad("Technology", 20) * rpad("Invested", 12) * rpad("Retires", 12) * rpad("Capacity", 15) * "Type")
        push!(lines, "    " * "-" ^ 70)

        for ret in investment_retirements
            cap_str = ret.type == "battery" ? "$(round(ret.capacity, digits=1)) MWh" : "$(round(ret.capacity, digits=1)) MW"
            push!(lines, "    " * rpad(ret.tech, 20) * rpad("$(ret.inv_year)", 12) * rpad("$(ret.retire_year)", 12) * rpad(cap_str, 15) * ret.type)
        end

        # Summary by year
        push!(lines, "\n    Retirement summary by year:")
        years_with_retirements = unique([r.retire_year for r in investment_retirements])
        for yr in sort(years_with_retirements)
            yr_retirements = filter(r -> r.retire_year == yr, investment_retirements)
            gen_cap = sum([r.capacity for r in yr_retirements if r.type == "generator"], init=0.0)
            bat_cap = sum([r.capacity for r in yr_retirements if r.type == "battery"], init=0.0)
            summary = "      $(yr): "
            parts = String[]
            if gen_cap > 0
                push!(parts, "$(round(gen_cap, digits=1)) MW generators")
            end
            if bat_cap > 0
                push!(parts, "$(round(bat_cap, digits=1)) MWh batteries")
            end
            push!(lines, summary * join(parts, ", "))
        end
    end

    # ==========================================================================
    # Debug: Objective Function Components
    # ==========================================================================
    push!(lines, "\n" * "=" ^ 100)
    push!(lines, "[OBJECTIVE FUNCTION BREAKDOWN - $(system_name)]")
    push!(lines, "-" ^ 100)
    total_investment = sum(result.total_investment_by_year)
    total_operational = sum(result.total_operational_cost_by_year)
    push!(lines, "  Total Investment (undiscounted, overnight): \$$(musd(total_investment)) M")
    push!(lines, "  Total Investment Annuities (undiscounted): \$$(musd(sum(annuities))) M")
    push!(lines, "  Total Operational (undiscounted): \$$(musd(total_operational)) M")
    push!(lines, "  NPV Objective: \$$(musd(result.objective)) M")

    # Discounted investment annuities + operating cost; the rest of the
    # objective is the annual cost of the assets in service (fixed O&M, life
    # extension, decommissioning) and the budget and adequacy slacks
    calculated_npv = 0.0
    for y_idx in 1:num_years
        df = 1.0 / ((1.0 + input.discount_rate) ^ (y_idx - 1))
        calculated_npv += (annuities[y_idx] + result.total_operational_cost_by_year[y_idx]) * df
    end
    push!(lines, "  NPV of investment + operation: \$$(musd(calculated_npv)) M")
    push!(lines, "  Asset costs and slack penalties (NPV): \$$(musd(result.objective - calculated_npv)) M")

    push!(lines, "\n" * "=" ^ 100)
    push!(lines, "END OF SOLUTION SUMMARY FOR SYSTEM: $(uppercase(system_name))")
    push!(lines, "=" ^ 100)

    return join(lines, "\n")
end

# =============================================================================
# Solution Export
# =============================================================================

"""
    export_solution_to_dict(result::MasterProblemResult, input::MasterProblemInput)

Export solution to a dictionary for JSON/HDF5 serialization.
"""
function export_solution_to_dict(
    result::MasterProblemResult,
    input::MasterProblemInput
)::Dict{String, Any}
    export_dict = Dict{String, Any}()

    export_dict["status"] = string(result.status)
    export_dict["objective"] = result.objective
    export_dict["solve_time"] = result.solve_time
    export_dict["years"] = input.years

    # Technology investment decisions
    tech_inv_export = Dict{String, Any}()
    for (y_idx, tech_dict) in result.tech_investment
        year_str = string(input.years[y_idx])
        tech_inv_export[year_str] = Dict{String, Vector{Float64}}()
        for (t, vals) in tech_dict
            tech_inv_export[year_str][input.technologies[t].name] = vals
        end
    end
    export_dict["tech_investment"] = tech_inv_export

    # Battery technology investment decisions
    bat_tech_pow_export = Dict{String, Any}()
    bat_tech_cap_export = Dict{String, Any}()
    for (y_idx, bt_dict) in result.bat_tech_power_investment
        year_str = string(input.years[y_idx])
        bat_tech_pow_export[year_str] = Dict{String, Vector{Float64}}()
        bat_tech_cap_export[year_str] = Dict{String, Vector{Float64}}()
        for (bt, vals) in bt_dict
            bat_tech_pow_export[year_str][input.battery_technologies[bt].name] = vals
            bat_tech_cap_export[year_str][input.battery_technologies[bt].name] = result.bat_tech_capacity_investment[y_idx][bt]
        end
    end
    export_dict["bat_tech_power_investment"] = bat_tech_pow_export
    export_dict["bat_tech_capacity_investment"] = bat_tech_cap_export

    # Share not retired (1.0 = active, not in service yet or fully
    # life-extended, 0.0 = retired)
    gen_life_export = Dict{String, Any}()
    for (y_idx, gen_dict) in result.gen_life_extension
        year_str = string(input.years[y_idx])
        gen_life_export[year_str] = Dict{String, Vector{Float64}}()
        for (g, vals) in gen_dict
            gen_life_export[year_str][input.generators[g].name] = vals
        end
    end
    export_dict["retirement_status"] = gen_life_export

    # Converter investment decisions (MW built that year, by converter name)
    convs = Dict(master_converters(input.network))
    export_dict["converter_investment"] = Dict{String, Any}(
        string(input.years[y_idx]) => Dict{String, Float64}(
            convs[key].name => v for (key, v) in conv_dict)
        for (y_idx, conv_dict) in result.converter_investment)

    # Summary metrics
    export_dict["total_investment_by_year"] = result.total_investment_by_year
    export_dict["annuity_cost_by_year"] = annuity_costs(result, length(input.years))
    export_dict["total_operational_cost_by_year"] = result.total_operational_cost_by_year
    export_dict["re_penetration_by_year"] = result.re_penetration_by_year
    export_dict["re_penetration_by_system"] = Dict{String, Any}(
        k => collect(v) for (k, v) in result.re_penetration_by_system
    )

    return export_dict
end
