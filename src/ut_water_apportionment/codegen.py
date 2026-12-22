"""Generate a self-contained Python module that executes the compiled solver."""
from __future__ import annotations

from inspect import getsource
import math
import re

from .settlement import (
    _check_priority_day, _constraint_matrix, _priority_cohorts,
    build_day_rows,
)
from .state import CheckedInput, NFOperations, RuntimeSlots

from .function_blocks import (
    Constant, EmissionContext, EXPRESSION_HELPERS, SlotSign,
    possible_signs, scalar_expr,
)
from .lp import (
    DirectCalculationKernel,
    LPKernel,
    ProportionalCalculationKernel,
    ExpressionKernel,
)
from .lp import BlockLP, Maximize, Proportional, Slot, Scalar
from .models import AccountingLimit, FlowComponentsTypes, NaturalFlowMode, PathTrxn, TrxnGroup, ZoneTypes


TOL = 1e-7
NONNEGATIVE = frozenset((0, 1))
NONPOSITIVE = frozenset((-1, 0))

_IDENTIFIER_RE = re.compile(r"[^0-9A-Za-z_]+")

_PROPORTIONAL_SOURCE = """
def _sum_in_order(values):
    # Analytical kernels historically add the shares in transaction order.
    # Preserving their rounding keeps signs of near-zero reported residuals stable.
    total = 0.0
    for value in values:
        total += value
    return total


def _allocate_proportionally(state, references, maximum, commit, blockers, sum_shares=_sum_in_order):
    if any(isnan(cfs) or cfs < 0 for cfs in references.values()):
        raise SolverError('Invalid proportional reference cfs')
    phases = [
        {name: 1.0 for name, cfs in references.items() if isinf(cfs) and cfs > 0},
        {name: cfs for name, cfs in references.items() if isfinite(cfs) and cfs > 0},
    ]
    calls = 0

    def classify(names):
        nonlocal calls
        names = list(names)
        if not names:
            return []
        witness, extra = maximum(state, {name: 1.0 for name in names})
        calls += extra
        if witness > TOL:
            return []
        if len(names) == 1:
            return names
        middle = len(names) // 2
        return classify(names[:middle]) + classify(names[middle:])

    for active in phases:
        while active:
            scale = max(active.values())
            total = sum_shares(value / scale for value in active.values())
            factors = {name: (value / scale) / total for name, value in active.items()}
            increment, extra = maximum(state, factors)
            calls += extra
            commit(state, {name: factor * increment for name, factor in factors.items()})
            blocked = blockers(state, active)
            if not blocked:
                blocked = classify(active)
            if not blocked:
                raise SolverError('Proportional allocation made no blocking progress')
            active = {name: cfs for name, cfs in active.items() if name not in blocked}

    return calls
""".strip()

_DAILY_READING_SOURCE = """
def _no_loss(day):
    raise ValueError(f"No loss definition applies on {day}")


def _series_at(series, measurement_id, index):
    values = series[measurement_id]
    return values[index] if 0 <= index < len(values) else None


def _weighted_reading(series, terms, index, flow_id, day):
    total = 0.0
    for measurement_id, factor in terms:
        reading = _series_at(series, measurement_id, index)
        if reading is not None:
            total += reading * factor
    if not isfinite(total):
        raise ValueError(f"Non-finite measurement for {flow_id!r} on {day}")
    return total


def _storage_change(series, gauges, index):
    for measurement_id in gauges:
        today = _series_at(series, measurement_id, index)
        yesterday = _series_at(series, measurement_id, index - 1)
        if today is not None and yesterday is not None:
            return today - yesterday
    return 0.0
""".strip()


_DIRECT_SOURCE = """
def checked_nonnegative_increment(amount):
    if not isfinite(amount) or amount < -TOL:
        raise SolverError(f'Invalid allocation increment: {amount}')
    return max(0.0, amount)
""".strip()

_SCALAR_INTERVAL_SOURCE = """
def _scalar_interval(name, lower, upper, objective, constraints):
    upper = float('inf') if upper is None else upper
    if lower == 0 and -TOL <= upper < 0:
        upper = 0.0
    if not isfinite(lower) or isnan(upper):
        raise SolverError(f"Invalid bounds for {name}")
    for label, coeff, lo, hi in constraints:
        if not isfinite(coeff) or any(x is not None and not isfinite(x) for x in (lo, hi)):
            raise SolverError(f"Invalid constraint {label}")
        if abs(coeff) <= 1e-15:
            if (lo is not None and lo > TOL) or (hi is not None and hi < -TOL):
                raise SolverError(f"Infeasible constraint {label}")
            continue
        if coeff < 0:
            lo, hi = (-hi if hi is not None else None), (-lo if lo is not None else None)
            coeff = -coeff
        if lo is not None:
            lower = max(lower, lo / coeff)
        if hi is not None:
            upper = min(upper, hi / coeff)
    if upper < lower:
        if not isfinite(upper) or lower - upper > TOL * max(1, abs(lower), abs(upper)):
            raise SolverError(f"Infeasible direct interval for {name}")
        lower = upper = (lower + upper) / 2
    return checked_nonnegative_increment(upper if objective > 0 else lower)
""".strip()

_LP_SOURCE = """
def _solve_lp(bounds, constraints, *, weights=None, proportions=None):
    from scipy.optimize import linprog

    indices = {name: i for i, name in enumerate(bounds)}
    width = len(bounds) + (proportions is not None)
    limits = []
    for lower, upper in bounds.values():
        if not isfinite(lower) or (upper is not None and isnan(upper)):
            raise SolverError("Non-finite variable bound")
        if lower == 0 and upper is not None and -TOL <= upper < 0:
            upper = 0.0
        limits.append((lower, upper))
    eq, eq_rhs, ub, ub_rhs = [], [], [], []
    for label, coefficients, lower, upper in constraints:
        if not all(isfinite(c) for c in coefficients.values()):
            raise SolverError(f"Non-finite coefficient in {label}")
        if any(x is not None and not isfinite(x) for x in (lower, upper)):
            raise SolverError(f"Non-finite bound in {label}")
        row = [0.0] * width
        for name, coefficient in coefficients.items():
            row[indices[name]] = coefficient
        if lower is not None and lower == upper:
            eq.append(row)
            eq_rhs.append(lower)
        else:
            if upper is not None:
                ub.append(row)
                ub_rhs.append(upper)
            if lower is not None:
                ub.append([-v for v in row])
                ub_rhs.append(-lower)
    objective = [0.0] * width
    if proportions is None:
        for name, weight in weights.items():
            objective[indices[name]] = -weight
    else:
        limits.append((0, None))
        objective[-1] = -1
        for name, factor in proportions.items():
            row = [0.0] * width
            row[indices[name]], row[-1] = -1, factor
            ub.append(row)
            ub_rhs.append(0.0)
    result = linprog(
        objective,
        A_ub=ub or None,
        b_ub=ub_rhs or None,
        A_eq=eq or None,
        b_eq=eq_rhs or None,
        bounds=limits,
        method="highs-ds",
        # The committed awards are used as bounds in subsequent blocks.
        options={"primal_feasibility_tolerance": TOL / 10},
    )
    if not result.success:
        raise SolverError(f"LP for {tuple(bounds)} failed: {result.message}")
    return result.x.tolist()


def _structural_blockers(bounds, constraints, active):
    # Find exhausted limits and rows with no live offsetting variables.
    blocked = {name for name in active if bounds[name][1] is not None and bounds[name][1] <= TOL}
    for _, coefficients, lower, upper in constraints:
        live = {
            key: c for key, c in coefficients.items()
            if bounds[key][1] is None or bounds[key][1] > TOL
        }
        if upper is not None and upper <= TOL and all(c >= -TOL for c in live.values()):
            blocked.update(k for k in active if live.get(k, 0) > TOL)
        if lower is not None and lower >= -TOL and all(c <= TOL for c in live.values()):
            blocked.update(k for k in active if live.get(k, 0) < -TOL)
    return blocked
""".strip()


def _identifier(text: str) -> str:
    text = _IDENTIFIER_RE.sub("_", text).strip("_")
    if not text:
        text = "slot"
    if text[0].isdigit():
        text = "_" + text
    return text


def _py_float(value: float) -> str:
    number = float(value)
    if number == 0.0:
        return "0.0"
    if math.isinf(number):
        return "float('inf')" if number > 0 else "float('-inf')"
    if math.isnan(number):
        return "float('nan')"
    return repr(number)


def _py_optional_float(value: float | None) -> str:
    return "None" if value is None else _py_float(value)


def _nonnegative(value):
    expression = scalar_expr(value)
    return (not isinstance(expression, Constant) or math.isfinite(expression.value)) and (
        possible_signs(expression) <= NONNEGATIVE
    )


def _capacity_proof(model, slot):
    """Find one bound covering the total committed consumption of a capacity."""
    changes = {name: updates[slot] for name, updates in model.updates.items() if slot in updates}
    lowers = [model.variables[name].lower for name in changes]
    if not all(_nonnegative(lower) for lower in lowers):
        return None
    consumers = {name: change for name, change in changes.items() if not _nonnegative(change)}
    inputs = [*changes.values(), *lowers]
    if not consumers:
        return inputs
    if len(consumers) == 1:
        name, change = next(iter(consumers.items()))
        if model.variables[name].upper == slot and scalar_expr(change) == Constant(-1.0):
            return inputs
    for row in model.constraints:
        if (row.upper == slot
                and all(scalar_expr(row.coefficients.get(name, 0.0)) == scalar_expr(change, -1.0)
                        for name, change in consumers.items())
                and all(_nonnegative(c) and _nonnegative(model.variables[n].lower)
                        for n, c in row.coefficients.items())):
            return [*inputs, *row.coefficients.values(),
                    *(model.variables[n].lower for n in row.coefficients)]
    return None


