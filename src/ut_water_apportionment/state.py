"""Validate input data into pure immutable structures and assign runtime slots."""
from collections import deque
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from math import inf, isclose
from types import MappingProxyType

from .lp import Slot
from .models import (
    AccountingGraph,
    DEFAULT_TRXN_PRIORITY,
    FlowComponentsTypes,
    InterzoneFlow,
    MeasurementCollection,
    NaturalFlowMode,
    PathTrxn,
    SolverInput,
    TrxnGroup,
    TrxnPathItem,
    Zone,
    ZoneAccount,
    ZoneTypes,
)


class UnsupportedBlockInput(NotImplementedError):
    """An accounting feature has not yet been implemented by this compiler."""


@dataclass(frozen=True)
class SpillCreditSpec:
    """A residual non-natural -> natural direction that can create NF credit."""

    flow_id: str
    factor: int
    receiving_zone: str
    available: Slot
    settled_claimants: tuple[str, ...] = ()


@dataclass(frozen=True)
class NFRoute:
    """Immutable stream-to-stream calculated natural-flow route descriptor."""

    id: str
    to_zone: str
    bidirectional: bool


@dataclass(frozen=True)
class NFOperations:
    """Precomputed natural-flow route candidates and topological zone order."""

    routes: Mapping[str, tuple[NFRoute, ...]]
    stream_order: tuple[str, ...] | None


@dataclass(frozen=True)
class CheckedGraph:
    """Validated graph snapshot with read-only lookup tables."""

    zones: tuple[Zone, ...]
    interzone_flows: tuple[InterzoneFlow, ...]
    zones_by_id: Mapping[str, Zone]
    flows_by_id: Mapping[str, InterzoneFlow]
    zone_accounts: Mapping[tuple[str, str], ZoneAccount]
    zone_inflows: Mapping[str, tuple[InterzoneFlow, ...]]
    zone_outflows: Mapping[str, tuple[InterzoneFlow, ...]]

    def get_zone_by_id(self, zone_id: str) -> Zone:
        if zone_id not in self.zones_by_id:
            raise ValueError(f"Cannot find zone id {zone_id}")
        return self.zones_by_id[zone_id]

    def get_flow_by_id(self, flow_id: str) -> InterzoneFlow:
        if flow_id not in self.flows_by_id:
            raise ValueError(f"Cannot find interzone-flow id {flow_id}")
        return self.flows_by_id[flow_id]

    def get_zone_account(self, zone_id: str, account_id: str) -> ZoneAccount:
        key = (zone_id, account_id)
        if key not in self.zone_accounts:
            raise ValueError(
                f"Cannot find ZoneAccount {account_id!r} in zone {zone_id!r}."
            )
        return self.zone_accounts[key]

    def get_zone_outflows(self, zone_id: str) -> tuple[InterzoneFlow, ...]:
        return self.zone_outflows.get(zone_id, ())

    def get_zone_inflows(self, zone_id: str) -> tuple[InterzoneFlow, ...]:
        return self.zone_inflows.get(zone_id, ())


@dataclass(frozen=True)
class CheckedSchedule:
    """Validated schedule snapshot and read-only path lookups."""

    all_trxns: tuple[PathTrxn | TrxnGroup, ...]
    priority_paths: Mapping[str, tuple[float, ...]]
    ordered_paths: Mapping[str, tuple[TrxnPathItem, ...]]
    nf_zone_by_trxn_id: Mapping[str, str]
    from_zone_by_trxn_id: Mapping[str, Zone]
    to_zone_by_trxn_id: Mapping[str, Zone]
    lookup_flow_trxns: Mapping[str, tuple[tuple[PathTrxn, TrxnPathItem], ...]]

    def get_nf_zone_id(self, trxn: PathTrxn | TrxnGroup) -> str | None:
        return self.nf_zone_by_trxn_id.get(trxn.id)

    def get_from_zone(self, trxn: PathTrxn) -> Zone | None:
        return self.from_zone_by_trxn_id.get(trxn.id)

    def get_to_zone(self, trxn: PathTrxn) -> Zone | None:
        return self.to_zone_by_trxn_id.get(trxn.id)


@dataclass(frozen=True)
class CheckedInput:
    """Read-only compile-time tables and privately owned copies of input models."""

    beg_date: str
    end_date: str
    measurement_begin: str
    measurement_end: str
    measurement_series: Mapping[str, tuple[float | None, ...]]
    external_natural_flows: Mapping[str, Mapping[str, float]]
    graph: CheckedGraph
    schedule: CheckedSchedule
    zone_lags: Mapping[str, int]
    flow_lags: Mapping[str, int]
    balance_order: tuple[tuple[str, tuple[InterzoneFlow, ...]], ...]
    max_daily_apportionment: float
    period: "PeriodMeasPlan"
    transaction_lags: Mapping[str, int]


