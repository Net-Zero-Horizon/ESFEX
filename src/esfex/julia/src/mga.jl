"""
mga.jl - MGA (Modeling to Generate Alternatives) and SPORES

1. Solve the cost-optimal problem → C*, x*₀
2. Add the near-optimal constraint: total_cost ≤ (1 + ε) × C*
3. Solve the alternatives, each with its own objective over the builds:
   - MGA: Hop-Skip-Jump (DeCarolis 2011): minimise every build weighted by
     the number of earlier plans that used it (`hsj_weights`);
   - SPORES (Lombardi et al. 2020; 2023): the scores' loop
     (`spores_scores`), the fewest MW built, or one HSJ alternative.
"""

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
budget row are in \$ (coefficients of 1 to 1e7, a slack of 1e8). On one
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
    use_alternative_method!(model)

Solve the alternatives of MGA and SPORES with HiGHS's dual simplex, the
master's fallback method (`model.ext[:method_fallback]`), when the LP method
of the master is ESFEX's and not the user's; a method the configuration sets
stays. The cost-optimal plan keeps the interior point. With Gurobi the
alternatives keep its barrier, and the fallback stays the fallback.

HiGHS's interior points stall on the alternatives' objectives, which weigh
a few builds and leave the operation without cost. On one master
(2 years, 2 % slack) HiPO and then IPX ended "no progress" in 5 of the 6
alternatives of a SPORES and an MGA run, with a feasible iterate 15 % above
the optimum: the dual side does not converge. The dual simplex solved all
six in about 4 minutes each, and Gurobi's barrier solves the same LP in
9 s, so the LP is sound. Without this the fallback (`optimize_falling_back!`)
came to the simplex after about 5 minutes of interior point per
alternative.
"""
function use_alternative_method!(model::Model)
    fallback = get(model.ext, :method_fallback, nothing)
    (fallback === nothing || isempty(fallback) ||
     JuMP.solver_name(model) != "HiGHS") && return
    for (name, val) in fallback
        set_attribute(model, name, val)
    end
    # The alternatives' method is the fallback: its status stands
    delete!(model.ext, :method_fallback)
    return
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
3. For k=1..K: Hop-Skip-Jump (DeCarolis 2011): minimise every build
   weighted by the number of earlier plans that used it (`hsj_weights`)

# Arguments
- `input`: Master problem specification
- `num_alternatives`: Number of diversity alternatives K (excludes cost-optimal)
- `slack_fraction`: Near-optimal slack ε (0.05 = 5% cost increase allowed)
- `use_representative_days`: Use representative days for operations
- `investment_threshold`: MW a plan builds for HSJ to count the build as used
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
    # Every build of every investment period, and what each plan built
    elements = hsj_elements(spores_elements(vars, input))
    history = [spores_capacities(elements)]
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
    use_alternative_method!(model)

    @info "MGA/SPORES: Added near-optimal constraint (cost ≤ $(max_cost))"

    # =====================================================================
    # STEP 2: Iterative diversity maximization
    # =====================================================================
    for k in 1:num_alternatives
        @info "MGA/SPORES: Generating alternative $(k)/$(num_alternatives)..."

        # Each build weighted by the plans before it that used it
        set_capacity_scores_objective!(model, elements,
                                       hsj_weights(history, investment_threshold))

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
        push!(history, spores_capacities(elements))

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
# Each ``set_*_objective!`` replaces the model's current objective with a
# linear objective over the builds. The cost-cap constraint added by the
# caller stays in place so every alternative is feasible against the same
# near-optimal envelope.


"""
    set_min_build_objective!(model, vars, input)

Replace the model objective with the SPORES *minimum-total-build* objective:

    min  Σ_{t,n,y} x_invest_{t,n,y}
       + Σ_{bt,n,y} x_bat_pow_{bt,n,y}
       + Σ_{(i,j),y} x_transfer_{(i,j),y}

