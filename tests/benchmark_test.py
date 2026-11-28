"""

Case                     Days   Compile ms     Solve ms  LP solves
uinta                      31      531.841      431.900          0
duchesne                   31     3220.953     1131.511         60
green_2025                365     2666.926    16531.942       1460
provo_2025                365    49564.981    52814.996       1209
price_2023                365     2421.193    28508.269          0
fremont_2023              365        2.479        1.321          0
cottonwood_2023           365    38898.924   187713.467      18967

"""
from argparse import ArgumentParser
from datetime import date
from math import isclose
from statistics import median
from timeit import Timer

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
    compile,
)


def make_problem(with_reservoir=False, one_day=False):
    """Build the equal-priority, reservoir, or one-day counterflow example."""
    begin = "2000-01-01"
    end = begin if one_day else "2000-01-03"
    zones = [Zone("RIVER", ZoneTypes.STREAM),
             Zone("SYS", ZoneTypes.SYSTEM_GAIN_LOSS),
             Zone("USER", ZoneTypes.USE)]
    flows = [
        InterzoneFlow("RIVER>USER", "RIVER", "USER",
                      flow_measurements=[FlowMeasurement("diversion")]),
        InterzoneFlow("SYS>RIVER", "SYS", "RIVER", bidirectional=True,
                      flow_type=FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE),
    ]
    second_path = [TrxnPathItem("RIVER>USER")]
    measurement_begin = begin
    series = [MeasurementSeries("diversion", [12, 3, 10])]

    if with_reservoir:
        zones.append(Zone("STO", ZoneTypes.STORAGE, storage_meas_ids=["STO"]))
        flows.insert(0, InterzoneFlow(
            "RIVER>STO", "RIVER", "STO", bidirectional=True,
            flow_type=FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE,
        ))
        second_path.insert(0, TrxnPathItem("RIVER>STO", factor=-1))
        measurement_begin = "1999-12-31"
        diversion = [12, 12] if one_day else [12, 12, 3, 10]
        series = [MeasurementSeries("diversion", diversion),
                  MeasurementSeries("STO", [1200] * len(diversion))]

    return SolverInput(
        accounting_graph=AccountingGraph(zones, flows),
        measurements=MeasurementCollection(series, measurement_begin, end),
        txns=[
            PathTrxn("TRXN_1", priority=1, upper_limit=3,
                     path=[TrxnPathItem("RIVER>USER")]),
            PathTrxn("TRXN_2", priority=2 if with_reservoir else 1,
                     upper_limit=6, path=second_path),
        ],
        beg_date=begin,
        end_date=end,
    )


def check_diversions(output, expected):
    """Check the examples once before the timer starts."""
    for transaction, expected_values in zip(("TRXN_1", "TRXN_2"), expected, strict=True):
        actual = [row.value for row in output.apportionments
                  if row.txn_id == transaction and row.interzone_flow_id == "RIVER>USER"]
        if len(actual) != len(expected_values) or not all(
            isclose(value, target, abs_tol=1e-7)
            for value, target in zip(actual, expected_values)
        ):
            raise AssertionError(f"{transaction}: expected {expected_values}, got {actual}")


def main():
    from pathlib import Path

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--lp", action="store_true", help="Force numerical LP kernels")
    parser.add_argument("--repeats", type=int, default=1, help="Timing batches per example")
    parser.add_argument("--compile-iterations", type=int, default=1, help="Compiles per batch")
    parser.add_argument("--solve-iterations", type=int, default=2, help="Solves per batch")
    args = parser.parse_args()
    if min(args.repeats, args.compile_iterations, args.solve_iterations) < 1:
        parser.error("Repeats and iteration counts must be positive")

    cases = [
        #("Equal priority", make_problem(), ([3, 1, 3], [6, 2, 6])),
        #("Reservoir", make_problem(with_reservoir=True), ([3, 3, 3], [0, 0, 0])),
        #("Counterflow example", make_problem(with_reservoir=True, one_day=True),([3], [0])),

        ('uinta', SolverInput.from_json(Path("tests") / "real_problem_files" / "uinta.json"), None),
        ('duchesne', SolverInput.from_json(Path("tests") / "real_problem_files" / "duchesne.json"), None),
        ('green_2025', SolverInput.from_json(Path("tests") / "real_problem_files" / "green_2025.json"), None),
        ('provo_2025', SolverInput.from_json(Path("tests") / "real_problem_files" / "provo_2025.json"), None),
        ('price_2023', SolverInput.from_json(Path("tests") / "real_problem_files" / "price_2023.json"), None),
        ('fremont_2023', SolverInput.from_json(Path("tests") / "real_problem_files" / "fremont_2023.json"), None),
        ('cottonwood_2023', SolverInput.from_json(Path("tests") / "real_problem_files" / "cottonwood_2023.json"), None),

    ]
    options = CompileOptions(compile_to_formulas=not args.lp)
    print(f"{'Case':<24} {'Days':>4} {'Compile ms':>12} {'Solve ms':>12} {'LP solves':>10}")
    for name, problem, expected in cases:
        plan = compile(problem, options)
        output = plan.solve()
        if expected:
            check_diversions(output, expected)
        n_days = (date.fromisoformat(problem.end_date) - date.fromisoformat(problem.beg_date)).days + 1

        compile_times = Timer(lambda: compile(problem, options)).repeat(
            repeat=args.repeats, number=args.compile_iterations,
        )
        solve_times = Timer(plan.solve).repeat(
            repeat=args.repeats, number=args.solve_iterations,
        )
        compile_ms = 1000 * median(compile_times) / args.compile_iterations
        solve_ms = 1000 * median(solve_times) / args.solve_iterations
        lp_solves = (output.compilation_report or {}).get("execution_lp_solves", "?")
        print(f"{name:<24} {n_days:>4} {compile_ms:>12.3f} {solve_ms:>12.3f} {lp_solves:>10}")


if __name__ == "__main__":
    main()
