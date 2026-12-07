"""

Case                     Days  Compile sec    Solve sec  LP solves
all_colorado_basin        365      345.703      407.987      24044
cottonwood_2023           365        7.370       67.090      17688
duchesne                   31        1.463        1.578        182
duchesne_2026             365        1.622        8.376       1394
ferron_2025               365        0.097        0.291          0
fremont_2025              365        0.271        0.875          0
green_2025                365        1.276        6.243       1304
huntington_2025           365        0.657        2.785          0
ogden_2025                365        0.344        0.742          0
price_2023                365        1.175       10.284          0
provo_2025                365       10.850       30.685       1515
provo_2026_wcwepped       365      202.242      183.790      51048
spanish_fork_2025         365        0.316        0.814          0
uinta                      31        0.289        0.216          0
weber_2025                365        1.517        5.668       1300


After 12/5 changes:
Case                     Days  Compile sec    Solve sec  LP solves
all_colorado_basin        365      350.873      421.596      24047
cottonwood_2023           365        9.947       64.478      17688
duchesne                   31        1.677        0.381          0
duchesne_2026             365        1.916        3.733          0
ferron_2025               365        0.148        0.350          0
fremont_2025              365        0.423        0.867          0
green_2025                365        1.418        2.900          0
huntington_2025           365        0.871        2.894          0
ogden_2025                365        0.417        0.693          0
price_2023                365        1.516       11.107          0
provo_2025                365       22.619       36.880       1515
provo_2026_wcwepped       365      273.594      180.581      51048
spanish_fork_2025         365        0.431        0.807          0
uinta                      31        0.346        0.200          0
weber_2025                365        1.693        2.001          0


"""

from argparse import ArgumentParser
from datetime import date
from math import isclose
import multiprocessing as mp
from pathlib import Path
from queue import Empty
from time import perf_counter

from ut_water_apportionment import (
    CompileOptions,
    SolverInput,
    compile,
)

DEFAULT_TIMEOUT = 60*60


def _benchmark_worker(filepath: Path, use_lp: bool, result_queue: mp.Queue):
    """Runs a single benchmark case once inside an isolated child process."""
    try:
        problem = SolverInput.from_json(filepath)
        options = CompileOptions(compile_to_formulas=not use_lp)

        t0 = perf_counter()
        plan = compile(problem, options)
        compile_s = perf_counter() - t0

        t1 = perf_counter()
        output = plan.solve()
        solve_s = perf_counter() - t1

        n_days = (date.fromisoformat(problem.end_date) - date.fromisoformat(problem.beg_date)).days + 1
        lp_solves = (output.compilation_report or {}).get("execution_lp_solves", "?")

        result_queue.put(("ok", (n_days, compile_s, solve_s, lp_solves)))
    except Exception as exc:
        result_queue.put(("error", repr(exc)))


def main(filename_filter: str | None = None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--lp", action="store_true", help="Force numerical LP kernels")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"Max seconds per case (default: {DEFAULT_TIMEOUT})",
    )
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("Timeout must be positive")

    problem_dir = Path("tests") / "real_problem_files"

    if filename_filter is None:
        json_files = sorted(problem_dir.glob("*.json"))
    else:
        json_files = sorted(problem_dir.glob(filename_filter))
    if not json_files:
        parser.error(f"No JSON files found in {problem_dir}")

    print(f"{'Case':<24} {'Days':>4} {'Compile sec':>12} {'Solve sec':>12} {'LP solves':>10}")

    for filepath in json_files:
        name = filepath.stem
        result_queue = mp.Queue()
        proc = mp.Process(target=_benchmark_worker, args=(filepath, args.lp, result_queue))
        proc.start()
        proc.join(timeout=args.timeout)

        if proc.is_alive():
            proc.terminate()
            proc.join()
            print(f"{name:<24} {'-':>4} {'TIMEOUT':>12} {'-':>12} {'-':>10}")
            continue

        try:
            status, payload = result_queue.get_nowait()
        except Empty:
            print(f"{name:<24} {'-':>4} {'CRASHED':>12} {'-':>12} {'-':>10}")
            continue

        if status == "error":
            print(f"{name:<24} {'-':>4} {'ERROR':>12} {payload}")
        else:
            n_days, compile_s, solve_s, lp_solves = payload
            print(f"{name:<24} {n_days:>4} {compile_s:>12.3f} {solve_s:>12.3f} {lp_solves:>10}")


if __name__ == "__main__":
    main()
    #main('provo_2026_wcwepped.json')