i.e. the smallest cumulative MW commitment that still satisfies every other
constraint (including the cost-cap added by the caller). Investment-period
gating: only the period-start years have investment variables.
"""
function set_min_build_objective!(
    model::Model,
    vars::MasterProblemVariables,
    input::MasterProblemInput,
)

    num_years = length(input.years)
    n_buses = input.network.num_buses
    n_tech = length(input.technologies)
    n_bat_tech = length(input.battery_technologies)
    ypp = vars.years_per_inv_period

    obj = AffExpr(0.0)
    # Every build at its limit
    span = 0.0
    for y_idx in 1:ypp:num_years
        # The sites that can enter service this year (their lead_time)
        tech_sites = tech_sites_in_year(vars, input, y_idx)
        bat_tech_sites = bat_tech_sites_in_year(vars, input, y_idx)
        for t in 1:n_tech, (s, site) in enumerate(tech_sites[t])
            add_to_expression!(obj, vars.tech_investment[y_idx][t][s], 1.0)
            span += max(site_limit(site, input.technologies[t].invest_max), 0.0)
        end
        for bt in 1:n_bat_tech, (s, site) in enumerate(bat_tech_sites[bt])
            add_to_expression!(obj, vars.bat_tech_power_investment[y_idx][bt][s], 1.0)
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
scored, nor are candidates whose `lead_time` leaves them no year to enter
service in.
"""
function spores_elements(vars::MasterProblemVariables, input::MasterProblemInput)
    num_years = length(input.years)
    ypp = vars.years_per_inv_period
    starts = collect(1:ypp:num_years)
    out = SporesElement[]
    for (t, tech) in enumerate(input.technologies),
            (s, site) in enumerate(tech_sites_in_year(vars, input, num_years)[t])
        push!(out, SporesElement(
            [vars.tech_investment[y][t][s] for y in build_starts(input, tech.lead_time, ypp, num_years)],
            site_limit(site, tech.invest_max)))
    end
    for (bt, btech) in enumerate(input.battery_technologies),
            (s, site) in enumerate(bat_tech_sites_in_year(vars, input, num_years)[bt])
        push!(out, SporesElement(
            [vars.bat_tech_power_investment[y][bt][s]
             for y in build_starts(input, btech.lead_time, ypp, num_years)],
            site_limit(site, btech.invest_max_power)))
    end
    for key in sort!(collect(keys(last_builds(vars.transfer_investment, ypp))))
        v = [vars.transfer_investment[y][key] for y in starts
             if haskey(vars.transfer_investment[y], key)]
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
    hsj_elements(elements) -> Vector{SporesElement}

One element per investment variable: each build of each investment period
of `elements`, with the element's limit. Hop-Skip-Jump weighs the decision
variables one by one (DeCarolis 2011).
"""
hsj_elements(elements::Vector{SporesElement}) =
    SporesElement[SporesElement([v], e.limit) for e in elements for v in e.builds]


"""
    hsj_weights(history, threshold) -> Vector{Float64}

The Hop-Skip-Jump weight of each investment variable (DeCarolis 2011, after
Brill et al. 1982): the number of earlier plans (`history`, the
cost-optimal plan first) in which it was above `threshold` MW. Minimising
the builds so weighted looks for a plan that uses as few of the variables
used before as it can.
"""
function hsj_weights(history::Vector{Vector{Float64}}, threshold::Real)
    isempty(history) && return Float64[]
    return Float64[count(plan -> plan[i] > threshold, history)
                   for i in eachindex(history[1])]
end


"""
    set_capacity_scores_objective!(model, elements, scores)

Replace the model objective with the one of SPORES (Lombardi et al. 2020,
Eq. 3; Calliope's `min_spores`) and of Hop-Skip-Jump: minimise every build
weighted by its element's score, `min Σ_k w_k Σ_y x_{k,y}`.
"""
function set_capacity_scores_objective!(
    model::Model,
    elements::Vector{SporesElement},
    scores::Vector{Float64},
)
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
- ``:min_total_build``: one alternative with the fewest MW built;
- ``:hsj_diversity``: one Hop-Skip-Jump alternative, weighted by every
  plan before it (`hsj_weights`).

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
    for obj in objectives
        obj in (:capacity_scores, :min_total_build, :hsj_diversity) ||
            error("SPORES: unknown objective :$(obj). Valid values: " *
                  ":capacity_scores, :min_total_build, :hsj_diversity")
    end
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
    # HSJ: every plan so far, per investment variable
    hsj_vars = hsj_elements(elements)
    hsj_history = [spores_capacities(hsj_vars)]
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
    use_alternative_method!(model)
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
        push!(hsj_history, spores_capacities(hsj_vars))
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
        if obj_sym === :min_total_build
            set_min_build_objective!(model, vars, input)
        elseif obj_sym === :hsj_diversity
            # Every plan before it, of any objective
            set_capacity_scores_objective!(model, hsj_vars,
                                           hsj_weights(hsj_history, investment_threshold))
        else
            error("SPORES: unknown objective :$(obj_sym). Valid values: " *
                  ":capacity_scores, :min_total_build, :hsj_diversity")
        end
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
