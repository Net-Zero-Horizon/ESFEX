"""
mga.jl - MGA/SPORES (Modeling to Generate Alternatives)

Implements the SPORES algorithm (Lombardi et al. 2020) for generating
diverse near-optimal investment alternatives in capacity expansion planning.

Algorithm:
1. Solve cost-optimal problem → C*, x*₀
2. Add near-optimal constraint: total_cost ≤ (1 + ε) × C*
3. For k = 1..K:
   a. Compute frequency scores from previous solutions
   b. Set diversity-maximizing LP objective
   c. Solve → x*_k
"""

"""
    compute_frequency_scores(
        alternatives, input;
        investment_threshold = 0.1
    )

Compute SPORES frequency scores for each (technology, site, year) combination
(`candidate_sites`) based on investment patterns in previous solutions.

For each investment variable:
- `frequency = count(invested > threshold) / num_solutions`
- `score = 1 - 2 × frequency`

Score ranges from +1 (never invested → encourage) to -1 (always invested → discourage).

# Returns
- `Dict{String, Float64}`: Variable key → diversity score
"""
function compute_frequency_scores(
    alternatives::Vector{MasterProblemResult},
    input::MasterProblemInput;
    investment_threshold::Float64 = 0.1
)::Dict{String, Float64}
    if isempty(alternatives)
        return Dict{String, Float64}()
    end

    num_alts = length(alternatives)
    num_years = length(input.years)
    n_tech = length(input.technologies)
    n_bat_tech = length(input.battery_technologies)
    # The master's sites (build_master_variables!)
    tech_sites = master_tech_sites(input)
    bat_tech_sites = master_bat_tech_sites(input)

    counts = Dict{String, Int}()

    for alt in alternatives
        for y_idx in 1:num_years
            # Technology investments, per site (the alternatives hold them
            # per bus)
            if haskey(alt.tech_investment, y_idx)
                for t in 1:n_tech
                    if haskey(alt.tech_investment[y_idx], t)
                        for (n, site) in enumerate(tech_sites[t])
                            if site_total(site, alt.tech_investment[y_idx][t]) > investment_threshold
                                key = "tech_$(t)_$(n)_$(y_idx)"
                                counts[key] = get(counts, key, 0) + 1
                            end
                        end
                    end
                end
            end

            # Battery technology power investments
            if haskey(alt.bat_tech_power_investment, y_idx)
                for bt in 1:n_bat_tech
                    if haskey(alt.bat_tech_power_investment[y_idx], bt)
                        for (n, site) in enumerate(bat_tech_sites[bt])
                            if site_total(site, alt.bat_tech_power_investment[y_idx][bt]) > investment_threshold
                                key = "bat_tech_pow_$(bt)_$(n)_$(y_idx)"
                                counts[key] = get(counts, key, 0) + 1
                            end
                        end
                    end
                end
            end

            # Battery technology capacity investments
            if haskey(alt.bat_tech_capacity_investment, y_idx)
                for bt in 1:n_bat_tech
                    if haskey(alt.bat_tech_capacity_investment[y_idx], bt)
                        for (n, site) in enumerate(bat_tech_sites[bt])
                            if site_total(site, alt.bat_tech_capacity_investment[y_idx][bt]) > investment_threshold
                                key = "bat_tech_cap_$(bt)_$(n)_$(y_idx)"
                                counts[key] = get(counts, key, 0) + 1
                            end
                        end
                    end
                end
            end

            # Transmission investments
            if haskey(alt.transfer_investment, y_idx)
                for ((i, j), inv_value) in alt.transfer_investment[y_idx]
                    if inv_value > investment_threshold
                        key = "trans_$(i)_$(j)_$(y_idx)"
                        counts[key] = get(counts, key, 0) + 1
                    end
                end
            end
        end
    end

    # Convert counts to scores: score = 1 - 2 × frequency
    scores = Dict{String, Float64}()
    for (key, count) in counts
        frequency = count / num_alts
        scores[key] = 1.0 - 2.0 * frequency
    end

    return scores
end

