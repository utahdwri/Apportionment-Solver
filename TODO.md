
There are build_* functions in both blocks.py and state.py. These should only provide data structures and be located in one file or the other, not sure there is a reason to keep both.

Move input.validate_period() from the SolverInput into the state.py file.








BlockLP and PriorityBlock are still mutable: PriorityBlock in blocks_3.py mutates classes[key].trxns.append(txn) on a list, and BlockLP in lp_2.py still uses mutable dict and list fields without frozen=True.

Host Boundary & Encapsulation Leaks -- _verify_priority() reaches into plan._executor.__globals__: In solver_4.py, _verify_priority() scrapes private underscore helpers and constants (_bind_day, _initialize_natural_flow, _apply_spill_credits*, _close_day, DEFAULT_MEASUREMENTS, TOL, SPILL_TOL) out of the exec()ed namespace—and check_priority() compiles a dummy 0-block solver string solely to harvest those globals. If execute() stays the sole public contract of the generated module, either expose a clean host-side day-binding helper over CheckedInput or formalize the generated module's exported entry points in __all__.


1. Standalone Code & Dependency Regressions

- inspect.getsource() crept back into codegen: emit_spill_settlement() imports _constraint_matrix and _settle_priorities from settlement.py and splices their source text into the generated module using getsource(...), which reintroduces fragile file-scraping that breaks in packaged wheels/zipapps and splits generated runtime code across modules.

- Every ScalarFormulaKernel unconditionally forces a scipy dependency again: has_runtime_guards was dropped from ScalarFormulaProgram and ScalarFormulaKernel, so emit_scalar_formula() unconditionally calls self.emit_lp_binding(model, fallback_name) (self.needs_lp = True).   Even when every coefficient sign is statically proven at compile time, the generated file still emits _solve_lp (from scipy.optimize import linprog).Proportional ScalarFormulaKernel blocks also now call *{fallback_name}_rows(state) on every water-filling iteration just to run _structural_blockers, rebuilding fresh bounds dicts and constraints lists in pure-formula mode. Splitting _structural_blockers out of _LP_SOURCE and restoring has_runtime_guards keeps formula-only plans free of scipy.

- late_spill pulls numpy and scipy into early-settleable models and runs redundant sweeps: In codegen_4.py, late_spill = any(completed > 0 for completed in spill_schedule) triggers _settle_spill (which imports numpy, scipy.sparse, and scipy.optimize.linprog) whenever any release has claimants—even when _early_spill_claimants() proved the release can settle during the sweep and no senior stream right precedes completed.   Separately, at the end of _allocate_day(), if self.spill_ops: re-runs every _block_i(state) a second time even on days when discovered_credit == 0 (or when only 0 in spill_schedule ran before the first sweep and was already allocated).