"""Daily resource constraints, spill settlement, and priority verification."""

from .models import ZoneTypes


def build_day_rows(checked, slots, spill, indices, groups):
    """Build day rows as (terms, upper bound, sign applied to the terms)."""
    rows = []
    flows = {}
    nf_rows = {zone: {} for zone in slots.natural_flow}
    account_rows = {
        slot: {} for slot in (*slots.account_in_remaining.values(),
                              *slots.account_out_remaining.values())
    }
    for name, index in indices.items():
        path = checked.schedule.ordered_paths.get(name)
        if not path:
            continue
        txn = slots.transactions[name]
        for leg in path:
            forward, reverse = flows.setdefault(leg.flow_id, ({}, {}))
            terms = forward if leg.factor > 0 else reverse
            terms[index] = slots.flow_coefficients[name, leg.flow_id][0]
        for zone, terms in nf_rows.items():
            pair = slots.transaction_nf_coefficients.get((name, zone))
            if pair is not None and pair[0].constant_value != 0:
                terms[index] = pair[0]
        if txn.from_account is not None:
            source = checked.schedule.get_from_zone(txn)
            slot = slots.account_out_remaining.get((source.id, txn.from_account))
            if slot is not None:
                account_rows[slot][index] = 1.0
        if txn.to_account is not None:
            destination = checked.schedule.get_to_zone(txn)
            slot = slots.account_in_remaining.get((destination.id, txn.to_account))
            if slot is not None:
                account_rows[slot][index] = slots.to_account_coefficients[name][0]

    natural_types = {ZoneTypes.STREAM, ZoneTypes.SYSTEM_GAIN_LOSS}
    counterflow = []
    for flow_id, (forward, reverse) in flows.items():
        flow = checked.graph.get_flow_by_id(flow_id)
        endpoints = {checked.graph.get_zone_by_id(zone).type for zone in (flow.from_zone, flow.to_zone)}
        if flow.bidirectional and forward and reverse and endpoints - natural_types:
            # Opposite storage movements cancel in a net measurement.
            counterflow.append((slots.measurements[flow_id], forward, reverse))
            forward = reverse = forward | reverse
        if forward:
            rows.append((forward, slots.measurement_forward_remaining[flow_id], 1))
        if reverse and flow.bidirectional:
            rows.append((reverse, slots.measurement_reverse_remaining[flow_id], -1))

    rows.extend((terms, slots.natural_flow[zone], 1) for zone, terms in nf_rows.items() if terms)
    rows.extend((terms, slot, 1) for slot, terms in account_rows.items() if terms)
    for group, children in groups:
        terms = dict.fromkeys(children, 1.0)
        terms[group] = -1.0
        rows.extend(((terms, 0.0, 1), (terms, 0.0, -1)))

    spill_rows = [
        (spec, flows[spec.flow_id][0] | flows[spec.flow_id][1] if spec.flow_id in flows else {})
        for spec in spill
    ]
    return rows, spill_rows, counterflow


def _constraint_matrix(rows, width):
    """Bind signed resource rows to a sparse matrix and upper bounds."""
    import numpy as np
    from scipy.sparse import csr_matrix

    row_indices, columns, coefficients, bounds = [], [], [], []
    for terms, bound, sign in rows:
        for col, coefficient in terms.items():
            if coefficient:
                row_indices.append(len(bounds))
                columns.append(col)
                coefficients.append(sign * coefficient)
        bounds.append(bound)
    matrix = csr_matrix((coefficients, (row_indices, columns)), shape=(len(bounds), width))
    return matrix, np.asarray(bounds)


