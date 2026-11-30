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

    #with open("output.txt", "w", encoding="utf-8") as file:
    #    file.write(str(compiled_system))

    #return

    results = compiled_system.solve()

    print(f'Execute Time: {perf_counter() - t0}')

    return results


#@unittest.skip('too long')
class RealProblems(unittest.TestCase):
    """

    """

    def test_uinta(self):
        from pathlib import Path

        filepath = Path("tests") / "real_problem_files" / "uinta.json"
        input = SolverInput.from_json(filepath)
        results = solve(input)

    def test_duchesne(self):
        from pathlib import Path

        filepath = Path("tests") / "real_problem_files" / "duchesne.json"
        input = SolverInput.from_json(filepath)
        results = solve(input)

    def test_duchesne_2026(self):
        from pathlib import Path

        filepath = Path("tests") / "real_problem_files" / "duchesne_2026.json"
        input = SolverInput.from_json(filepath)
        results = solve(input)

    def test_green_2025(self):
        from pathlib import Path

        filepath = Path("tests") / "real_problem_files" / "green_2025.json"
        input = SolverInput.from_json(filepath)
        results = solve(input)

    def test_prov_2025(self):
        from pathlib import Path

        filepath = Path("tests") / "real_problem_files" / "provo_2025.json"
        input = SolverInput.from_json(filepath)
        results = solve(input)

    def test_price_2023(self):
        from pathlib import Path

        filepath = Path("tests") / "real_problem_files" / "price_2023.json"
        input = SolverInput.from_json(filepath)
        results = solve(input)

    def test_fremont_2023(self):
        from pathlib import Path

        filepath = Path("tests") / "real_problem_files" / "fremont_2023.json"
        input = SolverInput.from_json(filepath)
        results = solve(input)

    def test_cottonwood_2023(self):
        from pathlib import Path

        filepath = Path("tests") / "real_problem_files" / "cottonwood_2023.json"
        input = SolverInput.from_json(filepath)
        results = solve(input)