"""
    set_alternative_objective!(model, objective, sense, span) -> Float64

Set the objective of an alternative in the dollars of the cost slack and
return the factor it was multiplied by: the slack of the near-optimal bound
(`model.ext[:alternative_budget]`, set by `run_mga_spores` and `run_spores`)
over `span`, the largest magnitude the objective can reach as written.
`alternative_objective_value` gives the value in the objective's own units.

The objectives of the alternatives weigh each build by `1 / x_max`: their
coefficients are 1e-6 to 1e-2 for limits of hundreds to hundreds of
thousands of MW and their values a few units, in a model whose costs and
budget row are in \$ (coefficients of 1 to 1e7, a slack of 1e8). On the Cuba
master (2 years, 4 representative days, 0.5 M rows) HiGHS's interior points,
HiPO and then IPX, stopped with "no progress" 2 % short of the optimum of
the first alternative with the objective as written or times 10, and
reached it with any factor from 100 to 1e9. On the 5-year master (3.2 M
rows) HiPO stalls at a relative gap of 1e-4 with factors of 1.3e3 (the
reciprocal of the geometric mean of the coefficients) and 2e5 (the smallest
coefficient made 1) and restarts as IPX, an hour per alternative; with this
factor, 1.9e6 on both masters, it solves each of the first three
alternatives alone in 11 minutes (the cost optimum takes 6). It changes
neither the feasible plans nor which of them is optimal.

The budget row is left in \$: divided by its right-hand side, HiGHS drops
the coefficients that fall under 1e-9 (672 on the small master) and solves
another problem.
"""
function set_alternative_objective!(model::Model, objective, sense, span::Real)
    budget = get(model.ext, :alternative_budget, 0.0)
    scale = (budget > 0 && isfinite(span) && span > 0) ? budget / span : 1.0
    model.ext[:alternative_objective_scale] = scale
    # An affine expression also for a single variable: a master built
    # without bridges takes no variable as its objective
    set_objective_function(model, scale * objective)
    set_objective_sense(model, sense)
    return scale
end

"""
    set_alternative_budget!(model, optimal_cost, max_cost)

Record the \$ the alternatives may spend above the cost-optimal plan, the
unit of their objectives (`set_alternative_objective!`). Without slack, the
cost of the plan itself.
"""
function set_alternative_budget!(model::Model, optimal_cost::Real, max_cost::Real)
    slack = max_cost - optimal_cost
    model.ext[:alternative_budget] = slack > 0 ? slack : abs(optimal_cost)
    return
end

"""
    alternative_objective_value(model) -> Float64

The value of the objective set by `set_alternative_objective!`, in the
objective's own units.
"""
alternative_objective_value(model::Model) =
    objective_value(model) / get(model.ext, :alternative_objective_scale, 1.0)

# The status of a solve that gave no alternative, with the solver's own word
function unsolved_status(model::Model)
    detail = try raw_status(model) catch; "" end
    return string(termination_status(model)) * (isempty(detail) ? "" : " ($(detail))")
end

"""
    set_spores_objective!(model, vars, input, frequency_scores)

Replace the model objective with a diversity-maximizing SPORES objective.

Objective: max Σ score_{g,n,y} × x_{g,n,y} / x_max_{g,n}

Each investment variable is weighted by its frequency score (encouraging
under-represented investments) and normalized by maximum capacity.

The model sense is changed to MAX_SENSE.
"""
function set_spores_objective!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput,
    frequency_scores::Dict{String, Float64}
)
    num_years = length(input.years)
    n_buses = input.network.num_buses
    b2n = input.network.bus_to_node
    n_tech = length(input.technologies)
    n_bat_tech = length(input.battery_technologies)

    diversity_obj = AffExpr(0.0)
    # Each term is at most |score| (a build at its limit)
    span = 0.0

    # Technology investments (only at investment period starts)
    ypp = vars.years_per_inv_period
    for y_idx in 1:ypp:num_years
        for t in 1:n_tech
            tech = input.technologies[t]
            for (n, site) in enumerate(vars.tech_sites[t])
                x_max = site_limit(site, tech.invest_max)
                if x_max <= 0
                    continue
                end

                key = "tech_$(t)_$(n)_$(y_idx)"
                # Default score = 1.0 for variables never invested (encourage new)
                score = get(frequency_scores, key, 1.0)
                coeff = score / x_max
                span += abs(score)
                add_to_expression!(diversity_obj, vars.tech_investment[y_idx][t][n], coeff)
            end
        end
    end

    # Battery technology power investments
    for y_idx in 1:ypp:num_years
        for bt in 1:n_bat_tech
            bat_tech = input.battery_technologies[bt]
            for (n, site) in enumerate(vars.bat_tech_sites[bt])
                x_max = site_limit(site, bat_tech.invest_max_power)
                if x_max <= 0
                    continue
                end

                key = "bat_tech_pow_$(bt)_$(n)_$(y_idx)"
                score = get(frequency_scores, key, 1.0)
                coeff = score / x_max
                span += abs(score)
                add_to_expression!(diversity_obj, vars.bat_tech_power_investment[y_idx][bt][n], coeff)
            end
        end
    end

    # Battery technology capacity investments
    for y_idx in 1:ypp:num_years
        for bt in 1:n_bat_tech
            bat_tech = input.battery_technologies[bt]
            for (n, site) in enumerate(vars.bat_tech_sites[bt])
                x_max = site_limit(site, bat_tech.invest_max_capacity)
                if x_max <= 0
                    continue
                end

                key = "bat_tech_cap_$(bt)_$(n)_$(y_idx)"
                score = get(frequency_scores, key, 1.0)
                coeff = score / x_max
                span += abs(score)
                add_to_expression!(diversity_obj, vars.bat_tech_capacity_investment[y_idx][bt][n], coeff)
            end
        end
    end

    # Transmission investments
    for y_idx in 1:ypp:num_years
        for ((i, j), var) in vars.transfer_investment[y_idx]
            # The corridor's room (`corridor_invest_room`)
            x_max = has_upper_bound(var) ? upper_bound(var) : 0.0
            if x_max <= 0
                continue
            end

            key = "trans_$(i)_$(j)_$(y_idx)"
            score = get(frequency_scores, key, 1.0)
            coeff = score / x_max
            span += abs(score)
            add_to_expression!(diversity_obj, var, coeff)
        end
    end

    # Replace objective: maximize diversity
    set_alternative_objective!(model, diversity_obj, MAX_SENSE, span)