def _settle_priorities(rows, caps, refs, priority_classes, discovery):
    """Compute absolute awards on the fixed daily feasible set.

    Finish each priority class before its children and before the next junior
    class. Within a class maximize the minimum weighted award, fix the members
    that cannot grow, and repeat. Each iteration fixes at least one member.
    The discovery awards can certify a fully satisfied class when feasible.
    """
    import numpy as np
    from scipy.optimize import linprog
    from scipy.sparse import bmat, coo_matrix, csr_matrix

    n = len(caps)
    matrix, rhs = _constraint_matrix(rows, n)
    caps = np.asarray(caps, dtype=float)
    refs = np.asarray(refs, dtype=float)
    floor = np.zeros(n)
    ceiling = caps.copy()
    positive = matrix.maximum(0)
    negative = matrix.minimum(0)
    positive.eliminate_zeros()
    negative.eliminate_zeros()
    # Express exhaustion in award units even on rows with small loss factors.
    least = np.full(len(rhs), np.inf)
    positive_terms = positive.tocoo()
    np.minimum.at(least, positive_terms.row, positive_terms.data)
    row_tolerance = np.where(np.isfinite(least), least * 1e-12, 0.0)
    offsets = np.asarray(negative.getnnz(axis=0)) > 0
    witness = np.array(discovery)
    witness_feasible = (np.all(witness >= 0) and np.all(witness <= caps + 1e-9)
                        and np.all(matrix @ witness <= rhs + 1e-9))
    calls = 0

    def fix_exhausted():
        # A saturated row with no free negative term pins every consumer.
        # Repeat to propagate fixed parent totals into their children.
        while True:
            free = ceiling > floor
            tight = (rhs - matrix @ floor <= row_tolerance) & (negative @ free == 0)
            blocked = free & (np.asarray(positive[tight].getnnz(axis=0)) > 0)
            if not blocked.any():
                return
            ceiling[blocked] = floor[blocked]

    def maximize(active, weights):
        nonlocal witness, witness_feasible, calls
        # A junior column with only positive coefficients can stay at its floor.
        needed = offsets.copy()
        needed[active] = True
        cols = np.flatnonzero(needed & (ceiling > floor))
        base = matrix[:, cols]
        keep = base.getnnz(axis=1) > 0
        remaining = rhs - matrix @ floor
        if np.any(remaining[~keep] < -1e-7):
            raise RuntimeError("Infeasible fixed awards in spill settlement")
        constraints = base[keep]
        limits = remaining[keep]
        positions = np.searchsorted(cols, active)
        variable_bounds = np.column_stack((np.zeros(len(cols)), ceiling[cols] - floor[cols]))
        if len(active) == 1:
            # If no flexible witness shares a target row, each positive row
            # gives a scalar upper bound. Other rows can be settled separately.
            column = constraints[:, positions[0]].tocoo()
            if ((column.data > 0).all()
                    and (constraints[column.row].getnnz(axis=1) == 1).all()):
                increment = min(variable_bounds[positions[0], 1],
                                (limits[column.row] / column.data).min(initial=np.inf))
                if np.isfinite(increment):
                    witness_feasible = False
                    return floor[active] + max(0.0, increment), active
            objective = np.zeros(len(cols))
            objective[positions[0]] = -1
        else:
            # x[i] >= weight[i] * level. A positive dual weight on one
            # of these rows proves that member is pinned at the optimal level.
            demand = coo_matrix((-np.ones(len(active)), (np.arange(len(active)), positions)),
                                shape=(len(active), len(cols)))
            constraints = bmat([[constraints, None], [demand, csr_matrix(weights[:, None])]], format="csr")
            limits = np.r_[limits, floor[active]]
            variable_bounds = np.vstack((variable_bounds, [0, np.inf]))
            objective = np.r_[np.zeros(len(cols)), -1.0]

        options = {"primal_feasibility_tolerance": 1e-9, "dual_feasibility_tolerance": 1e-9}
        calls += 1
        result = linprog(objective, A_ub=constraints, b_ub=limits, bounds=variable_bounds,
                         method="highs-ds", options=options)
        if result.status == 2:
            # Presolve can report infeasibility at a tight tolerance even
            # when the original rows admit the previous round's solution.
            calls += 1
            result = linprog(objective, A_ub=constraints, b_ub=limits, bounds=variable_bounds,
                             method="highs-ds", options={**options, "presolve": False})
        if not result.success:
            raise RuntimeError(f"Could not settle spill by priority: {result.message}")
        witness_feasible = True
        witness = floor.copy()
        witness[cols] += result.x[:len(cols)]
        if len(active) == 1:
            return witness[active], active
        level = result.x[-1]
        # At least one floor must support the common objective. Pin only
        # proven blockers, leaving every other member free at the next level.
        dual = result.ineqlin.marginals[-len(active):]
        blocked = active[dual < -1e-12]
        if not len(blocked):
            raise RuntimeError("No limiting award at the optimal spill sharing level")
        return weights * level, blocked

    for priority in priority_classes:
        members = np.asarray(priority, dtype=int)
        for unbounded in (True, False):
            active = members[np.isinf(refs[members]) == unbounded]
            while len(active):
                fix_exhausted()
                active = active[ceiling[active] > floor[active]]
                if not len(active):
                    break
                if witness_feasible and np.all(witness[active] == caps[active]):
                    floor[active] = ceiling[active] = caps[active]
                    break
                weights = np.ones(len(active)) if unbounded else refs[active] / max(refs[active])
                awards, blocked = maximize(active, weights)
                floor[active] = np.clip(awards, floor[active], ceiling[active])
                ceiling[blocked] = floor[blocked]

    if np.any(matrix @ floor - rhs > 1e-7):
        raise RuntimeError("Final spill awards exceed a daily constraint")
    return floor, calls


