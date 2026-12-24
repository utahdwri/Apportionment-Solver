from dataclasses import dataclass
from math import isfinite

from .function_blocks import SimplifyOptions, SlotSign, simplify
from .models import PathTrxn, TrxnGroup, ZoneTypes
from .lp import (
    CompiledKernel, DirectCalculationKernel, LPKernel,
    ProportionalCalculationKernel, ExpressionKernel,
)
from .lp import BlockLP, Constraint, Maximize, Proportional, Slot, Variable
from .state import CheckedInput, RuntimeSlots


@dataclass
class PriorityBlock:
    trxns: list[TrxnGroup | PathTrxn]
    priority_order: float
    priority_path: tuple[float, ...] = ()


@dataclass(frozen=True)
class CompiledOperation:
    """A priority-block kernel and the signed flows it must renormalize."""

    kernel: CompiledKernel
    normalize_flows: tuple[str, ...] = ()
    opposing_residuals: tuple[tuple[Slot, Slot], ...] = ()


@dataclass(frozen=True)
class CompileOptions:
    """Control kernel selection and the optional per-block symbolic time limit."""

    max_daily_apportionment: float | None = None
    compile_to_formulas: bool = True
    max_rows: int = 5000
    max_formula_variables: int | None = 200
    formula_compile_timeout_seconds: float | None = 5

    def __post_init__(self) -> None:
        timeout = self.formula_compile_timeout_seconds
        if timeout is not None and (not isfinite(timeout) or timeout < 0.0):
            raise ValueError("formula_compile_timeout_seconds must be finite and nonnegative")


def spill_replay_transactions(
    checked: CheckedInput,
    layout: RuntimeSlots
) -> set[str]:
    """Find non-storage paths and the groups that can award them water."""
    eligible = set()
    for name, txn in layout.transactions.items():
        if isinstance(txn, PathTrxn):
            source = checked.schedule.get_from_zone(txn)
            if source is not None and source.type != ZoneTypes.STORAGE:
                eligible.add(name)
                while name in layout.parents:
                    name = layout.parents[name]
                    eligible.add(name)
    return eligible


def build_priority_block_operations(
    checked: CheckedInput,
    slots: RuntimeSlots,
    options: CompileOptions,
    *,
    eligible: set[str] | None = None,         # the collection of transaction ids that can participate
    reuse: tuple[CompiledOperation, ...] = () # already compiled blocks it can use again.
) -> tuple[CompiledOperation, ...]:
    """Convert the schedule of transactions to allocation block operations."""

    operations = []

    schedule = checked.schedule

    # All transactions are elibible if none are specified.
    if eligible is None:
        eligible = set(slots.transactions.keys())

    # Get the schedule, including only eligible transactions.
    scheduled = (
        (txn, schedule.priority_paths[txn.id])
        for txn in schedule.all_trxns
        if txn.id in eligible
    )

    # index previously compiled operations for reuse if the the LP model, flow
    # normalization, and measured-direction guards all match
    previous = {tuple(op.kernel.model.updates): op for op in reuse}

    joint_groups = set()
    net_by_rank: dict[tuple[float, ...], dict[str, frozenset[int]]] = {}

    # Loop through each priority in order.
    for block in _priority_blocks(scheduled):
        trxn_ids, unfinished = _block_scope(block, checked, slots, eligible)
        groups = [target for target in block.trxns if isinstance(target, TrxnGroup)]
        children = [child for group in groups for child in group.children_trxns
                    if child.id in eligible]

        # Decide whether to look for joint counterflow.
        parent_award = (
            len(groups) == len(block.trxns)
            and all(isinstance(child, PathTrxn) for child in children)
            and len({child.priority for child in children}) == 1
        )
        # Restrict new group reservations to children that are realized together.
        # Separate child classes could need counterflow already used by a sibling.
        child_award = bool(joint_groups.intersection(unfinished))
        tied_paths = len(block.trxns) > 1 and not unfinished and all(
            isinstance(target, PathTrxn) for target in block.trxns
        )
        endpoints = ()
        if parent_award or child_award or tied_paths:
            endpoints = tuple(_counterflow_endpoints(sorted(trxn_ids), checked, slots))
        joint = any(
            txn.id in eligible
            and schedule.priority_paths[txn.id] >= block.priority_path
            and (leg.factor > 0) != (endpoint.factor > 0)
            for endpoint, _ in endpoints
            for txn, leg in schedule.lookup_flow_trxns[endpoint.flow_id]
        )
        if joint and parent_award:
            joint_groups.update(group.id for group in groups)

        target_ids = tuple(txn.id for txn in block.trxns)
        # A peer of a group can activate a net row on a leg that is internal
        # to a child path. Endpoint discovery alone will miss it in the child.
        # Keep only rows still used by the unfinished routes in this branch.
        parent_net = net_by_rank.get(block.priority_path[:-1])
        inherited = {}
        if parent_net:
            inherited = {
                leg.flow_id: parent_net[leg.flow_id]
                for name in sorted(trxn_ids)
                for leg in schedule.ordered_paths.get(name, ())
                if leg.flow_id in parent_net
            }
        counterflow = joint or bool(inherited) or any(
            _counterflow_endpoints(target_ids, checked, slots)
        )
        # Group feasibility must respect the measured-direction restrictions
        # the child paths will face when the reservation is realized.
        guarded_ids = sorted(trxn_ids) if counterflow else ()
        opposing_residuals = tuple(dict.fromkeys(
            (slots.limits[name],
             (slots.measurement_reverse_remaining if leg.factor > 0
              else slots.measurement_forward_remaining)[leg.flow_id])
            for name in guarded_ids
            for leg, _ in _counterflow_endpoints((name,), checked, slots)
        ))

        # Build the model and choose whether to reuse it.
        model = build_block_lp(checked, block, slots,
            counterflow=counterflow,
            include_group_endpoints=joint,
            inherited_net=inherited,
            eligible=eligible,
        )
        normalize_flows = _counterflow_normalize_flows(block, checked) if counterflow else ()
        if groups and model.net_directions:
            net_by_rank[block.priority_path] = model.net_directions

        # Keep the original directional residuals until the last child
        # using an inherited row commits. The signed balance is updated
        # immediately. Renormalizing early would turn a peer's outstanding
        # obligation into free slack in the child's fixed residual variable.
        if normalize_flows and (groups or inherited):
            pending_flows = {
                leg.flow_id
                for name in trxn_ids.difference(target_ids)
                for leg in schedule.ordered_paths.get(name, ())
                if leg.flow_id in inherited or (
                    leg.flow_id in model.net_directions
                    and schedule.priority_paths[name][:len(block.priority_path)] == block.priority_path
                )
            }
            normalize_flows = tuple(f for f in normalize_flows if f not in pending_flows)

        prior = previous.get(target_ids)
        if ( prior is not None
                and prior.kernel.model == model
                and prior.normalize_flows == normalize_flows
                and prior.opposing_residuals == opposing_residuals
            ):
            operations.append(prior)
        else:
            kernel = compile_block(model, options)
            op = CompiledOperation(kernel, normalize_flows, opposing_residuals)
            operations.append(op)

    return tuple(operations)