end

"""
    run_mga_spores(
        input::MasterProblemInput;
        num_alternatives = 10,
        slack_fraction = 0.05,
        use_representative_days = true,
        investment_threshold = 0.1,
        custom_constraints = nothing
    )

Run the MGA/SPORES algorithm to generate diverse near-optimal alternatives.

# Algorithm
1. Solve cost-optimal problem → C*, x*₀
2. Add constraint: cost ≤ (1+ε)×C*
3. For k=1..K: maximize diversity from previous solutions

# Arguments
- `input`: Master problem specification
- `num_alternatives`: Number of diversity alternatives K (excludes cost-optimal)
- `slack_fraction`: Near-optimal slack ε (0.05 = 5% cost increase allowed)
- `use_representative_days`: Use representative days for operations
- `investment_threshold`: MW threshold to count as "invested" for scoring
- `custom_constraints`: the user's constraints on the investment model, as
  `create_master_problem` takes them; every plan, the cost-optimal one
  included, keeps them

# Returns
- `MGAResult`: Container with all alternatives (index 1 = cost-optimal)
"""
function run_mga_spores(
    input::MasterProblemInput;
    num_alternatives::Int = 10,
    slack_fraction::Float64 = 0.05,
    use_representative_days::Bool = true,
    investment_threshold::Float64 = 0.1,
    custom_constraints = nothing
)::MGAResult

    # =====================================================================
    # STEP 0: Solve cost-optimal problem
    # =====================================================================
    @info "MGA/SPORES: Solving cost-optimal problem..."

    model, vars, targets = create_master_problem(
        input;
        use_representative_days = use_representative_days,
        custom_constraints = custom_constraints
    )
    optimize_master!(model)

    status = termination_status(model)
    if status != MOI.OPTIMAL && status != MOI.LOCALLY_SOLVED
        error("MGA/SPORES: Cost-optimal solve failed: $status")
    end

    optimal_cost = objective_value(model)

    # Save the total cost expression BEFORE changing the objective
    total_cost_expr = objective_function(model)

    # Extract cost-optimal solution
    optimal_solution = extract_master_solution(model, vars, input)
    # Alternatives curtail above the annual limit no more than this plan
    hold_curtailment_excess!(model)

    @info "MGA/SPORES: Optimal cost = $(optimal_cost)"
    @info "MGA/SPORES: Near-optimal bound = $(optimal_cost * (1 + slack_fraction))"

    # Initialize storage
    alternatives = MasterProblemResult[optimal_solution]
    alternative_costs = Float64[optimal_cost]
    diversity_objectives = Float64[]
    failures = String[]

    # =====================================================================
    # STEP 1: Add near-optimal constraint
    # =====================================================================
    max_cost = optimal_cost * (1.0 + slack_fraction)
    @constraint(model, mga_near_optimal, total_cost_expr <= max_cost)
    set_alternative_budget!(model, optimal_cost, max_cost)

    @info "MGA/SPORES: Added near-optimal constraint (cost ≤ $(max_cost))"

    # =====================================================================
    # STEP 2: Iterative diversity maximization
    # =====================================================================
    for k in 1:num_alternatives
        @info "MGA/SPORES: Generating alternative $(k)/$(num_alternatives)..."

        # Compute frequency scores from all previous solutions
        freq_scores = compute_frequency_scores(
            alternatives, input;
            investment_threshold = investment_threshold
        )

        # Set diversity-maximizing objective
        set_spores_objective!(model, vars, input, freq_scores)

        # Solve
        optimize_master!(model)

        status = termination_status(model)
        if status != MOI.OPTIMAL && status != MOI.LOCALLY_SOLVED
            @warn "MGA/SPORES: Alternative $(k) solve failed: $(status). " *
                  "Stopping with $(length(alternatives)) alternatives."
            # Each alternative builds on the ones before it: none follows
            push!(failures, "alternative $(k) of $(num_alternatives): " *
                            unsolved_status(model))
            break
        end

        # Extract diversity objective value
        div_obj = alternative_objective_value(model)
        push!(diversity_objectives, div_obj)

        # Evaluate actual cost using the saved cost expression
        alt_cost = value(total_cost_expr)
        push!(alternative_costs, alt_cost)

        # Extract solution (note: .objective field will contain diversity value)
        alt_solution = extract_master_solution(model, vars, input)
        push!(alternatives, alt_solution)

        cost_increase_pct = 100.0 * (alt_cost / optimal_cost - 1.0)
        @info "  Cost: $(alt_cost) ($(round(cost_increase_pct, digits=1))% above optimal)"
        @info "  Diversity objective: $(div_obj)"
    end

    @info "MGA/SPORES: Generated $(length(alternatives)) alternatives (including cost-optimal)"

    return MGAResult(
        alternatives,
        length(alternatives),
        slack_fraction,
        optimal_cost,
        alternative_costs,
        diversity_objectives,
        fill("hsj_diversity", length(diversity_objectives)),
        failures,
    )
