"""What the master may build of the fuel storage and routes of a system
(``fuel_infrastructure`` of the configuration)."""

from __future__ import annotations

from typing import Any, Sequence


def _fuels_of(item: dict) -> dict[str, dict]:
    """The fuels of a storage facility or route, each with its ``fuel_params``."""
    params = item.get('fuel_params') or {}
    names = [*(item.get('fuels') or ([item['fuel']] if item.get('fuel') else [])), *params]
    return {fuel: params.get(fuel) or {} for fuel in names}


def fuel_investment(params: dict, item: dict, capacity: float, expansion: float,
                    lifetime: float) -> dict[str, Any]:
    """What the master may build of a fuel in one storage facility or route:
    ``cost``, ``room`` (units, over the whole run), ``lifetime`` and
    ``lead_time``, from the fuel's *params* or else from the *item* itself.

    The room is ``invest_max_capacity``, or ``expansion_limit`` times the
    *capacity*. With a cost and no limit it is *expansion* times the
    capacity; with neither, nothing is built.
    """
    def first(*keys, default=0.0):
        return next((source[key] for source in (params, item) for key in keys
                     if source.get(key) is not None), default)

    # Studio projects saved before 0.5 call the cost invest_cost
    cost = float(first('investment_cost', 'invest_cost'))
    room = expansion * capacity if cost > 0 else 0.0
    for source in (params, item):
        if source.get('invest_max_capacity') is not None:
            room = float(source['invest_max_capacity'])
            break
        if source.get('expansion_limit') is not None:
            room = float(source['expansion_limit']) * capacity
            break
    return dict(cost=cost, room=max(room, 0.0), lifetime=float(first('lifetime', default=lifetime)),
                lead_time=int(first('lead_time', default=0)))


def fuel_infrastructure_by_fuel(infrastructure: dict[str, dict], num_nodes: int,
                                routes: Sequence[dict]) -> dict[str, dict]:
    """The storage and transport of each fuel in ``fuel_infrastructure``.

    Per fuel: ``storage``, what the master may build at each node
    (:func:`fuel_investment` of the facility there); ``transport``, the same
    for each of *routes*, from the pipeline between the same two nodes or
    else from one that names no nodes, which stands for every route;
    ``efficiency`` and ``max_hourly_dispatch_rate_fraction_of_capacity`` of
    its first facility and ``transport_capacity`` of its first pipeline.

    Several facilities of a fuel at one node are one tank for the model:
    their rooms add up, at their mean cost, with the lifetime and the
    construction time of the one with the most room.
    """
    none = dict(cost=0.0, room=0.0, lifetime=0.0, lead_time=0)
    out: dict[str, dict] = {}

    def entry(fuel: str) -> dict:
        return out.setdefault(fuel, {
            'storage': [none] * num_nodes, 'transport': [none] * len(routes), 'efficiency': 1.0,
            'max_hourly_dispatch_rate_fraction_of_capacity': -1.0, 'transport_capacity': 0.0})

    seen: set[str] = set()
    for item in (infrastructure.get('storage_facilities') or {}).values():
        node = int(item.get('node') or 0)
        node = node if node < num_nodes else 0        # as the runner sums the tanks
        for fuel, params in _fuels_of(item).items():
            e = entry(fuel)
            if fuel not in seen:
                seen.add(fuel)
                for key in ('efficiency', 'max_hourly_dispatch_rate_fraction_of_capacity'):
                    e[key] = float(params.get(key, item.get(key, e[key])))
            new = fuel_investment(params, item, float(params.get(
                'capacity', item.get('capacity') or 0.0)), expansion=1.0, lifetime=30.0)
            old = e['storage'][node]
            if old['room'] > 0 and new['room'] > 0:
                room = old['room'] + new['room']
                cost = (old['cost'] * old['room'] + new['cost'] * new['room']) / room
                new = {**max(old, new, key=lambda x: x['room']), 'room': room, 'cost': cost}
            elif old['room'] > 0:
                new = old
            e['storage'][node] = new

    pipelines: dict[str, dict[frozenset, list[tuple[dict, dict]]]] = {}
    for item in (infrastructure.get('transport_pipelines') or {}).values():
        ends = frozenset({item.get('from_node'), item.get('to_node')})
        for fuel, params in _fuels_of(item).items():
            if fuel not in pipelines:
                entry(fuel)['transport_capacity'] = float(
                    params.get('capacity', item.get('capacity') or 0.0))
            pipelines.setdefault(fuel, {}).setdefault(ends, []).append((params, item))
    for r, route in enumerate(routes):
        ends = frozenset({route.get('from_node'), route.get('to_node')})
        for fuel, carried in (route.get('fuel_params') or {}).items():
            by_ends = pipelines.get(fuel) or {}
            own = by_ends.get(ends) or [
                line for line in by_ends.get(frozenset({None}), [])
                if ends <= set(line[1].get('_system_nodes', ends))]
            if own:
                out[fuel]['transport'][r] = fuel_investment(
                    *own[0], float(carried.get('capacity') or 0.0), expansion=0.5, lifetime=20.0)
    return out
