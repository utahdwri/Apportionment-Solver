from pathlib import Path
from time import perf_counter
import unittest
from ut_water_apportionment import (
    compile,
    SolverInput,
    SolverOutput,
)


def solve(input: SolverInput, *, check_expected_values: bool = False) -> SolverOutput:
    from time import perf_counter

    input.beg_date = input.beg_date[:-5] + '01-01'
    input.end_date = input.end_date[:-5] + '12-31'

    t0 = perf_counter()
    compiled_system = compile(input)
    print(f'Compile Time: {perf_counter() - t0}')

    t0 = perf_counter()
    results = compiled_system.solve()
    print(f'Execute Time: {perf_counter() - t0}')

    return results


#@unittest.skip('too long')
class RealProblems(unittest.TestCase):

    def test_all_real_problems(self):
        problem_dir = Path("tests") / "real_problem_files"
        json_files = sorted(problem_dir.glob("*.json"))

        # Ensure the test fails if the directory is missing or empty
        self.assertTrue(json_files, f"No JSON files found in {problem_dir}")

        for filepath in json_files:
            with self.subTest(file=filepath.name):
                print(f"\n--- Running {filepath.name} ---")
                solver_input = SolverInput.from_json(filepath)
                results = solve(solver_input)