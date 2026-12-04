"""
Case                     Days  Compile sec    Solve sec  LP solves
uinta                      31        0.287        0.206          0
duchesne                   31        1.334        0.785        182
green_2025                365        1.231        5.895       1304
provo_2025                365       13.063       29.648       1515
price_2023                365        1.207       10.388          0
fremont_2023              365        0.001        0.001          0
cottonwood_2023           365       14.004       77.367      17688
"""
from argparse import ArgumentParser
from datetime import date
from math import isclose
from pathlib import Path
from time import perf_counter

from ut_water_apportionment import (
    CompileOptions,
    SolverInput,
    compile,
)


def check_diversions(output, expected):
    """Check the examples once."""
    for transaction, expected_values in zip(("TRXN_1", "TRXN_2"), expected, strict=True):
        actual = [
            row.value
            for row in output.apportionments
            if row.txn_id == transaction and row.interzone_flow_id == "RIVER>USER"
        ]
        if len(actual) != len(expected_values) or not all(
            isclose(value, target, abs_tol=1e-7)
            for value, target in zip(actual, expected_values)
        ):
            raise AssertionError(f"{transaction}: expected {expected_values}, got {actual}")


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--lp", action="store_true", help="Force numerical LP kernels")
    args = parser.parse_args()

    problem_dir = Path("tests") / "real_problem_files"
    json_files = sorted(problem_dir.glob("*.json"))
    if not json_files:
        parser.error(f"No JSON files found in {problem_dir}")

    options = CompileOptions(compile_to_formulas=not args.lp)
    print(f"{'Case':<24} {'Days':>4} {'Compile sec':>12} {'Solve sec':>12} {'LP solves':>10}")

    for filepath in json_files:
        name = filepath.stem
        problem = SolverInput.from_json(filepath)

        t0 = perf_counter()
        plan = compile(problem, options)
        compile_s = perf_counter() - t0

        t1 = perf_counter()
        output = plan.solve()
        solve_s = perf_counter() - t1

        n_days = (date.fromisoformat(problem.end_date) - date.fromisoformat(problem.beg_date)).days + 1
        lp_solves = (output.compilation_report or {}).get("execution_lp_solves", "?")
        print(f"{name:<24} {n_days:>4} {compile_s:>12.3f} {solve_s:>12.3f} {lp_solves:>10}")


if __name__ == "__main__":
    main()