end


# =============================================================================
# SPORES — distinct objectives for spatially-explicit practically-optimal runs
# =============================================================================
#
# Each ``set_*_objective!`` replaces the model's current objective with a new
# linear program suitable for the spatially-explicit SPORES family
# (Lombardi et al. 2020). The cost-cap constraint added by the caller stays in
# place so every alternative is feasible against the same near-optimal envelope.
#
# Auxiliary variables / constraints introduced by these objectives are stashed
# in ``model[_SPORES_AUX_KEY]`` so that successive calls on the same model
# (one per SPORES objective) can clean up the previous batch before installing
# their own — otherwise the model would accumulate dead variables across
# alternatives and the solver would slow down.

const _SPORES_AUX_KEY = :_spores_objective_aux

function _clear_spores_aux!(model::Model)
    od = JuMP.object_dictionary(model)
    if haskey(od, _SPORES_AUX_KEY)
        for ref in od[_SPORES_AUX_KEY]
            try
                JuMP.delete(model, ref)
            catch
                # The ref might have been deleted in a previous pass; the
                # try/catch keeps cleanup idempotent.
            end
        end
        delete!(od, _SPORES_AUX_KEY)
    end
end

function _stash_spores_aux!(model::Model, refs::AbstractVector)
    JuMP.object_dictionary(model)[_SPORES_AUX_KEY] = collect(refs)
end


