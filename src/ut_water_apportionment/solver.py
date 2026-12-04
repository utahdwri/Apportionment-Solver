import builtins
from dataclasses import dataclass, field
from datetime import date, timedelta
import linecache
from math import isclose
from typing import Any, Callable

from .blocks import (
    CompileOptions, build_priority_block_operations, spill_replay_transactions,
)
from .codegen import generate_code
from .models import (
    PathTrxn,
    SolverInput,
    SolverOutput,
    SolverOutputApportionment,
    TrxnGroup,
)
from .state import (
    build_nf_operations,
    build_slots,
    build_spill_operations,
    validated_input,
)


@dataclass(frozen=True)
class CompiledSolver:
    """Stores the generated python code along with a way to execute it."""

    python_code: str
    _executor: Callable[..., dict[str, Any]] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:

        # Set up _executor.
        filename = f"<apportionment-{abs(hash(self.python_code))}>"
        linecache.cache[filename] = (
            len(self.python_code),
            None,
            self.python_code.splitlines(keepends=True),
            filename,
        )
        namespace: dict[str, Any] = {}
        exec(builtins.compile(self.python_code, filename, "exec"), namespace)
        object.__setattr__(self, "_executor", namespace["execute"])

    def __str__(self) -> str:
        return self.python_code

    def code(self) -> str:
        return self.python_code

    def solve(self, *, check_priority: bool = False) -> SolverOutput:
        """Run the generated solver, optionally verifying priority as it runs."""
        raw = self._executor(check_priority=check_priority)
        rows = [
            SolverOutputApportionment(*row)
            for row in raw["apportionments"]
        ]
        report = {
            "execution_days": raw["execution_days"],
            "execution_lp_solves": raw["execution_lp_solves"],
            "whole_day_reallocation_opportunities": raw["whole_day_reallocation_opportunities"],
        }
        return SolverOutput(
            apportionments=rows,
            solver_backend="scipy-highs-block-kernels",
            solve_method="block_lp",
            compilation_report=report,
        )


def compile(
    input: SolverInput,
    options: CompileOptions = CompileOptions()
) -> CompiledSolver:
    """Validate input, build pure IR stages, and emit standalone Python code."""
    checked = validated_input(
        input, max_daily_apportionment=options.max_daily_apportionment
    )
    slots = build_slots(checked)
    natural_flow = build_nf_operations(checked, slots)
    blocks = build_priority_block_operations(checked, slots, options)
    spill = build_spill_operations(checked, slots)
    replay = ()
    if spill:
        eligible = spill_replay_transactions(checked, slots)
        replay = build_priority_block_operations(
            checked, slots, options, eligible=eligible, reuse=blocks,
        )
    python_code = generate_code(checked, slots, natural_flow, blocks, spill, replay)

    return CompiledSolver(python_code)


def solve(
    input: SolverInput,
    options: CompileOptions = CompileOptions(),
    *,
    check_expected_values: bool = False,
    check_priority: bool = True,
) -> SolverOutput:
    """Compile and solve, checking priority by default."""

    output = compile(input, options).solve(check_priority=check_priority)

    if check_expected_values:
        verify_expected_values(output, input)

    return output


def verify_expected_values(
    results: SolverOutput,
    solver_input: SolverInput,
    *,
    tol: float = 1e-4,
) -> None:
    """Verify solved apportionments against ``TrxnPathItem.expected_values``."""
    first = date.fromisoformat(solver_input.beg_date)
    length = (date.fromisoformat(solver_input.end_date) - first).days + 1

    rows_by_key: dict[tuple[str, str, str], list[float]] = {}
    for row in results.apportionments:
        key = (row.date, row.interzone_flow_id, row.txn_id)
        rows_by_key.setdefault(key, []).append(row.value)

    count = 0
    for txn in _iter_path_trxns(solver_input.txns):
        for leg in txn.path:
            if leg.expected_values is None:
                continue
            if len(leg.expected_values) < length:
                raise ValueError(
                    f"Expected series for {txn.id!r} on {leg.flow_id!r} "
                    f"needs {length} entries"
                )
            for day_idx in range(length):
                expected = leg.expected_values[day_idx]
                day_str = (first + timedelta(days=day_idx)).isoformat()
                matches = rows_by_key.get((day_str, leg.flow_id, txn.id), [])
                if not matches:
                    raise ValueError(
                        f"(date, trxn_id, flow_id) of "
                        f"{(day_str, txn.id, leg.flow_id)} not found."
                    )
                if len(matches) > 1:
                    raise ValueError(
                        f"Multiple results found for "
                        f"{(day_str, txn.id, leg.flow_id)}."
                    )
                if expected is not None:
                    count += 1
                    actual = matches[0]
                    if abs(expected - actual) >= tol:
                        diag = _format_day_diagnostics(
                            results, solver_input, day_idx, day_str, tol
                        )
                        raise AssertionError(
                            f'Var "{txn.id}" on "{leg.flow_id}": '
                            f"computed ({actual}) != expected ({expected}) "
                            f"on {day_str}\n{diag}"
                        )

    if count == 0:
        raise ValueError("No trxn path-items were given an expected_value!")


def _iter_path_trxns(txns: list[PathTrxn | TrxnGroup]):
    """Yield every ``PathTrxn`` in schedule order, including group children."""
    for txn in txns:
        if isinstance(txn, TrxnGroup):
            yield from _iter_path_trxns(txn.children_trxns)
        elif isinstance(txn, PathTrxn):
            yield txn


def _format_day_diagnostics(
    results: SolverOutput,
    solver_input: SolverInput,
    day_idx: int,
    day_str: str,
    tol: float,
) -> str:
    """Summarize expected vs. computed leg values on a failing day."""
    lines = [f"Diagnostics for {day_str}:"]
    for txn in _iter_path_trxns(solver_input.txns):
        for leg in txn.path:
            actuals = results.get_result_value(
                date=day_str, trxn_id=txn.id, flow_id=leg.flow_id
            )
            actual = actuals[0].value if actuals else None
            exp = (
                leg.expected_values[day_idx]
                if leg.expected_values is not None and day_idx < len(leg.expected_values)
                else None
            )
            flag = ""
            if exp is not None and actual is not None and abs(exp - actual) >= tol:
                flag = f"  <-- expected {exp}"
            lines.append(
                f"  {txn.id} [{leg.flow_id}]: computed={actual}{flag}"
            )
    return "\n".join(lines)