def _counterflow_endpoints(names, checked, layout):
    """Yield bidirectional endpoints, marked as deliveries into storage or use."""
    natural_types = {ZoneTypes.STREAM, ZoneTypes.SYSTEM_GAIN_LOSS}
    for name in names:
        txn = layout.transactions[name]
        if not isinstance(txn, PathTrxn):
            continue
        path = checked.schedule.ordered_paths[name]
        if not path:
            continue
        for leg, zone, inflow in (
            (path[-1], checked.schedule.get_to_zone(txn), True),
            (path[0], checked.schedule.get_from_zone(txn), False),
        ):
            if zone is not None and zone.type not in natural_types:
                if checked.graph.get_flow_by_id(leg.flow_id).bidirectional:
                    yield leg, inflow


def _counterflow_normalize_flows(block, checked) -> tuple[str, ...]:
    # Only targets write state. Witness paths are provisional.
    return tuple(dict.fromkeys(
        leg.flow_id
        for txn in block.trxns if isinstance(txn, PathTrxn)
        for leg in checked.schedule.ordered_paths[txn.id]
        if checked.graph.get_flow_by_id(leg.flow_id).bidirectional
    ))




def compile_block(model: BlockLP, options: CompileOptions):
    """Select a direct calculation, a reduced expression, or the original LP."""
    if options.compile_to_formulas:
        for compiler in (try_compile_direct_calculation, try_compile_proportional_calculation):
            operation = compiler(model)
            if operation is not None:
                return operation
        operation = try_compile_expression(model, options)
        if operation is not None:
            return operation
    return LPKernel(model)





def _priority_blocks(transactions) -> list[PriorityBlock]:
    priority_classes = {}
    seen = set()
    for txn, key in transactions:
        if txn.id in seen:
            raise ValueError(f"Duplicate transaction ID: {txn.id!r}")
        seen.add(txn.id)
        if isinstance(txn, PathTrxn) and txn.is_slack:
            continue
        if key not in priority_classes:
            # Preserve the historical numeric label for callers displaying blocks.
            label = txn.priority
            if len(key) > 1 and label <= priority_classes[key[:-1]].priority_order:
                label = priority_classes[key[:-1]].priority_order + 1e-5
            priority_classes[key] = PriorityBlock([], label, key)
        priority_classes[key].trxns.append(txn)
    return [priority_classes[key] for key in sorted(priority_classes)]