def _priority_cohorts(ranks, current, refs):
    """Yield targets with the same protected awards, from senior to junior."""
    from itertools import groupby
    from math import isclose, isfinite

    order = []
    for i, (rank, award, ref) in enumerate(zip(ranks, current, refs)):
        finite = isfinite(ref)
        share = award / ref if finite and ref else award
        order.append((rank, finite, share, i))
    order.sort()
    for (rank, _), peers in groupby(order, key=lambda entry: entry[:2]):
        first_share = None
        targets = []
        for _, _, share, index in peers:
            if first_share is None or not isclose(first_share, share, rel_tol=1e-12):
                if targets:
                    yield rank, targets
                first_share, targets = share, []
            targets.append(index)
        yield rank, targets


def _check_priority_day(day, names, ranks, current, caps, refs, groups, rows, tol):
    """Search the day's feasible set for an improvement that respects priority."""
    from math import isfinite
    import numpy as np
    from scipy.optimize import linprog

    matrix, right_hand_side = _constraint_matrix(rows, len(names))
    positive = matrix.maximum(0).tocsc()
    negative = matrix.minimum(0)
    positive.eliminate_zeros()
    negative.eliminate_zeros()
    can_free_capacity = np.zeros(len(names), dtype=bool)
    can_free_capacity[negative.indices] = True
    lower_bounds = np.zeros(len(names))
    lp_tolerance = max(1e-10, min(tol / 10, 1e-7))
    upper_bounds = caps.copy()
    negative_minimum = negative @ upper_bounds
    peer_classes = {}
    for i, rank in enumerate(ranks):
        peer_classes.setdefault((rank, isfinite(refs[i])), []).append(i)
    weights = np.where(np.isfinite(refs) & (refs > 0), refs, 1.0)
    previous_rank = None
    for rank, targets in _priority_cohorts(ranks, current, refs):
        lower_bounds[targets] = current[targets]
        targets = [i for i in targets if caps[i] > current[i] + tol]
        if not targets:
            continue

        if groups and rank != previous_rank:
            upper_bounds = caps.copy()
            for parent, _ in groups:
                parent_rank = ranks[parent]
                if len(parent_rank) < len(rank) and parent_rank == rank[:len(parent_rank)]:
                    upper_bounds[parent] = min(upper_bounds[parent], current[parent])
            negative_minimum = negative @ upper_bounds
            previous_rank = rank

        if (lower_bounds > upper_bounds + tol).any():
            continue
        floor = np.minimum(lower_bounds, upper_bounds)

        # A saturated row can rule out an increase without an LP solve.
        margin = right_hand_side - (positive @ floor + negative_minimum)
        peers = peer_classes[rank, isfinite(refs[targets[0]])]

        for target in targets:
            start, end = positive.indptr[target:target + 2]
            if (margin[positive.indices[start:end]] <= tol * positive.data[start:end]).any():
                continue

            # Keep peer transfers within the weighted sharing rule.
            target_floor = floor.copy()
            share = (current[target] + tol) / weights[target]
            peer_floor = np.minimum(current[peers], weights[peers] * share)
            target_floor[peers] = np.maximum(floor[peers], peer_floor)

            available = upper_bounds - target_floor
            flexible = np.flatnonzero(can_free_capacity & (available > 0))
            remaining = right_hand_side - matrix @ target_floor
            active_columns = np.append(flexible[flexible != target], target)
            active_matrix = matrix[:, active_columns]
            active_rows = active_matrix.getnnz(axis=1) > 0
            if (remaining[~active_rows] < -lp_tolerance).any():
                continue

            objective = np.zeros(len(active_columns))
            objective[-1] = -1.0
            bounds = np.column_stack((np.zeros(len(active_columns)), available[active_columns]))
            result = linprog(
                objective,
                A_ub=active_matrix[active_rows],
                b_ub=remaining[active_rows],
                bounds=bounds,
                method="highs-ds",
                options={"primal_feasibility_tolerance": lp_tolerance},
            )
            if result.status == 2:
                continue

            label = f"Priority violation on {day} for {names[target]!r} (priority {rank})"
            if result.status == 3:
                raise AssertionError(
                    f"{label}. The feasible increase above {current[target]:.9g} is unbounded."
                )
            if not result.success:
                raise RuntimeError(f"Could not check priority on {day}: {result.message}")

            if result.x[-1] > tol:
                alternate = target_floor.copy()
                alternate[active_columns] += result.x
                if (matrix @ alternate > right_hand_side + tol).any():
                    raise RuntimeError(
                        f"Priority check found a numerically infeasible candidate on {day}"
                    )
                changes = [
                    f"{names[i]!r} {current[i]:.9g} -> {alternate[i]:.9g}"
                    for i in range(len(names))
                    if i != target and abs(alternate[i] - current[i]) > tol
                ]
                detail = ", ".join(changes[:8]) or "none"
                if len(changes) > 8:
                    detail += f", and {len(changes) - 8} more"
                raise AssertionError(
                    f"{label}. Award {current[target]:.9g} can increase to {alternate[target]:.9g} "
                    f"without reducing a protected award. Other changes: {detail}."
                )
