"""Regressions for applying priority after transaction-dependent spill is known."""
import unittest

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


class ResidualSpillPriorityTests(unittest.TestCase):

    def _problem(self, *, priority_b, expected_a, expected_b):
        day = "2025-01-01"
        measured_flows = [
            ("RELEASE", "STORAGE", "A", 10),
            ("A>DELIVERY_USER", "A", "DELIVERY_USER", 10),
            ("A>C", "A", "C", 6),
            ("B>C", "B", "C", 10),
            ("C>USER", "C", "USER", 10),
            ("C>OTHER", "C", "OTHER", 6),
        ]
        flows = [
            InterzoneFlow(flow_id, source, destination,
                          flow_measurements=[FlowMeasurement(flow_id)])
            for flow_id, source, destination, _ in measured_flows
        ]
        flows.extend(
            InterzoneFlow(
                f"GAIN_{zone}", "SYS", zone, bidirectional=True,
                flow_type=FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE,
            )
            for zone in ("A", "B", "C")
        )
        return SolverInput(
            beg_date=day,
            end_date=day,
            accounting_graph=AccountingGraph(
                zones=[
                    Zone("SYS", ZoneTypes.SYSTEM_GAIN_LOSS),
                    Zone("STORAGE", ZoneTypes.STORAGE),
                    Zone("A", ZoneTypes.STREAM),
                    Zone("B", ZoneTypes.STREAM),
                    Zone("C", ZoneTypes.STREAM),
                    Zone("DELIVERY_USER", ZoneTypes.USE),
                    Zone("USER", ZoneTypes.USE),
                    Zone("OTHER", ZoneTypes.USE),
                ],
                interzone_flows=flows,
            ),
            measurements=MeasurementCollection(
                beg_date=day, end_date=day,
                series=[MeasurementSeries(flow_id, [value])
                        for flow_id, _, _, value in measured_flows],
            ),
            txns=[
                PathTrxn(
                    "LOCAL_RIGHT", priority=1, upper_limit=6,
                    path=[TrxnPathItem("A>DELIVERY_USER", expected_values=[6])],
                ),
                PathTrxn(
                    "STORAGE_DELIVERY", priority=2, upper_limit=10,
                    path=[
                        TrxnPathItem("RELEASE", expected_values=[4]),
                        TrxnPathItem("A>DELIVERY_USER", expected_values=[4]),
                    ],
                ),
                PathTrxn(
                    "TRXN_A", priority=3, upper_limit=10,
                    path=[
                        TrxnPathItem("A>C", expected_values=[expected_a]),
                        TrxnPathItem("C>USER", expected_values=[expected_a]),
                    ],
                ),
                PathTrxn(
                    "TRXN_B", priority=priority_b, upper_limit=10,
                    path=[
                        TrxnPathItem("B>C", expected_values=[expected_b]),
                        TrxnPathItem("C>USER", expected_values=[expected_b]),
                    ],
                ),
            ],
        )

    def test_residual_spill_obeys_priority_at_shared_diversion(self):
        """Preserve senior awards, then apply priority to the residual spill.

        [STORAGE]
         |
         | 10cfs
         v                                          LOCAL_RIGHT     : priority 1,  6cfs, A>DELIVERY_USER
        [ ] --------10--------> [DELIVERY_USER]     STORAGE_DELIVERY: priority 2, 10cfs, STORAGE>A>DELIVERY_USER
        [A]                                         TRXN_A          : priority 3, 10cfs, A>C>USER
        [ ] -- 6--> [ ] --10--> [USER]              TRXN_B          : priority ?, 10cfs, B>C>USER
                    [C]
        [B] --10--> [ ] -- 6--> [OTHER]

        A has 6 cfs of original natural flow and a 10 cfs reservoir release.
        LOCAL_RIGHT uses all 6 cfs of original natural flow and leaves 4 cfs
        of room at its diversion for STORAGE_DELIVERY. Only the remaining
        6 cfs of the release is spill. B has 10 cfs of original natural flow.

        Both downstream rights share the 10 cfs C>USER diversion. The current
        solver gives B the whole diversion before it credits A's residual
        spill. Either expected split fits the measured flows and preserves
        the 6 cfs local right and the 4 cfs storage delivery.
        """
        for priority_b, expected_a, expected_b in ((4, 6, 4), (3, 5, 5)):
            with self.subTest(priority_b=priority_b):
                problem = self._problem(
                    priority_b=priority_b, expected_a=expected_a, expected_b=expected_b,
                )
                result = solve(problem, check_expected_values=True)
                spill, = result.get_result_value(
                    date=problem.beg_date, flow_id="RELEASE",
                    trxn_id="SLACK_STORAGE_TO_A_RELEASE",
                )
                self.assertAlmostEqual(spill.value, 6)


if __name__ == "__main__":
    unittest.main()