def _block_scope(
    block: PriorityBlock,
    checked: CheckedInput,
    layout: RuntimeSlots,
    eligible: set[str]
):
    """Find group paths required to demonstrate a feasible allocation."""
    target_ids = [txn.id for txn in block.trxns]
    class_path = block.priority_path or (block.priority_order,)
    included = set(target_ids)

    # A group target is limited to what its descendants could consume under
    # the conditions that exist at the parent's priority.  Descendants are
    # feasibility witnesses here. Their own classes choose the child routes.
    for name in target_ids:
        transaction = layout.transactions[name]
        if isinstance(transaction, TrxnGroup):
            included.update(layout.descendants(name) & eligible)

    # Preserve every unfinished peer award while choosing child routes. Later
    # children can demonstrate a feasible completion without committing it.
    unfinished = {}
    for group_id in layout.groups:
        parent_path = checked.schedule.priority_paths[group_id]
        if (group_id not in eligible or parent_path != class_path[:len(parent_path)]
                or len(parent_path) == len(class_path)):
            continue
        group = layout.transactions[group_id]
        children = [child.id for child in group.children_trxns
                    if child.id in eligible and checked.schedule.priority_paths[child.id] >= class_path]
        if children:
            unfinished[group_id] = children
            for child_id in children:
                included.update(layout.descendants(child_id) & eligible)

    return included, unfinished


