# Utah Water Right Apportionment Solver

![test status](https://github.com/utahdwri/Apportionment-Solver/actions/workflows/python-app.yml/badge.svg)


## 1. After-the-fact distribution accounting
In Utah, water is distributed by priority in accordance with water rights. Accounting for this distribution is done after-the-fact, after measurements of diversions, reservoir storage, and streamflows are known are known. Because water users generally have a portfolio containing multiple direct flow water rights as well as contracts for storage or import water, measuring total deliveries alone is not enough. Distribution accounting subdivides the water actually diverted into the components representing water diverted under each authorization -- it colors or names the water that moved through the system.

The primary purpose of this accounting is to assess the degree that water is being distributed in accordance with priority. These results may also provide insights into the historical actual supply that a water right has recieved; this may be much lower than the paper entitlement in river systems with variable flows.

## 2. Solver Input
This library performs daily after-the-fact accounting, calculating apportionments for each water right and delivery authorization. The following is required:

- **An Accounting Graph** representing the physical and administrative network,
- **Measurements** of diversions, imports, streamflows, and storage volumes, and
- **A Transaction Schedule** defining the paths, priority ordering, and limits of water authorizations.

### 2.1. Stream Network Graph (`AccountingGraph`)

The `AccountingGraph` is a directed flow network composed of `Zone` nodes connected by `InterzoneFlow` arcs:

- **Zone Types (`ZoneTypes`):**
  - `STREAM`: Represents a river reach where natural flow accumulates, routes downstream, and can be diverted.
  - `USE`: Represents a diversion destination (such as a canal service area, municipal use, or reservoir evaporation sink).
  - `IMPORT`: Represents an external source bringing non-native or transbasin water into the system.
  - `STORAGE`: Represents a reservoir. Storage zones can reference end-of-day volume gauges (`storage_meas_ids`) and host tracked `ZoneAccount` balances.
  - `SYSTEM_GAIN_LOSS`: Represents the hydrological source of unmeasured reach gains and the destination of reach/conveyance losses.
  - `DEPLETION`: Represents consumptive depletion sinks for depletion accounting extensions.

- **Flow Direction & Bidirectionality:** Every `InterzoneFlow` defines a nominal direction from `from_zone` to `to_zone`. Setting `bidirectional=True` allows net physical flow to be negative (moving from `to_zone` to `from_zone`). Bidirectional arcs are typically used for river reach gain/loss connections (positive = gain into stream, negative = seepage loss from stream) and on-stream reservoir connections (positive = net diversion into storage, negative = net release from storage).

- **Natural Flow Modes (`NaturalFlowMode`):** Each `InterzoneFlow` governs how natural flow enters and routes through `STREAM` zones:
  - `CALCULATED`: Natural flow is computed and propagated upstream-to-downstream across `STREAM` zones, incorporating calculated reach gains/losses and endpoint conveyance losses. This is the automatic default for arcs connecting two `STREAM` zones or a `STREAM` and `SYSTEM_GAIN_LOSS` zone.
  - `SPECIFIED`: Natural flow on the arc is read directly from `nf_measurements` (for example, a gauged headwater inflow or explicitly apportioned tributary).
  - `ZERO`: The arc contributes no natural flow of its own (the default for `USE`, `IMPORT`, `STORAGE`, and `DEPLETION` connections), though unallocated storage releases or imports entering a stream can still create downstream spill credits.
  - **Upstream Boundary Natural Flows:** `SolverInput.external_natural_flows` optionally maps boundary `flow_id`s to `{date: value}` dictionaries when natural flow is passed in from an upstream model. On active days, any natural flow already consumed upstream of the boundary (`external_nf - measured_flow`) is deducted from downstream remaining natural flow so it cannot be apportioned twice.

- **Endpoint & Conveyance Losses (`LossDefinition`):** Losses occur at zone boundaries rather than mid-arc:
  - `loss_from_zone` removes a fraction of flow as it exits `from_zone`, and `loss_to_zone` removes a fraction as it enters `to_zone`. Individual transactions may also specify `loss_before` and `loss_after` fractions on any `TrxnPathItem`.
  - `LossDefinition.linear(fraction)` defines a constant fractional loss in `[0, 1]`, and `LossDefinition.time_varying_piecewise_linear(intervals, default=...)` selects loss definitions over inclusive `[beg_date, end_date]` `LossInterval`s. Reach gain/loss balances and natural-flow routing automatically account for endpoint losses.
  - *(Note: While `LossDefinition` can serialize multi-segment piecewise curves, the compiled solver currently supports constant and time-varying zero-intercept fractional losses and raises `UnsupportedBlockInput` for multi-segment or intercept loss curves.)*

### 2.2. Measurements (`MeasurementCollection`)

The physical flow along every `InterzoneFlow` must be determinable each day—either from gauge observations (`FlowComponentsTypes.OBSERVATION`) or from zone mass balance (`FLOW_BALANCE_OF_DESTINATION_ZONE` or `FLOW_BALANCE_OF_SOURCE_ZONE`, satisfying $\text{Inflow} = \text{Outflow} + \Delta\text{Storage}$). When `flow_measurements` is omitted on an arc entering `STORAGE` or linking `STREAM` and `SYSTEM_GAIN_LOSS`, the solver infers the appropriate flow-balance type automatically and solves dependent residual zones in topological order.

Storage series listed in `Zone.storage_meas_ids` represent **end-of-day** volumes, so storage change on day $t$ is $\Delta S(t) = S(t) - S(t - 1)$. Therefore, `measurements.beg_date` should begin at least one day prior to `SolverInput.beg_date` whenever storage changes (or multi-day lags) are active on the first simulation day. Multiple `storage_meas_ids` on a zone act as prioritized fallback gauges: the first series with valid readings on both day $t$ and day $t - 1$ is used.

#### Measurement Adjustment Factors
Each `FlowMeasurement(measurement_id, adjustment_factor=1.0)` multiplies its raw `MeasurementSeries` reading before summing across all measurements attached to an `InterzoneFlow` (or `nf_measurements`). Negative adjustment factors subtract return or reverse-direction gauges, while fractional factors scale or split a shared gauge. On one-way (`bidirectional=False`) observation arcs, negative combined totals are clamped to `0.0`.

#### Lag Adjustments
`InterzoneFlow.lag_from_zone` and `lag_to_zone` represent travel-time offsets entering or leaving a zone. At compile time, the solver traverses the graph to compute consistent integer day offsets for all zones and flows (raising `ValueError` if parallel paths imply conflicting lag totals). Daily flow balances and allocations are solved in lag-aligned hydrologic time and then shifted back so each `TrxnPathItem` is reported on the calendar date water physically crossed that arc.

### 2.3. Transaction Schedule (`PathTrxn` and `TrxnGroup`)

- **Transactions (`PathTrxn`):** A `PathTrxn` traces one continuous, non-branching path from a source `Zone` to a destination `Zone` across one or more `TrxnPathItem` legs. Natural-flow water rights originate at `STREAM` zones (and are constrained by routed natural flow), storage deliveries originate at `STORAGE` zones, and imports originate at `IMPORT` zones.
- **Transaction Components (`TrxnPathItem`):** Each leg specifies a `flow_id` and a direction `factor` (`+1` with the arc, `-1` against the arc, such as in an upstream exchange or reservoir release along a `STREAM -> STORAGE` arc). On every `InterzoneFlow`, the sum of allocated Transaction Components plus unallocated reporting slack equals the physical flow.
- **Group Hierarchies (`TrxnGroup`):** A `TrxnGroup` places child `PathTrxn`s (or nested `TrxnGroup`s) under a shared parent priority and finite cap—for example, a water right or supplemental group permitted to divert through multiple canals or points of diversion. Each transaction's effective priority is its hierarchical tuple `(parent_priority, child_priority, ...)`. During the parent group's priority block, children serve only as temporary feasibility witnesses to cap the group award at what can physically be realized; child routes are not locked in until their own sub-priority blocks execute, preventing premature route commitments from blocking equal-priority peers.
- **Daily, Cumulative, and Account Limits:**
  - **Daily & Call Limits:** `upper_limit` and `call_limit` accept a constant `float`, `None` (unbounded), or an `AccountingLimit` composed of half-open `[beg_date, end_date)` `AccountingLimitInterval`s. Active service windows can also be restricted with `beg_date` and `end_date` (inclusive), and an optional global ceiling can be set via `CompileOptions(max_daily_apportionment=...)`.
  - **Cumulative Limits:** `cumulative_limit` caps running multi-day volume across the simulation and optionally resets to zero on `cumulative_reset_before_MMDD` (accepting `'MMDD'` or `'MM-DD'`, such as `'04-01'` or `'10-01'`).
  - **Zone Account Limits (`ZoneAccount`):** Setting `from_account` or `to_account` on a `PathTrxn` links it to a `ZoneAccount(id, starting_balance, balance_floor, balance_ceiling)` in its source or destination zone. Daily withdrawals cannot reduce an account below `balance_floor` (charged in anchor units), and deposits cannot raise an account above `balance_ceiling` (credited in path-delivered units after conveyance losses). Account balances update at the close of each day, so deposits made today become available for withdrawal tomorrow.
- **Two-Phase Equal-Priority Sharing:** When multiple transactions share the exact same priority path, capacity is shared in two sequential phases using each transaction's daily entitlement (`reference_cfs`, determined before applying `max_daily_apportionment`):
  1. **Phase 1 (Unbounded authorizations, `reference_cfs = inf`):** Active unbounded transactions advance together at an equal `1:1` rate until each hits a physical, natural-flow, or account bottleneck.
  2. **Phase 2 (Finite authorizations, `0 < reference_cfs < inf`):** Remaining capacity is shared in proportion to each active member's `reference_cfs`. Whenever one or more members hit a bottleneck, they are fixed and proportional water-filling continues among the remaining unblocked members.

### 2.4. Specified Time Period

The solver operates on a daily timestep from `SolverInput.beg_date` through `SolverInput.end_date` (inclusive), which must fall within `[measurements.beg_date, measurements.end_date]`. Sub-daily and multi-day timesteps are not supported.

Travel-time lags currently support **nonnegative whole days only**. Both `InterzoneFlow.lag_from_zone` and `lag_to_zone` must be integer-valued (`1.0` is accepted; `0.5` and `1.5` raise `UnsupportedBlockInput`).

### 2.5. A Note on Units

The solver does not prescribe what units should be used for measurements or transaction limits, but whatever is used must be consistent. For example, if you provide daily diversion measuements in cfs, you'd need to also provide storage measurements in cfs-days, storage limits in cfs-days, and transaction limits in cfs-days. Or everything in acre-feet. Or everything in whatever, so long as it's consistent across the provided input.

### 2.6. Example Input

```python
from ut_water_apportionment import (
    AccountingGraph,
    FlowComponentsTypes,
    FlowMeasurement,
    InterzoneFlow,
    MeasurementCollection,
    MeasurementSeries,
    PathTrxn,
    SolverInput,
    TrxnPathItem,
    Zone,
    ZoneTypes,
    solve,
)

graph = AccountingGraph(
    zones=[
        Zone(id="RIVER", type=ZoneTypes.STREAM),
        Zone(id="SYS", type=ZoneTypes.SYSTEM_GAIN_LOSS),
        Zone(id="USER", type=ZoneTypes.USE),
    ],
    interzone_flows=[
        InterzoneFlow(
            id="RIVER>USER",
            from_zone="RIVER",
            to_zone="USER",
            flow_measurements=[FlowMeasurement(measurement_id="1")],
        ),
        InterzoneFlow(
            id="SYS>RIVER",
            from_zone="SYS",
            to_zone="RIVER",
            flow_type=FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE,
            bidirectional=True,
        ),
    ],
)

measurements = MeasurementCollection(
    beg_date="2000-01-01",
    end_date="2000-01-01",
    series=[MeasurementSeries(id="1", values=[12.0])],
)

schedule = [
    PathTrxn(id="TRXN_1", priority=1, upper_limit=3,  path=[TrxnPathItem(flow_id="RIVER>USER")]),
    PathTrxn(id="TRXN_2", priority=2, upper_limit=6,  path=[TrxnPathItem(flow_id="RIVER>USER")]),
    PathTrxn(id="TRXN_3", priority=3, upper_limit=12, path=[TrxnPathItem(flow_id="RIVER>USER")]),
    PathTrxn(id="TRXN_4", priority=4, upper_limit=4,  path=[TrxnPathItem(flow_id="RIVER>USER")]),
]

solver_input = SolverInput(
    beg_date="2000-01-01",
    end_date="2000-01-01",
    accounting_graph=graph,
    measurements=measurements,
    txns=schedule,
)

results = solve(solver_input)
results.print_apportionments()
```

---

## 3. Solver Output

Calling `solve(solver_input)` returns a `SolverOutput` object containing:

- `apportionments`: A list of `SolverOutputApportionment` records, one per transaction path leg per day:
  - `date` (`str`): Physical calendar date (`YYYY-MM-DD`) for that specific leg after unlagging.
  - `interzone_flow_id` (`str`): The `InterzoneFlow` traversed.
  - `txn_id` (`str`): Transaction ID, or an automatically generated unallocated slack ID.
  - `value` (`float`): Signed flow apportioned to the leg (negative values indicate flow opposite the arc's nominal direction).
  - `is_forward` (`bool`): Direction flag, preserving nominal leg orientation even when `value == 0.0`.
  - `reason` (`str | None`): Optional diagnostic tag.
- `compilation_report`: Execution telemetry dictionary (`{"execution_days": ..., "execution_lp_solves": ...}`).
- **Query & Display Helpers:**
  - `results.get_result_value(date=..., trxn_id=..., flow_id=...)` filters output records.
  - `results.print_apportionments(date=..., flow_id=..., txn_id=...)` prints a formatted table.
- **Unallocated Slack Rows:** Any physical flow not claimed by scheduled transactions is reported on automatic slack legs (`SLACK_<FROM>_TO_<TO>_<FLOW_ID>`). On `STREAM`-to-`STREAM` reaches, slack is further split into `<SLACK_ID>_NF` (remaining physical natural flow) and `<SLACK_ID>_CPI` (unallocated imported or reservoir carriage water).

For the example in Section 2.6, `results.print_apportionments(flow_id="RIVER>USER")` prints:

```text
Date       | Flow       | Transaction                     | Value | Direction | Reason
-----------+------------+---------------------------------+-------+-----------+-------
2000-01-01 | RIVER>USER | SLACK_RIVER_TO_USER_RIVER>USER  | 0.000 | Forward   |
2000-01-01 | RIVER>USER | TRXN_1                          | 3.000 | Forward   |
2000-01-01 | RIVER>USER | TRXN_2                          | 6.000 | Forward   |
2000-01-01 | RIVER>USER | TRXN_3                          | 3.000 | Forward   |
2000-01-01 | RIVER>USER | TRXN_4                          | 0.000 | Forward   |
```

By default, `solve(..., check_priority=True)` independently checks priority in the initial allocation and in spill replay. Each check uses the capacity available at the start of that pass and raises an `AssertionError` if an award could improve under that pass’s priority and sharing rules. With priority checking enabled, `compilation_report["whole_day_reallocation_opportunities"]` can contain one example per day of how a different whole-day allocation could improve an award by reopening committed decisions. Unit tests can additionally pass `check_expected_values=True` to validate against `TrxnPathItem.expected_values`.

---

## 4. The Apportionment Process

Although there are infinitely many ways to partition a known diversion between its several authorizations, there is only one correct solution to the apportionment problem. The correct solution satisfies the following rules:

### 4.1. Forward Distribution Rules & Lexicographic Max-Min Fairness

In the conceptual forward model, the Distributor allocates water according to four rules:

1. **Well-Defined Paths:** Every transaction follows a single continuous path from one source zone to one destination zone. Authorizations with multiple delivery routes are represented as separate child transactions under a `TrxnGroup`.
2. **Upper Limits:** No transaction (or group) may receive more water than its active daily, call, cumulative, or account capacity limit.
3. **Strict Priority Apportionment:** Senior transactions are maximized before junior transactions are considered. A transaction receives less than its limit only when its destination demand/measurement is saturated or its source supply (routed natural flow or storage/account balance) is exhausted.
4. **Equal-Priority Proportions:** Tied transactions share available capacity equally when unbounded (Phase 1) and proportionally to their `reference_cfs` limits when finite (Phase 2), freezing blocked members as bottlenecks are hit and continuing among unblocked peers.

Mathematically, Rules 3 and 4 correspond to **lexicographic max-min fairness** (hierarchical water-filling) across priority classes.

### 4.2. Inverse Accounting Challenges: Storage Ambiguity & Spills

When solving the inverse problem from net measurements, two physical phenomena require explicit tie-breaking and settlement conventions:

- **On-Stream Storage & Counterflow Ambiguity:** On-stream reservoirs can simultaneously divert stream inflow and release stored water, while storage gauges only reveal the *net* change ($\text{Inflow} - \text{Release} = \Delta S$).
  - In most situations, this does not create ambiguity because senior natural-flow rights, downstream gauges, and transaction limits pin one direction directly, and minimizing unnecessary component flow sets opposing flow to zero.
  - Genuine counterflow arises when a reservoir shows zero (or small) net change while stored water is physically released to supply a downstream delivery and an equal stream inflow fills storage—or when upstream exchanges move water against physical flow.
  - **Resolution Convention:** The solver always prefers the measured net direction first (minimizing gross component flow so phantom simultaneous fill-and-release is never invented to inflate diversions). Counterflow completion is unlocked on a bidirectional storage edge *only* when directional capacity is exhausted and a real, feasible same-or-junior opposite-direction transaction exists as a witness—while strictly protecting senior water rights and reserving any witness obligations required by later blocks.

- **Reservoir Releases & Import Spills:** After the full initial priority schedule finishes, the unassigned portion of measured releases and imports is reserved as **spill** and credited to downstream natural flow after losses. The solver then repeats the original priority classes for paths that start outside storage, using the remaining measurement, transaction, group, account, and natural-flow capacity. Mixed groups can replay their eligible children within the parent’s remaining limit. Equal-priority weights apply to the increments in that pass. Every initial award is fixed, including zero storage awards. Reporting and daily carryover use the sum of initial awards and spill increments.

- **Measurement Error:** Real-world gauges have measurement uncertainty, but for after-the-fact accounting the solver treats provided measurements as exact ground truth. Gauge reconciliation and QA/QC are handled upstream as a data management step.

### 4.3. Solver Objective Summary

Given observed net flows, network losses/lags, account balances, and transaction limits, each daily solve satisfies:

1. **Primary Objective (Lexicographic Priority & Fairness):** Maximize allocations from most senior to most junior priority class, applying two-phase water-filling (equal unbounded sharing followed by proportional `reference_cfs` sharing) within each tied class and preserving `TrxnGroup` feasibility.
2. **Secondary Objective (Minimal Component Flow):** Among priority-equivalent solutions on bidirectional and storage arcs, prefer the measured net direction and minimize total absolute Transaction Component flow so counterflow is used only when witnessed by feasible opposing transactions.

---

## 5. Practical Modeling Notes

### Modeling Common Water Right Limits
1. **Daily Diversion Limit:** Specified via `upper_limit` (constant `float` or seasonal `AccountingLimit`) and optional `call_limit` for administrative river calls.
2. **Annual or Seasonal Volume Limit:** Specified via `cumulative_limit` and `cumulative_reset_before_MMDD` (for example, `'10-01'` for water-year resets or `'01-01'` for calendar-year resets).
3. **Acreage / Duty Limits:** When a portfolio of supplemental water rights serves a shared irrigated acreage whose active acres vary, placing the rights as ordered children inside a `TrxnGroup` whose `upper_limit` reflects the active acreage duty caps combined diversions so the juniormost active right is curtailed first when partial acreage is irrigated.
4. **Reservoir Storage & Banked Accounts:** Modeled via `ZoneAccount` (`starting_balance`, `balance_floor`, `balance_ceiling`) paired with `from_account` and `to_account` on `PathTrxn`.
5. **Portable JSON Inputs:** `SolverInput` instances can be saved and reloaded with `solver_input.to_json("input.json", indent=2)` and `SolverInput.from_json("input.json")`.

---

## 6. Compiled Solver Architecture

Rather than building and solving a monolithic multi-leg linear program from scratch on every simulation day, `compile()` lowers a validated `SolverInput` into a **standalone, human-readable Python module** containing a zero-argument `execute()` function:

```python
from ut_water_apportionment import CompileOptions, compile

plan = compile(
    solver_input,
    options=CompileOptions(
        max_daily_apportionment=None,
        compile_to_formulas=True,
    ),
)

print(plan.code())                 # Inspect or save the exact standalone Python program
result = plan.solve()              # Execute the compiled plan and build SolverOutput
print(result.compilation_report)   # {'execution_days': ..., 'execution_lp_solves': ...}
```

For each priority block, the compiler selects the fastest exact representation available:

---

## 6. Compiled Solver Architecture

Rather than building and solving a monolithic multi-leg linear program from scratch on every simulation day, `compile()` lowers a validated `SolverInput` into a **standalone, human-readable Python module** containing a zero-argument `execute()` function:### 4.2. Forward Distribution Rules & Lexicographic Max-Min Fairness

In the conceptual forward model, the Distributor allocates water according to four rules:

1. **Well-Defined Paths:** Every transaction follows a single continuous path from one source zone to one destination zone. Authorizations with multiple delivery routes are represented as separate child transactions under a `TrxnGroup`.
2. **Upper Limits:** No transaction (or group) may receive more water than its active daily, call, cumulative, or account capacity limit.
3. **Strict Priority Apportionment:** Senior transactions are maximized before junior transactions are considered. A transaction receives less than its limit only when its destination demand/measurement is saturated or its source supply (routed natural flow or storage/account balance) is exhausted.
4. **Equal-Priority Proportions:** Tied transactions share available capacity equally when unbounded (Phase 1) and proportionally to their `reference_cfs` limits when finite (Phase 2), freezing blocked members as bottlenecks are hit and continuing among unblocked peers.

Mathematically, Rules 3 and 4 correspond to **lexicographic max-min fairness** (hierarchical water-filling) across priority classes.

Because measurements, limits, natural-flow routing, and allocation blocks are emitted directly into the generated source code, saving `plan.code()` to a `.py` file produces a self-contained script (`python compiled_plan.py` writes JSON results to `stdout`) with zero runtime dependency on `ut_water_apportionment`—and zero `scipy`/`numpy` dependency when priority checking is disabled and all initial and replay blocks compile to analytical formulas.