"""
    set_min_build_objective!(model, vars, input)

Replace the model objective with the SPORES *minimum-total-build* objective:

    min  Σ_{t,n,y} x_invest_{t,n,y}
       + Σ_{bt,n,y} x_bat_pow_{bt,n,y}
       + Σ_{(i,j),y} x_transfer_{(i,j),y}

i.e. the smallest cumulative MW commitment that still satisfies every other
constraint (including the cost-cap added by the caller). Investment-period
gating mirrors ``set_spores_objective!`` so only period-start years count.
"""
function set_min_build_objective!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput,
)
    _clear_spores_aux!(model)

    num_years = length(input.years)
    n_buses = input.network.num_buses
    n_tech = length(input.technologies)
    n_bat_tech = length(input.battery_technologies)
    ypp = vars.years_per_inv_period

    obj = AffExpr(0.0)
    # Every build at its limit
    span = 0.0
    for y_idx in 1:ypp:num_years
        for t in 1:n_tech, v in vars.tech_investment[y_idx][t]
            add_to_expression!(obj, v, 1.0)
        end
        for t in 1:n_tech, site in vars.tech_sites[t]
            span += max(site_limit(site, input.technologies[t].invest_max), 0.0)
        end
        for bt in 1:n_bat_tech, v in vars.bat_tech_power_investment[y_idx][bt]
            add_to_expression!(obj, v, 1.0)
        end
        for bt in 1:n_bat_tech, site in vars.bat_tech_sites[bt]
            span += max(site_limit(site, input.battery_technologies[bt].invest_max_power), 0.0)
        end
        for (_, var) in vars.transfer_investment[y_idx]
            add_to_expression!(obj, var, 1.0)
            has_upper_bound(var) && (span += max(upper_bound(var), 0.0))
        end
    end

    set_alternative_objective!(model, obj, MIN_SENSE, span)
end


"""
    SporesElement

One place where the master can build, as SPORES scores it: a candidate
technology or battery technology at one site, or a transmission corridor.
`builds` holds its investment variable of each investment period and
`limit` its build limit (MW).
"""
struct SporesElement
    builds::Vector{VariableRef}
    limit::Float64
end


"""
    spores_elements(vars, input) -> Vector{SporesElement}

Every place the master can build: the sites of the candidate technologies,
the power of the sites of the battery technologies and the corridors, as
Calliope's SPORES scores the capacity of each technology at each node
(`flow_cap`). Existing units are no decision of the master and are not
scored.
"""
function spores_elements(vars::MasterProblemVariables, input::MasterProblemInput)
    starts = collect(1:vars.years_per_inv_period:length(input.years))
    out = SporesElement[]
    for (t, tech) in enumerate(input.technologies), (s, site) in enumerate(vars.tech_sites[t])
        push!(out, SporesElement([vars.tech_investment[y][t][s] for y in starts],
                                 site_limit(site, tech.invest_max)))
    end
    for (bt, btech) in enumerate(input.battery_technologies),
            (s, site) in enumerate(vars.bat_tech_sites[bt])
        push!(out, SporesElement([vars.bat_tech_power_investment[y][bt][s] for y in starts],
                                 site_limit(site, btech.invest_max_power)))
    end
    for key in sort!(collect(keys(vars.transfer_investment[starts[1]])))
        v = [vars.transfer_investment[y][key] for y in starts]
        push!(out, SporesElement(v, has_upper_bound(v[1]) ? upper_bound(v[1]) : Inf))
    end
    return out
end


"""
    spores_capacities(elements) -> Vector{Float64}

What the last solve built at each element, over the horizon.
"""
spores_capacities(elements::Vector{SporesElement}) =
    Float64[sum(value(v) for v in e.builds; init = 0.0) for e in elements]


"""
    spores_scores(history, elements, scoring, old_scores; threshold = 0.1)

The SPORES score of each element for the next alternative, from the
capacities each earlier plan built (`history`, the cost-optimal plan
first), as Calliope 0.7 computes them (`Model._spores_update_model`;
Lombardi, Pickering and Pfenninger 2023, Eqs. 2, 5 and 7):

- `:relative_deployment`: the score of the previous alternative plus the
  share of its limit the last plan built, where that share passes
  `threshold`;
- `:evolving_average`: `1 / max(r, 0.001)` with
  `r = |x̄ - x_last| / x̄`, `x̄` the mean of every earlier plan, and 0 where
  nothing was ever built; for the first alternative, the integer scores;
- `:integer` (used by the first `:evolving_average` alternative): the
  previous score plus 1000 where the last plan built more than `threshold`
  times its largest build.
"""
function spores_scores(
    history::Vector{Vector{Float64}},
    elements::Vector{SporesElement},
    scoring::Symbol,
    old_scores::Vector{Float64};
    threshold::Float64 = 0.1,
)
    latest = history[end]
    if scoring === :integer
        largest = isempty(latest) ? 0.0 : maximum(latest)
        return old_scores .+ [x > threshold * largest ? 1000.0 : 0.0 for x in latest]
    elseif scoring === :relative_deployment
        unbounded = count(e -> !isfinite(e.limit), elements)
        unbounded == 0 || error("SPORES: `relative_deployment` scores each build by " *
            "its limit, and $(unbounded) places to build have none")
        share = latest ./ [e.limit for e in elements]
        return old_scores .+ [r > threshold ? r : 0.0 for r in share]
    elseif scoring === :evolving_average
        average = sum(history) ./ length(history)
        change = abs.(average .- latest) ./ average   # NaN where never built
        if sum(c for c in change if !isnan(c); init = 0.0) == 0
            return spores_scores(history, elements, :integer, old_scores;
                                 threshold = threshold)
        end
        # Not added to the previous score
        return [isnan(c) ? 0.0 : 1.0 / max(c, 0.001) for c in change]
    end
    error("SPORES: unknown scoring algorithm :$(scoring). " *
          "Valid values: :evolving_average, :relative_deployment")