def build_block_lp(
        checked: CheckedInput,
        block: PriorityBlock,
        layout: RuntimeSlots,
        *,
        counterflow: bool = False,
        include_group_endpoints: bool = False,
        inherited_net: dict[str, frozenset[int]] | None = None,
        eligible: set[str] | None = None,
    ) -> BlockLP:
    """Build the incremental LP used to allocate one priority block.

    The LP is intentionally smaller than ``Apportioner._build_linear_equations``:
    each variable is an *additional transaction allocation* rather than a
    variable for every path leg.  Path continuity has already been collapsed
    into the runtime flow/natural-flow coefficient slots in ``state_layout``.

    Variables
    ---------
    * Current block transactions: the increments we are actually allocating.
    * Descendants of a group target: temporary local feasibility witnesses
      showing how much the parent could be consumed under current conditions.
      They exist only in the parent's own priority block.
    * Counterflow witnesses: future opposite-direction transactions, including
      dependencies at their other storage sources and destinations recursively.

    Constraints
    -----------
    * Measurement rows: transaction increments may not exceed the remaining
      measured interzone-flow capacity in the transaction's direction.
    * Natural-flow rows: stream-origin increments may not exceed remaining
      routed natural flow.
    * Parent-feasibility rows: temporary child witnesses must be able to
      consume the parent increment under current parent-priority conditions.
    * Parent-award rows: unfinished children must jointly account for each
      already-awarded group's remaining amount.

    Only the current block's target variables are committed to runtime state.
    The other variables are LP witnesses and disappear after the solve.
    """


    # ------------------------------------------------------------------
    # 1. Identify the target transactions and any auxiliary witness
    #    transactions that must exist in this block LP.
    # ------------------------------------------------------------------
    target_ids = [txn.id for txn in block.trxns]
    targets = set(target_ids)
    if not targets or len(targets) != len(target_ids):
        raise ValueError("A priority block must contain distinct target transactions")

    class_path = block.priority_path or (block.priority_order,)
    for transaction in block.trxns:
        if transaction.id not in layout.transactions:
            raise ValueError(f"Unknown block transaction: {transaction.id!r}")
        if checked.schedule.priority_paths[transaction.id] != class_path:
            raise ValueError(f"Priority mismatch for {transaction.id!r}")

    if eligible is None:
        eligible = set(layout.transactions.keys())

    included, unfinished = _block_scope(block, checked, layout, eligible)

    # Counterflow completion: identify the reservoir-edge net-flow rows that
    # need to be active. Both storage fills and releases may use real future
    # opposite-direction transactions as feasibility witnesses.
    locked_flow_directions: dict[str, set[int]] = {
        flow_id: set(directions) for flow_id, directions in (inherited_net or {}).items()
    }
    storage_outflow_directions: dict[str, set[int]] = {}

    # When a counterflow target entering a non-natural zone is justified by future
    # counterflow transactions, that witness can belong to a transaction
    # group. The witness itself is not committed in this block, so remember
    # the corresponding group reservation that must be carried forward when
    # the target is committed. This keeps grouped and ungrouped counterflow
    # witnesses equivalent during counterflow completion.
    counterflow_group_credits: dict[str, dict[Slot, Slot]] = {}

    if counterflow:
        endpoint_names = sorted(included) if include_group_endpoints else target_ids
        for leg, inflow in _counterflow_endpoints(endpoint_names, checked, layout):
            directions = locked_flow_directions if inflow else storage_outflow_directions
            directions.setdefault(leg.flow_id, set()).add(1 if leg.factor > 0 else -1)

        # A witness can originate in or deliver to another storage zone. Follow
        # both endpoint dependencies until every required edge has been visited.
        # Only real same/later-priority transactions enter this closure, and
        # unrelated counterflow stays outside the block.
        counterflow_witnesses: dict[tuple[str, int], list[tuple[str, int]]] = {}
        pending = [
            (flow_id, direction)
            for source in (locked_flow_directions, storage_outflow_directions)
            for flow_id, directions in source.items()
            for direction in sorted(directions)
        ]
        visited = set()
        while pending:
            flow_id, target_direction = pending.pop()
            key = (flow_id, target_direction)
            if key in visited:
                continue
            visited.add(key)
            witnesses = counterflow_witnesses.setdefault(key, [])
            for transaction, item in checked.schedule.lookup_flow_trxns[flow_id]:
                name = transaction.id
                if (name not in eligible
                        or checked.schedule.priority_paths[name] < class_path
                        or (1 if item.factor > 0 else -1) != -target_direction):
                    continue
                included.add(name)
                path = checked.schedule.ordered_paths[name]
                index = next(i for i, leg in enumerate(path) if leg.flow_id == flow_id)
                witnesses.append((name, index))
                endpoints = (
                    (checked.schedule.get_from_zone(transaction), path[0],
                     storage_outflow_directions),
                    (checked.schedule.get_to_zone(transaction), path[-1],
                     locked_flow_directions),
                )
                for zone, endpoint, endpoint_directions in endpoints:
                    # The shared edge already has the required net-flow row.
                    # Recurse through any other storage source or destination.
                    if (zone is None
                            or zone.type in {ZoneTypes.STREAM, ZoneTypes.SYSTEM_GAIN_LOSS}
                            or endpoint.flow_id == flow_id
                            or not checked.graph.get_flow_by_id(endpoint.flow_id).bidirectional):
                        continue
                    direction = 1 if endpoint.factor > 0 else -1
                    endpoint_directions.setdefault(endpoint.flow_id, set()).add(direction)
                    pending.append((endpoint.flow_id, direction))

        # If every usable counterflow witness for a target edge is a direct
        # child of the same group, committing the senior counterflow target must
        # preserve that witness requirement as an outstanding reservation.
        # Otherwise the later child block would see no reservation and could
        # collapse back to zero even though the senior target was accepted
        # using that child as its feasibility witness.
        #
        # Restrict this transfer to witnesses whose shared reservoir edge is
        # their first path item. Their transaction increment is then exactly
        # the magnitude of flow on that edge, so the senior target's runtime
        # flow coefficient is also the correct reservation coefficient.
        for target_name in target_ids:
            target = layout.transactions[target_name]
            if not isinstance(target, PathTrxn):
                continue
            to_zone = checked.schedule.get_to_zone(target)
            path = checked.schedule.ordered_paths[target_name]
            if (
                to_zone is None
                or to_zone.type in {ZoneTypes.STREAM, ZoneTypes.SYSTEM_GAIN_LOSS}
                or not path
            ):
                continue
            item = path[-1]
            flow = checked.graph.get_flow_by_id(item.flow_id)
            if not flow.bidirectional:
                continue
            target_direction = 1 if item.factor > 0 else -1
            witnesses = counterflow_witnesses.get(
                (item.flow_id, target_direction), []
            )
            if not witnesses or any(index != 0 for _, index in witnesses):
                continue
            parents = {layout.parents.get(name) for name, _ in witnesses}
            if len(parents) != 1 or None in parents:
                continue
            parent = next(iter(parents))
            signed, negated = layout.flow_coefficients[target_name, item.flow_id]
            reservation_coefficient = signed if target_direction > 0 else negated
            counterflow_group_credits.setdefault(target_name, {})[
                layout.groups[parent] # type: ignore
            ] = reservation_coefficient

    # ------------------------------------------------------------------
    # 2. Add the target and witness increments in stable transaction order.
    # ------------------------------------------------------------------
    variables = {
        name: Variable(lower=0.0, upper=layout.limits[name])
        for name in layout.transactions if name in included
    }

    counterflow_residual_variables: dict[tuple[str, int], str] = {}
    combined_directions: dict[str, set[int]] = {}
    if counterflow:
        # Preserve any pre-existing signed reservoir residual as a fixed
        # feasibility witness.  This makes zero *additional* allocation
        # feasible on independent storage edges without allowing the residual
        # to become new counterflow capacity.
        for source in (locked_flow_directions, storage_outflow_directions):
            for flow_id, directions in source.items():
                combined_directions.setdefault(flow_id, set()).update(directions)
        for flow_id, directions in combined_directions.items():
            # If both directions are modeled, measured-direction transactions
            # can use the opening residual. Only the unused portion is slack.
            fixed = len(directions) == 1
            if 1 in directions:
                name = f"__counterflow_existing_reverse__[{flow_id!r}]"
                slot = layout.measurement_reverse_remaining[flow_id]
                counterflow_residual_variables[(flow_id, -1)] = name
                variables[name] = Variable(lower=slot if fixed else 0.0, upper=slot)
            if -1 in directions:
                name = f"__counterflow_existing_forward__[{flow_id!r}]"
                slot = layout.measurement_forward_remaining[flow_id]
                counterflow_residual_variables[(flow_id, 1)] = name
                variables[name] = Variable(lower=slot if fixed else 0.0, upper=slot)

    # Build constraints incrementally, in the same style as the legacy LP
    # builder: add a named row, then attach transaction coefficients to it.
    # Keeping these small helpers local makes the LP construction below read
    # like a list of variables and equations without introducing another public
    # builder abstraction.
    constraint_order = []
    constraint_data = {}

    def add_constraint(name, *, lower=None, upper=None):
        if name in constraint_data:
            return
        constraint_order.append(name)
        constraint_data[name] = {
            'coefficients': {},
            'lower': lower,
            'upper': upper,
        }

    def set_coefficient(constraint_name, variable_name, coefficient):
        constraint_data[constraint_name]['coefficients'][variable_name] = coefficient

    # ------------------------------------------------------------------
    # 3. Add interzone-flow measurement constraints.
    #
    # The direct stage uses nonnegative gross capacity in the currently
    # measured direction. Counterflow completion uses signed net residuals on
    # target endpoint flows, with real future opposite-direction transactions
    # available as temporary feasibility witnesses.
    # ------------------------------------------------------------------
    if not counterflow:
        for name in variables:
            transaction = layout.transactions[name]
            if not isinstance(transaction, PathTrxn):
                continue
            for item in checked.schedule.ordered_paths[name]:
                if item.factor > 0:
                    direction = "forward"
                    capacity = layout.measurement_forward_remaining[item.flow_id]
                else:
                    direction = "reverse"
                    if item.flow_id not in layout.measurement_reverse_remaining:
                        # A negative accounting component on a one-way physical
                        # reach is balanced by forward reporting slack. It does
                        # not consume a separate reverse gross-flow capacity.
                        continue
                    capacity = layout.measurement_reverse_remaining[item.flow_id]
                constraint_name = f"measurement_{direction}[{item.flow_id!r}]"
                add_constraint(constraint_name, upper=capacity)
                signed, negated = layout.flow_coefficients[name, item.flow_id]
                set_coefficient(
                    constraint_name, name, signed if item.factor > 0 else negated
                )
    else:
        # Counterflow is special only on relevant bidirectional reservoir
        # edges. Ordinary one-way reaches still consume their usual forward
        # gross capacity. This is important because a counterflow-supported
        # target can traverse one-way reaches too; freezing those capacities
        # would let a later sweep consume the same physical capacity again.
        flow_rows = {}
        for name in variables:
            if name not in layout.transactions:
                continue
            transaction = layout.transactions[name]
            if not isinstance(transaction, PathTrxn):
                continue
            for item in checked.schedule.ordered_paths[name]:
                flow = checked.graph.get_flow_by_id(item.flow_id)
                if not flow.bidirectional:
                    if item.factor < 0:
                        # As in the direct stage, a negative accounting
                        # component on a one-way physical reach does not
                        # consume a separate reverse gross-flow capacity.
                        continue
                    constraint_name = f"measurement_forward[{item.flow_id!r}]"
                    add_constraint(
                        constraint_name,
                        upper=layout.measurement_forward_remaining[item.flow_id],
                    )
                    signed, _ = layout.flow_coefficients[name, item.flow_id]
                    set_coefficient(constraint_name, name, signed)
                    continue

                inflow_directions = locked_flow_directions.get(item.flow_id)
                outflow_directions = storage_outflow_directions.get(item.flow_id)
                directions = (inflow_directions or set()) | (outflow_directions or set())
                if not directions:
                    # A bidirectional witness leg outside the counterflow
                    # closure still has its ordinary directional capacity.
                    # Dropping it would make the witness artificially feasible.
                    direction = "forward" if item.factor > 0 else "reverse"
                    remaining = (
                        layout.measurement_forward_remaining if item.factor > 0
                        else layout.measurement_reverse_remaining
                    )
                    constraint_name = f"measurement_{direction}[{item.flow_id!r}]"
                    add_constraint(constraint_name, upper=remaining[item.flow_id])
                    signed, negated = layout.flow_coefficients[name, item.flow_id]
                    set_coefficient(
                        constraint_name, name, signed if item.factor > 0 else negated
                    )
                    continue
                row = flow_rows.setdefault(item.flow_id, {
                    'coefficients': {}, 'directions': directions,
                })
                row['coefficients'][name] = layout.flow_coefficients[
                    name, item.flow_id
                ][0]

        # Add fixed witnesses for the signed residual that existed before
        # this counterflow completion.
        for (flow_id, direction), variable_name in counterflow_residual_variables.items():
            directions = (locked_flow_directions.get(flow_id, set())
                          | storage_outflow_directions.get(flow_id, set()))
            row = flow_rows.setdefault(flow_id, {
                'coefficients': {}, 'directions': directions,
            })
            row['coefficients'][variable_name] = float(direction)

        for flow_id, row in flow_rows.items():
            directions = row['directions']
            bound = layout.measurement_available[flow_id]
            constraint_name = f"measurement_net[{flow_id!r}]"
            if directions == {1}:
                add_constraint(constraint_name, upper=bound)
            elif directions == {-1}:
                add_constraint(constraint_name, lower=bound)
            else:
                add_constraint(constraint_name, lower=bound, upper=bound)
            for name, coefficient in row['coefficients'].items():
                set_coefficient(constraint_name, name, coefficient)

    # ------------------------------------------------------------------
    # 4. Add natural-flow constraints.
    #
    #       sum(nf_coefficient[source, zone] * increment[txn])
    #           <= remaining_nf[zone]
    #
    #    Only transactions with a natural-flow source participate.  The routing
    #    coefficients are runtime slots because they can vary with daily losses
    #    and natural-flow routing.
    # ------------------------------------------------------------------
    for name in variables:
        if name not in layout.transactions:
            continue
        transaction = layout.transactions[name]
        if not isinstance(transaction, PathTrxn):
            continue
        source = checked.schedule.get_nf_zone_id(transaction)
        if source is None:
            continue
        for zone in layout.natural_flow:
            constraint_name = f"natural_flow[{zone!r}]"
            add_constraint(
                constraint_name,
                upper=layout.natural_flow[zone],
            )
            set_coefficient(
                constraint_name,
                name,
                layout.transaction_nf_coefficients[name, zone][0],
            )

    # ------------------------------------------------------------------
    # 5. Add zone-account capacity constraints.
    #
    #    Withdrawals use the transaction's anchor amount directly:
    #
    #        sum(increment[txn]) <= beginning_balance - floor
    #
    #    Deposits use the delivered amount at the end of the path:
    #
    #        sum(delivery_factor[txn] * increment[txn])
    #            <= ceiling - beginning_balance
    #
    #    The bounds are initialized once at the start of each day.  This
    #    deliberately matches the legacy LP: a deposit made today does not
    #    create additional withdrawal capacity until the following day.
    # ------------------------------------------------------------------
    for name in variables:
        if name not in layout.transactions:
            continue
        transaction = layout.transactions[name]
        if not isinstance(transaction, PathTrxn):
            continue

        if transaction.from_account is not None:
            from_zone = checked.schedule.get_from_zone(transaction)
            if from_zone is None:
                raise ValueError(f"Cannot resolve source zone for {name!r}")
            key = (from_zone.id, transaction.from_account)
            if key in layout.account_out_remaining:
                constraint_name = f"account_out[{key!r}]"
                add_constraint(
                    constraint_name,
                    upper=layout.account_out_remaining[key],
                )
                set_coefficient(constraint_name, name, 1.0)

        if transaction.to_account is not None:
            to_zone = checked.schedule.get_to_zone(transaction)
            if to_zone is None:
                raise ValueError(f"Cannot resolve destination zone for {name!r}")
            key = (to_zone.id, transaction.to_account)
            if key in layout.account_in_remaining:
                constraint_name = f"account_in[{key!r}]"
                add_constraint(
                    constraint_name,
                    upper=layout.account_in_remaining[key],
                )
                set_coefficient(
                    constraint_name,
                    name,
                    layout.to_account_coefficients[name][0],
                )

    # ------------------------------------------------------------------
    # A new group award plus any outstanding amount from earlier increments
    # must fit through its direct children, including nested groups.
    for name in variables:
        if name not in layout.transactions:
            continue
        transaction = layout.transactions[name]
        if not isinstance(transaction, TrxnGroup):
            continue
        constraint_name = f"parent_feasibility[{name!r}]"
        add_constraint(
            constraint_name,
            lower=layout.groups[name],
            upper=layout.groups[name],
        )
        for child in transaction.children_trxns:
            if child.id not in eligible:
                continue
            set_coefficient(constraint_name, child.id, 1.0)
        set_coefficient(constraint_name, name, -1.0)

    # ------------------------------------------------------------------
    # All remaining children must collectively realize the fixed award. This
    # prevents a flexible child from taking another group's only usable route.
    for parent, children in unfinished.items():
        constraint_name = f"parent_award[{parent!r}]"
        add_constraint(constraint_name, lower=layout.groups[parent], upper=layout.groups[parent])
        for child in children:
            set_coefficient(constraint_name, child, 1.0)

    constraints = [
        Constraint(
            name,
            constraint_data[name]['coefficients'],
            lower=constraint_data[name]['lower'],
            upper=constraint_data[name]['upper'],
        )
        for name in constraint_order
    ]

    # ------------------------------------------------------------------
    # 7. Define the allocation rule for the target variables.
    # ------------------------------------------------------------------
    if len(target_ids) == 1:
        rule = Maximize({target_ids[0]: 1.0})
    else:
        rule = Proportional({
            name: layout.reference_cfs[name]
            for name in target_ids
        })

    # ------------------------------------------------------------------
    # 8. Define what gets committed after the LP finds the target increments.
    #
    #    These are state updates, not LP constraints.  Witness variables never
    #    appear here, so their temporary LP values are discarded.
    # ------------------------------------------------------------------
    updates = {}
    for name in target_ids:
        transaction = layout.transactions[name]

        # Every committed allocation increases its reported allocation and
        # consumes the transaction's remaining daily/call/cumulative limit.
        effects: dict[Slot, float | Slot]  = {
            layout.allocated[name]: 1.0,
            layout.limits[name]: -1.0,
        }

        # A counterflow target can have been accepted only because a future
        # counterflow child was available as a witness. Carry that obligation
        # forward in the same reservation state used by ordinary group
        # allocation so the later child is not lost merely because it is
        # nested.
        for slot, coefficient in counterflow_group_credits.get(name, {}).items():
            effects[slot] = coefficient

        # Allocating a child discharges that much of its parent's reservation.
        if name in layout.parents:
            effects[layout.groups[layout.parents[name]]] = -1.0

        if isinstance(transaction, TrxnGroup):
            # Allocating a group creates capacity reserved for its children.
            effects[layout.groups[name]] = 1.0
        else:
            # Allocating a path transaction consumes measured-flow and natural-
            # flow residuals using the negative counterpart of each coefficient.
            for item in checked.schedule.ordered_paths[name]:
                signed, negated = layout.flow_coefficients[name, item.flow_id]

                # Signed physical residual: residual -= signed_flow.
                effects[layout.measurements[item.flow_id]] = negated
                effects[layout.measurement_available[item.flow_id]] = negated

                # Bidirectional counterflow edges freeze their directional
                # capacity views while solving and are renormalized once from
                # the final signed residual after the kernel returns.
                # Ordinary one-way reaches are not counterflow edges, so they
                # continue to consume forward capacity incrementally.
                flow = checked.graph.get_flow_by_id(item.flow_id)
                if not counterflow or not flow.bidirectional:
                    if item.factor > 0:
                        effects[layout.measurement_forward_remaining[item.flow_id]] = negated
                    elif item.flow_id in layout.measurement_reverse_remaining:
                        effects[layout.measurement_reverse_remaining[item.flow_id]] = signed

            if transaction.from_account is not None:
                from_zone = checked.schedule.get_from_zone(transaction)
                if from_zone is None:
                    raise ValueError(f"Cannot resolve source zone for {name!r}")
                key = (from_zone.id, transaction.from_account)
                if key in layout.account_out_remaining:
                    effects[layout.account_out_remaining[key]] = -1.0

            if transaction.to_account is not None:
                to_zone = checked.schedule.get_to_zone(transaction)
                if to_zone is None:
                    raise ValueError(f"Cannot resolve destination zone for {name!r}")
                key = (to_zone.id, transaction.to_account)
                if key in layout.account_in_remaining:
                    effects[layout.account_in_remaining[key]] = (
                        layout.to_account_coefficients[name][1]
                    )

            source = checked.schedule.get_nf_zone_id(transaction)
            if source is not None:
                for zone in layout.natural_flow:
                    effects[layout.natural_flow[zone]] = (
                        layout.transaction_nf_coefficients[name, zone][1]
                    )

        updates[name] = effects

    return BlockLP(
        variables, constraints, rule, updates,
        net_directions={key: frozenset(value) for key, value in combined_directions.items()},
    )


