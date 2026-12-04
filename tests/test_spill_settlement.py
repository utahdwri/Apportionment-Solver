"""Priority regressions reduced from Cottonwood and Provo."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ut_water_apportionment import (
    AccountingGraph, CompileOptions, FlowComponentsTypes, FlowMeasurement,
    InterzoneFlow, MeasurementCollection, MeasurementSeries, NaturalFlowMode, PathTrxn,
    SolverInput, TrxnGroup, TrxnPathItem, Zone, ZoneAccount, ZoneTypes, compile as compile_plan, solve,
)


DAY = "2025-01-01"


def river_problem(zones, readings, transactions, *, bidirectional=("RES",)):
    """Each reading gives the destination and measured outflow from RIVER."""
    flows = [
        InterzoneFlow(name, "RIVER", destination, bidirectional=destination in bidirectional,
                      flow_measurements=[FlowMeasurement(name)])
        for name, destination, _ in readings
    ]
    flows.append(InterzoneFlow(
        "GAIN", "SYS", "RIVER", bidirectional=True,
        flow_type=FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE,
    ))
    return SolverInput(
        AccountingGraph([Zone("SYS", ZoneTypes.SYSTEM_GAIN_LOSS),
                         Zone("RIVER", ZoneTypes.STREAM), *zones], flows),
        transactions,
        MeasurementCollection([MeasurementSeries(name, [value]) for name, _, value in readings], DAY, DAY),
        DAY, DAY,
    )


class SpillSettlementTests(unittest.TestCase):
    def check_spill(self, problem, expected):
        for formulas in (True, False):
            with self.subTest(compile_to_formulas=formulas):
                options = CompileOptions(compile_to_formulas=formulas)
                output = solve(problem, options, check_expected_values=True)
                spill, = output.get_result_value(date=DAY, flow_id="RELEASE",
                                                 trxn_id="SLACK_RES_TO_RIVER_RELEASE")
                self.assertAlmostEqual(spill.value, expected)

    def test_cottonwood_cannot_refill_a_fully_spilling_reservoir(self):
        """A provisional counterflow witness cannot turn 6 cfs of spill into 8.

        Both the outlet and the reservoir release measure 6 cfs, leaving no
        original natural flow. The junior delivery can cover the outlet using
        a reverse accounting leg on a one-way flow. It leaves no outlet demand
        for WITNESS, so the whole measured reservoir release is spill.

        JUNIOR keeps the full diversion, and the credited release is reserved
        on the reservoir edge. SENIOR and FILL both receive zero in replay.
        """
        problem = river_problem(
            [Zone("RES", ZoneTypes.STORAGE), Zone("PAPER", ZoneTypes.STORAGE),
             Zone("USE", ZoneTypes.USE)],
            [("RELEASE", "RES", -6), ("OTHER_SOURCE", "PAPER", 0), ("DIV", "USE", 6)],
            [
                PathTrxn("SENIOR", priority=1, upper_limit=4,
                         path=[TrxnPathItem("DIV", expected_values=[0])]),
                PathTrxn("FILL", priority=2, upper_limit=6,
                         path=[TrxnPathItem("RELEASE", expected_values=[0])]),
                PathTrxn("JUNIOR", priority=3, upper_limit=6, path=[
                    TrxnPathItem("OTHER_SOURCE", factor=-1, expected_values=[-6]),
                    TrxnPathItem("DIV", expected_values=[6]),
                ]),
                PathTrxn("WITNESS", priority=4, upper_limit=6, path=[
                    TrxnPathItem("RELEASE", factor=-1, expected_values=[0]),
                    TrxnPathItem("DIV", expected_values=[0]),
                ]),
            ],
        )
        self.check_spill(problem, -6)

    def test_cottonwood_storage_deliveries_keep_their_outlets(self):
        """The 8 cfs of spill leaves both 2 cfs storage deliveries intact.

        The senior group's two children take 2 cfs each in the first pass.
        After both storage deliveries, only B has remaining room, so all
        4 cfs of the group's replay award goes to B.
        """
        account = ZoneAccount("ACCOUNT", starting_balance=4, balance_floor=0)
        problem = river_problem(
            [Zone("RES", ZoneTypes.STORAGE, accounts=[account]), Zone("USE", ZoneTypes.USE)],
            [("RELEASE", "RES", -12), ("A", "USE", 4), ("B", "USE", 8), ("OTHER", "USE", 4)],
            [
                TrxnGroup("GROUP", priority=1, upper_limit=8, children_trxns=[
                    PathTrxn("CHILD_A", priority=1, upper_limit=8,
                             path=[TrxnPathItem("A", expected_values=[2])]),
                    PathTrxn("CHILD_B", priority=1, upper_limit=8,
                             path=[TrxnPathItem("B", expected_values=[6])]),
                ]),
                PathTrxn("JUNIOR", priority=2, upper_limit=4,
                         path=[TrxnPathItem("B", expected_values=[0])]),
                PathTrxn("STORE_A", priority=3, upper_limit=4, from_account="ACCOUNT",
                         path=[TrxnPathItem("RELEASE", factor=-1, expected_values=[-2]),
                               TrxnPathItem("A", expected_values=[2])]),
                PathTrxn("STORE_B", priority=4, upper_limit=4, from_account="ACCOUNT",
                         path=[TrxnPathItem("RELEASE", factor=-1, expected_values=[-2]),
                               TrxnPathItem("B", expected_values=[2])]),
            ],
        )
        self.check_spill(problem, -8)

    def test_initial_priority_check_catches_storage_delivery_displacing_senior(self):
        problem = river_problem(
            [Zone("RES", ZoneTypes.STORAGE), Zone("USE", ZoneTypes.USE)],
            [("RELEASE", "RES", -4), ("DIV", "USE", 4), ("OTHER", "USE", 4)],
            [
                PathTrxn("NATURAL", priority=1, upper_limit=4,
                         path=[TrxnPathItem("DIV", expected_values=[4])]),
                PathTrxn("DELIVERY", priority=2, upper_limit=4, path=[
                    TrxnPathItem("RELEASE", factor=-1, expected_values=[0]),
                    TrxnPathItem("DIV", expected_values=[0]),
                ]),
            ],
        )
        self.check_spill(problem, -4)

        plan = compile_plan(problem)
        namespace = plan._executor.__globals__
        senior, storage = namespace["_block_0"], namespace["_block_1"]

        def allocate_junior_first(state, day, deferrals):
            return storage(state, deferrals) + senior(state)

        with patch.dict(namespace, _allocate_day=allocate_junior_first):
            with self.assertRaisesRegex(AssertionError, r"Priority violation.*'NATURAL'.*initial allocation"):
                plan.solve(check_priority=True)

    def test_senior_peers_share_available_spill_room_before_junior(self):
        problem = river_problem(
            [Zone("RES", ZoneTypes.STORAGE), Zone("USE", ZoneTypes.USE)],
            [("RELEASE", "RES", -8), ("DIV", "USE", 10), ("OUTLET", "USE", 2)],
            [
                PathTrxn("A", priority=1, upper_limit=12,
                         path=[TrxnPathItem("DIV", expected_values=[20 / 3])]),
                PathTrxn("B", priority=1, upper_limit=6,
                         path=[TrxnPathItem("DIV", expected_values=[10 / 3])]),
                PathTrxn("JUNIOR", priority=2, upper_limit=10,
                         path=[TrxnPathItem("DIV", expected_values=[0])]),
                PathTrxn("DELIVERY", priority=3, upper_limit=2, path=[
                    TrxnPathItem("RELEASE", factor=-1, expected_values=[-2]),
                    TrxnPathItem("OUTLET", expected_values=[2]),
                ]),
            ],
        )
        self.check_spill(problem, -6)

        plan = compile_plan(problem)
        namespace = plan._executor.__globals__
        check_replay = namespace["_check_replay_priority"]

        def award_spill_to_junior(day, opening, final, deferrals):
            final[namespace["S_ALLOCATED_A"]] -= 1
            final[namespace["S_ALLOCATED_JUNIOR"]] += 1
            check_replay(day, opening, final, deferrals)

        with patch.dict(namespace, _check_replay_priority=award_spill_to_junior):
            with self.assertRaisesRegex(AssertionError, r"Priority violation.*'A'.*spill replay"):
                plan.solve(check_priority=True)

    def test_mixed_group_replays_only_eligible_children_with_remaining_parent_limit(self):
        problem = river_problem(
            [Zone("RES", ZoneTypes.STORAGE), Zone("USE", ZoneTypes.USE)],
            [("RELEASE", "RES", -10), ("DIV", "USE", 9), ("OUTLET", "USE", 3)],
            [TrxnGroup("PARENT", priority=1, upper_limit=5, children_trxns=[
                PathTrxn("NATURAL", priority=1, upper_limit=9,
                         path=[TrxnPathItem("DIV", expected_values=[2])]),
                PathTrxn("STORAGE", priority=2, upper_limit=3, path=[
                    TrxnPathItem("RELEASE", factor=-1, expected_values=[-3]),
                    TrxnPathItem("OUTLET", expected_values=[3]),
                ]),
            ])],
        )
        self.check_spill(problem, -7)

        # Give the parent 2 cfs of replay room. The first pass still gives
        # its children the same 2 + 3 cfs, and the replay only adds to NATURAL.
        problem.txns[0].upper_limit = 7
        problem.txns[0].children_trxns[0].path[0].expected_values = [4]
        self.check_spill(problem, -7)

    def test_replay_fill_cannot_use_a_new_storage_delivery_as_witness(self):
        problem = river_problem(
            [Zone("RES", ZoneTypes.STORAGE), Zone("OTHER_RES", ZoneTypes.STORAGE),
             Zone("USE", ZoneTypes.USE)],
            [("RELEASE", "RES", -6), ("OTHER_EDGE", "OTHER_RES", 0), ("DIV", "USE", 6)],
            [
                PathTrxn("FILL", priority=1, upper_limit=6,
                         path=[TrxnPathItem("OTHER_EDGE", expected_values=[0])]),
                PathTrxn("WITNESS", priority=2, upper_limit=6, path=[
                    TrxnPathItem("OTHER_EDGE", factor=-1, expected_values=[0]),
                    TrxnPathItem("DIV", expected_values=[0]),
                ]),
                PathTrxn("NATURAL", priority=3, upper_limit=6,
                         path=[TrxnPathItem("DIV", expected_values=[6])]),
            ],
            bidirectional=("RES", "OTHER_RES"),
        )
        self.check_spill(problem, -6)

    def test_initial_and_replay_awards_count_once_against_cumulative_limit(self):
        problem = river_problem(
            [Zone("RES", ZoneTypes.STORAGE), Zone("USE", ZoneTypes.USE)],
            [("RELEASE", "RES", -6), ("DIV", "USE", 8)],
            [TrxnGroup("PARENT", priority=1, upper_limit=8, cumulative_limit=9, children_trxns=[
                PathTrxn("NATURAL", priority=1, upper_limit=8,
                         path=[TrxnPathItem("DIV", expected_values=[8, 1])]),
            ])],
        )
        problem.end_date = "2025-01-02"
        problem.measurements = MeasurementCollection(
            [MeasurementSeries("RELEASE", [-6, -6]), MeasurementSeries("DIV", [8, 8])],
            DAY, problem.end_date,
        )
        solve(problem, check_expected_values=True)

    def test_spill_credits_only_release_not_already_counted_as_natural_flow(self):
        problem = river_problem(
            [Zone("RES", ZoneTypes.STORAGE), Zone("USE", ZoneTypes.USE)],
            [("RELEASE", "RES", -6), ("DIV", "USE", 10)],
            [PathTrxn("NATURAL", priority=1, upper_limit=10,
                      path=[TrxnPathItem("DIV", expected_values=[6])])],
        )
        flows = {flow.id: flow for flow in problem.accounting_graph.interzone_flows}
        release = flows["RELEASE"]
        release.natural_flow_mode = NaturalFlowMode.SPECIFIED
        release.nf_measurements = [FlowMeasurement("RELEASE_NF")]
        flows["GAIN"].natural_flow_mode = NaturalFlowMode.ZERO
        problem.measurements = MeasurementCollection([
            MeasurementSeries("RELEASE", [-6]), MeasurementSeries("RELEASE_NF", [-4]),
            MeasurementSeries("DIV", [10]),
        ], DAY, DAY)
        self.check_spill(problem, -6)

    def test_provo_nearly_tied_reported_group_totals(self):
        """A child-sum discrepancy of 5e-8 cfs cannot justify taking a peer's award.

        Two groups with weights 0.043 and 0.011 each receive half their weight.
        Move a known amount between reported children, preserving the measured
        diversion. The first transfer models roundoff in the real group totals.
        The second introduces an inequity well above the check's 1e-6 cfs tolerance.
        """
        groups = [
            TrxnGroup(name, priority=1, upper_limit=cap, children_trxns=[
                PathTrxn(name + suffix, priority=1, upper_limit=cap,
                         path=[TrxnPathItem("DIV", expected_values=[cap / 4])])
                for suffix in ("_A", "_B")
            ]) for name, cap in (("LARGE", 0.043), ("SMALL", 0.011))
        ]
        storage_delivery = PathTrxn("DELIVERY", priority=2, upper_limit=0.003, path=[
            TrxnPathItem("RELEASE", factor=-1, expected_values=[-0.003]),
            TrxnPathItem("DELIVERY_OUTLET", expected_values=[0.003]),
        ])
        problem = river_problem(
            [Zone("RES", ZoneTypes.STORAGE), Zone("USE", ZoneTypes.USE)],
            [("DIV", "USE", 0.027), ("DELIVERY_OUTLET", "USE", 0.003), ("RELEASE", "RES", -0.021)],
            [*groups, storage_delivery],
        )
        self.check_spill(problem, -0.018)
        plan = compile_plan(problem)
        namespace = plan._executor.__globals__
        allocate_day = namespace["_allocate_day"]
        large = namespace["S_ALLOCATED_LARGE_A"]
        small = namespace["S_ALLOCATED_SMALL_A"]

        def with_transfer(shift):
            def allocate(state, day, deferrals):
                calls = allocate_day(state, day, deferrals)
                state[large] -= shift
                state[small] += shift
                return calls

            return allocate

        for shift in (5e-8, 2e-5):
            with self.subTest(transfer=shift), patch.dict(
                namespace, _allocate_day=with_transfer(shift),
            ), patch("ut_water_apportionment.solver.compile", return_value=plan):
                if shift < 1e-6:
                    solve(problem)
                else:
                    solve(problem, check_priority=False)
                    with self.assertRaisesRegex(AssertionError, r"Priority violation.*LARGE"):
                        solve(problem)

    def test_standalone_priority_check_without_spill(self):
        problem = river_problem(
            [Zone("USE", ZoneTypes.USE)],
            [("DIV", "USE", 8.0)],
            [PathTrxn(name, priority=1, upper_limit=10.0, path=[TrxnPathItem("DIV")])
             for name in ("A", "B")],
        )
        with TemporaryDirectory() as directory:
            script = Path(directory) / "apportionment.py"
            script.write_text(compile_plan(problem).code(), encoding="utf-8")
            unchecked = subprocess.run(
                [sys.executable, "-I", "-S", str(script)],
                check=True, capture_output=True, text=True,
            )
            checked = subprocess.run(
                [sys.executable, "-I", str(script), "--check-priority"],
                check=True, capture_output=True, text=True,
            )

        self.assertEqual(json.loads(checked.stdout), json.loads(unchecked.stdout))
        apportionments = json.loads(checked.stdout)["apportionments"]
        self.assertEqual({row[2]: row[3] for row in apportionments if row[2] in {"A", "B"}},
                         {"A": 4.0, "B": 4.0})

    def test_standalone_rejects_water_awarded_to_junior(self):
        """Reversing two awards preserves the diversion but violates seniority."""
        problem = river_problem(
            [Zone("USE", ZoneTypes.USE)],
            [("DIV", "USE", 8.0)],
            [
                PathTrxn("SENIOR", priority=1, upper_limit=10.0, path=[TrxnPathItem("DIV")]),
                PathTrxn("JUNIOR", priority=2, upper_limit=10.0, path=[TrxnPathItem("DIV")]),
            ],
        )
        generated = compile_plan(problem).code()
        main = 'if __name__ == "__main__":'
        # Change only the fixture's generated code. Both awards use the same
        # path, so swapping them leaves the measured flow and limits satisfied.
        override = """