end


"""
    set_capacity_scores_objective!(model, elements, scores)

Replace the model objective with the one of SPORES (Lombardi et al. 2020,
Eq. 3; Calliope's `min_spores`): minimise every build weighted by its
element's score, `min Σ_k w_k Σ_y x_{k,y}`.
"""
function set_capacity_scores_objective!(
    model::Model,
    elements::Vector{SporesElement},
    scores::Vector{Float64},
)
    _clear_spores_aux!(model)
    obj = AffExpr(0.0)
    # Every build at its limit
    span = 0.0
    for (e, w) in zip(elements, scores)
        w > 0 || continue
        for v in e.builds
            add_to_expression!(obj, v, w)
        end
        isfinite(e.limit) && (span += w * e.limit)
    end
    set_alternative_objective!(model, obj, MIN_SENSE, span)
end


"""
    apply_spores_objective!(model, vars, input, objective::Symbol;
                            frequency_scores = nothing)

Dispatcher that routes a SPORES objective symbol to the matching
``set_*_objective!`` function. Each call cleans up auxiliary variables
the previous objective installed (see :func:`_clear_spores_aux!`) so the
model can be reused across an entire SPORES sweep without bloat.

The Symbol values mirror :class:`SporesObjective` in the Python schema:
``:hsj_diversity``, ``:min_total_build``. ``:capacity_scores`` is a loop of
alternatives and is run by :func:`run_spores` itself.
"""
function apply_spores_objective!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput,
    objective::Symbol;
    frequency_scores::Union{Nothing, Dict{String, Float64}} = nothing,
)
    if objective === :hsj_diversity
        frequency_scores === nothing &&
            error("apply_spores_objective!: :hsj_diversity requires frequency_scores")
        set_spores_objective!(model, vars, input, frequency_scores)
    elseif objective === :min_total_build
        set_min_build_objective!(model, vars, input)
    else
        error("apply_spores_objective!: unknown SPORES objective :$(objective). " *
              "Valid values: :hsj_diversity, :min_total_build " *
              "(:capacity_scores is run by run_spores)")
    end
end