def try_compile_direct_calculation(lp_model: BlockLP) -> DirectCalculationKernel | None:
    """Compile an exact one-variable maximization as a direct calculation.

    ``build_block_lp`` has already collapsed path-leg continuity into runtime
    coefficients.  Therefore a block containing only its target variable is a
    scalar LP: all variable/row bounds intersect to form one feasible interval,
    and the maximizing endpoint is the exact LP solution.

    Return ``None`` whenever auxiliary reservation/counterflow witnesses or a
    proportional allocation rule make the block genuinely multi-variable.
    Those cases fall through to the later analytical/LP compilers.
    """
    if not isinstance(lp_model.rule, Maximize):
        return None
    if len(lp_model.variables) != 1:
        return None

    name = next(iter(lp_model.variables))
    if set(lp_model.rule.coefficients) != {name}:
        return None

    # The generated block builder currently emits a constant +1 objective.
    # Accept any finite, non-zero constant coefficient; a Slot-valued objective
    # could cross zero between days and is better left to the generic kernel.
    objective = lp_model.rule.coefficients[name]
    if isinstance(objective, Slot):
        return None
    objective = float(objective)
    if not isfinite(objective) or abs(objective) <= 1e-15:
        return None

    # With one declared variable every row should already be scalar, but keep
    # this check explicit so a malformed hand-built BlockLP does not silently
    # lose a coupled coefficient.
    for constraint in lp_model.constraints:
        if set(constraint.coefficients) - {name}:
            return None

    if set(lp_model.updates) - {name}:
        return None

    return DirectCalculationKernel(lp_model)