_allocate_correctly = _allocate_day

def _allocate_day(state, day, deferrals):
    calls = _allocate_correctly(state, day, deferrals)
    senior = state[S_ALLOCATED_SENIOR]
    state[S_ALLOCATED_SENIOR] = state[S_ALLOCATED_JUNIOR]
    state[S_ALLOCATED_JUNIOR] = senior
    return calls

"""
        with TemporaryDirectory() as directory:
            script = Path(directory) / "apportionment.py"
            script.write_text(generated, encoding="utf-8")
            command = [sys.executable, "-I", str(script)]
            checked = subprocess.run(
                [*command, "--check-priority"], check=True, capture_output=True, text=True,
            )

            script.write_text(generated.replace(main, override + main, 1), encoding="utf-8")
            unchecked = subprocess.run(command, check=True, capture_output=True, text=True)
            rejected = subprocess.run([*command, "--check-priority"], capture_output=True, text=True)

        for output, expected in ((checked, {"SENIOR": 8.0, "JUNIOR": 0.0}),
                                 (unchecked, {"SENIOR": 0.0, "JUNIOR": 8.0})):
            self.assertEqual(
                {row[2]: row[3] for row in json.loads(output.stdout)["apportionments"]
                 if row[2] in expected},
                expected,
            )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(rejected.stdout, "")
        self.assertRegex(
            rejected.stderr,
            rf"AssertionError: Priority violation on {DAY} for 'SENIOR'.*Award 0 can increase to 8",
        )