@dataclass(frozen=True)
class RuntimeSlots:
    """Immutable 1D state-slot assignments and keyed lookup tables."""

    slots: Mapping[str, Slot] = field(default_factory=lambda: MappingProxyType({}))
    transactions: Mapping[str, PathTrxn | TrxnGroup] = field(
        default_factory=lambda: MappingProxyType({})
    )
    parents: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    allocated: Mapping[str, Slot] = field(default_factory=lambda: MappingProxyType({}))
    limits: Mapping[str, Slot] = field(default_factory=lambda: MappingProxyType({}))
    reference_cfs: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    groups: Mapping[str, Slot] = field(default_factory=lambda: MappingProxyType({}))
    measurements: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    measurement_available: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    measurement_forward_remaining: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    measurement_reverse_remaining: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    loss_from_delivery: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    loss_to_delivery: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    specified_natural_flow: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    boundary_natural_flow: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    boundary_natural_active: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    flow_natural: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    natural_at_zone: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    natural_flow: Mapping[str, Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    flow_coefficients: Mapping[tuple[str, str], tuple[Slot, Slot]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    nf_coefficients: Mapping[tuple[str, str], tuple[Slot, Slot]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    transaction_nf_coefficients: Mapping[tuple[str, str], tuple[Slot, Slot]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    account_out_remaining: Mapping[tuple[str, str], Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    account_in_remaining: Mapping[tuple[str, str], Slot] = field(
        default_factory=lambda: MappingProxyType({})
    )
    to_account_coefficients: Mapping[str, tuple[Slot, Slot]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def descendants(self, name: str) -> set[str]:
        result = {name}
        transaction = self.transactions[name]
        if isinstance(transaction, TrxnGroup):
            for child in transaction.children_trxns:
                result.update(self.descendants(child.id))
        return result


class _SlotBuilder:
    """Private mutable accumulator used only inside ``build_slots``."""

    def __init__(self, transactions: dict[str, PathTrxn | TrxnGroup]) -> None:
        self.slots: dict[str, Slot] = {}
        self.transactions = transactions
        self.parents: dict[str, str] = {}
        self.allocated: dict[str, Slot] = {}
        self.limits: dict[str, Slot] = {}
        self.reference_cfs: dict[str, Slot] = {}
        self.groups: dict[str, Slot] = {}
        self.measurements: dict[str, Slot] = {}
        self.measurement_available: dict[str, Slot] = {}
        self.measurement_forward_remaining: dict[str, Slot] = {}
        self.measurement_reverse_remaining: dict[str, Slot] = {}
        self.loss_from_delivery: dict[str, Slot] = {}
        self.loss_to_delivery: dict[str, Slot] = {}
        self.specified_natural_flow: dict[str, Slot] = {}
        self.boundary_natural_flow: dict[str, Slot] = {}
        self.boundary_natural_active: dict[str, Slot] = {}
        self.flow_natural: dict[str, Slot] = {}
        self.natural_at_zone: dict[str, Slot] = {}
        self.natural_flow: dict[str, Slot] = {}
        self.flow_coefficients: dict[tuple[str, str], tuple[Slot, Slot]] = {}
        self.nf_coefficients: dict[tuple[str, str], tuple[Slot, Slot]] = {}
        self.transaction_nf_coefficients: dict[tuple[str, str], tuple[Slot, Slot]] = {}
        self.account_out_remaining: dict[tuple[str, str], Slot] = {}
        self.account_in_remaining: dict[tuple[str, str], Slot] = {}
        self.to_account_coefficients: dict[str, tuple[Slot, Slot]] = {}

    def add(
        self,
        name: str,
        *,
        sign: int = 0,
        source_index: int | None = None,
        source_factor: float = 1.0,
        constant_value: float | None = None,
    ) -> Slot:
        if name in self.slots:
            raise ValueError(f"Duplicate runtime slot: {name}")
        if sign not in (-1, 0, 1):
            raise ValueError(f"Invalid slot sign metadata: {sign}")
        slot = Slot(
            len(self.slots),
            name,
            sign,
            source_index=source_index,
            source_factor=source_factor,
            constant_value=constant_value,
        )
        self.slots[name] = slot
        return slot

    def coefficient_pair(
        self,
        name: str,
        *,
        first_sign: int = 1,
        constant_value: float | None = None,
    ) -> tuple[Slot, Slot]:
        if first_sign not in (-1, 1):
            raise ValueError("Coefficient-pair sign must be +1 or -1")
        first = self.add(name, sign=first_sign, constant_value=constant_value)
        second = self.add(
            "negative_" + name,
            sign=-first_sign,
            source_index=first.index,
            source_factor=-1.0,
            constant_value=(None if constant_value is None else -constant_value),
        )
        return first, second

    def freeze(self) -> RuntimeSlots:
        return RuntimeSlots(**{k: MappingProxyType(v) for k, v in vars(self).items()})


# ---------------------------------------------------------------------------
# Validation & Graph / Schedule / Measurement Precomputation
# ---------------------------------------------------------------------------

def _check_fractional_loss(loss) -> None:
    definitions = [interval.loss for interval in loss.intervals]
    if loss.default is not None:
        definitions.append(loss.default)
    if not loss.intervals:
        definitions.append(loss)
    for definition in definitions:
        if (
            len(definition.segments) != 1
            or definition.segments[0].min_driver_flow != 0
            or definition.segments[0].max_driver_flow is not None
            or definition.segments[0].loss_intercept != 0
        ):
            raise UnsupportedBlockInput("Piecewise/absolute losses need a segment kernel")


def _default_natural_flow_mode(
    from_type: ZoneTypes, to_type: ZoneTypes
) -> NaturalFlowMode:
    types = {from_type, to_type}
    if types == {ZoneTypes.STREAM} or types == {
        ZoneTypes.STREAM,
        ZoneTypes.SYSTEM_GAIN_LOSS,
    }:
        return NaturalFlowMode.CALCULATED
    return NaturalFlowMode.ZERO


def _resolve_implied_flow_type(
    flow: InterzoneFlow,
    from_type: ZoneTypes,
    to_type: ZoneTypes,
) -> FlowComponentsTypes:
    if len(flow.flow_measurements) > 0:
        return flow.flow_type
    if to_type == ZoneTypes.STORAGE:
        return FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE
    if to_type == ZoneTypes.STREAM and from_type == ZoneTypes.SYSTEM_GAIN_LOSS:
        return FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE
    if from_type == ZoneTypes.STREAM and to_type == ZoneTypes.SYSTEM_GAIN_LOSS:
        return FlowComponentsTypes.FLOW_BALANCE_OF_SOURCE_ZONE
    return flow.flow_type


def _validate_residual_routes(
    zones_by_id: Mapping[str, Zone],
    flows: tuple[InterzoneFlow, ...],
) -> None:
    residual_flows_by_zone: dict[str, list[InterzoneFlow]] = {}
    for flow in flows:
        if flow.flow_type == FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE:
            zone_id = flow.to_zone
        elif flow.flow_type == FlowComponentsTypes.FLOW_BALANCE_OF_SOURCE_ZONE:
            zone_id = flow.from_zone
        else:
            continue
        residual_flows_by_zone.setdefault(zone_id, []).append(flow)

    for zone_id, zone_flows in residual_flows_by_zone.items():
        if zones_by_id[zone_id].type not in {ZoneTypes.STREAM, ZoneTypes.STORAGE}:
            continue
        gain_routes = [f for f in zone_flows if f.residual_for_gains]
        loss_routes = [f for f in zone_flows if f.residual_for_losses]
        if len(gain_routes) != 1:
            raise ValueError(
                f"Zone {zone_id!r} must have exactly one residual "
                f"gain route; found {[f.id for f in gain_routes]}."
            )
        if len(loss_routes) != 1:
            raise ValueError(
                f"Zone {zone_id!r} must have exactly one residual "
                f"loss route; found {[f.id for f in loss_routes]}."
            )


def _build_checked_graph(raw_graph: AccountingGraph) -> CheckedGraph:
    zone_ids = [z.id for z in raw_graph.zones]
    flow_ids = [f.id for f in raw_graph.interzone_flows]
    if len(zone_ids) != len(set(zone_ids)):
        raise ValueError("Accounting graph contains duplicate zone IDs.")
    if len(flow_ids) != len(set(flow_ids)):
        raise ValueError("Accounting graph contains duplicate interzone-flow IDs.")

    zones = tuple(deepcopy(raw_graph.zones))
    zones_by_id = {z.id: z for z in zones}
    zone_accounts: dict[tuple[str, str], ZoneAccount] = {}

    for zone in zones:
        account_ids = [a.id for a in zone.accounts]
        if len(account_ids) != len(set(account_ids)):
            raise ValueError(f"Zone {zone.id!r} contains duplicate ZoneAccount IDs.")
        for account in zone.accounts:
            zone_accounts[(zone.id, account.id)] = account

    normalized_flows: list[InterzoneFlow] = []
    inflows: dict[str, list[InterzoneFlow]] = {z.id: [] for z in zones}
    outflows: dict[str, list[InterzoneFlow]] = {z.id: [] for z in zones}

    for raw_flow in raw_graph.interzone_flows:
        for field_name in ("lag_from_zone", "lag_to_zone"):
            lag = getattr(raw_flow, field_name)
            if not float(lag).is_integer():
                raise UnsupportedBlockInput(
                    "Fractional-day lags are not supported by the compiled solver: "
                    f"flow {raw_flow.id!r} has {field_name}={lag!r}. "
                    "Use nonnegative whole-day lags."
                )
        if raw_flow.from_zone not in zones_by_id:
            raise ValueError(
                f"Flow {raw_flow.id!r} references unknown from_zone {raw_flow.from_zone!r}."
            )
        if raw_flow.to_zone not in zones_by_id:
            raise ValueError(
                f"Flow {raw_flow.id!r} references unknown to_zone {raw_flow.to_zone!r}."
            )
        _check_fractional_loss(raw_flow.loss_from_zone)
        _check_fractional_loss(raw_flow.loss_to_zone)

        from_type = zones_by_id[raw_flow.from_zone].type
        to_type = zones_by_id[raw_flow.to_zone].type
        nf_mode = (
            _default_natural_flow_mode(from_type, to_type)
            if raw_flow.natural_flow_mode is None
            else raw_flow.natural_flow_mode
        )
        flow_type = _resolve_implied_flow_type(raw_flow, from_type, to_type)
        flow = replace(deepcopy(raw_flow), natural_flow_mode=nf_mode, flow_type=flow_type)

        normalized_flows.append(flow)
        outflows[flow.from_zone].append(flow)
        inflows[flow.to_zone].append(flow)

    flows_tuple = tuple(normalized_flows)
    _validate_residual_routes(zones_by_id, flows_tuple)

    return CheckedGraph(
        zones=zones,
        interzone_flows=flows_tuple,
        zones_by_id=MappingProxyType(zones_by_id),
        flows_by_id=MappingProxyType({f.id: f for f in flows_tuple}),
        zone_accounts=MappingProxyType(zone_accounts),
        zone_inflows=MappingProxyType({k: tuple(v) for k, v in inflows.items()}),
        zone_outflows=MappingProxyType({k: tuple(v) for k, v in outflows.items()}),
    )


def _traverse_trxns(
    trxns: list[PathTrxn | TrxnGroup] | tuple[PathTrxn | TrxnGroup, ...],
) -> Iterator[PathTrxn | TrxnGroup]:
    for txn in trxns:
        yield txn
        if isinstance(txn, TrxnGroup):
            yield from _traverse_trxns(txn.children_trxns)


def _transactions_with_priority_paths(
    transactions: tuple[PathTrxn | TrxnGroup, ...] | list[PathTrxn | TrxnGroup],
    parent_path: tuple[float, ...] = (),
) -> Iterator[tuple[PathTrxn | TrxnGroup, tuple[float, ...]]]:
    for txn in transactions:
        path = (*parent_path, txn.priority)
        yield txn, path
        if isinstance(txn, TrxnGroup):
            yield from _transactions_with_priority_paths(txn.children_trxns, path)


def _order_path(trxn: PathTrxn, graph: CheckedGraph) -> tuple[TrxnPathItem, ...]:
    if not trxn.path:
        return ()

    next_by_zone: dict[str, tuple[str, TrxnPathItem]] = {}
    for item in trxn.path:
        flow = graph.get_flow_by_id(item.flow_id)
        if item.factor >= 0:
            from_zone, to_zone = flow.from_zone, flow.to_zone
        else:
            from_zone, to_zone = flow.to_zone, flow.from_zone

        if from_zone in next_by_zone:
            raise ValueError(
                f"Transaction {trxn.id!r} branches at zone {from_zone!r}."
            )
        next_by_zone[from_zone] = (to_zone, item)

    starts = set(next_by_zone.keys())
    ends = {dest for dest, _ in next_by_zone.values()}
    roots = starts - ends
    if len(roots) != 1:
        raise ValueError(
            f"Transaction {trxn.id!r} does not form one continuous path."
        )

    ordered: list[TrxnPathItem] = []
    zone = next(iter(roots))
    visited = {zone}

    while zone in next_by_zone:
        zone, item = next_by_zone[zone]

        if zone in visited:
            raise ValueError(
                f"Transaction {trxn.id!r} contains a loop: "
                f"flow {item.flow_id!r} returns to zone {zone!r}."
            )

        visited.add(zone)
        ordered.append(item)

    if len(ordered) != len(trxn.path):
        raise ValueError(
            f"Transaction {trxn.id!r} does not form one continuous path."
        )
    return tuple(ordered)


def _build_checked_schedule(
    graph: CheckedGraph,
    raw_txns: list[PathTrxn | TrxnGroup],
) -> CheckedSchedule:
    seen: set[str] = set()
    for trxn in _traverse_trxns(raw_txns):
        if trxn.id in seen:
            raise ValueError(f"Duplicate transaction id: {trxn.id!r}")
        seen.add(trxn.id)
        if isinstance(trxn, PathTrxn):
            for item in trxn.path:
                if item.flow_id not in graph.flows_by_id:
                    raise ValueError(
                        f"Transaction {trxn.id!r} references "
                        f"unknown interzone-flow {item.flow_id!r}."
                    )

    next_default = DEFAULT_TRXN_PRIORITY

    def assign_priority(node: PathTrxn | TrxnGroup) -> None:
        nonlocal next_default
        if not (isinstance(node, PathTrxn) and node.is_slack):
            if node.priority == DEFAULT_TRXN_PRIORITY:
                node.priority = next_default
                next_default += 1
        if isinstance(node, TrxnGroup):
            for child in node.children_trxns:
                assign_priority(child)

    prepared = deepcopy(raw_txns)
    for txn in prepared:
        assign_priority(txn)
    for flow in graph.interzone_flows:
        prepared.append(
            PathTrxn(
                id=f"SLACK_{flow.from_zone}_TO_{flow.to_zone}_{flow.id}",
                path=[TrxnPathItem(flow_id=flow.id, factor=1)],
                upper_limit=None,
                is_slack=True,
            )
        )
        if flow.bidirectional:
            prepared.append(
                PathTrxn(
                    id=f"SLACK_{flow.to_zone}_TO_{flow.from_zone}_{flow.id}",
                    path=[TrxnPathItem(flow_id=flow.id, factor=-1)],
                    upper_limit=None,
                    is_slack=True,
                )
            )

    all_trxns_list: list[PathTrxn | TrxnGroup] = []
    priority_paths: dict[str, tuple[float, ...]] = {}
    for txn, ppath in _transactions_with_priority_paths(prepared):
        all_trxns_list.append(txn)
        priority_paths[txn.id] = ppath

    ordered_paths: dict[str, tuple[TrxnPathItem, ...]] = {}
    from_zones: dict[str, Zone] = {}
    to_zones: dict[str, Zone] = {}
    nf_zones: dict[str, str] = {}
    flow_trxns: dict[str, list[tuple[PathTrxn, TrxnPathItem]]] = {
        f.id: [] for f in graph.interzone_flows
    }

    for txn in all_trxns_list:
        if not isinstance(txn, PathTrxn):
            continue
        ordered = _order_path(txn, graph)
        ordered_paths[txn.id] = ordered

        if ordered:
            first_flow = graph.get_flow_by_id(ordered[0].flow_id)
            from_id = first_flow.from_zone if ordered[0].factor > 0 else first_flow.to_zone
            from_zones[txn.id] = graph.get_zone_by_id(from_id)

            last_flow = graph.get_flow_by_id(ordered[-1].flow_id)
            to_id = last_flow.to_zone if ordered[-1].factor > 0 else last_flow.from_zone
            to_zones[txn.id] = graph.get_zone_by_id(to_id)

        if not txn.is_slack:
            if txn.from_account is not None:
                from_zone = from_zones.get(txn.id)
                if from_zone is None:
                    raise ValueError(
                        f"Transaction {txn.id!r} has from_account "
                        f"{txn.from_account!r} but no path/source zone."
                    )
                if (from_zone.id, txn.from_account) not in graph.zone_accounts:
                    raise ValueError(
                        f"Transaction {txn.id!r} references from_account "
                        f"{txn.from_account!r}, which is not defined in its "
                        f"source zone {from_zone.id!r}."
                    )
            if txn.to_account is not None:
                to_zone = to_zones.get(txn.id)
                if to_zone is None:
                    raise ValueError(
                        f"Transaction {txn.id!r} has to_account "
                        f"{txn.to_account!r} but no path/destination zone."
                    )
                if (to_zone.id, txn.to_account) not in graph.zone_accounts:
                    raise ValueError(
                        f"Transaction {txn.id!r} references to_account "
                        f"{txn.to_account!r}, which is not defined in its "
                        f"destination zone {to_zone.id!r}."
                    )
            source = from_zones.get(txn.id)
            if source is not None and source.type == ZoneTypes.STREAM:
                nf_zones[txn.id] = source.id

        for leg in txn.path:
            flow_trxns[leg.flow_id].append((txn, leg))

    return CheckedSchedule(
        all_trxns=tuple(all_trxns_list),
        priority_paths=MappingProxyType(priority_paths),
        ordered_paths=MappingProxyType(ordered_paths),
        nf_zone_by_trxn_id=MappingProxyType(nf_zones),
        from_zone_by_trxn_id=MappingProxyType(from_zones),
        to_zone_by_trxn_id=MappingProxyType(to_zones),
        lookup_flow_trxns=MappingProxyType(
            {k: tuple(v) for k, v in flow_trxns.items()}
        ),
    )


def _validate_measurement_references(
    graph: CheckedGraph,
    measurements: MeasurementCollection,
) -> None:
    available_ids = {x.id for x in measurements.series}
    for flow in graph.interzone_flows:
        if flow.flow_type == FlowComponentsTypes.OBSERVATION:
            for m in flow.flow_measurements:
                if str(m.measurement_id) not in available_ids:
                    raise ValueError(
                        f"Interzone flow {flow.id!r} references missing "
                        f"measurement {m.measurement_id!r}."
                    )
        if flow.natural_flow_mode == NaturalFlowMode.SPECIFIED:
            for m in flow.nf_measurements:
                if str(m.measurement_id) not in available_ids:
                    raise ValueError(
                        f"Natural flow for {flow.id!r} references missing "
                        f"measurement {m.measurement_id!r}."
                    )
    for zone in graph.zones:
        for meas_id in zone.storage_meas_ids:
            if str(meas_id) not in available_ids:
                raise ValueError(
                    f"Zone {zone.id!r} references missing storage "
                    f"measurement {meas_id!r}."
                )


def _calculate_lags(
    graph: CheckedGraph,
) -> tuple[Mapping[str, int], Mapping[str, int]]:
    flow_lags: dict[str, float] = {}
    zone_lags: dict[str, float] = {}

    def set_flow_lag(flow: InterzoneFlow, lag: float) -> None:
        if flow.id in flow_lags:
            if not isclose(flow_lags[flow.id], lag, abs_tol=1e-9):
                raise ValueError(
                    f"Computed absolute lag times of {lag} for interzone-flow id: "
                    f'"{flow.id}" is inconsistent with existing value of '
                    f"{flow_lags[flow.id]}!"
                )
            return
        flow_lags[flow.id] = lag
        iter_over_zone(flow.to_zone, lag - flow.lag_to_zone)
        iter_over_zone(flow.from_zone, lag - flow.lag_from_zone)

    def iter_over_zone(zone_id: str, lag: float) -> None:
        if graph.get_zone_by_id(zone_id).type not in (
            ZoneTypes.STREAM,
            ZoneTypes.STORAGE,
        ):
            return
        zone_lags[zone_id] = lag
        for flow in graph.get_zone_inflows(zone_id):
            set_flow_lag(flow, lag + flow.lag_to_zone)
        for flow in graph.get_zone_outflows(zone_id):
            set_flow_lag(flow, lag + flow.lag_from_zone)

    for flow in graph.interzone_flows:
        if flow.id not in flow_lags:
            set_flow_lag(flow, 0.0)

    min_lag = (
        min([*flow_lags.values(), *zone_lags.values()]) if flow_lags else 0.0
    )
    zones = {zid: int(round(lag - min_lag)) for zid, lag in zone_lags.items()}
    flows = {fid: int(round(lag - min_lag)) for fid, lag in flow_lags.items()}
    return MappingProxyType(zones), MappingProxyType(flows)


def _balance_order(
    graph: CheckedGraph,
) -> tuple[tuple[str, tuple[InterzoneFlow, ...]], ...]:
    zone_calc_order: list[str] = []
    flow_balance_calcs: dict[str, list[str]] = {}
    residual_flows_by_zone: dict[str, list[InterzoneFlow]] = {}

    def add_calc(zone_id: str, required_by: str, flow: InterzoneFlow) -> None:
        flow_balance_calcs.setdefault(zone_id, []).append(required_by)
        residual_flows_by_zone.setdefault(zone_id, []).append(flow)

    for flow in graph.interzone_flows:
        if flow.flow_type == FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE:
            add_calc(flow.to_zone, flow.from_zone, flow)
        elif flow.flow_type == FlowComponentsTypes.FLOW_BALANCE_OF_SOURCE_ZONE:
            add_calc(flow.from_zone, flow.to_zone, flow)

    while flow_balance_calcs:
        dependencies = {
            dep for deps in flow_balance_calcs.values() for dep in deps
        }
        removed = 0
        for key in list(flow_balance_calcs.keys()):
            if key not in dependencies:
                zone_calc_order.append(key)
                del flow_balance_calcs[key]
                removed += 1
        if removed == 0:
            raise ValueError("Circular dependency in residual calculations!")

    return tuple((z, tuple(residual_flows_by_zone[z])) for z in zone_calc_order)


# ---------------------------------------------------------------------------
# Public Pipeline Stage Builders
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PeriodMeasPlan:
    """Inclusive dates for a report in the local calendar of each flow."""

    beg_date: str
    end_date: str
    execution_begin: str
    execution_end: str
    measurement_begin: str
    measurement_end: str
    zone_lags: Mapping[str, int]
    flow_lags: Mapping[str, int]


def plan_meas_period(
    accounting_graph: AccountingGraph, beg_date: str, end_date: str
) -> PeriodMeasPlan:
    """Plan before fetching measurements. prev_days is a minimum lookback."""
    return _plan_meas_period(_build_checked_graph(accounting_graph), beg_date, end_date)


def _plan_meas_period(
    graph: CheckedGraph, beg_date: str, end_date: str
) -> PeriodMeasPlan:
    begin, end = date.fromisoformat(beg_date), date.fromisoformat(end_date)
    if end < begin:
        raise ValueError("end_date precedes beg_date")

    # Note: these are both dictionaries where the values are absolute time lags.
    # EXECUTION_TIME = MEAS_TIME + LAG
    zones, flows = _calculate_lags(graph)

    # * Determine the execution period:
    exe_beg = begin + timedelta(days=min(flows.values(), default=0))
    exe_end = end + timedelta(days=max(flows.values(), default=0))

    # * Determine the required measurement period.
    storage_lags = [zones.get(z.id, 0) for z in graph.zones if z.storage_meas_ids]
    lookback = max(
        max(flows.values(), default=0),
        max(storage_lags, default=-1) + 1 # consider storage separately because change in storage requires prev day
    )
    meas_beg = exe_beg - timedelta(days=lookback)
    # Boundary flows use the same local dates as observations. Storage may
    # have a smaller lag than any flow, so include it at the trailing edge.
    newest_lag = min((*flows.values(), *storage_lags), default=0)
    meas_end = exe_end - timedelta(days=newest_lag)
    ids = {str(mid) for z in graph.zones for mid in z.storage_meas_ids}
    for flow in graph.interzone_flows:
        if flow.flow_type == FlowComponentsTypes.OBSERVATION:
            ids.update(str(m.measurement_id) for m in flow.flow_measurements)
        if flow.natural_flow_mode == NaturalFlowMode.SPECIFIED:
            ids.update(str(m.measurement_id) for m in flow.nf_measurements)
    return PeriodMeasPlan(
        begin.isoformat(), end.isoformat(), exe_beg.isoformat(), exe_end.isoformat(),
        meas_beg.isoformat(), meas_end.isoformat(), zones, flows,
    )


def _transaction_lags(
    schedule: CheckedSchedule,
    flow_lags: Mapping[str, int],
) -> Mapping[str, int]:
    """Use the first directed measurement, including its endpoint offset.

    Groups with one shared start lag inherit it. A group spanning different
    start dates gets the most downsteram lag.
    """
    starts: dict[str, set[int]] = {}
    result: dict[str, int] = {}

    # The checked schedule lists each parent before its children. Reversing it allows
    # us to calculate the children first.
    for txn in reversed(schedule.all_trxns):
        if isinstance(txn, TrxnGroup):
            lags = set()
            for child in txn.children_trxns:
                for lag in starts[child.id]:
                    lags.add(lag)
        else:
            path = schedule.ordered_paths[txn.id]
            lags = {flow_lags[path[0].flow_id]} if path else set()

        starts[txn.id] = lags

        # If every child has the same starting lag, that lag also applies to the parent.
        if len(lags) == 1:
            result[txn.id] = next(iter(lags))
        elif len(lags) > 1:
            result[txn.id] = min(lags)

    return MappingProxyType(result)


def validated_input(
    input: SolverInput,
    *,
    max_daily_apportionment: float | None = None,
) -> CheckedInput:
    """Validate the input and return a new data structure that contains additional
    info and helpers."""

    input.validate_period()
    graph = _build_checked_graph(input.accounting_graph)
    schedule = _build_checked_schedule(graph, input.txns)
    _validate_measurement_references(graph, input.measurements)
    period = _plan_meas_period(graph, input.beg_date, input.end_date)
    zone_lags, flow_lags = period.zone_lags, period.flow_lags
    balance_order = _balance_order(graph)

    unknown = input.external_natural_flows.keys() - graph.flows_by_id.keys()
    if unknown:
        raise ValueError(f"Unknown boundary natural flow IDs: {sorted(unknown)}")

    return CheckedInput(
        period=period,
        transaction_lags=_transaction_lags(schedule, flow_lags),
        beg_date=input.beg_date,
        end_date=input.end_date,
        measurement_begin=input.measurements.beg_date,
        measurement_end=input.measurements.end_date,
        measurement_series=MappingProxyType({
            series.id: tuple(series.values) for series in input.measurements.series
        }),
        external_natural_flows=MappingProxyType({
            name: MappingProxyType(dict(values))
            for name, values in input.external_natural_flows.items()
        }),
        graph=graph,
        schedule=schedule,
        zone_lags=zone_lags,
        flow_lags=flow_lags,
        balance_order=balance_order,
        max_daily_apportionment=(
            inf if max_daily_apportionment is None else max_daily_apportionment
        ),
    )


def build_slots(checked: CheckedInput) -> RuntimeSlots:
    """Allocate a deterministic, immutable 1D ``RuntimeSlots`` layout."""

    graph, schedule = checked.graph, checked.schedule
    transactions = {
        txn.id: txn
        for txn in schedule.all_trxns
        if not (isinstance(txn, PathTrxn) and txn.is_slack)
    }
    builder = _SlotBuilder(transactions)

    flow_coefficient_cache: dict[tuple, tuple[Slot, Slot]] = {}
    account_coefficient_cache: dict[tuple, tuple[Slot, Slot]] = {}

    def path_factor_signature(path, index):
        transitions = []
        for j in range(1, index + 1):
            previous = path[j - 1]
            item = path[j]
            transitions.append((
                previous.flow_id,
                previous.factor > 0,
                float(previous.loss_after),
                item.flow_id,
                item.factor > 0,
                float(item.loss_before),
            ))
        return tuple(transitions)

    def constant_fraction(loss):
        definitions = [interval.loss for interval in loss.intervals]
        if loss.default is not None:
            definitions.append(loss.default)
        if not loss.intervals:
            definitions.append(loss)
        values = {float(defn.segments[0].loss_slope) for defn in definitions}
        return next(iter(values)) if len(values) == 1 else None

    def path_factor_constant(path, index):
        factor = 1.0
        for j in range(1, index + 1):
            previous = path[j - 1]
            item = path[j]
            upstream = graph.get_flow_by_id(previous.flow_id)
            downstream = graph.get_flow_by_id(item.flow_id)
            upstream_exit_loss = (
                upstream.loss_to_zone if previous.factor > 0 else upstream.loss_from_zone
            )
            downstream_entry_loss = (
                downstream.loss_from_zone if item.factor > 0 else downstream.loss_to_zone
            )
            upstream_fraction = constant_fraction(upstream_exit_loss)
            downstream_fraction = constant_fraction(downstream_entry_loss)
            if upstream_fraction is None or downstream_fraction is None:
                return None
            factor *= (
                (1.0 - upstream_fraction)
                * (1.0 - previous.loss_after)
                * (1.0 - downstream_fraction)
                * (1.0 - item.loss_before)
            )
        return factor

    for name, txn in builder.transactions.items():
        if isinstance(txn, TrxnGroup):
            if (
                txn.upper_limit is None
                and txn.call_limit is None
                and txn.cumulative_limit is None
            ):
                raise UnsupportedBlockInput(f"Group {name!r} needs a finite daily limit")
            builder.groups[name] = builder.add(f"remaining_group[{name!r}]")
            for child in txn.children_trxns:
                builder.parents[child.id] = name
        else:
            path = schedule.ordered_paths[name]
            for index, item in enumerate(path):
                signature = (
                    "flow",
                    float(item.factor),
                    path_factor_signature(path, index),
                )
                pair = flow_coefficient_cache.get(signature)
                if pair is None:
                    path_constant = path_factor_constant(path, index)
                    coefficient_constant = (
                        None
                        if path_constant is None
                        else float(item.factor) * path_constant
                    )
                    pair = builder.coefficient_pair(
                        f"flow_coefficient[{(name, item.flow_id)!r}]",
                        first_sign=1 if item.factor > 0 else -1,
                        constant_value=coefficient_constant,
                    )
                    flow_coefficient_cache[signature] = pair
                builder.flow_coefficients[name, item.flow_id] = pair
            if txn.to_account is not None:
                signature = ("to_account", path_factor_signature(path, len(path) - 1))
                pair = account_coefficient_cache.get(signature)
                if pair is None:
                    account_constant = path_factor_constant(path, len(path) - 1)
                    pair = builder.coefficient_pair(
                        f"to_account_coefficient[{name!r}]",
                        constant_value=account_constant,
                    )
                    account_coefficient_cache[signature] = pair
                builder.to_account_coefficients[name] = pair
        builder.allocated[name] = builder.add(f"allocated[{name!r}]")
        builder.limits[name] = builder.add(f"remaining_limit[{name!r}]")
        builder.reference_cfs[name] = builder.add(f"reference_cfs[{name!r}]")

    for zone in graph.zones:
        for account in zone.accounts:
            key = (zone.id, account.id)
            if account.balance_floor is not None:
                builder.account_out_remaining[key] = builder.add(
                    f"remaining_account_out[{key!r}]"
                )
            if account.balance_ceiling is not None:
                builder.account_in_remaining[key] = builder.add(
                    f"remaining_account_in[{key!r}]"
                )

    for flow in graph.interzone_flows:
        builder.measurements[flow.id] = builder.add(f"remaining_measured[{flow.id!r}]")
        builder.measurement_available[flow.id] = builder.add(
            f"remaining_measured_available[{flow.id!r}]"
        )
        builder.measurement_forward_remaining[flow.id] = builder.add(
            f"remaining_measured_forward[{flow.id!r}]"
        )
        if flow.bidirectional:
            builder.measurement_reverse_remaining[flow.id] = builder.add(
                f"remaining_measured_reverse[{flow.id!r}]"
            )
        builder.loss_from_delivery[flow.id] = builder.add(
            f"loss_from_delivery[{flow.id!r}]", sign=1
        )
        builder.loss_to_delivery[flow.id] = builder.add(
            f"loss_to_delivery[{flow.id!r}]", sign=1
        )
        builder.flow_natural[flow.id] = builder.add(
            f"natural_flow_on_flow[{flow.id!r}]"
        )
        if flow.natural_flow_mode == NaturalFlowMode.SPECIFIED:
            builder.specified_natural_flow[flow.id] = builder.add(
                f"specified_natural_flow[{flow.id!r}]"
            )
        if flow.id in checked.external_natural_flows:
            builder.boundary_natural_flow[flow.id] = builder.add(
                f"boundary_natural_flow[{flow.id!r}]"
            )
            builder.boundary_natural_active[flow.id] = builder.add(
                f"boundary_natural_active[{flow.id!r}]", sign=1
            )

    for zone in graph.zones:
        if zone.type == ZoneTypes.STREAM:
            builder.natural_at_zone[zone.id] = builder.add(
                f"natural_at_zone[{zone.id!r}]"
            )
            builder.natural_flow[zone.id] = builder.add(f"remaining_nf[{zone.id!r}]")

    boundary_flow_ids = set(checked.external_natural_flows)
    calculated_outflows_by_zone: dict[str, list[InterzoneFlow]] = {}
    for flow in graph.interzone_flows:
        if flow.natural_flow_mode != NaturalFlowMode.CALCULATED:
            continue
        if (
            graph.get_zone_by_id(flow.from_zone).type == ZoneTypes.STREAM
            and graph.get_zone_by_id(flow.to_zone).type == ZoneTypes.STREAM
        ):
            calculated_outflows_by_zone.setdefault(flow.from_zone, []).append(flow)

    def nf_coefficient_constant(source: str, destination: str) -> float | None:
        if source == destination:
            return 1.0
        zone_id = source
        factor: float | None = 1.0
        visited: set[str] = set()
        while zone_id in calculated_outflows_by_zone:
            if zone_id in visited:
                return None
            visited.add(zone_id)
            candidates = calculated_outflows_by_zone[zone_id]
            if len(candidates) != 1:
                return None
            flow = candidates[0]
            if flow.id in boundary_flow_ids:
                factor = None
            from_fraction = constant_fraction(flow.loss_from_zone)
            to_fraction = constant_fraction(flow.loss_to_zone)
            if from_fraction is None or to_fraction is None:
                factor = None
            elif factor is not None:
                factor *= (1.0 - from_fraction) * (1.0 - to_fraction)
            zone_id = flow.to_zone
            if zone_id == destination:
                return factor
        return 0.0

    sources = {schedule.get_nf_zone_id(t) for t in builder.transactions.values()}
    valid_sources = sorted(s for s in sources if s is not None)
    for source in valid_sources:
        for zone in builder.natural_flow:
            constant = nf_coefficient_constant(source, zone)
            builder.nf_coefficients[source, zone] = builder.coefficient_pair(
                f"nf_coefficient[{(source, zone)!r}]",
                constant_value=constant,
            )

    def source_withdrawal_constant(transaction: PathTrxn) -> float | None:
        path = schedule.ordered_paths[transaction.id]
        if not path:
            return 0.0
        item = path[0]
        if item.loss_before >= 1.0:
            return None
        flow = graph.get_flow_by_id(item.flow_id)
        endpoint_loss = (
            flow.loss_from_zone if item.factor > 0 else flow.loss_to_zone
        )
        fraction = constant_fraction(endpoint_loss)
        if fraction is None or fraction >= 1.0:
            return None
        delivered = (1.0 - fraction) * (1.0 - item.loss_before)
        return abs(float(item.factor)) / delivered

    for name, transaction in builder.transactions.items():
        if not isinstance(transaction, PathTrxn):
            continue
        source = schedule.get_nf_zone_id(transaction)
        if source is None:
            continue
        source_constant = source_withdrawal_constant(transaction)
        for zone in builder.natural_flow:
            route_constant = nf_coefficient_constant(source, zone)
            constant = (
                None
                if source_constant is None or route_constant is None
                else source_constant * route_constant
            )
            builder.transaction_nf_coefficients[name, zone] = builder.coefficient_pair(
                f"transaction_nf_coefficient[{(name, zone)!r}]",
                constant_value=constant,
            )

    return builder.freeze()


def build_nf_operations(
    checked: CheckedInput, layout: RuntimeSlots
) -> NFOperations:
    """Build immutable stream-zone route descriptors and topological stream order."""

    routes: dict[str, list[NFRoute]] = {}
    indegree = dict.fromkeys(layout.natural_at_zone, 0)
    for flow in checked.graph.interzone_flows:
        if (
            flow.natural_flow_mode == NaturalFlowMode.CALCULATED
            and flow.from_zone in indegree
            and flow.to_zone in indegree
        ):
            routes.setdefault(flow.from_zone, []).append(
                NFRoute(
                    id=flow.id,
                    to_zone=flow.to_zone,
                    bidirectional=flow.bidirectional,
                )
            )
            indegree[flow.to_zone] += 1

    ready = deque(z for z, degree in indegree.items() if degree == 0)
    order: list[str] = []
    while ready:
        zone = ready.popleft()
        order.append(zone)
        for route in routes.get(zone, ()):
            indegree[route.to_zone] -= 1
            if indegree[route.to_zone] == 0:
                ready.append(route.to_zone)

    return NFOperations(
        routes=MappingProxyType({z: tuple(rs) for z, rs in routes.items()}),
        stream_order=tuple(order) if len(order) == len(indegree) else None,
    )


def _settled_storage_claimants(flow, checked, layout):
    """Identify storage deliveries with capacity that can only decrease."""
    if (flow.bidirectional or flow.flow_type != FlowComponentsTypes.OBSERVATION
            or flow.natural_flow_mode != NaturalFlowMode.ZERO
            or flow.id in checked.external_natural_flows):
        return ()
    schedule = checked.schedule
    claimants = tuple(txn.id for txn, _ in schedule.lookup_flow_trxns[flow.id] if not txn.is_slack)
    for name in claimants:
        path = schedule.ordered_paths[name]
        if name in layout.parents or path[0].flow_id != flow.id:
            return ()
        if any(leg.factor <= 0 or checked.graph.get_flow_by_id(leg.flow_id).bidirectional
               for leg in path):
            return ()
    return claimants


def build_spill_operations(
    checked: CheckedInput, layout: RuntimeSlots
) -> tuple[SpillCreditSpec, ...]:
    """Identify the signed release directions that can supply spill."""
    graph = checked.graph
    natural_types = {ZoneTypes.STREAM, ZoneTypes.SYSTEM_GAIN_LOSS}
    credits: list[SpillCreditSpec] = []
    for flow in graph.interzone_flows:
        source_type = graph.get_zone_by_id(flow.from_zone).type
        destination_type = graph.get_zone_by_id(flow.to_zone).type
        if source_type not in natural_types and destination_type in natural_types:
            factor = 1
            receiving_zone = flow.to_zone
        elif (
            flow.bidirectional
            and destination_type not in natural_types
            and source_type in natural_types
        ):
            factor = -1
            receiving_zone = flow.from_zone
        else:
            continue
        if receiving_zone not in layout.natural_flow:
            raise UnsupportedBlockInput(
                f"Spill on {flow.id!r} needs a receiving stream zone, got {receiving_zone!r}"
            )
        credits.append(
            SpillCreditSpec(
                flow_id=flow.id,
                factor=factor,
                receiving_zone=receiving_zone,
                available=layout.measurement_available[flow.id],
                settled_claimants=(
                    _settled_storage_claimants(flow, checked, layout)
                    if source_type == ZoneTypes.STORAGE else ()
                ),
            )
        )
    return tuple(credits)