def try_compile_proportional_calculation(lp_model: BlockLP) -> ProportionalCalculationKernel | None:
    """Compile a monotone equal-priority block as analytical water filling.

    The proportional LP can be reduced exactly when all declared variables are
    target allocations and every constraint is an upper-capacity row.  With
    nonnegative runtime coefficients, increasing any allocation only consumes
    capacity, so the largest common proportional increment is the minimum of:

    * each active member's remaining variable capacity divided by its share; and
    * each shared row's remaining capacity divided by the active cohort's
      weighted use of that row.

    After committing that increment, members with zero scalar residual capacity
    are removed and the calculation repeats.  This is the same blocked-member
    water-filling schedule used by ``LPKernel.execute``, without its common-
    increment LP or per-member classification LPs.

    Reservation descendants, reservoir counterflow witnesses, lower/equality
    rows, and known negative coefficients remain genuine coupled LP cases and
    fall through.  Slot-valued coefficients are checked at runtime by the
    proportional kernel; an unexpected negative value uses its LP fallback.
    """
    if not isinstance(lp_model.rule, Proportional):
        return None

    targets = set(lp_model.rule.reference_cfs)
    if not targets or set(lp_model.variables) != targets:
        return None
    if set(lp_model.updates) - targets:
        return None

    for name in sorted(targets):
        variable = lp_model.variables[name]
        if isinstance(variable.lower, Slot):
            return None
        lower = float(variable.lower)
        if not isfinite(lower) or lower != 0.0:
            return None

    coefficient_slots = set()
    for constraint in lp_model.constraints:
        if constraint.lower is not None:
            return None
        if set(constraint.coefficients) - targets:
            return None
        for coefficient in constraint.coefficients.values():
            if isinstance(coefficient, Slot):
                # A structurally nonpositive runtime coefficient means this is
                # not a monotone water-filling row.  Let the static symbolic
                # formula compiler handle the coupled case instead of selecting
                # this kernel and discovering the sign only during solve().
                if coefficient.sign == SlotSign.NONPOSITIVE:
                    return None
                coefficient_slots.add(coefficient.index)
                continue
            coefficient = float(coefficient)
            if not isfinite(coefficient) or coefficient < 0.0:
                return None

    # Runtime coefficient slots may vary by date, but they must be constant
    # during one block execution.  If committing an increment can mutate a
    # coefficient slot, later water-filling rounds would need the generic LP
    # machinery (and could even change the sign after a partial commit).
    updated_slots = {
        slot.index
        for effects in lp_model.updates.values()
        for slot in effects
    }
    if coefficient_slots & updated_slots:
        return None

    return ProportionalCalculationKernel(lp_model)



def try_compile_expression(model: BlockLP, options: CompileOptions) -> ExpressionKernel | None:
    """Reduce a coupled LP using the independently usable expression module."""
    targets = set(model.updates)
    if not targets or targets - set(model.variables):
        return None
    if isinstance(model.rule, Proportional):
        if set(model.rule.reference_cfs) != targets:
            return None
    elif isinstance(model.rule, Maximize):
        if len(model.rule.coefficients) != 1:
            return None
        name, coefficient = next(iter(model.rule.coefficients.items()))
        if name not in targets or isinstance(coefficient, Slot) or float(coefficient) != 1.0:
            return None
    else:
        return None
    expression = simplify(model, SimplifyOptions(
        max_rows=options.max_rows,
        max_variables=options.max_formula_variables,
        timeout_seconds=options.formula_compile_timeout_seconds,
    ))
    if expression is model:
        return None
    return ExpressionKernel(model, expression)
