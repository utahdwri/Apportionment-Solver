"""Run against the revised src.zip. The alternate order is for this example only."""
from ut_water_apportionment import (
    AccountingGraph, FlowComponentsTypes, FlowMeasurement, InterzoneFlow,
    MeasurementCollection, MeasurementSeries, PathTrxn, SolverInput, TrxnPathItem,
    Zone, ZoneTypes, compile as compile_plan,
)

def build(priority_b):
    date = "2025-01-01"
    zones = [Zone("SYS", ZoneTypes.SYSTEM_GAIN_LOSS), Zone("STORAGE", ZoneTypes.STORAGE)]
    zones += [Zone(zone, ZoneTypes.STREAM) for zone in ("A", "B", "C")]
    zones += [Zone(zone, ZoneTypes.USE) for zone in ("USER", "OTHER")]
    observations = [
        ("SPILL", "STORAGE", "A"), ("A>C", "A", "C"), ("B>C", "B", "C"),
        ("C>USER", "C", "USER"), ("C>OTHER", "C", "OTHER"),
    ]
    flows = [InterzoneFlow(name, start, end, flow_measurements=[FlowMeasurement(name)])
             for name, start, end in observations]
    flows.extend(InterzoneFlow("gain_" + zone, "SYS", zone, bidirectional=True,
                              flow_type=FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE)
                 for zone in ("A", "B", "C"))
    txns = [
        PathTrxn("T_A", priority=1, upper_limit=10,
                 path=[TrxnPathItem("A>C"), TrxnPathItem("C>USER")]),
        PathTrxn("T_B", priority=priority_b, upper_limit=10,
                 path=[TrxnPathItem("B>C"), TrxnPathItem("C>USER")]),
    ]
    measurements = MeasurementCollection(
        [MeasurementSeries(name, [10]) for name, _, _ in observations], date, date,
    )
    return SolverInput(AccountingGraph(zones, flows), txns, measurements, date, date)


def apportionment_pair(rows):
    by_transaction = {transaction: amount for _, flow, transaction, amount, *_ in rows
                      if flow == "C>USER"}
    return by_transaction["T_A"], by_transaction["T_B"]


def run_generated(plan, *, credit_first):
    namespace = {}
    source = plan.code()
    if credit_first:
        # For this input no transaction uses the spill edge. Its credit can
        # therefore be held fixed while checking the alternate allocation.
        start = source.index("def _allocate_day(")
        end = source.index("    return lp_solves", start)
        allocation = source[start:end]
        credit = "    _apply_spill_credits(state)\n"
        assert allocation.count(credit) == 1
        before_sweep = "    _validate_direct_inputs(state)\n"
        assert allocation.count(before_sweep) == 1
        allocation = allocation.replace(credit, "").replace(before_sweep, before_sweep + credit)
        source = source[:start] + allocation + source[end:]
    exec(compile(source, "<counterexample>", "exec"), namespace)
    credits = []
    apply_credit = namespace["_apply_spill_credits"]

    def track_credit(state):
        amount = apply_credit(state)
        credits.append(amount)
        return amount

    namespace["_apply_spill_credits"] = track_credit
    result = namespace["execute"]()
    return apportionment_pair(result["apportionments"]), credits


if __name__ == "__main__":
    for label, rank_b, expected_alternative in (
        ("A senior to B", 2, (10.0, 0.0)),
        ("A and B tied", 1, (5.0, 5.0)),
    ):
        plan = compile_plan(build(rank_b))
        current, current_credits = run_generated(plan, credit_first=False)
        alternative, alternative_credits = run_generated(plan, credit_first=True)
        assert current == (0.0, 10.0)
        assert alternative == expected_alternative
        assert current_credits == alternative_credits == [10.0]
        print(f"{label}: current {current}, alternative {alternative}, credit {current_credits[0]} cfs")
