import unittest

from ut_water_apportionment import (
    AccountingGraph,
    CompileOptions,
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


class CounterflowPriorityTests(unittest.TestCase):
    def test_counterflow_preserves_equal_shares_with_positive_net_inflow(self):
        """Share both flow limits among tied transactions using counterflow.

        [ ]<--(+2)--> [Sto] --(8)--> [U]     x1 THROUGH    R>S>U   priority-1  10
        [R]                                  x2 FILL       R>S     priority-1  10
        [ ] ------------------(6)--> [V]     x3 OUTLET_ONL   S>U   priority-1  10
                                             x4 RELEASE      S>R>V priority-2   6

        -
        There are 3 priority-1 transactions.

        x1 + x2 <= 8        [nat flow constraint]
        x1 + x2 - x4 <= 12  [known net R>S]
        x1 + x3 <= 8        [known S>U]
        x4 <= 6             [known R>V]
        x1, x2, x3 <= 10    [wr limits]

        combining:

        2x <= 8             [nat flow constraint]
        2x - x4 <= 12       [known net R>S]
        2x <= 8             [known S>U]
        x4 <= 6             [known R>V]
        3x <= 30            [wr limits]

        x1, x2, x3 = 4, after which they are all maximized




        Net reservoir inflow is 2 cfs. A 6 cfs release to a separate user
        supports 8 cfs of gross inflow. The through transaction shares that
        inflow with the fill and shares an 8 cfs outlet with the outlet-only
        transaction. All three have the same priority and limit, so each
        can receive 4 cfs.
        """
        day = "2025-01-01"
        problem = SolverInput(
            beg_date=day,
            end_date=day,
            accounting_graph=AccountingGraph(
                zones=[
                    Zone("SYS", ZoneTypes.SYSTEM_GAIN_LOSS),
                    Zone("R", ZoneTypes.STREAM),
                    Zone("S", ZoneTypes.STORAGE),
                    Zone("U", ZoneTypes.USE),
                    Zone("V", ZoneTypes.USE),
                ],
                interzone_flows=[
                    InterzoneFlow(
                        "GAIN", "SYS", "R", bidirectional=True,
                        flow_type=FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE,
                    ),
                    InterzoneFlow("R>S", "R", "S", bidirectional=True,
                                  flow_measurements=[FlowMeasurement("NET_INFLOW")]),
                    InterzoneFlow("S>U", "S", "U",
                                  flow_measurements=[FlowMeasurement("OUTLET")]),
                    InterzoneFlow("R>V", "R", "V",
                                  flow_measurements=[FlowMeasurement("RELEASE_USE")]),
                ],
            ),
            measurements=MeasurementCollection(
                beg_date=day,
                end_date=day,
                series=[
                    MeasurementSeries("NET_INFLOW", [2]),
                    MeasurementSeries("OUTLET", [8]),
                    MeasurementSeries("RELEASE_USE", [6]),
                ],
            ),
            txns=[
                PathTrxn("THROUGH", priority=1, upper_limit=10, path=[
                    TrxnPathItem("R>S", expected_values=[4]),
                    TrxnPathItem("S>U", expected_values=[4]),
                ]),
                PathTrxn("FILL", priority=1, upper_limit=10, path=[
                    TrxnPathItem("R>S", expected_values=[4]),
                ]),
                PathTrxn("OUTLET_ONLY", priority=1, upper_limit=10, path=[
                    TrxnPathItem("S>U", expected_values=[4]),
                ]),
                PathTrxn("RELEASE", priority=2, upper_limit=6, path=[
                    TrxnPathItem("R>S", factor=-1, expected_values=[-6]),
                    TrxnPathItem("R>V", expected_values=[6]),
                ]),
            ],
        )
        for formulas in (True, False):
            with self.subTest(compile_to_formulas=formulas):
                solve(problem, CompileOptions(compile_to_formulas=formulas),
                      check_expected_values=True)


if __name__ == "__main__":
    unittest.main()