class PythonPlanEmitter:
    """Emit a self-contained Python solver module from compiled IR."""

    def __init__(self, checked: CheckedInput, state_layout:RuntimeSlots, nf_ops:NFOperations, spill_ops):
        self.checked = checked
        self.nf_ops = nf_ops
        self.spill_ops = spill_ops
        self.state_layout = state_layout
        self.group_slots = {slot.index for slot in state_layout.groups.values()}
        self.capacity_slots = {
            slot.index
            for capacities in (
                state_layout.limits, state_layout.groups, state_layout.natural_flow,
                state_layout.measurement_forward_remaining, state_layout.measurement_reverse_remaining,
                state_layout.account_in_remaining, state_layout.account_out_remaining,
            )
            for slot in capacities.values()
        }
        self.lines: list[str] = []
        self.needs_lp = False
        self.needs_interval = False
        self.commit_functions: list[tuple[dict, str]] = []
        self.slot_names: dict[int, str] = {}
        self.slots_by_index = {slot.index: slot for slot in state_layout.slots.values()}
        used: set[str] = set()
        for slot in sorted(state_layout.slots.values(), key=lambda value: value.index):
            base = "S_" + _identifier(slot.name).upper()
            name = base
            suffix = 2
            while name in used:
                name = f"{base}_{suffix}"
                suffix += 1
            used.add(name)
            self.slot_names[slot.index] = name

        graph = checked.graph
        self.flow_tags = {
            flow.id: f"{index}_{_identifier(flow.id)}"
            for index, flow in enumerate(graph.interzone_flows)
        }
        self.zone_tags = {
            zone.id: f"{index}_{_identifier(zone.id)}"
            for index, zone in enumerate(graph.zones)
        }

    def emit(self, line: str = ""):
        self.lines.append(line)

    def slot_ref(self, slot: Slot) -> str:
        return f"state[{self.slot_names[slot.index]}]"

    def scalar(self, value: Scalar) -> str:
        if isinstance(value, Slot):
            if value.constant_value is None:
                return self.slot_ref(value)
            value = value.constant_value
        return _py_float(float(value))

    def product(self, coefficient: Scalar, expression: str) -> str:
        code = self.scalar(coefficient)
        if code == "0.0":
            return "0.0"
        if code == "1.0":
            return expression
        if code == "-1.0":
            return f"-({expression})"
        return f"({code}) * ({expression})"

    def scaled_scalar(self, value: Scalar, factor: float) -> str:
        if isinstance(value, Slot):
            if value.constant_value is not None:
                return self.scalar(factor * value.constant_value)
            if value.source_index is not None:
                return self.product(
                    factor * value.source_factor,
                    f"state[{self.slot_names[value.source_index]}]",
                )
        elif factor != 1.0:
            return self.scalar(factor * value)
        return self.product(factor, self.scalar(value))

    def optional_scalar(self, value) -> str:
        return "None" if value is None else self.scalar(value)

    def _loss_expr_on_day(self, loss, day_var: str) -> str:
        """Emit a Python expression evaluating remaining delivery factor (1 - loss) on day_var."""
        if not loss.intervals:
            return _py_float(1.0 - float(loss.segments[0].loss_slope))
        default_expr = (
            f"_no_loss({day_var})"
            if loss.default is None
            else self._loss_expr_on_day(loss.default, day_var)
        )
        expr = default_expr
        for interval in reversed(loss.intervals):
            branch_expr = self._loss_expr_on_day(interval.loss, day_var)
            expr = (
                f"({branch_expr} if {interval.beg_date!r} <= {day_var} <= {interval.end_date!r} "
                f"else {expr})"
            )
        return expr

    def _limit_expr_on_day(self, limit, day_var: str) -> str:
        """Emit a Python expression evaluating a daily cap on day_var, or 'None'."""
        if limit is None:
            return "None"
        if isinstance(limit, AccountingLimit):
            expr = "0.0"
            for interval in reversed(limit.intervals):
                val = _py_float(float(interval.value))
                expr = f"({val} if {interval.beg_date!r} <= {day_var} < {interval.end_date!r} else {expr})"
            return expr
        return _py_float(float(limit))

    def emit_embedded_data(self):
        problem = self.checked
        graph = self.checked.graph
        self.emit("# " + "=" * 76)
        self.emit("# EMBEDDED INPUT DATA")
        self.emit("# " + "=" * 76)
        self.emit(f"BEGIN_DATE = {problem.beg_date!r}")
        self.emit(f"END_DATE = {problem.end_date!r}")
        self.emit(f"MEASUREMENT_BEGIN_DATE = {problem.measurement_begin!r}")
        self.emit(f"MAX_DAILY_APPORTIONMENT = {_py_float(self.checked.max_daily_apportionment)}")
        self.emit("")

        self.emit("DEFAULT_MEASUREMENTS = {")
        for name, values in sorted(problem.measurement_series.items()):
            rendered = ", ".join("None" if v is None else _py_float(v) for v in values)
            self.emit(f"    {name!r}: ({rendered},)," if values else f"    {name!r}: (),")
        self.emit("}")
        self.emit("")

        self.emit("EXTERNAL_NATURAL_FLOWS = {")
        for flow_id, by_day in sorted(problem.external_natural_flows.items()):
            entries = ", ".join(f"{d!r}: {_py_float(v)}" for d, v in sorted(by_day.items()))
            self.emit(f"    {flow_id!r}: {{{entries}}},")
        self.emit("}")
        self.emit("")

        self.emit("INITIAL_ACCOUNT_BALANCES = {")
        for zone in sorted(graph.zones, key=lambda z: z.id):
            for account in sorted(zone.accounts, key=lambda a: a.id):
                self.emit(f"    ({zone.id!r}, {account.id!r}): {_py_float(account.starting_balance)},")
        self.emit("}")
        self.emit("")

    def emit_reading(self, slot, flow_id, lag, measurements, *, clamp=False):
        terms = ", ".join(
            f"({str(m.measurement_id)!r}, {_py_float(m.adjustment_factor)})"
            for m in measurements
        )
        terms = f"({terms},)" if terms else "()"
        self.emit(f"    _total = _weighted_reading(series, {terms}, index - {lag}, {flow_id!r}, day)")
        value = "max(0.0, _total)" if clamp else "_total"
        self.emit(f"    {self.slot_ref(slot)} = {value}")

    def emit_daily_bookkeeping(self):
        checked = self.checked
        layout = self.state_layout
        graph = checked.graph
        schedule = checked.schedule

        self.emit("# " + "=" * 76)
        self.emit("# DAILY BINDING, CARRYOVER & REPORTING")
        self.emit("# " + "=" * 76)
        self.emit(_DAILY_READING_SOURCE)
        self.emit("")

        self.emit("def _bind_day(state, series, index, day, balances, used, dates):")
        for flow in graph.interzone_flows:
            from_slot = self.slot_ref(layout.loss_from_delivery[flow.id])
            to_slot = self.slot_ref(layout.loss_to_delivery[flow.id])
            self.emit(f"    {from_slot} = {self._loss_expr_on_day(flow.loss_from_zone, 'day')}")
            self.emit(f"    {to_slot} = {self._loss_expr_on_day(flow.loss_to_zone, 'day')}")
            lag = checked.flow_lags[flow.id]
            if flow.flow_type == FlowComponentsTypes.OBSERVATION:
                self.emit_reading(layout.measurements[flow.id], flow.id, lag,
                                  flow.flow_measurements, clamp=not flow.bidirectional)
            if flow.id in layout.specified_natural_flow:
                self.emit_reading(layout.specified_natural_flow[flow.id], flow.id,
                                  lag, flow.nf_measurements)

        for zone_id, residuals in checked.balance_order:
            zone = graph.get_zone_by_id(zone_id)
            lag = int(checked.zone_lags.get(zone_id, 0))
            inflows = ", ".join(self.slot_ref(layout.measurements[f.id])
                                for f in graph.get_zone_inflows(zone_id))
            outflows = ", ".join(self.slot_ref(layout.measurements[f.id])
                                 for f in graph.get_zone_outflows(zone_id))
            inflows = f"({inflows},)" if inflows else "()"
            outflows = f"({outflows},)" if outflows else "()"
            gauges = tuple(map(str, zone.storage_meas_ids)) if zone.type in (
                ZoneTypes.STREAM, ZoneTypes.STORAGE
            ) else ()
            self.emit(f"    _change = _storage_change(series, {gauges!r}, index - {lag})")
            self.emit(f"    _residual = sum({outflows}) + _change - sum({inflows})")
            self.emit(f"    if not isfinite(_residual): raise ValueError(\"Non-finite residual for zone \" + {zone_id!r} + ' on ' + day)")
            for f in residuals:
                into_zone = f.to_zone == zone_id
                sign_lit = "1.0" if into_zone else "-1.0"
                endpoint_slot = self.slot_ref(
                    layout.loss_to_delivery[f.id] if into_zone else layout.loss_from_delivery[f.id]
                )
                target_slot = self.slot_ref(layout.measurements[f.id])
                self.emit(f"    if _residual >= 0 and {bool(f.residual_for_gains)!r}:")
                self.emit(f"        if {endpoint_slot} <= 1e-10:")
                self.emit(f"            if _residual > 1e-10: raise ValueError(f'Cannot deliver residual {{_residual}} on {{day}}')")
                self.emit(f"            {target_slot} = 0.0")
                self.emit("        else:")
                self.emit(f"            {target_slot} = ({sign_lit}) * _residual / {endpoint_slot}")
                self.emit(f"    elif _residual < 0 and {bool(f.residual_for_losses)!r}:")
                self.emit(f"        {target_slot} = ({sign_lit}) * _residual * {endpoint_slot}")

        for flow in sorted(graph.interzone_flows, key=lambda f: f.id):
            m_slot = self.slot_ref(layout.measurements[flow.id])
            a_slot = self.slot_ref(layout.measurement_available[flow.id])
            f_slot = self.slot_ref(layout.measurement_forward_remaining[flow.id])
            self.emit(f"    _val = {m_slot}")
            self.emit(f"    {a_slot} = _val")
            self.emit(f"    {f_slot} = max(0.0, _val)")
            if flow.id in layout.measurement_reverse_remaining:
                r_slot = self.slot_ref(layout.measurement_reverse_remaining[flow.id])
                self.emit(f"    {r_slot} = max(0.0, -_val)")

        for flow_id in sorted(layout.boundary_natural_flow):
            amt_slot = self.slot_ref(layout.boundary_natural_flow[flow_id])
            act_slot = self.slot_ref(layout.boundary_natural_active[flow_id])
            key = f"dates[{checked.flow_lags[flow_id]}]"
            self.emit(f"    if {key} in EXTERNAL_NATURAL_FLOWS.get({flow_id!r}, {{}}):")
            self.emit(f"        _bval = EXTERNAL_NATURAL_FLOWS[{flow_id!r}][{key}]")
            self.emit(f"        if not isfinite(_bval): raise ValueError('Non-finite boundary flow for ' + {flow_id!r} + ' on ' + day)")
            self.emit(f"        {amt_slot} = _bval")
            self.emit(f"        {act_slot} = 1.0")

        for zone in sorted(graph.zones, key=lambda z: z.id):
            for account in sorted(zone.accounts, key=lambda a: a.id):
                key = (zone.id, account.id)
                if key in layout.account_out_remaining and account.balance_floor is not None:
                    self.emit(
                        f"    {self.slot_ref(layout.account_out_remaining[key])} = max(0.0, balances[{key!r}] - {_py_float(account.balance_floor)})"
                    )
                if key in layout.account_in_remaining and account.balance_ceiling is not None:
                    self.emit(
                        f"    {self.slot_ref(layout.account_in_remaining[key])} = max(0.0, {_py_float(account.balance_ceiling)} - balances[{key!r}])"
                    )

        # Resolve caps and activity against the first ordered leg's local
        # date. Reuse the same date strings as the per-leg output rows.
        first_lag = min(checked.flow_lags.values(), default=0)
        for txn in schedule.all_trxns:
            name = txn.id
            if isinstance(txn, PathTrxn) and txn.is_slack:
                continue
            path = schedule.ordered_paths.get(name, ())
            is_group = isinstance(txn, TrxnGroup)
            empty_path = (not is_group) and (len(path) == 0)
            lag = checked.transaction_lags.get(name)
            local = f"dates[{lag}]" if lag is not None else "day"
            reset = (txn.cumulative_reset_before_MMDD or "").replace("-", "")
            lim_slot = self.slot_ref(layout.limits[name])
            ref_slot = self.slot_ref(layout.reference_cfs[name])
            if txn.cumulative_limit is not None:
                # Earlier local dates supply context to other reaches. Start
                # the requested period with its full cumulative allowance.
                resets = []
                if lag is not None and lag > first_lag:
                    resets.append(f"{local} == BEGIN_DATE")
                if reset:
                    resets.append(f"{local}[5:7] + {local}[8:] == {reset!r}")
                if resets:
                    self.emit(f"    if {' or '.join(resets)}: used[{name!r}] = 0.0")
                self.emit(f"    _cum_rem = max(0.0, {_py_float(txn.cumulative_limit)} - used.get({name!r}, 0.0))")
            else:
                self.emit("    _cum_rem = None")
            upper_expr = self._limit_expr_on_day(txn.upper_limit, local)
            call_expr = self._limit_expr_on_day(txn.call_limit, local)
            self.emit(f"    _caps = [_c for _c in ({upper_expr}, {call_expr}, _cum_rem) if _c is not None]")
            self.emit("    _raw_cap = min(_caps, default=float('inf'))")
            inactive_cond = f"{empty_path!r}"
            if txn.beg_date:
                inactive_cond += f" or {local} < {txn.beg_date!r}"
            if txn.end_date:
                inactive_cond += f" or {local} > {txn.end_date!r}"
            self.emit(f"    if {inactive_cond}: _raw_cap = 0.0")
            self.emit(f"    if isnan(_raw_cap) or _raw_cap < 0.0 or ({is_group!r} and not isfinite(_raw_cap)):")
            self.emit(f"        raise ValueError('Invalid allocation limit for ' + {name!r} + ' on ' + {local} + ': ' + str(_raw_cap))")
            self.emit(f"    {ref_slot} = _raw_cap")
            self.emit(f"    {lim_slot} = min(_raw_cap, MAX_DAILY_APPORTIONMENT)")

        for txn in schedule.all_trxns:
            if not isinstance(txn, PathTrxn) or txn.is_slack:
                continue
            path = schedule.ordered_paths.get(txn.id, ())
            if not path:
                continue
            self.emit("    _delivery = 1.0")
            for i, leg in enumerate(path):
                pos_slot, neg_slot = layout.flow_coefficients[txn.id, leg.flow_id]
                if i > 0:
                    prev = path[i - 1]
                    up_slot = self.slot_ref(
                        layout.loss_to_delivery[prev.flow_id] if prev.factor > 0 else layout.loss_from_delivery[prev.flow_id]
                    )
                    dn_slot = self.slot_ref(
                        layout.loss_from_delivery[leg.flow_id] if leg.factor > 0 else layout.loss_to_delivery[leg.flow_id]
                    )
                    self.emit(
                        f"    _delivery *= {up_slot} * {_py_float(1.0 - float(prev.loss_after))} * {dn_slot} * {_py_float(1.0 - float(leg.loss_before))}"
                    )
                self.emit(f"    {self.slot_ref(pos_slot)} = {_py_float(leg.factor)} * _delivery")
                self.emit(f"    {self.slot_ref(neg_slot)} = -{self.slot_ref(pos_slot)}")
            if txn.id in layout.to_account_coefficients:
                acc_pos, acc_neg = layout.to_account_coefficients[txn.id]
                self.emit(f"    {self.slot_ref(acc_pos)} = _delivery")
                self.emit(f"    {self.slot_ref(acc_neg)} = -_delivery")
        self.emit("")

    def emit_carryover(self):
        layout = self.state_layout
        schedule = self.checked.schedule
        self.emit("def _close_day(state, balances, used):")
        for txn in schedule.all_trxns:
            if isinstance(txn, PathTrxn) and txn.is_slack:
                continue
            name = txn.id
            alloc_slot = self.slot_ref(layout.allocated[name])
            has_cum = txn.cumulative_limit is not None
            debit_key = (schedule.get_from_zone(txn).id, txn.from_account) if isinstance(txn, PathTrxn) and schedule.ordered_paths.get(name) and txn.from_account is not None else None
            credit_key = (schedule.get_to_zone(txn).id, txn.to_account) if isinstance(txn, PathTrxn) and schedule.ordered_paths.get(name) and txn.to_account is not None else None
            if not (has_cum or debit_key or credit_key):
                continue
            self.emit(f"    _amt = max(0.0, {alloc_slot})")
            if has_cum:
                self.emit(f"    used[{name!r}] = used.get({name!r}, 0.0) + _amt")
            if debit_key is not None:
                self.emit(f"    balances[{debit_key!r}] -= _amt")
            if credit_key is not None:
                deliv_slot = self.slot_ref(layout.to_account_coefficients[name][0])
                self.emit(f"    balances[{credit_key!r}] += _amt * {deliv_slot}")
        self.emit("    return")
        self.emit("")

    def emit_daily_report(self):
        layout = self.state_layout
        graph = self.checked.graph
        schedule = self.checked.schedule
        self.emit("def _report_day(state, dates_by_lag):")
        has_rows = False
        for txn in schedule.all_trxns:
            if not isinstance(txn, PathTrxn):
                continue
            for leg in txn.path:
                flow = graph.get_flow_by_id(leg.flow_id)
                lag = self.checked.flow_lags[flow.id]
                split = txn.is_slack and flow.from_zone in layout.natural_flow and flow.to_zone in layout.natural_flow
                has_rows = True
                self.emit(f"    _day = dates_by_lag[{lag}]")
                if txn.is_slack:
                    m_slot = self.slot_ref(layout.measurements[flow.id])
                    self.emit(f"    _amt = max(0.0, {m_slot} * {_py_float(leg.factor)})")
                else:
                    a_slot = self.slot_ref(layout.allocated[txn.id])
                    c_slot = self.slot_ref(layout.flow_coefficients[txn.id, flow.id][0])
                    self.emit(f"    _amt = {a_slot} * {c_slot} / {_py_float(leg.factor)}")
                self.emit(f"    if not isfinite(_amt): raise SolverError('Non-finite allocation for ' + {txn.id!r} + ' on ' + _day)")
                if split:
                    nf_slot = self.slot_ref(layout.flow_natural[flow.id])
                    self.emit(f"    _nf = {nf_slot}")
                    self.emit(f"    yield (_day, {flow.id!r}, {txn.id + '_NF'!r}, _nf * {_py_float(leg.factor)}, True, None)")
                    self.emit(f"    yield (_day, {flow.id!r}, {txn.id + '_CPI'!r}, (_amt - _nf) * {_py_float(leg.factor)}, _amt > _nf, '')")
                else:
                    self.emit(f"    yield (_day, {flow.id!r}, {txn.id!r}, _amt * {_py_float(leg.factor)}, {bool(leg.factor > 0)!r}, '')")
        if not has_rows:
            self.emit("    return ()")
        self.emit("")

    def prepare_direct_formulas(self, operations):
        self.written_slots = {
            slot.index for op in operations
            for updates in op.model.updates.values() for slot in updates
        }
        capacities = set()
        for family in (
            "limits", "natural_flow", "measurement_forward_remaining",
            "measurement_reverse_remaining", "account_out_remaining", "account_in_remaining",
        ):
            capacities.update(getattr(self.state_layout, family, {}).values())
        self.capacity_proofs = {slot: set() for slot in capacities}
        for op in operations:
            written = {slot for updates in op.model.updates.values() for slot in updates}
            for slot in written & self.capacity_proofs.keys():
                proof = _capacity_proof(op.model, slot)
                if proof is None or not all(self.immutable(c) for c in proof):
                    del self.capacity_proofs[slot]
                else:
                    self.capacity_proofs[slot].update(proof)
        self.direct_inputs = {}

    def immutable(self, value):
        return not isinstance(value, Slot) or not (
            {value.index, value.source_index} & self.written_slots
        )

    def require_direct_input(self, value, allow_infinity=False, sign=0, tolerance=0.0):
        sign = sign.value if isinstance(sign, SlotSign) else sign
        if not isinstance(value, Slot) or value.constant_value is not None:
            return
        key = (value, sign)
        previous = self.direct_inputs.get(key, (True, tolerance))
        self.direct_inputs[key] = (previous[0] and allow_infinity, min(previous[1], tolerance))
        if value.source_index is not None:
            source = self.slots_by_index[value.source_index]
            source_sign = sign * (1 if value.source_factor >= 0 else -1)
            self.require_direct_input(source, sign=source_sign)

    def direct_bounds(self, operation):
        model, name = operation.model, operation.name
        variable = model.variables[name]
        objective = scalar_expr(model.rule.coefficients[name])
        if (scalar_expr(variable.lower) != Constant(0.0)
                or not self.immutable(variable.lower)
                or not self.immutable(model.rule.coefficients[name])
                or not isinstance(objective, Constant)
                or not math.isfinite(objective.value) or objective.value <= 0):
            return None
        inputs, bounds = [], []
        if variable.upper is not None:
            upper = scalar_expr(variable.upper)
            if isinstance(upper, Constant) and (math.isnan(upper.value) or upper.value < 0):
                return None
            sign = 1 if self.immutable(variable.upper) or variable.upper in self.capacity_proofs else 0
            inputs.append((variable.upper, True, sign, TOL))
            bounds.append(self.scalar(variable.upper))
        for row in model.constraints:
            coefficient = row.coefficients.get(name, 0.0)
            if not self.immutable(coefficient):
                return None
            for bound, direction in ((row.upper, 1.0), (row.lower, -1.0)):
                if bound is None:
                    continue
                c = scalar_expr(coefficient, direction)
                rhs = scalar_expr(bound, direction)
                if (not possible_signs(c) <= NONNEGATIVE
                        or isinstance(c, Constant) and not math.isfinite(c.value)
                        or isinstance(rhs, Constant) and not _nonnegative(rhs.value)):
                    return None
                can_be_zero = not isinstance(c, Constant) or c.value == 0.0
                if can_be_zero and isinstance(bound, Slot) and bound.constant_value is None:
                    if direction != 1.0 or bound not in self.capacity_proofs:
                        return None
                    inputs.extend(
                        (v, False, v.sign, 0.0) for v in self.capacity_proofs[bound]
                        if isinstance(v, Slot)
                    )
                sign = int(direction) if self.immutable(bound) or bound in self.capacity_proofs else 0
                inputs.append((bound, False, sign, TOL))
                if c == Constant(0.0):
                    continue
                inputs.append((coefficient, False, getattr(coefficient, "sign", 0), 0.0))
                capacity = self.scaled_scalar(bound, direction)
                divisor = self.scaled_scalar(coefficient, direction)
                term = capacity if c == Constant(1.0) else f"({capacity}) / ({divisor})"
                if isinstance(rhs, Constant) and isinstance(c, Constant):
                    term = _py_float(rhs.value / c.value)
                if can_be_zero:
                    term = f"({term} if {divisor} > 0.0 else float('inf'))"
                bounds.append(term)
        bounded_slots = {variable.upper, *(row.upper for row in model.constraints)}
        for slot, coefficient in model.updates.get(name, {}).items():
            if not self.immutable(coefficient):
                return None
            if slot in bounded_slots and _capacity_proof(model, slot) is None:
                return None
            expression = scalar_expr(coefficient)
            if (not (possible_signs(expression) <= NONNEGATIVE or possible_signs(expression) <= NONPOSITIVE)
                    or isinstance(expression, Constant) and not math.isfinite(expression.value)):
                return None
            inputs.append((coefficient, False, getattr(coefficient, "sign", 0), 0.0))
        for value, allow_infinity, sign, tolerance in inputs:
            self.require_direct_input(value, allow_infinity, sign, tolerance)
        return list(dict.fromkeys(bounds)) or ["float('inf')"]

    def emit_direct_validation(self):
        self.emit("def _validate_direct_inputs(state):")
        if self.direct_inputs:
            self.emit("    for index, allow_infinity, sign, tolerance, label in (")
            for (slot, sign), (allow_infinity, tolerance) in sorted(
                    self.direct_inputs.items(), key=lambda item: (item[0][0].index, item[0][1])):
                tol_code = "TOL" if tolerance == TOL else _py_float(tolerance)
                self.emit(f"        ({self.slot_names[slot.index]}, {allow_infinity!r}, {sign}, {tol_code}, {slot.name!r}),")
            self.emit("    ):")
            self.emit("        value = state[index]")
            self.emit("        if isnan(value) or value == float('-inf') or (not allow_infinity and not isfinite(value)):")
            self.emit("            raise SolverError(f'Invalid daily input {label}: {value}')")
            self.emit("        if sign and sign * value < -tolerance:")
            self.emit("            raise SolverError(f'Invalid daily input sign {label}: {value}')")
        self.emit("    return None")
        self.emit("")

    def readable_scalar(self, value: Scalar) -> str:
        if isinstance(value, Slot):
            return value.name
        number = float(value)
        if math.isinf(number):
            return "INF" if number > 0 else "-INF"
        if math.isnan(number):
            return "NAN"
        return repr(number)

    def readable_linear_expression(self, coefficients: dict[str, Scalar]) -> list[str]:
        lines: list[str] = []
        for name, coefficient in coefficients.items():
            if isinstance(coefficient, Slot):
                term = f"({coefficient.name}) * {name}"
                sign = "+"
            else:
                number = float(coefficient)
                if abs(number) <= 1e-15:
                    continue
                magnitude = abs(number)
                term = name if magnitude == 1.0 else f"{magnitude!r} * {name}"
                sign = "+" if number >= 0 else "-"
            if not lines:
                lines.append(f"- {term}" if sign == "-" else term)
            else:
                lines.append(f"{sign} {term}")
        return lines or ["0"]

    def readable_lp_lines(self, model: BlockLP) -> list[str]:
        lines: list[str] = ["Numerical LP fallback", "", "VARIABLES"]
        for name, variable in model.variables.items():
            lower = self.readable_scalar(variable.lower)
            if variable.upper is None:
                lines.append(f"    {name} >= {lower}")
            else:
                upper = self.readable_scalar(variable.upper)
                lines.append(f"    {lower} <= {name} <= {upper}")
        lines.extend(["", "ALLOCATION RULE"])
        if isinstance(model.rule, Maximize):
            lines.append("    MAXIMIZE")
            for term in self.readable_linear_expression(model.rule.coefficients):
                lines.append(f"        {term}")
        elif isinstance(model.rule, Proportional):
            lines.append("    PROPORTIONAL")
            for name, reference in model.rule.reference_cfs.items():
                lines.append(f"        {name}: reference_cfs = {self.readable_scalar(reference)}")
        else:
            lines.append(f"    {model.rule!r}")
        lines.extend(["", "CONSTRAINTS"])
        if not model.constraints:
            lines.append("    (none)")
        for constraint in model.constraints:
            lines.append(f"    {constraint.name}:")
            expression = self.readable_linear_expression(constraint.coefficients)
            lower = None if constraint.lower is None else self.readable_scalar(constraint.lower)
            upper = None if constraint.upper is None else self.readable_scalar(constraint.upper)
            if lower is not None:
                lines.append(f"        {lower} <=")
            for term in expression:
                lines.append(f"        {term}")
            if upper is not None:
                lines.append(f"        <= {upper}")
        lines.extend(["", "COMMITTED STATE UPDATES"])
        if not model.updates:
            lines.append("    (none)")
        for variable_name, updates in model.updates.items():
            lines.append(f"    {variable_name}:")
            if not updates:
                lines.append("        (none)")
                continue
            for slot, coefficient in updates.items():
                lines.append(f"        {slot.name} += ({self.readable_scalar(coefficient)}) * {variable_name}")
        return lines

    def emit_commented_lp(self, model: BlockLP):
        for line in self.readable_lp_lines(model):
            escaped = line.encode("unicode_escape").decode("ascii")
            self.emit("#" if not escaped else f"# {escaped}")


    def emit_lp_binding(self, model, name):
        self.needs_lp = True
        self.emit(f"def {name}_rows(state):")
        self.emit("    bounds = {")
        for var, spec in model.variables.items():
            self.emit(f"        {var!r}: ({self.scalar(spec.lower)}, {self.optional_scalar(spec.upper)}),")
        self.emit("    }")
        self.emit("    constraints = [")
        for row in model.constraints:
            coeff = ", ".join(f"{k!r}: {self.scalar(v)}" for k, v in row.coefficients.items())
            lower, upper = self.optional_scalar(row.lower), self.optional_scalar(row.upper)
            if isinstance(row.lower, Slot) and row.lower == row.upper and row.lower.index in self.group_slots:
                # Keep the running reservation during proportional allocation.
                # HiGHS can reject its equality for a sub-tolerance remainder.
                lower = upper = f"(0.0 if abs({lower}) <= TOL else {lower})"
            self.emit(f"        ({row.name!r}, {{{coeff}}}, {lower}, {upper}),")
        self.emit("    ]")
        self.emit("    return bounds, constraints")
        self.emit("")

    def emit_lp_execution(self, model, name):
        self.emit_lp_binding(model, name)
        commit = self.emit_commit_function(model, name + "_commit")
        self.emit(f"def {name}(state):")
        if isinstance(model.rule, Maximize):
            weights = ", ".join(f"{k!r}: {self.scalar(v)}" for k, v in model.rule.coefficients.items())
            self.emit(f"    weights = {{{weights}}}")
            self.emit(f"    bounds, rows = {name}_rows(state)")
            self.emit("    solution = _solve_lp(bounds, rows, weights=weights)")
            self.emit("    increments = {k: checked_nonnegative_increment(v) for k, v in zip(bounds, solution) if k in weights}")
            self.emit(f"    {commit}(state, increments)")
            self.emit("    return 1")
        else:
            refs = ", ".join(f"{k!r}: {self.scalar(v)}" for k, v in model.rule.reference_cfs.items())
            self.emit("    def maximum(state, factors):")
            self.emit(f"        x = _solve_lp(*{name}_rows(state), proportions=factors)")
            self.emit("        return max(0.0, x[-1]), 1")
            self.emit("    def blockers(state, active):")
            self.emit(f"        return _structural_blockers(*{name}_rows(state), active)")
            self.emit(f"    return _allocate_proportionally(state, {{{refs}}}, maximum, {commit}, blockers, sum_shares=sum)")
        self.emit("")

    def emit_commit_function(self, model: BlockLP, function_name: str) -> str:
        for updates, existing_name in self.commit_functions:
            if updates == model.updates:
                return existing_name
        self.commit_functions.append((model.updates, function_name))
        self.emit(f"def {function_name}(state, increments):")
        self.emit_commit(model, {name: f"increments.get({name!r}, 0.0)" for name in model.updates})
        self.emit("    return None")
        self.emit("")
        return function_name

    def emit_commit(self, model: BlockLP, increments: dict[str, str], indent="    "):
        terms: dict[int, list[str]] = {}
        reads = set()
        for name, increment in increments.items():
            for slot, coefficient in model.updates.get(name, {}).items():
                term = self.product(coefficient, increment)
                if term == "0.0":
                    continue
                terms.setdefault(slot.index, []).append(term)
                if isinstance(coefficient, Slot) and coefficient.constant_value is None:
                    reads.add(coefficient.index)
        snapshot = bool(reads.intersection(terms))
        for index in sorted(terms):
            expression = " + ".join(terms[index])
            target = f"_change_{index} =" if snapshot else f"state[{self.slot_names[index]}] +="
            self.emit(f"{indent}{target} {expression}")
        if snapshot:
            for index in sorted(terms):
                self.emit(f"{indent}state[{self.slot_names[index]}] += _change_{index}")
        # An exhausted capacity can be slightly negative after an LP-backed
        # increment. Normalize the capacity used by later blocks.
        for index in sorted(self.capacity_slots.intersection(terms)):
            capacity = f"state[{self.slot_names[index]}]"
            self.emit(f"{indent}if -CAPACITY_TOL <= {capacity} < 0.0:")
            self.emit(f"{indent}    {capacity} = 0.0")

    def emit_direct(self, operation: DirectCalculationKernel, function_name: str):
        bounds = self.direct_bounds(operation)
        if bounds is None:
            self.needs_interval = True
            name = operation.name
            model = operation.model
            var = model.variables[name]
            self.emit(f"def {function_name}(state):")
            self.emit("    rows = [")
            for row in model.constraints:
                c = self.scalar(row.coefficients.get(name, 0.0))
                self.emit(f"        ({row.name!r}, {c}, {self.optional_scalar(row.lower)}, {self.optional_scalar(row.upper)}),")
            self.emit("    ]")
            self.emit(f"    amount = _scalar_interval({name!r}, {self.scalar(var.lower)}, {self.optional_scalar(var.upper)}, {self.scalar(model.rule.coefficients[name])}, rows)")
            self.emit_commit(model, {name: "amount"})
            self.emit("    return 0")
            self.emit("")
            return
        self.emit(f"def {function_name}(state):")
        self.emit(f"    # Direct formula for {operation.name!r}")
        if len(bounds) == 1:
            self.emit(f"    amount = {bounds[0]}")
        else:
            self.emit("    amount = min(")
            for bound in bounds:
                self.emit(f"        {bound},")
            self.emit("    )")
        self.emit("    amount = checked_nonnegative_increment(amount)")
        for slot, coefficient in operation.model.updates.get(operation.name, {}).items():
            expression = scalar_expr(coefficient)
            if expression == Constant(0.0):
                continue
            negative = possible_signs(expression) <= NONPOSITIVE
            magnitude = self.scaled_scalar(coefficient, -1.0 if negative else 1.0)
            change = "amount" if magnitude == "1.0" else f"({magnitude}) * amount"
            self.emit(f"    state[{self.slot_names[slot.index]}] {'-=' if negative else '+='} {change}")
        self.emit("    return 0")
        self.emit("")

    def emit_proportional(self, operation: ProportionalCalculationKernel, function_name: str, fallback_name: str):
        model = operation.model
        if not isinstance(model.rule, Proportional):
            raise TypeError("ProportionalCalculationKernel requires a Proportional allocation rule")
        targets = tuple(operation.targets)
        common_name = function_name + "_common_increment"
        self.emit(f"def {common_name}(state, factors, allow_unbounded=False):")
        self.emit("    _upper = float('inf')")
        for name in targets:
            variable = model.variables[name]
            if variable.upper is not None:
                self.emit(f"    if {name!r} in factors:")
                self.emit(f"        _vu = {self.scalar(variable.upper)}")
                self.emit("        if isnan(_vu) or _vu < -TOL: raise SolverError('Invalid proportional variable bound')")
                self.emit(f"        _upper = min(_upper, max(0.0, _vu) / factors[{name!r}])")
        for index, constraint in enumerate(model.constraints):
            if constraint.upper is None:
                continue
            pieces = [
                self.product(constraint.coefficients[name], f"factors.get({name!r}, 0.0)")
                for name in targets
                if name in constraint.coefficients
            ]
            consumption = " + ".join(piece for piece in pieces if piece != "0.0") or "0.0"
            self.emit(f"    _capacity_{index} = {self.scalar(constraint.upper)}  # {constraint.name!r}")
            self.emit(f"    if _capacity_{index} < -TOL: raise SolverError({('Negative remaining capacity: ' + constraint.name)!r})")
            if consumption != "0.0":
                self.emit(f"    _use_{index} = {consumption}")
                self.emit(f"    if _use_{index} > 1e-15:")
                self.emit(f"        _upper = min(_upper, max(0.0, _capacity_{index}) / _use_{index})")
        self.emit("    if not allow_unbounded and not isfinite(_upper): raise SolverError('Unbounded proportional increment')")
        self.emit("    if _upper < -TOL: raise SolverError('Infeasible proportional increment')")
        self.emit("    return max(0.0, _upper), 0")
        self.emit("")

        blockers_name = function_name + "_blocked_members"
        self.emit(f"def {blockers_name}(state, active):")
        self.emit("    _blocked = []")
        for name in targets:
            variable = model.variables[name]
            self.emit(f"    if {name!r} in active:")
            if variable.upper is None:
                self.emit("        _upper = float('inf')")
            else:
                self.emit(f"        _upper = {self.scalar(variable.upper)}")
                self.emit("        if isnan(_upper) or _upper < -TOL: raise SolverError('Invalid proportional variable bound')")
                self.emit("        _upper = max(0.0, _upper)")
            for constraint in model.constraints:
                if constraint.upper is None or name not in constraint.coefficients:
                    continue
                self.emit(f"        _coefficient = {self.scalar(constraint.coefficients[name])}")
                self.emit("        if _coefficient > 1e-15:")
                self.emit(f"            _capacity = {self.scalar(constraint.upper)}")
                self.emit(f"            if _capacity < -TOL: raise SolverError({('Negative remaining capacity: ' + constraint.name)!r})")
                self.emit("            _upper = min(_upper, max(0.0, _capacity) / _coefficient)")
            self.emit("        if _upper <= TOL:")
            self.emit(f"            _blocked.append({name!r})")
        self.emit("    return _blocked")
        self.emit("")
        commit_name = self.emit_commit_function(model, function_name + "_commit")

        seen_guard = set()
        guards = []
        for constraint in model.constraints:
            for coefficient in constraint.coefficients.values():
                if isinstance(coefficient, Slot) and coefficient.index not in seen_guard:
                    seen_guard.add(coefficient.index)
                    if coefficient.sign == SlotSign.ANY:
                        guards.append(coefficient)
        if guards:
            self.emit_lp_execution(model, fallback_name)
        self.emit(f"def {function_name}(state):")
        self.emit(f"    # Analytical proportional water filling for {list(targets)!r}")
        for slot in guards:
            self.emit(f"    if {self.scalar(slot)} < -TOL:")
            self.emit(f"        return {fallback_name}(state)")
        refs = ", ".join(f"{name!r}: {self.scalar(model.rule.reference_cfs[name])}" for name in targets)
        self.emit(f"    _references = {{{refs}}}")
        self.emit(f"    return _allocate_proportionally(state, _references, {common_name}, {commit_name}, {blockers_name})")
        self.emit("")

    def emit_expression(self, operation: ExpressionKernel, function_name: str, fallback_name: str):
        """Embed the expression's statements and own its runtime LP callback."""
        model = operation.model
        self.emit_commented_lp(model)
        self.emit_lp_binding(model, fallback_name)
        maximum_name = function_name + "_maximum_expression"
        context = EmissionContext(
            temporary_prefix="_expression",
            helper_names={"solve_lp": "_objective"},
        )
        value = context.reference(operation.expression)
        self.expression_helpers.update(context.required_helpers - {"solve_lp"})
        self.emit(f"def {maximum_name}(state, factors, calls):")
        self.emit("    def _objective(bounds, rows, *, weights=None, proportions=None):")
        self.emit("        # Bind the original model to preserve reservation tolerances.")
        self.emit(f"        bounds, rows = {fallback_name}_rows(state)")
        self.emit("        if proportions is not None and len(proportions) == 1:")
        self.emit("            _name, _factor = next(iter(proportions.items()))")
        self.emit("            if _factor == 1.0:")
        self.emit("                weights, proportions = {_name: 1.0}, None")
        self.emit("        calls[0] += 1")
        self.emit("        solution = _solve_lp(bounds, rows, weights=weights, proportions=proportions)")
        self.emit("        if proportions is not None:")
        self.emit("            return float(solution[-1])")
        self.emit("        return sum(weights.get(name, 0.0) * amount for name, amount in zip(bounds, solution))")
        for line in context.lines:
            self.emit("    " + line)
        self.emit(f"    return {value}")
        self.emit("")
        scalar_name = function_name + "_scalar_maximum"
        self.emit(f"def {scalar_name}(state, factors):")
        self.emit("    calls = [0]")
        self.emit("    try:")
        self.emit(f"        return {maximum_name}(state, factors, calls), calls[0]")
        self.emit("    except (ValueError, ArithmeticError):")
        self.emit("        pass")
        self.emit("    if len(factors) == 1 and next(iter(factors.values())) == 1.0:")
        self.emit("        _name = next(iter(factors))")
        self.emit(f"        _result = _solve_lp(*{fallback_name}_rows(state), weights={{_name: 1.0}})")
        self.emit(f"        _index = {dict(zip(model.variables, range(len(model.variables))))!r}[_name]")
        self.emit("        return max(0.0, float(_result[_index])), calls[0] + 1")
        self.emit(f"    _result = _solve_lp(*{fallback_name}_rows(state), proportions=factors)")
        self.emit("    return max(0.0, float(_result[-1])), calls[0] + 1")
        self.emit("")
        commit_name = self.emit_commit_function(model, function_name + "_commit")
        if isinstance(model.rule, Proportional):
            blockers_name = function_name + "_structural_blockers"
            self.emit(f"def {blockers_name}(state, active):")
            self.emit(f"    return _structural_blockers(*{fallback_name}_rows(state), active)")
            self.emit("")
        self.emit(f"def {function_name}(state):")
        if isinstance(model.rule, Maximize):
            name = next(iter(model.rule.coefficients))
            self.emit(f"    _allocation, _calls = {scalar_name}(state, {{{name!r}: 1.0}})")
            self.emit(f"    {commit_name}(state, {{{name!r}: _allocation}})")
            self.emit("    return _calls")
        else:
            refs = ", ".join(f"{name!r}: {self.scalar(model.rule.reference_cfs[name])}" for name in operation.targets)
            self.emit(f"    return _allocate_proportionally(state, {{{refs}}}, {scalar_name}, {commit_name}, {blockers_name})")
        self.emit("")

    def emit_expression_helpers(self):
        for name in sorted(self.expression_helpers):
            self.emit(getsource(EXPRESSION_HELPERS[name]))
            self.emit("")

    def _flow_tag(self, flow_id: str) -> str:
        return self.flow_tags[flow_id]

    def _zone_tag(self, zone_id: str) -> str:
        return self.zone_tags[zone_id]

    def _loss_factor_slot(self, flow_id: str, endpoint: str) -> str:
        slots = self.state_layout.loss_from_delivery if endpoint == "from" else self.state_layout.loss_to_delivery
        return self.slot_names[slots[flow_id].index]

    def _route_name(self, zone_id: str) -> str:
        return f"_nf_selected_outflow_{self._zone_tag(zone_id)}"

    def _routing_coeff_name(self, zone_id: str) -> str:
        return f"_nf_routing_coefficients_from_{self._zone_tag(zone_id)}"

    def _adjust_remaining_name(self, zone_id: str) -> str:
        return f"_nf_adjust_remaining_from_{self._zone_tag(zone_id)}"

    def _calculated_losses_name(self, zone_id: str) -> str:
        return f"_nf_calculated_endpoint_losses_{self._zone_tag(zone_id)}"

    def emit_nf_propagation_step(self, zone_id: str, indent: str, route: str):
        layout = self.state_layout
        source = self.slot_names[layout.natural_at_zone[zone_id].index]
        for index, flow in enumerate(self.nf_ops.routes.get(zone_id, ())):
            branch = "if" if index == 0 else "elif"
            destination = self.slot_names[layout.natural_at_zone[flow.to_zone].index]
            natural = self.slot_names[layout.flow_natural[flow.id].index]
            from_factor = self._loss_factor_slot(flow.id, "from")
            to_factor = self._loss_factor_slot(flow.id, "to")
            self.emit(f"{indent}{branch} {route} == {flow.id!r}:")
            self.emit(f"{indent}    _source = state[{source}]")
            if not flow.bidirectional:
                self.emit(f"{indent}    _source = max(0.0, _source)")
            self.emit(f"{indent}    _value = _deliver(state, {from_factor}, _source)")
            self.emit(f"{indent}    state[{natural}] = _value")
            self.emit(f"{indent}    state[{destination}] += _deliver(state, {to_factor}, _value)")

    def emit_nf_endpoint_effect(self, flow, indent: str, boundary: bool = False):
        graph = self.checked.graph
        from_stream = graph.get_zone_by_id(flow.from_zone).type == ZoneTypes.STREAM
        to_stream = graph.get_zone_by_id(flow.to_zone).type == ZoneTypes.STREAM
        from_factor = self._loss_factor_slot(flow.id, "from")
        to_factor = self._loss_factor_slot(flow.id, "to")
        self.emit(indent + "if abs(_value) > NF_TOL:")
        self.emit(indent + "    if _value > 0:")
        if to_stream:
            target = self.slot_names[self.state_layout.natural_at_zone[flow.to_zone].index]
            self.emit(indent + f"        state[{target}] += _deliver(state, {to_factor}, _value)")
        if from_stream and not boundary:
            source = self.slot_names[self.state_layout.natural_at_zone[flow.from_zone].index]
            self.emit(indent + f"        state[{source}] -= _required_inflow(state, {from_factor}, _value)")
        if not to_stream and (not from_stream or boundary):
            self.emit(indent + "        pass")
        self.emit(indent + "    else:")
        if from_stream:
            source = self.slot_names[self.state_layout.natural_at_zone[flow.from_zone].index]
            self.emit(indent + f"        state[{source}] += _deliver(state, {from_factor}, -_value)")
        if to_stream and not boundary:
            target = self.slot_names[self.state_layout.natural_at_zone[flow.to_zone].index]
            self.emit(indent + f"        state[{target}] -= _required_inflow(state, {to_factor}, -_value)")
        if not from_stream and (not to_stream or boundary):
            self.emit(indent + "        pass")

    def emit_loss_transform_functions(self):
        self.emit("# " + "=" * 76)
        self.emit("# ENDPOINT LOSS TRANSFORMS")
        self.emit("# " + "=" * 76)
        self.emit("""
def _deliver(state, factor_slot, value):
    factor = state[factor_slot]
    if not isfinite(factor) or factor < -TOL:
        raise SolverError(f'Invalid delivery factor for slot {factor_slot}')
    if abs(value) <= NF_TOL:
        return 0.0
    return value * max(0.0, factor)


def _required_inflow(state, factor_slot, remaining):
    factor = state[factor_slot]
    if not isfinite(factor) or factor < -TOL:
        raise SolverError(f'Invalid delivery factor for slot {factor_slot}')
    if abs(remaining) <= NF_TOL:
        return 0.0
    if factor <= TOL:
        raise SolverError(f'Cannot invert zero-delivery loss for slot {factor_slot}')
    return remaining / factor
""".strip())
        self.emit("")

    def emit_nf_route_selectors(self):
        layout = self.state_layout
        for zone_id, candidates in self.nf_ops.routes.items():
            fn = self._route_name(zone_id)
            self.emit(f"def {fn}(state):")
            self.emit("    _selected = None")
            for flow in candidates:
                active_slot = layout.boundary_natural_active.get(flow.id)
                condition = "True" if active_slot is None else f"state[{self.slot_names[active_slot.index]}] < 0.5"
                self.emit(f"    if {condition}:  # {flow.id!r}")
                self.emit("        if _selected is not None:")
                self.emit(f"            raise SolverError({('Natural flow at zone ' + zone_id + ' has multiple calculated outflows')!r})")
                self.emit(f"        _selected = {flow.id!r}")
            self.emit("    return _selected")
            self.emit("")

    def emit_nf_calculated_loss_functions(self):
        layout = self.state_layout
        graph = self.checked.graph
        loss_zones = set()
        for flow in graph.interzone_flows:
            if flow.natural_flow_mode != NaturalFlowMode.CALCULATED:
                continue
            if graph.get_zone_by_id(flow.from_zone).type == ZoneTypes.SYSTEM_GAIN_LOSS and graph.get_zone_by_id(flow.to_zone).type == ZoneTypes.STREAM:
                loss_zones.add(flow.to_zone)
            elif graph.get_zone_by_id(flow.from_zone).type == ZoneTypes.STREAM and graph.get_zone_by_id(flow.to_zone).type == ZoneTypes.SYSTEM_GAIN_LOSS:
                loss_zones.add(flow.from_zone)
        for zone_id in layout.natural_flow:
            if zone_id not in loss_zones:
                continue
            fn = self._calculated_losses_name(zone_id)
            self.emit(f"def {fn}(state):")
            self.emit("    _total_loss = 0.0")
            for flow in graph.get_zone_inflows(zone_id):
                measured = self.slot_names[layout.measurements[flow.id].index]
                factor_slot = self._loss_factor_slot(flow.id, "to")
                tag = self._flow_tag(flow.id)
                self.emit(f"    _measured_{tag} = state[{measured}]")
                self.emit(f"    if _measured_{tag} >= 0:")
                self.emit(f"        _remaining = _deliver(state, {factor_slot}, _measured_{tag})")
                self.emit(f"        _total_loss += _measured_{tag} - _remaining")
                self.emit("    else:")
                self.emit(f"        _before = _required_inflow(state, {factor_slot}, -_measured_{tag})")
                self.emit(f"        _total_loss += _before + _measured_{tag}")
            for flow in graph.get_zone_outflows(zone_id):
                measured = self.slot_names[layout.measurements[flow.id].index]
                factor_slot = self._loss_factor_slot(flow.id, "from")
                tag = self._flow_tag(flow.id)
                self.emit(f"    _measured_{tag} = state[{measured}]")
                self.emit(f"    if _measured_{tag} >= 0:")
                self.emit(f"        _before = _required_inflow(state, {factor_slot}, _measured_{tag})")
                self.emit(f"        _total_loss += _before - _measured_{tag}")
                self.emit("    else:")
                self.emit(f"        _remaining = _deliver(state, {factor_slot}, -_measured_{tag})")
                self.emit(f"        _total_loss += -_measured_{tag} - _remaining")
            self.emit("    return _total_loss")
            self.emit("")

    def emit_nf_routing_coefficient_functions(self):
        layout = self.state_layout
        candidates_by_zone = self.nf_ops.routes
        stream_zones = tuple(layout.natural_flow)
        graph = self.checked.graph
        needed = {source for source, _ in layout.nf_coefficients}
        needed.update(spill.receiving_zone for spill in self.spill_ops)
        needed.update(
            graph.get_flow_by_id(flow_id).to_zone
            for flow_id in layout.boundary_natural_flow
            if graph.get_zone_by_id(graph.get_flow_by_id(flow_id).to_zone).type == ZoneTypes.STREAM
        )
        for source in stream_zones:
            if source not in needed:
                continue
            fn = self._routing_coeff_name(source)
            self.emit(f"def {fn}(state):")
            self.emit(f"    _coefficients = {{{source!r}: 1.0}}")
            self.emit("    _factor = 1.0")
            self.emit(f"    _zone = {source!r}")
            self.emit("    _visited = set()")
            self.emit("    while True:")
            self.emit("        if _zone in _visited:")
            self.emit("            raise SolverError('Calculated natural-flow routes contain a cycle')")
            self.emit("        _visited.add(_zone)")
            for i, zone_id in enumerate(stream_zones):
                prefix = "if" if i == 0 else "elif"
                candidates = candidates_by_zone.get(zone_id, [])
                self.emit(f"        {prefix} _zone == {zone_id!r}:")
                if not candidates:
                    self.emit("            break")
                    continue
                self.emit(f"            _flow = {self._route_name(zone_id)}(state)")
                self.emit("            if _flow is None:")
                self.emit("                break")
                for j, flow in enumerate(candidates):
                    branch = "if" if j == 0 else "elif"
                    from_factor = layout.loss_from_delivery[flow.id]
                    to_factor = layout.loss_to_delivery[flow.id]
                    self.emit(f"            {branch} _flow == {flow.id!r}:")
                    self.emit(
                        f"                _factor *= state[{self.slot_names[from_factor.index]}] * state[{self.slot_names[to_factor.index]}]"
                    )
                    self.emit(f"                _zone = {flow.to_zone!r}")
                self.emit("            if _factor <= NF_TOL:")
                self.emit("                break")
                self.emit("            _coefficients[_zone] = _factor")
            self.emit("        else:")
            self.emit("            break")
            self.emit("    return _coefficients")
            self.emit("")

            adjust = self._adjust_remaining_name(source)
            self.emit(f"def {adjust}(state, amount):")
            self.emit("    if abs(amount) <= NF_TOL:")
            self.emit("        return")
            self.emit(f"    _coefficients = {fn}(state)")
            for zone_id, remaining_slot in layout.natural_flow.items():
                self.emit(f"    _coefficient = _coefficients.get({zone_id!r}, 0.0)")
                self.emit("    if _coefficient:")
                self.emit(f"        state[{self.slot_names[remaining_slot.index]}] += amount * _coefficient")
                self.emit(f"        if abs(state[{self.slot_names[remaining_slot.index]}]) <= NF_TOL:")
                self.emit(f"            state[{self.slot_names[remaining_slot.index]}] = 0.0")
            self.emit("")

    def emit_nf_initialization(self):
        layout = self.state_layout
        graph = self.checked.graph
        self.emit("# " + "=" * 76)
        self.emit("# NATURAL-FLOW INITIALIZATION")
        self.emit("# " + "=" * 76)
        self.emit("def _initialize_natural_flow(state):")
        for slot in layout.natural_at_zone.values():
            self.emit(f"    state[{self.slot_names[slot.index]}] = 0.0")
        for slot in layout.natural_flow.values():
            self.emit(f"    state[{self.slot_names[slot.index]}] = 0.0")
        for slot in layout.flow_natural.values():
            self.emit(f"    state[{self.slot_names[slot.index]}] = 0.0")
        for positive, negative in layout.nf_coefficients.values():
            self.emit(f"    state[{self.slot_names[positive.index]}] = 0.0")
            self.emit(f"    state[{self.slot_names[negative.index]}] = 0.0")
        for positive, negative in layout.transaction_nf_coefficients.values():
            self.emit(f"    state[{self.slot_names[positive.index]}] = 0.0")
            self.emit(f"    state[{self.slot_names[negative.index]}] = 0.0")

        self.emit("")
        sources = sorted({source for source, _ in layout.nf_coefficients})
        for source in sources:
            self.emit(f"    _coefficients = {self._routing_coeff_name(source)}(state)")
            for zone_id in layout.natural_flow:
                pair = layout.nf_coefficients.get((source, zone_id))
                if pair is None:
                    continue
                positive, negative = pair
                self.emit(f"    _value = _coefficients.get({zone_id!r}, 0.0)")
                self.emit(f"    state[{self.slot_names[positive.index]}] = _value")
                self.emit(f"    state[{self.slot_names[negative.index]}] = -_value")

        self.emit("")
        for name, transaction in layout.transactions.items():
            if not isinstance(transaction, PathTrxn):
                continue
            source = self.checked.schedule.get_nf_zone_id(transaction)
            if source is None:
                continue
            path = self.checked.schedule.ordered_paths[name]
            if not path:
                continue
            item = path[0]
            if item.loss_before >= 1.0:
                self.emit(f"    raise SolverError({('First path loss leaves no deliverable flow for ' + name)!r})")
                continue
            endpoint = "from" if item.factor > 0 else "to"
            factor_slot = self._loss_factor_slot(item.flow_id, endpoint)
            before_factor = 1.0 - float(item.loss_before)
            self.emit(
                f"    _source_per_anchor = _required_inflow(state, {factor_slot}, {_py_float(abs(float(item.factor)) / before_factor)})  # {name!r}"
            )
            for zone_id in layout.natural_flow:
                pair = layout.transaction_nf_coefficients.get((name, zone_id))
                if pair is None:
                    continue
                positive, negative = pair
                route = layout.nf_coefficients[source, zone_id][0]
                self.emit(f"    _value = _source_per_anchor * state[{self.slot_names[route.index]}]")
                self.emit(f"    state[{self.slot_names[positive.index]}] = _value")
                self.emit(f"    state[{self.slot_names[negative.index]}] = -_value")

        self.emit("")
        for flow in graph.interzone_flows:
            active = layout.boundary_natural_active.get(flow.id)
            boundary = layout.boundary_natural_flow.get(flow.id)
            from_type = graph.get_zone_by_id(flow.from_zone).type
            to_type = graph.get_zone_by_id(flow.to_zone).type
            is_system_calculated = (
                flow.natural_flow_mode == NaturalFlowMode.CALCULATED
                and {from_type, to_type} == {ZoneTypes.STREAM, ZoneTypes.SYSTEM_GAIN_LOSS}
            )
            if active is not None:
                self.emit(f"    if state[{self.slot_names[active.index]}] >= 0.5:  # boundary {flow.id!r}")
                self.emit(f"        _value = state[{self.slot_names[boundary.index]}]")
                self.emit(f"        state[{self.slot_names[layout.flow_natural[flow.id].index]}] = _value")
                self.emit_nf_endpoint_effect(flow, "        ", boundary=True)
                if is_system_calculated:
                    self.emit("    else:")
                    indent = "        "
                else:
                    continue
            elif is_system_calculated:
                indent = "    "
            else:
                continue

            measured_slot = layout.measurements[flow.id]
            if from_type == ZoneTypes.SYSTEM_GAIN_LOSS and to_type == ZoneTypes.STREAM:
                expression = f"state[{self.slot_names[measured_slot.index]}] + {self._calculated_losses_name(flow.to_zone)}(state)"
            elif from_type == ZoneTypes.STREAM and to_type == ZoneTypes.SYSTEM_GAIN_LOSS:
                expression = f"state[{self.slot_names[measured_slot.index]}] - {self._calculated_losses_name(flow.from_zone)}(state)"
            else:
                continue
            self.emit(indent + f"_value = {expression}")
            if not flow.bidirectional:
                self.emit(indent + "_value = max(0.0, _value)")
            self.emit(indent + f"state[{self.slot_names[layout.flow_natural[flow.id].index]}] = _value")
            self.emit_nf_endpoint_effect(flow, indent)

        self.emit("")
        for flow in graph.interzone_flows:
            specified = layout.specified_natural_flow.get(flow.id)
            if specified is None:
                continue
            active = layout.boundary_natural_active.get(flow.id)
            if active is not None:
                self.emit(f"    if state[{self.slot_names[active.index]}] < 0.5:")
                indent = "        "
            else:
                indent = "    "
            self.emit(indent + f"_value = state[{self.slot_names[specified.index]}]")
            if not flow.bidirectional:
                self.emit(indent + "if _value < -TOL:")
                self.emit(indent + f"    raise SolverError({('Specified natural flow cannot be negative for ' + flow.id)!r})")
            self.emit(indent + f"state[{self.slot_names[layout.flow_natural[flow.id].index]}] = _value")
            self.emit_nf_endpoint_effect(flow, indent)

        self.emit("")
        candidates_by_zone = self.nf_ops.routes
        order = self.nf_ops.stream_order
        if order is not None:
            for zone_id in order:
                if zone_id not in candidates_by_zone:
                    continue
                source = self.slot_names[layout.natural_at_zone[zone_id].index]
                self.emit(f"    if abs(state[{source}]) > NF_TOL:  # {zone_id!r}")
                self.emit(f"        _flow = {self._route_name(zone_id)}(state)")
                self.emit_nf_propagation_step(zone_id, "        ", "_flow")
        else:
            zones = tuple(layout.natural_at_zone)
            self.emit(f"    _incoming = {dict.fromkeys(zones, 0)!r}")
            self.emit("    _routes = {}")
            for zone_id, candidates in candidates_by_zone.items():
                self.emit(f"    _routes[{zone_id!r}] = {self._route_name(zone_id)}(state)")
                for flow in candidates:
                    self.emit(f"    if _routes[{zone_id!r}] == {flow.id!r}:")
                    self.emit(f"        _incoming[{flow.to_zone!r}] += 1")
            self.emit("    _ready = [zone for zone, count in _incoming.items() if count == 0]")
            self.emit("    _processed = 0")
            self.emit("    while _ready:")
            self.emit("        _zone = _ready.pop()")
            self.emit("        _processed += 1")
            for index, zone_id in enumerate(zones):
                branch = "if" if index == 0 else "elif"
                self.emit(f"        {branch} _zone == {zone_id!r}:")
                if zone_id not in candidates_by_zone:
                    self.emit("            pass")
                    continue
                source = self.slot_names[layout.natural_at_zone[zone_id].index]
                self.emit(f"            _flow = _routes[{zone_id!r}]")
                self.emit(f"            if abs(state[{source}]) > NF_TOL:")
                self.emit_nf_propagation_step(zone_id, "                ", "_flow")
                for flow in candidates_by_zone[zone_id]:
                    self.emit(f"            if _flow == {flow.id!r}:")
                    self.emit(f"                _incoming[{flow.to_zone!r}] -= 1")
                    self.emit(f"                if _incoming[{flow.to_zone!r}] == 0:")
                    self.emit(f"                    _ready.append({flow.to_zone!r})")
            self.emit("    if _processed != len(_incoming):")
            self.emit("        raise SolverError('Calculated natural-flow routes contain a cycle')")

        self.emit("")
        for zone_id, natural_slot in layout.natural_at_zone.items():
            remaining_slot = layout.natural_flow[zone_id]
            self.emit(f"    state[{self.slot_names[remaining_slot.index]}] = max(0.0, state[{self.slot_names[natural_slot.index]}])")

        self.emit("")
        for flow_id, boundary in layout.boundary_natural_flow.items():
            flow = graph.get_flow_by_id(flow_id)
            active = layout.boundary_natural_active[flow_id]
            measured = layout.measurements[flow_id]
            self.emit(f"    if state[{self.slot_names[active.index]}] >= 0.5:  # {flow_id!r}")
            self.emit(
                f"        _already_apportioned = state[{self.slot_names[boundary.index]}] - state[{self.slot_names[measured.index]}]"
            )
            self.emit(
                f"        _amount_at_entry = _deliver(state, {self._loss_factor_slot(flow_id, 'to')}, _already_apportioned)"
            )
            if graph.get_zone_by_id(flow.to_zone).type == ZoneTypes.STREAM:
                self.emit(f"        {self._adjust_remaining_name(flow.to_zone)}(state, -_amount_at_entry)")

        for remaining_slot in layout.natural_flow.values():
            self.emit(f"    state[{self.slot_names[remaining_slot.index]}] = max(0.0, state[{self.slot_names[remaining_slot.index]}])")
        self.emit("    return")
        self.emit("")

    def settled_spill_schedule(self, operations):
        """Find storage releases that can be credited before a later priority class."""
        completed = {}
        for i, op in enumerate(operations, start=1):
            model = op.kernel.model
            if not op.normalize_flows and len(model.variables) == len(model.updates) == 1:
                completed[next(iter(model.updates))] = i

        schedule = {}
        for index, spill in enumerate(self.spill_ops):
            if spill.settled_claimants:
                last = max(completed.get(name, len(operations)) for name in spill.settled_claimants)
                if last < len(operations):
                    schedule.setdefault(last, []).append((index, spill))
        return dict(sorted(schedule.items()))

    def emit_spill_credit_function(self, name, spills):
        layout = self.state_layout
        self.emit(f"def {name}(state, releases, whole_day=None):")
        self.emit("    credited = False")
        for i, spill in spills:
            available = self.slot_ref(spill.available)
            sign = spill.factor
            remaining = layout.measurement_forward_remaining if sign > 0 else layout.measurement_reverse_remaining
            capacity = self.slot_ref(remaining[spill.flow_id])
            self.emit(f"    # Reserve the unassigned measured release on {spill.flow_id!r}.")
            self.emit(f"    measured = releases[{i}]")
            self.emit(f"    release = min(measured, {sign} * {available})")
            self.emit(f"    releases[{i}] = max(0.0, release)")
            self.emit("    if release > SPILL_TOL:")
            # Keep the physical residual for slack reporting.
            self.emit(f"        {available} -= {sign} * release")
            self.emit(f"        {capacity} = max(0.0, {capacity} - release)")
            endpoint = "to" if sign > 0 else "from"
            loss = self._loss_factor_slot(spill.flow_id, endpoint)
            adjust = self._adjust_remaining_name(spill.receiving_zone)
            natural = self.slot_ref(layout.flow_natural[spill.flow_id])
            self.emit(f"        already_natural = max(0.0, {sign} * {natural})")
            if sign > 0 and spill.flow_id in layout.boundary_natural_active:
                active = self.slot_ref(layout.boundary_natural_active[spill.flow_id])
                self.emit(f"        if {active} >= 0.5:")
                self.emit("            # A downstream boundary already accounts for the measured residual.")
                self.emit("            already_natural = measured")
            self.emit(f"        credit = _deliver(state, {loss}, max(0.0, release - already_natural))")
            self.emit("        if credit > NF_TOL:")
            self.emit("            credited = True")
            self.emit(f"            {adjust}(state, credit)")
            self.emit("            if whole_day is not None:")
            self.emit(f"                {adjust}(whole_day, credit)")
        self.emit("    return credited")
        self.emit("")

    def allocation_values(self, slots, names, *, state="state"):
        return "[" + ", ".join(f"{state}[{self.slot_names[slots[n].index]}]" for n in names) + "]"

    def terms_expr(self, terms):
        return "{" + ", ".join(f"{i}: {self.scalar(c)}" for i, c in terms.items()) + "}"

    def emit_day_rows(self, phase, rows, counterflows):
        """Bind the phase's resource constraints to its opening state."""
        self.emit(f"def _{phase}_rows(state, current):")
        self.emit("    rows = [")
        for terms, bound, sign in rows:
            self.emit(f"        ({self.terms_expr(terms)}, {self.scalar(bound)}, {sign}),")
        self.emit("    ]")
        for slot, forward, reverse in counterflows:
            measured = self.slot_ref(slot)
            self.emit(f"    if abs({measured}) > TOL:")
            for terms, sign in ((forward, 1), (reverse, -1)):
                self.emit(f"        terms = {self.terms_expr(terms)}")
                self.emit(f"        gross = {sign} * sum(current[i] * c for i, c in terms.items())")
                self.emit(f"        rows.append((terms, max({sign} * {measured}, gross), {sign}))")
        self.emit("    return rows")
        self.emit("")

    def emit_spill_bound_updates(self, schedule, operations, rows):
        """Apply each settled release at the same priority boundary as allocation."""
        layout = self.state_layout
        affected = set(layout.natural_flow.values())
        affected.update(layout.measurement_forward_remaining[spill.flow_id]
                        for spills in schedule.values() for _, spill in spills)
        slots = tuple((i, bound.index) for i, (_, bound, _) in enumerate(rows) if bound in affected)
        self.emit("def _spill_bound_updates(state, releases):")
        self.emit("    state = state.copy()")
        self.emit("    releases = releases.copy()")
        self.emit(f"    changed_rows = {slots!r}")
        self.emit("    updates = []")
        for completed, spills in schedule.items():
            target = next(iter(operations[completed].kernel.model.updates))
            rank = self.checked.schedule.priority_paths[target]
            selected = " or ".join(f"releases[{i}] > SPILL_TOL" for i, _ in spills)
            self.emit(f"    if {selected}:")
            self.emit(f"        _apply_spill_after_{completed}_blocks(state, releases)")
            self.emit(f"        updates.append(({rank!r}, [(row, state[slot]) for row, slot in changed_rows]))")
        self.emit("    return updates")
        self.emit("")

    def emit_priority_check(self, phase, names, *, settled_spill=None, operations=()):
        layout = self.state_layout
        index = {name: i for i, name in enumerate(names)}
        ranks = tuple(self.checked.schedule.priority_paths[name] for name in names)
        groups = tuple(
            (index[name], tuple(index[child.id] for child in layout.transactions[name].children_trxns
                                if child.id in index))
            for name in layout.groups if name in index
        )
        groups = tuple(sorted(groups, key=lambda group: len(ranks[group[0]]), reverse=True))
        rows, flows, counterflows = build_day_rows(self.checked, layout, index, groups)
        self.emit_day_rows(phase, rows, counterflows)
        extra = ", *, completion=False" if phase == "initial" else ""
        if settled_spill:
            self.emit_spill_bound_updates(settled_spill, operations, rows)
            extra += ", initial_releases=None"
        self.emit(f"def _check_{phase}_priority(day, state, final, deferrals=None, releases=None{extra}):")
        self.emit("    import numpy as np")
        self.emit(f"    names = {names!r}")
        self.emit(f"    ranks = {ranks!r}")
        self.emit(f"    groups = {groups!r}")
        self.emit("    tol = 1e-6")
        self.emit(f"    current = np.asarray({self.allocation_values(layout.allocated, names, state='final')})")
        if phase == "initial":
            self.emit("    if completion:")
            self.emit(f"        current -= {self.allocation_values(layout.allocated, names)}")
        self.emit("    invalid = np.flatnonzero(~np.isfinite(current) | (current < -tol))")
        self.emit("    if len(invalid):")
        self.emit("        raise ValueError(f'Invalid priority-check award for {names[invalid[0]]!r} on {day}')")
        self.emit("    np.maximum(current, 0.0, out=current)")
        self.emit("    for parent, children in groups:")
        self.emit("        current[parent] = current[list(children)].sum()")
        self.emit(f"    caps = np.asarray({self.allocation_values(layout.limits, names)})")
        self.emit("    if not np.any(caps > current + tol):")
        self.emit("        return")
        self.emit(f"    refs = np.asarray({self.allocation_values(layout.reference_cfs, names)})")
        self.emit(f"    rows = _{phase}_rows(state, current)")
        if phase == "initial":
            for i, spec in enumerate(self.spill_ops):
                forward, reverse = flows.get(spec.flow_id, ({}, {}))
                if not (forward or reverse):
                    continue
                measured = self.slot_ref(layout.measurements[spec.flow_id])
                sign = spec.factor
                self.emit(f"    terms = {self.terms_expr(forward | reverse)}")
                self.emit(f"    if releases is not None and releases[{i}] > SPILL_TOL:")
                self.emit(f"        assigned = {measured} - {sign} * releases[{i}]")
                self.emit("        rows.extend(((terms, assigned, 1), (terms, -assigned, -1)))")
            self.emit("    if completion:")
            self.emit("        phase = 'counterflow completion'")
            self.emit("    else:")
            self.emit("        phase = 'initial allocation' if releases is None else 'whole-day reallocation'")
        else:
            self.emit("    phase = 'spill replay'")
        limit_slots = tuple(layout.limits[name].index for name in names)
        self.emit(f"    limit_slots = {limit_slots!r}")
        self.emit("    deferred = {rank: [i for i, slot in enumerate(limit_slots) if slot in slots]")
        self.emit("                for rank, slots in (deferrals or {}).items()}")
        if settled_spill:
            self.emit("    updates = _spill_bound_updates(state, initial_releases) if initial_releases is not None else ()")
        self.emit("    _check_priority_day(day, names, ranks, current, caps, refs, groups, rows, tol,")
        bound_updates = ", bound_updates=updates" if settled_spill else ""
        self.emit(f"                        phase=phase, deferred=deferred{bound_updates})")
        self.emit("")

    def emit_spill_replay_driver(self, replay, block_names, names, settled_spill):
        layout = self.state_layout
        extra = ", early_spill" if settled_spill else ""
        self.emit(f"def _replay_spill(state, day, releases, whole_day, opportunities{extra}):")
        if settled_spill:
            self.emit("    if whole_day is not None:")
            for completed in settled_spill:
                self.emit(f"        _apply_spill_after_{completed}_blocks(whole_day, releases)")
        condition = " and not early_spill" if settled_spill else ""
        self.emit(f"    if not _apply_spill_credits(state, releases, whole_day){condition}:")
        self.emit("        return 0")
        self.emit("    lp_solves = 0")
        for group in reversed(layout.groups):
            # The initial allocation can carry a reservation created by an
            # earlier counterflow block. Count the realized child awards.
            awarded = self.slot_ref(layout.allocated[group])
            remaining = self.slot_ref(layout.limits[group])
            children = " + ".join(
                self.slot_ref(layout.allocated[child.id])
                for child in layout.transactions[group].children_trxns
            ) or "0.0"
            self.emit(f"    realized = {children}")
            self.emit(f"    {remaining} = max(0.0, {remaining} + ({awarded} - realized))")
            self.emit(f"    {awarded} = realized")
        self.emit("    # Track only replay increments in the award slots during this pass.")
        self.emit(f"    initial = {self.allocation_values(layout.allocated, names)}")
        for name in names:
            self.emit(f"    {self.slot_ref(layout.allocated[name])} = 0.0")
            if name in layout.groups:
                self.emit(f"    {self.slot_ref(layout.groups[name])} = 0.0")
        self.emit("    opening = state.copy() if whole_day is not None else None")
        self.emit("    deferrals = {} if opening is not None else None")
        self.emit_allocation_blocks(replay, block_names)
        self.emit("    if opening is not None:")
        self.emit("        _check_replay_priority(day, opening, state, deferrals)")
        self.emit("    # Reporting and day-to-day accounting use the combined awards.")
        for i, name in enumerate(names):
            self.emit(f"    {self.slot_ref(layout.allocated[name])} += initial[{i}]")
        self.emit("    if whole_day is not None:")
        self.emit("        try:")
        self.emit("            _check_initial_priority(day, whole_day, state, releases=releases)")
        self.emit("        except AssertionError as opportunity:")
        self.emit("            opportunities.append(str(opportunity))")
        self.emit("    return lp_solves")
        self.emit("")

    def emit_natural_flow_program(self):
        self.emit_loss_transform_functions()
        self.emit_nf_route_selectors()
        self.emit_nf_calculated_loss_functions()
        self.emit_nf_routing_coefficient_functions()
        self.emit_nf_initialization()

    def emit_lp(self, operation: LPKernel, function_name: str):
        self.emit_commented_lp(operation.model)
        self.emit_lp_execution(operation.model, function_name)

    def emit_operation(self, operation, function_name: str, fallback_name: str):
        if isinstance(operation, DirectCalculationKernel):
            self.emit_direct(operation, function_name)
        elif isinstance(operation, ProportionalCalculationKernel):
            self.emit_proportional(operation, function_name, fallback_name)
        elif isinstance(operation, ExpressionKernel):
            self.emit_expression(operation, function_name, fallback_name)
        elif isinstance(operation, LPKernel):
            self.emit_lp(operation, function_name)
        else:
            raise TypeError(f"Unknown compiled operation: {operation!r}")

    def emit_execute_driver(self, lags: tuple[int, ...], has_replay, has_counterflow, has_early_spill):
        self.emit("# " + "=" * 76)
        self.emit("# SIMULATION DRIVER")
        self.emit("# " + "=" * 76)
        self.emit("def execute(*, check_priority=False):")
        self.emit("    first = date.fromisoformat(MEASUREMENT_BEGIN_DATE)")
        period = self.checked.period
        self.emit(f"    current = date.fromisoformat({period.execution_begin!r})")
        self.emit(f"    end = date.fromisoformat({period.execution_end!r})")
        self.emit("    balances = dict(INITIAL_ACCOUNT_BALANCES)")
        self.emit("    used = {}")
        self.emit("    rows = []")
        self.emit("    opportunities = []")
        self.emit("    lp_solves = 0")
        self.emit("    days = 0")
        self.emit("")
        self.emit("    # Loop through each day in the period.")
        self.emit("    while current <= end:")
        self.emit("        day = current.isoformat()")
        self.emit(f"        state = [0.0] * {len(self.state_layout.slots)}")
        lag_map = ", ".join(f"{lag}: (current - timedelta(days={lag})).isoformat()" for lag in lags)
        self.emit(f"        dates = {{{lag_map}}}")
        self.emit("        _bind_day(state, DEFAULT_MEASUREMENTS, (current - first).days, day, balances, used, dates)")
        self.emit("        _initialize_natural_flow(state)")
        if self.state_layout.transactions:
            self.emit("        opening = state.copy() if check_priority else None")
        if has_replay:
            releases = ", ".join(f"{op.factor} * {self.slot_ref(op.available)}" for op in self.spill_ops)
            self.emit(f"        releases = [{releases}]")
        self.emit("        deferrals = {}" if has_counterflow else "        deferrals = {} if check_priority else None")
        if has_early_spill:
            self.emit("        initial_solves, early_spill = _allocate_day(state, day, deferrals, releases)")
            self.emit("        lp_solves += initial_solves")
        else:
            self.emit("        lp_solves += _allocate_day(state, day, deferrals)")
        if self.state_layout.transactions:
            self.emit("        if check_priority:")
            extra = ", initial_releases=releases" if has_early_spill else ""
            self.emit(f"            _check_initial_priority(day, opening, state, deferrals{extra})")
        if has_counterflow:
            self.emit("        lp_solves += _complete_counterflow(state, day, deferrals, check_priority)")
        if has_replay:
            extra = ", early_spill" if has_early_spill else ""
            self.emit(f"        lp_solves += _replay_spill(state, day, releases, opening, opportunities{extra})")
        self.emit("        for row in _report_day(state, dates):")
        if len(lags) > 1:
            self.emit("            if not BEGIN_DATE <= row[0] <= END_DATE:")
            self.emit("                continue")
        if lags and lags[-1]:
            self.emit("            if abs(row[3]) > 1e-12:")
            self.emit("                row = (*row[:4], row[3] > 0, row[5])")
        self.emit("            rows.append(row)")
        self.emit("        _close_day(state, balances, used)")
        self.emit("        days += 1")
        self.emit("        if current == end:")
        self.emit("            break")
        self.emit("        current += timedelta(days=1)")
        self.emit("    return {")
        self.emit('        "apportionments": rows,')
        self.emit('        "execution_days": days,')
        self.emit('        "execution_lp_solves": lp_solves,')
        self.emit('        "whole_day_reallocation_opportunities": opportunities,')
        self.emit("    }")
        self.emit("")
        self.emit('if __name__ == "__main__":')
        self.emit("    import argparse")
        self.emit("    import json")
        self.emit("    import sys")
        self.emit("    parser = argparse.ArgumentParser()")
        self.emit("    parser.add_argument('--check-priority', action='store_true')")
        self.emit("    args = parser.parse_args()")
        self.emit("    json.dump(execute(check_priority=args.check_priority), sys.stdout)")
        self.emit("    print()")
        self.emit("")

    def emit_counterflow_normalization(self, flow_ids, indent):
        layout = self.state_layout
        for flow_id in flow_ids:
            available = self.slot_ref(layout.measurement_available[flow_id])
            forward = self.slot_ref(layout.measurement_forward_remaining[flow_id])
            reverse = self.slot_ref(layout.measurement_reverse_remaining[flow_id])
            self.emit(f"{indent}{forward} = max(0.0, {available})")
            self.emit(f"{indent}{reverse} = max(0.0, -{available})")

    def emit_allocation_blocks(self, operations, block_names, *, state="state", deferrals="deferrals",
                               settled_spill=()):
        parent_guards = set()
        for completed, op in enumerate(operations, start=1):
            fn = block_names[id(op)]
            rank = self.checked.schedule.priority_paths[next(iter(op.kernel.model.updates))]
            if len(rank) == 1:
                parent_guards.clear()
            args = f"{state}, {deferrals}" if op.opposing_residuals else state
            if op.opposing_residuals:
                target_limits = {self.state_layout.limits[name] for name in op.kernel.model.updates}
                new_guards = {
                    (limit, opposing) for limit, opposing in op.opposing_residuals
                    if limit not in target_limits and (limit, opposing) not in parent_guards
                }
                # Keep the restrictions used to prove a group award while its
                # children realize it. A committed peer can change the net residual.
                if new_guards:
                    indices = sorted((limit.index, opposing.index) for limit, opposing in new_guards)
                    guards = ", ".join(
                        f"({limit}, {opposing}): {state}[{self.slot_names[opposing]}]"
                        for limit, opposing in indices
                    )
                    if parent_guards:
                        self.emit(f"    group_measurements.update({{{guards}}})")
                    else:
                        self.emit(f"    group_measurements = {{{guards}}}")
                    parent_guards.update(new_guards)
                if len(rank) > 1 and parent_guards.intersection(op.opposing_residuals):
                    args += ", group_measurements"
            self.emit(f"    lp_solves += {fn}({args})")
            if completed in settled_spill:
                self.emit(f"    early_spill |= _apply_spill_after_{completed}_blocks(state, releases)")

    def emit_counterflow_completion(self, operations, block_names):
        """Revisit deferred fills and releases before crediting residual spill."""
        if not self.spill_ops:
            return False
        guards = {}
        for op in operations:
            if op.opposing_residuals:
                rank = self.checked.schedule.priority_paths[next(iter(op.kernel.model.updates))]
                opposing_slots = {}
                for limit, opposing in op.opposing_residuals:
                    opposing_slots.setdefault(limit.index, []).append(opposing.index)
                guards[rank] = opposing_slots
        if not guards:
            return False

        flows = {flow_id for op in operations for flow_id in op.normalize_flows}
        available = tuple(sorted(self.state_layout.measurement_available[flow_id].index for flow_id in flows))
        self.emit("def _complete_counterflow(state, day, deferrals, check_priority):")
        self.emit(f"    guards = {guards!r}")
        self.emit("    if not any(state[limit] > TOL and all(state[slot] <= TOL for slot in guards[rank][limit])")
        self.emit("               for rank, deferred in deferrals.items() for limit in deferred):")
        self.emit("        return 0")
        self.emit("    completed = state.copy()")
        self.emit("    completion_deferrals = {} if check_priority else None")
        self.emit("    lp_solves = 0")
        self.emit_allocation_blocks(operations, block_names, state="completed", deferrals="completion_deferrals")
        self.emit("    # Commit only if the added counterflow has a corresponding delivery or fill.")
        self.emit(f"    if all(min(0.0, state[slot]) - TOL <= completed[slot] <= max(0.0, state[slot]) + TOL")
        self.emit(f"           for slot in {available!r}):")
        self.emit("        if check_priority:")
        self.emit("            _check_initial_priority(day, state, completed, completion_deferrals, completion=True)")
        self.emit("        state[:] = completed")
        self.emit("    return lp_solves")
        self.emit("")
        return True

    def build(self, operations, replay) -> str:
        self.expression_helpers = set()
        all_operations = tuple({id(op): op for op in (*operations, *replay)}.values())
        kernels = tuple(operation.kernel for operation in all_operations)

        self.emit('"""Standalone generated water apportionment solver."""')
        self.emit('__all__ = ["execute"]')
        self.emit("from datetime import date, timedelta")
        self.emit("from math import isfinite, isinf, isnan")
        self.emit("")
        self.emit(f"TOL = {_py_float(TOL)}")
        self.emit("NF_TOL = 1e-6")
        self.emit("SPILL_TOL = 1e-7")
        self.emit("CAPACITY_TOL = 1e-6")
        self.emit("")
        self.emit("class SolverError(RuntimeError):")
        self.emit("    pass")
        self.emit("")

        for slot in sorted(self.state_layout.slots.values(), key=lambda value: value.index):
            self.emit(f"{self.slot_names[slot.index]} = {slot.index}")
        self.emit("")

        self.emit_embedded_data()
        self.emit_daily_bookkeeping()
        self.emit_carryover()
        self.emit_daily_report()

        if kernels:
            self.emit(_DIRECT_SOURCE)
            self.emit("")
        if any(isinstance(operation.model.rule, Proportional) for operation in kernels):
            self.emit(_PROPORTIONAL_SOURCE)
            self.emit("")

        self.prepare_direct_formulas(kernels)
        self.emit_natural_flow_program()
        layout = self.state_layout
        settled_spill = self.settled_spill_schedule(operations) if replay else {}
        if layout.transactions:
            self.emit(getsource(_constraint_matrix))
            self.emit(getsource(_priority_cohorts))
            self.emit(getsource(_check_priority_day))
            self.emit_priority_check("initial", tuple(layout.transactions), settled_spill=settled_spill,
                                     operations=operations)
        if replay:
            replay_names = tuple(name for op in replay for name in op.kernel.model.updates)
            settled_indices = set()
            for completed, spills in settled_spill.items():
                self.emit_spill_credit_function(f"_apply_spill_after_{completed}_blocks", spills)
                settled_indices.update(i for i, _ in spills)
            self.emit_spill_credit_function("_apply_spill_credits",
                                            [(i, spill) for i, spill in enumerate(self.spill_ops)
                                             if i not in settled_indices])
            self.emit_priority_check("replay", replay_names)

        block_names = {}
        for index, operation in enumerate(all_operations):
            kernel = operation.kernel
            block_name = f"_block_{index}"
            block_names[id(operation)] = block_name
            counterflow = operation.opposing_residuals or operation.normalize_flows
            kernel_name = f"{block_name}_kernel" if counterflow else block_name
            self.emit("# " + "=" * 76)
            self.emit(f"# BLOCK {index}: {list(kernel.model.updates)!r} ({type(kernel).__name__})")
            self.emit("# " + "=" * 76)
            self.emit_operation(kernel, kernel_name, f"{kernel_name}_fallback")
            if counterflow:
                args = "state, deferrals=None" if operation.opposing_residuals else "state"
                rank = self.checked.schedule.priority_paths[next(iter(kernel.model.updates))]
                if operation.opposing_residuals and len(rank) > 1:
                    args += ", group_measurements=None"
                self.emit(f"def {block_name}({args}):")
                if operation.opposing_residuals:
                    self.emit("    # Assign outstanding measured flow before allocating against it.")
                    if len(rank) > 1:
                        self.emit("    group_measurements = group_measurements or {}")
                    self.emit("    deferred = {}")
                    for limit, opposing in operation.opposing_residuals:
                        limit_name = self.slot_names[limit.index]
                        opposing_name = self.slot_names[opposing.index]
                        remaining = f"state[{opposing_name}]"
                        if len(rank) > 1:
                            remaining = f"group_measurements.get(({limit_name}, {opposing_name}), {remaining})"
                        self.emit(f"    if {remaining} > TOL:")
                        self.emit(f"        deferred.setdefault({limit_name}, state[{limit_name}])")
                        self.emit(f"        state[{limit_name}] = 0.0")
                    self.emit("    if deferrals is not None and deferred:")
                    self.emit(f"        deferrals[{rank!r}] = set(deferred)")
                self.emit(f"    lp_solves = {kernel_name}(state)")
                if operation.opposing_residuals:
                    self.emit("    for slot, limit in deferred.items():")
                    self.emit("        state[slot] = limit")
                self.emit_counterflow_normalization(operation.normalize_flows, "    ")
                self.emit("    return lp_solves")
                self.emit("")

        self.emit_expression_helpers()
        self.emit_direct_validation()
        extra = ", releases=None" if settled_spill else ""
        self.emit(f"def _allocate_day(state, day, deferrals=None{extra}):")
        self.emit("    _validate_direct_inputs(state)")
        self.emit("    lp_solves = 0")
        if settled_spill:
            self.emit("    early_spill = False")
        self.emit_allocation_blocks(operations, block_names, settled_spill=settled_spill)
        self.emit("    return lp_solves, early_spill" if settled_spill else "    return lp_solves")
        self.emit("")
        has_counterflow = self.emit_counterflow_completion(operations, block_names)
        if replay:
            self.emit_spill_replay_driver(replay, block_names, replay_names, settled_spill)

        if self.needs_interval:
            self.emit(_SCALAR_INTERVAL_SOURCE)
            self.emit("")
        if self.needs_lp:
            self.emit(_LP_SOURCE)
            self.emit("")

        lags = tuple(sorted(set(self.checked.flow_lags.values())))
        self.emit_execute_driver(lags, bool(replay), has_counterflow, bool(settled_spill))
        return "\n".join(self.lines)


def generate_code(
    checked: CheckedInput,
    slots: RuntimeSlots,
    natural_flow: NFOperations,
    blocks,
    spill,
    replay,
) -> str:
    return PythonPlanEmitter(checked, slots, natural_flow, spill).build(blocks, replay)