"""
    run_spores(
        input;
        objectives = [:capacity_scores],
        spores_number = 3,
        scoring_algorithm = :evolving_average,
        slack_fraction = 0.05,
        use_representative_days = true,
        investment_threshold = 0.1,
        custom_constraints = nothing,
    )

Run a SPORES sweep: solve the cost-optimal plan, install the cost-cap
constraint at ``(1 + ε) × C*``, then solve the alternatives of each entry
of ``objectives`` in turn:

- ``:capacity_scores``: SPORES (Lombardi et al. 2020; 2023): `spores_number`
  alternatives, each minimising the builds weighted by scores computed from
  the plans before it (:func:`spores_scores`, `scoring_algorithm`
  `:evolving_average` or `:relative_deployment`). The loop stops at the
  first alternative not solved, as Calliope's does: the next scores need it.
- ``:min_total_build``, ``:hsj_diversity``: one alternative each.

Returns an :class:`MGAResult` whose ``alternatives[1]`` is the cost-optimal
plan and whose ``alternatives[2:end]`` are tagged in
``objective_labels`` with the SPORES objective that produced each one.
"""
function run_spores(
    input::MasterProblemInput;
    objectives::Vector{Symbol} = Symbol[:capacity_scores],
    spores_number::Int = 3,
    scoring_algorithm::Symbol = :evolving_average,
    slack_fraction::Float64 = 0.05,
    use_representative_days::Bool = true,
    investment_threshold::Float64 = 0.1,
    custom_constraints = nothing,
)::MGAResult
    scoring_algorithm in (:evolving_average, :relative_deployment) ||
        error("SPORES: unknown scoring algorithm :$(scoring_algorithm). " *
              "Valid values: :evolving_average, :relative_deployment")
    @info "SPORES: Solving cost-optimal problem..."
    model, vars, _ = create_master_problem(
        input;
        use_representative_days = use_representative_days,
        custom_constraints = custom_constraints,
    )
    optimize_master!(model)
    status = termination_status(model)
    if status != MOI.OPTIMAL && status != MOI.LOCALLY_SOLVED
        error("SPORES: Cost-optimal solve failed: $status")
    end

    optimal_cost = objective_value(model)
    total_cost_expr = objective_function(model)
    optimal_solution = extract_master_solution(model, vars, input)
    elements = spores_elements(vars, input)
    # What each plan of the scores' loop built, the cost-optimal plan first
    history = [spores_capacities(elements)]
    scores = zeros(length(elements))
    # Alternatives curtail above the annual limit no more than this plan
    hold_curtailment_excess!(model)

    @info "SPORES: Optimal cost = $(optimal_cost)"
    @info "SPORES: Near-optimal bound = $(optimal_cost * (1 + slack_fraction))"

    alternatives = MasterProblemResult[optimal_solution]
    alternative_costs = Float64[optimal_cost]
    objective_values = Float64[]
    objective_labels = String[]
    failures = String[]

    max_cost = optimal_cost * (1.0 + slack_fraction)
    @constraint(model, spores_near_optimal, total_cost_expr <= max_cost)
    set_alternative_budget!(model, optimal_cost, max_cost)
    @info "SPORES: Added near-optimal constraint (cost ≤ $(max_cost))"

    # Solve the model with its alternative objective and keep the plan;
    # false when it is not solved
    function solve_alternative!(obj_sym::Symbol, what::String)
        optimize_master!(model)
        status = termination_status(model)
        if status != MOI.OPTIMAL && status != MOI.LOCALLY_SOLVED
            @warn "SPORES: $(what) solve failed: $(status). Skipping."
            push!(failures, "$(obj_sym): " * unsolved_status(model))
            return false
        end
        obj_val = alternative_objective_value(model)
        alt_cost = value(total_cost_expr)
        push!(alternatives, extract_master_solution(model, vars, input))
        push!(alternative_costs, alt_cost)
        push!(objective_values, obj_val)
        push!(objective_labels, String(obj_sym))
        cost_increase_pct = 100.0 * (alt_cost / optimal_cost - 1.0)
        @info "  Cost: $(alt_cost) ($(round(cost_increase_pct, digits=1))% above optimal)"
        @info "  Objective value: $(obj_val)"
        return true
    end

    for (k, obj_sym) in enumerate(objectives)
        if obj_sym === :capacity_scores
            for n in 1:spores_number
                @info "SPORES: Solving objective $(k)/$(length(objectives)) — " *
                      ":capacity_scores $(n)/$(spores_number) ($(scoring_algorithm))"
                scores = spores_scores(history, elements, scoring_algorithm, scores)
                set_capacity_scores_objective!(model, elements, scores)
                if !solve_alternative!(obj_sym, "SPORE $(n)")
                    # The rest are not attempted: their scores need this plan
                    for m in (n + 1):spores_number
                        push!(failures, "$(obj_sym): not attempted after SPORE $(n)")
                    end
                    break
                end
                push!(history, spores_capacities(elements))
            end
            continue
        end

        @info "SPORES: Solving objective $(k)/$(length(objectives)) — :$(obj_sym)"
        # HSJ within a SPORES sweep treats earlier SPORES alternatives as
        # priors.
        freq_scores = obj_sym === :hsj_diversity ?
            compute_frequency_scores(
                alternatives, input;
                investment_threshold = investment_threshold,
            ) : nothing
        apply_spores_objective!(
            model, vars, input, obj_sym;
            frequency_scores = freq_scores,
        )
        solve_alternative!(obj_sym, "Objective :$(obj_sym)")
    end

    @info "SPORES: Generated $(length(alternatives)) alternatives (including cost-optimal)"

    return MGAResult(
        alternatives,
        length(alternatives),
        slack_fraction,
        optimal_cost,
        alternative_costs,
        objective_values,
        objective_labels,
        failures,
    )
end
