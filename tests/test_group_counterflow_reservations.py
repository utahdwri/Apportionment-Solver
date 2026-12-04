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
    TrxnGroup,
    TrxnPathItem,
    Zone,
    ZoneTypes,
    solve,
)


class GroupCounterflowReservationTests(unittest.TestCase):
    def _fill(self, name):
        return PathTrxn(
            name, priority=1, upper_limit=6,
            path=[TrxnPathItem("X", expected_values=[3])],
        )

    def _group(self, name):
        return TrxnGroup(
            name, priority=1, upper_limit=6,
            children_trxns=[self._fill(f"{name}_FILL")],
        )

    def _input(self, *txns):
        day = "2025-01-01"
        release = PathTrxn(
            "RELEASE", priority=2, upper_limit=6,
            path=[
                TrxnPathItem("X", factor=-1, expected_values=[-6]),
                TrxnPathItem("D", expected_values=[6]),
            ],
        )
        return SolverInput(
            beg_date=day,
            end_date=day,
            accounting_graph=AccountingGraph(
                zones=[
                    Zone("SYS", ZoneTypes.SYSTEM_GAIN_LOSS),
                    Zone("R", ZoneTypes.STREAM),
                    Zone("S", ZoneTypes.STORAGE),
                    Zone("U", ZoneTypes.USE),
                ],
                interzone_flows=[
                    InterzoneFlow(
                        "G", "SYS", "R", bidirectional=True,
                        flow_type=FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE,
                    ),
                    InterzoneFlow(
                        "X", "R", "S", bidirectional=True,
                        flow_measurements=[FlowMeasurement("X")],
                    ),
                    InterzoneFlow(
                        "D", "R", "U",
                        flow_measurements=[FlowMeasurement("D")],
                    ),
                ],
            ),
            measurements=MeasurementCollection(
                beg_date=day,
                end_date=day,
                series=[MeasurementSeries("X", [0]), MeasurementSeries("D", [6])],
            ),
            txns=[*txns, release],
        )

    def test_child_can_realize_reservation_after_standalone_fill(self):
        """The standalone 3 cfs fill creates a reverse balance on X."""
        problem = self._input(self._fill("STANDALONE_FILL"), self._group("GROUP"))
        solve(problem, check_expected_values=True)

    def test_tied_parents_share_counterflow(self):
        """Both groups can draw on the 6 cfs release through the same child class."""
        problem = self._input(self._group("GROUP_1"), self._group("GROUP_2"))
        solve(problem, check_expected_values=True)
