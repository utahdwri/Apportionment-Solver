"""Expression type/tree checks for LP reduction and the final expression pass."""

import unittest
from unittest.mock import patch

from ut_water_apportionment import function_blocks as fb


def counterflow_block(coefficient=-1.0):
    return fb.BlockLP(
        variables={
            "x": fb.Variable(upper=10.0),
            "release": fb.Variable(upper=3.0),
        },
        constraints=[
            fb.Constraint("net capacity", {"x": 1.0, "release": coefficient}, upper=2.0),
        ],
        rule=fb.Maximize({"x": 1.0}),
    )


class LPReductionTests(unittest.TestCase):
    def assertProjection(self, expression, original, rows):
        self.assertIsInstance(expression, fb.ProjectedLP)
        self.assertIs(expression.original, original)
        # Elimination can change row order while producing the same tree.
        self.assertIsInstance(expression.expression, fb.WitnessProjection)
        self.assertCountEqual(expression.expression.rows, rows)

    def test_nonnegative_capacity_reduces_to_minimum(self):
        block = fb.BlockLP(
            variables={"x": fb.Variable(lower=0.0, upper=10.0)},
            constraints=[
                fb.Constraint(
                    name="outlet capacity",
                    coefficients={"x": 2.0},
                    upper=fb.Slot(0, "remaining outlet capacity", fb.SlotSign.NONNEGATIVE),
                ),
            ],
            rule=fb.Maximize({"x": 1.0}),
        )

        expression = fb.simplify(block)

        self.assertIsInstance(expression, fb.MinExpr)
        self.assertEqual(expression, fb.MinExpr((
            fb.Constant(10.0),
            fb.DivExpr(
                fb.SlotExpr(0, "remaining outlet capacity", fb.SlotSign.NONNEGATIVE),
                fb.Constant(2.0),
            ),
        )))

    def test_constant_scalar_lp_reduces_to_constant(self):
        block = fb.BlockLP(
            {"x": fb.Variable(upper=10.0)},
            [fb.Constraint("outlet", {"x": 2.0}, upper=12.0)],
            fb.Maximize({"x": 1.0}),
        )
        self.assertEqual(fb.simplify(block), fb.Constant(6.0))

    def test_single_nonnegative_bound_reduces_directly_to_slot(self):
        slot = fb.Slot(0, "limit", fb.SlotSign.NONNEGATIVE)
        block = fb.BlockLP({"x": fb.Variable(upper=slot)}, [], fb.Maximize({"x": 1.0}))
        self.assertEqual(fb.simplify(block), fb.SlotExpr(0, "limit", fb.SlotSign.NONNEGATIVE))

    def test_single_constraint_reduces_directly_to_division(self):
        slot = fb.Slot(0, "capacity", fb.SlotSign.NONNEGATIVE)
        block = fb.BlockLP(
            {"x": fb.Variable()},
            [fb.Constraint("outlet", {"x": 2.0}, upper=slot)],
            fb.Maximize({"x": 1.0}),
        )
        self.assertEqual(fb.simplify(block), fb.DivExpr(
            fb.SlotExpr(0, "capacity", fb.SlotSign.NONNEGATIVE), fb.Constant(2.0),
        ))

    def test_positive_objective_weight_is_retained_in_result_tree(self):
        slot = fb.Slot(0, "limit", fb.SlotSign.NONNEGATIVE)
        block = fb.BlockLP({"x": fb.Variable(upper=slot)}, [], fb.Maximize({"x": 2.0}))
        self.assertEqual(fb.simplify(block), fb.MulExpr((
            fb.Constant(2.0), fb.SlotExpr(0, "limit", fb.SlotSign.NONNEGATIVE),
        )))

    def test_unknown_capacity_sign_retains_interval_check(self):
        slot = fb.Slot(0, "capacity")
        block = fb.BlockLP(
            {"x": fb.Variable(upper=10.0)},
            [fb.Constraint("outlet", {"x": 2.0}, upper=slot)],
            fb.Maximize({"x": 1.0}),
        )
        self.assertEqual(fb.simplify(block), fb.IntervalObjective(
            fb.Constant(0.0),
            fb.MinExpr((
                fb.Constant(10.0),
                fb.DivExpr(fb.SlotExpr(0, "capacity"), fb.Constant(2.0)),
            )),
            fb.Constant(1.0),
        ))

    def test_negative_objective_retains_dynamic_feasibility_check(self):
        block = fb.BlockLP(
            {"x": fb.Variable(upper=10.0)},
            [fb.Constraint("outlet", {"x": 2.0}, upper=fb.Slot(0, "capacity"))],
            fb.Maximize({"x": -1.0}),
        )
        expression = fb.simplify(block)
        self.assertIsInstance(expression, fb.IntervalObjective)
        self.assertEqual(expression.lower, fb.Constant(0.0))
        self.assertEqual(expression.weight, fb.Constant(-1.0))
        self.assertEqual(expression.upper, fb.MinExpr((
            fb.Constant(10.0),
            fb.DivExpr(fb.SlotExpr(0, "capacity"), fb.Constant(2.0)),
        )))

    def test_constant_negative_objective_selects_lower_endpoint(self):
        block = fb.BlockLP(
            {"x": fb.Variable(lower=2.0, upper=10.0)}, [],
            fb.Maximize({"x": -3.0}),
        )
        self.assertEqual(fb.simplify(block), fb.Constant(-6.0))

    def test_unbounded_interval_keeps_its_runtime_check(self):
        block = fb.BlockLP({"x": fb.Variable()}, [], fb.Maximize({"x": 1.0}))
        self.assertEqual(fb.simplify(block), fb.IntervalObjective(
            fb.Constant(0.0), fb.Constant(float("inf")), fb.Constant(1.0),
        ))

    def test_infeasible_interval_keeps_its_runtime_check(self):
        block = fb.BlockLP(
            {"x": fb.Variable(lower=5.0, upper=3.0)}, [], fb.Maximize({"x": 1.0}),
        )
        self.assertEqual(fb.simplify(block), fb.IntervalObjective(
            fb.Constant(5.0), fb.Constant(3.0), fb.Constant(1.0),
        ))

    def test_proportional_block_reduces_to_proportional_step_tree(self):
        block = fb.BlockLP(
            {"x": fb.Variable(upper=5.0), "y": fb.Variable(upper=7.0)},
            [fb.Constraint("shared", {"x": 1.0, "y": 1.0}, upper=8.0)],
            fb.Proportional({"x": 2.0, "y": 1.0}),
        )
        x, y = fb.FactorExpr("x"), fb.FactorExpr("y")
        self.assertEqual(fb.simplify(block), fb.ProportionalStep(
            expression=fb.IntervalObjective(
                lower=fb.Constant(0.0),
                upper=fb.MinExpr((
                    fb.LinearBound(x, fb.Constant(5.0)),
                    fb.LinearBound(y, fb.Constant(7.0)),
                    fb.LinearBound(fb.AddExpr((x, y)), fb.Constant(8.0)),
                )),
                weight=fb.Constant(1.0),
            ),
            reference_cfs={"x": 2.0, "y": 1.0},
        ))

    def test_counterflow_uses_fourier_motzkin_projection(self):
        block = counterflow_block()
        self.assertEqual(fb.simplify(block), fb.Constant(5.0))

    def test_runtime_sign_changes_retain_one_witness(self):
        block = counterflow_block(fb.Slot(0, "release coefficient"))
        self.assertProjection(fb.simplify(block), block, (
            fb.ProjectedRow(fb.SlotExpr(0, "release coefficient"), fb.Constant(1.0), fb.Constant(2.0)),
            fb.ProjectedRow(fb.Constant(0.0), fb.Constant(-1.0), fb.Constant(0.0)),
            fb.ProjectedRow(fb.Constant(0.0), fb.Constant(1.0), fb.Constant(10.0)),
            fb.ProjectedRow(fb.Constant(-1.0), fb.Constant(0.0), fb.Constant(0.0)),
            fb.ProjectedRow(fb.Constant(1.0), fb.Constant(0.0), fb.Constant(3.0)),
        ))

    def test_fixed_witness_is_substituted_before_variable_budget(self):
        block = fb.BlockLP(
            {"x": fb.Variable(upper=10.0), "release": fb.Variable(lower=3.0, upper=3.0)},
            [fb.Constraint("net", {"x": 1.0, "release": -1.0}, upper=2.0)],
            fb.Maximize({"x": 1.0}),
        )
        expression = fb.simplify(block, fb.SimplifyOptions(max_variables=1))
        self.assertEqual(expression, fb.Constant(5.0))

    def test_interchangeable_witnesses_are_aggregated(self):
        block = fb.BlockLP(
            {"x": fb.Variable(upper=20.0), "a": fb.Variable(upper=3.0), "b": fb.Variable(upper=5.0)},
            [fb.Constraint("net", {"x": 1.0, "a": -1.0, "b": -1.0}, upper=2.0),
             fb.Constraint("shared", {"a": 1.0, "b": 1.0}, upper=6.0)],
            fb.Maximize({"x": 1.0}),
        )
        expression = fb.simplify(block, fb.SimplifyOptions(max_variables=2))
        self.assertEqual(expression, fb.Constant(8.0))

    def test_equality_substitution_preserves_parent_child_relationship(self):
        block = fb.BlockLP(
            {"p": fb.Variable(upper=10.0), "a": fb.Variable(upper=3.0), "b": fb.Variable(upper=5.0)},
            [fb.Constraint("reservation", {"p": -1.0, "a": 1.0, "b": 1.0}, 0.0, 0.0)],
            fb.Maximize({"p": 1.0}),
        )
        self.assertEqual(fb.simplify(block), fb.Constant(8.0))

    def test_normalized_duplicate_rows_merge_to_tightest_bound(self):
        block = fb.BlockLP(
            {"x": fb.Variable(upper=10.0), "release": fb.Variable(upper=2.0)},
            [fb.Constraint("loose", {"x": 1.0, "release": -1.0}, upper=5.0),
             fb.Constraint("tight", {"x": 2.0, "release": -2.0}, upper=6.0)],
            fb.Maximize({"x": 1.0}),
        )
        expression = fb.simplify(block, fb.SimplifyOptions(max_rows=6))
        self.assertEqual(expression, fb.Constant(5.0))

    def test_monotone_targets_are_replaced_before_variable_budget(self):
        targets = {f"x{i}": 1.0 for i in range(10)}
        block = fb.BlockLP(
            {**{name: fb.Variable(upper=20.0) for name in targets}, "release": fb.Variable(upper=2.0)},
            [fb.Constraint("net", {**targets, "release": -1.0}, upper=3.0),
             *[fb.Constraint(name, {name: 1.0}, upper=10.0 + i) for i, name in enumerate(targets)]],
            fb.Proportional(targets),
        )
        expression = fb.simplify(block, fb.SimplifyOptions(max_variables=1))
        self.assertIsInstance(expression, fb.ProjectedLP)
        self.assertIs(expression.original, block)
        scalar = fb.AddExpr(tuple(fb.FactorExpr(name) for name in targets))
        coefficients = [*(fb.FactorExpr(name) for name in targets), scalar]
        bounds = [*(fb.Constant(10.0 + i) for i in range(10)), fb.Constant(5.0)]
        self.assertEqual(expression.expression, fb.IntervalObjective(
            lower=fb.ZERO_EXPR,
            upper=fb.MinExpr(tuple(fb.LinearBound(c, b, True, fb.BoundPolicy.PROJECTED)
                                   for c, b in zip(coefficients, bounds))),
            weight=fb.ONE_EXPR,
            tolerance=1e-8,
        ))

    def test_two_route_group_reduces_to_group_formula(self):
        for rule in (fb.Maximize({"p": 1.0}), fb.Proportional({"p": 2.0})):
            with self.subTest(rule=rule):
                block = fb.BlockLP(
                    {"p": fb.Variable(upper=20.0), "a": fb.Variable(upper=5.0), "b": fb.Variable(upper=7.0)},
                    [fb.Constraint("parent_feasibility['p']", {"p": -1.0, "a": 1.0, "b": 1.0}, 0.0, 0.0),
                     fb.Constraint("route a", {"a": 1.0}, upper=4.0),
                     fb.Constraint("route b", {"b": 1.0}, upper=6.0)],
                    rule,
                )
                expression = fb.simplify(block)
                if isinstance(rule, fb.Maximize):
                    self.assertEqual(expression, fb.Constant(10.0))
                else:
                    self.assertIsInstance(expression, fb.GroupFormula)
                    self.assertIs(expression.original, block)
                    factor = fb.FactorExpr("p")
                    self.assertEqual(expression.expression, fb.IntervalObjective(
                        fb.ZERO_EXPR,
                        fb.MinExpr((
                            fb.LinearBound(factor, fb.Constant(20.0), policy=fb.BoundPolicy.GROUP),
                            fb.LinearBound(factor, fb.Constant(12.0), policy=fb.BoundPolicy.GROUP),
                            fb.LinearBound(factor, fb.Constant(10.0), policy=fb.BoundPolicy.GROUP),
                            fb.PositivePartLimit(fb.Constant(4.0), fb.ZERO_EXPR, ((fb.Constant(-7.0), factor),)),
                            fb.PositivePartLimit(fb.Constant(6.0), fb.ZERO_EXPR, ((fb.Constant(-5.0), factor),)),
                        )),
                        fb.ONE_EXPR,
                    ))

    def test_duplicate_parent_equalities_preserve_both_limits(self):
        rows = [fb.Constraint(f"parent_feasibility[{child}]", {"p": -1., child: 1.}, 0., 0.)
                for child in ("a", "b")]
        for order in (rows, rows[::-1]):
            block = fb.BlockLP({"p": fb.Variable(upper=100.), "a": fb.Variable(upper=2.),
                                "b": fb.Variable(upper=10.)}, order, fb.Maximize({"p": 1.}))
            self.assertEqual(fb.simplify(block), fb.Constant(2.))

    def test_extrema_flatten_and_deduplicate(self):
        x = fb.SlotExpr(0, "x")
        self.assertEqual(fb.minimum(x, fb.MinExpr((x, fb.Constant(5.))), fb.Constant(7.)),
                         fb.MinExpr((fb.Constant(5.), x)))
        self.assertEqual(fb.maximum(x, fb.MaxExpr((x, fb.Constant(5.))), fb.Constant(7.)),
                         fb.MaxExpr((fb.Constant(7.), x)))

    def test_nonpositive_projection_only_needs_lower_endpoint(self):
        c = fb.SlotExpr(0, "c", fb.SlotSign.NONPOSITIVE)
        rhs = fb.SlotExpr(1, "rhs")
        rows = (fb.ProjectedRow(fb.ZERO_EXPR, c, rhs),)
        self.assertEqual(fb.simplify_expression(fb.WitnessProjection(rows)),
                         fb.IntervalObjective(fb.LinearBound(c, rhs, False, fb.BoundPolicy.PROJECTED),
                                              fb.Constant(float("inf")), fb.ONE_EXPR, 1e-8))

    def test_tiny_slope_policy_is_specific_to_groups(self):
        c, rhs = fb.Constant(1e-13), fb.Constant(5e-13)
        self.assertEqual(fb.simplify_expression(fb.LinearBound(c, rhs, policy=fb.BoundPolicy.GROUP)),
                         fb.Constant(float("inf")))
        self.assertEqual(fb.simplify_expression(fb.LinearBound(c, rhs)), fb.Constant(5.))

    def test_budget_exhaustion_retains_original_lp(self):
        cases = {
            "rows": fb.SimplifyOptions(max_rows=1),
            "variables": fb.SimplifyOptions(max_variables=0),
            "time": fb.SimplifyOptions(timeout_seconds=0.0),
        }
        for name, options in cases.items():
            with self.subTest(budget=name):
                block = counterflow_block()
                self.assertIs(fb.simplify(block, options), block)

    def test_runtime_row_budget_retains_original_lp(self):
        block = counterflow_block(fb.Slot(0, "release coefficient"))
        self.assertIs(fb.simplify(block, fb.SimplifyOptions(max_runtime_rows=1)), block)

    def test_unresolved_multiple_witness_signs_retain_original_lp(self):
        block = fb.BlockLP(
            {"x": fb.Variable(upper=10.0), "a": fb.Variable(upper=3.0), "b": fb.Variable(upper=4.0)},
            [fb.Constraint("net", {"x": 1.0, "a": fb.Slot(0, "a"), "b": fb.Slot(1, "b")}, upper=2.0)],
            fb.Maximize({"x": 1.0}),
        )
        self.assertIs(fb.simplify(block), block)

    def test_public_simplifier_applies_final_pass_to_projected_results(self):
        original = fb.simplify_expression
        with patch.object(fb, "simplify_expression", wraps=original) as final_pass:
            result = fb.simplify(counterflow_block())
        self.assertEqual(result, fb.Constant(5.0))
        self.assertTrue(any(
            isinstance(call.args[0], fb.ProjectedLP) for call in final_pass.call_args_list
        ))


class ExpressionTreeTests(unittest.TestCase):
    def test_arithmetic_and_extremum_constant_folding(self):
        cases = (
            (fb.AddExpr((fb.Constant(2.0), fb.Constant(3.0))), fb.Constant(5.0)),
            (fb.MulExpr((fb.Constant(2.0), fb.Constant(3.0))), fb.Constant(6.0)),
            (fb.DivExpr(fb.Constant(8.0), fb.Constant(2.0)), fb.Constant(4.0)),
            (fb.MinExpr((fb.Constant(10.0), fb.Constant(6.0))), fb.Constant(6.0)),
            (fb.MaxExpr((fb.Constant(float("-inf")), fb.Constant(0.0))), fb.Constant(0.0)),
        )
        for expression, expected in cases:
            with self.subTest(expression=expression):
                self.assertEqual(fb.simplify_expression(expression), expected)

    def test_empty_expression_identities(self):
        for expression, expected in (
            (fb.AddExpr(()), fb.Constant(0.0)),
            (fb.MulExpr(()), fb.Constant(1.0)),
            (fb.MinExpr(()), fb.Constant(float("inf"))),
            (fb.MaxExpr(()), fb.Constant(float("-inf"))),
        ):
            with self.subTest(expression=expression):
                self.assertEqual(fb.simplify_expression(expression), expected)

    def test_symbolic_arithmetic_preserves_expected_trees(self):
        slot = fb.SlotExpr(0, "value")
        cases = (
            (fb.AddExpr((slot, fb.Constant(0.0))), slot),
            (fb.MulExpr((slot, fb.Constant(1.0))), slot),
            (fb.DivExpr(slot, fb.Constant(1.0)), slot),
            (fb.DivExpr(slot, fb.Constant(2.0)), fb.DivExpr(slot, fb.Constant(2.0))),
            (fb.AddExpr((slot, fb.Constant(3.0))), fb.AddExpr((fb.Constant(3.0), slot))),
            (fb.MulExpr((slot, fb.Constant(2.0))), fb.MulExpr((fb.Constant(2.0), slot))),
            (fb.MinExpr((fb.Constant(10.0), fb.MinExpr((fb.Constant(20.0), slot)))),
             fb.MinExpr((fb.Constant(10.0), slot))),
            (fb.MaxExpr((fb.Constant(0.0), slot)), fb.MaxExpr((fb.Constant(0.0), slot))),
        )
        for expression, expected in cases:
            with self.subTest(expression=expression):
                self.assertEqual(fb.simplify_expression(expression), expected)

    def test_constant_slot_and_factor_leaves_are_preserved(self):
        for expression in (fb.Constant(3.0), fb.SlotExpr(0, "slot"), fb.FactorExpr("x")):
            with self.subTest(expression=expression):
                self.assertIs(fb.simplify_expression(expression), expression)

    def test_declared_constant_and_negated_slot_aliases(self):
        self.assertEqual(fb.scalar_expr(fb.Slot(9, "fixed", constant_value=7.0)), fb.Constant(7.0))
        alias = fb.Slot(9, "negative", fb.SlotSign.NONPOSITIVE, source_index=0, source_factor=-2.0)
        self.assertEqual(fb.scalar_expr(alias), fb.MulExpr((
            fb.Constant(-2.0), fb.SlotExpr(0, "negative", fb.SlotSign.NONNEGATIVE),
        )))
        self.assertEqual(fb.scalar_expr(fb.Slot(9, "zero", source_index=0, source_factor=0.0)), fb.ZERO_EXPR)

    def test_constant_condition_selects_and_simplifies_its_branch(self):
        for sign, expected in ((0.0, 3.0), (1.0, 3.0), (-1.0, 9.0)):
            with self.subTest(sign=sign):
                expression = fb.Condition(
                    fb.Constant(sign), fb.AddExpr((fb.Constant(1.0), fb.Constant(2.0))), fb.Constant(9.0),
                )
                self.assertEqual(fb.simplify_expression(expression), fb.Constant(expected))

    def test_dynamic_condition_retains_simplified_branches(self):
        slot = fb.SlotExpr(0, "check")
        expression = fb.Condition(
            slot, fb.AddExpr((fb.Constant(1.0), fb.Constant(2.0))),
            fb.MulExpr((fb.Constant(2.0), fb.Constant(4.0))),
        )
        self.assertEqual(fb.simplify_expression(expression), fb.Condition(
            slot, fb.Constant(3.0), fb.Constant(8.0),
        ))

    def test_capacity_limit_keeps_zero_sensitive_check_and_folds_children(self):
        expression = fb.LinearBound(
            fb.AddExpr((fb.Constant(1.0), fb.Constant(1.0))),
            fb.MulExpr((fb.Constant(3.0), fb.Constant(4.0))),
        )
        self.assertEqual(fb.simplify_expression(expression), fb.Constant(6.0))
        zero_sensitive = fb.LinearBound(fb.FactorExpr("x"), fb.SlotExpr(0, "capacity"))
        self.assertEqual(fb.simplify_expression(zero_sensitive), zero_sensitive)

    def test_proportional_step_final_pass_visits_its_expression(self):
        expression = fb.ProportionalStep(
            fb.IntervalObjective(fb.Constant(0.0), fb.MinExpr((fb.Constant(10.0), fb.Constant(6.0))),
                                 fb.Constant(1.0)),
            {"x": 2.0},
        )
        self.assertEqual(fb.simplify_expression(expression), fb.ProportionalStep(
            fb.Constant(6.0), {"x": 2.0},
        ))

    def test_projected_lp_final_pass_visits_all_row_expressions(self):
        block = counterflow_block()
        expression = fb.ProjectedLP(block, fb.WitnessProjection((
            fb.ProjectedRow(
                fb.AddExpr((fb.Constant(1.0), fb.Constant(-1.0))),
                fb.DivExpr(fb.Constant(4.0), fb.Constant(2.0)),
                fb.MinExpr((fb.Constant(12.0), fb.Constant(20.0))),
            ),
        )))
        self.assertEqual(fb.simplify_expression(expression), fb.Constant(6.0))

    def test_scalar_projection_reduces_to_minimum_with_dynamic_capacity(self):
        capacity = fb.SlotExpr(0, "capacity", fb.SlotSign.NONNEGATIVE)
        block = counterflow_block()
        rows = (
            fb.ProjectedRow(fb.ZERO_EXPR, fb.Constant(-1.0), fb.ZERO_EXPR),
            fb.ProjectedRow(fb.ZERO_EXPR, fb.ONE_EXPR, fb.Constant(10.0)),
            fb.ProjectedRow(fb.ZERO_EXPR, fb.Constant(2.0), capacity),
        )
        self.assertEqual(fb.simplify_expression(fb.ProjectedLP(block, fb.WitnessProjection(rows))),
                         fb.MinExpr((fb.Constant(10.0), fb.DivExpr(capacity, fb.Constant(2.0)))))

    def test_unknown_projected_capacity_preserves_interval_validation(self):
        capacity = fb.SlotExpr(0, "capacity")
        rows = (
            fb.ProjectedRow(fb.ZERO_EXPR, fb.Constant(-1.0), fb.ZERO_EXPR),
            fb.ProjectedRow(fb.ZERO_EXPR, fb.ONE_EXPR, capacity),
        )
        self.assertEqual(fb.simplify_expression(fb.WitnessProjection(rows)),
                         fb.IntervalObjective(fb.ZERO_EXPR, capacity, fb.ONE_EXPR, tolerance=1e-8))

    def test_zero_projected_row_retains_its_feasibility_check(self):
        bound = fb.LinearBound(fb.ZERO_EXPR, fb.SlotExpr(0, "residual"), True, fb.BoundPolicy.PROJECTED)
        self.assertEqual(fb.simplify_expression(bound), bound)
        self.assertEqual(fb.simplify_expression(fb.LinearBound(fb.ZERO_EXPR, fb.Constant(3.0), True, fb.BoundPolicy.PROJECTED)),
                         fb.Constant(float("inf")))

    def test_group_formula_final_pass_visits_its_expression(self):
        block = counterflow_block()
        body = fb.LinearBound(fb.Constant(2.0), fb.AddExpr((fb.Constant(2.0), fb.Constant(8.0))), policy=fb.BoundPolicy.GROUP)
        self.assertEqual(fb.simplify_expression(fb.GroupFormula(block, body)), fb.Constant(5.0))

    def test_group_guard_is_kept_when_route_coefficient_can_be_zero(self):
        block = counterflow_block()
        slot = fb.SlotExpr(0, "route coefficient", fb.SlotSign.NONNEGATIVE)
        body = fb.DivExpr(fb.Constant(10.0), fb.PositiveExpr(fb.AddExpr((slot, fb.ZERO_EXPR))))
        expected = fb.GroupFormula(block, fb.DivExpr(fb.Constant(10.0), fb.PositiveExpr(slot)))
        self.assertEqual(fb.simplify_expression(fb.GroupFormula(block, body)), expected)

    def test_safe_positive_guard_folds_and_unsafe_guard_remains(self):
        self.assertEqual(fb.simplify_expression(fb.PositiveExpr(fb.Constant(2.0))), fb.Constant(2.0))
        for value in (0.0, -1.0, 1e-13):
            expression = fb.PositiveExpr(fb.Constant(value))
            self.assertEqual(fb.simplify_expression(expression), expression)

    def test_nonnegative_check_folds_valid_capacity_only(self):
        self.assertEqual(fb.simplify_expression(fb.NonnegativeExpr(fb.Constant(-1e-9))), fb.ZERO_EXPR)
        expression = fb.NonnegativeExpr(fb.Constant(-1.0))
        self.assertEqual(fb.simplify_expression(expression), expression)

    def test_positive_part_limit_folds_constants(self):
        expression = fb.PositivePartLimit(fb.Constant(4.0), fb.ZERO_EXPR,
                                          ((fb.Constant(-7.0), fb.Constant(2.0)),))
        self.assertEqual(fb.simplify_expression(expression), fb.Constant(5.5))

    def test_positive_part_limit_folds_children_and_preserves_dynamic_breakpoints(self):
        factor = fb.FactorExpr("p")
        expression = fb.PositivePartLimit(fb.Constant(4.0), fb.AddExpr(()),
                                          ((fb.AddExpr((fb.Constant(-3.0), fb.Constant(-4.0))), factor),))
        self.assertEqual(fb.simplify_expression(expression),
                         fb.PositivePartLimit(fb.Constant(4.0), fb.ZERO_EXPR, ((fb.Constant(-7.0), factor),)))

    def test_proportional_reduction_keeps_default_factor_binding_after_unwrapping(self):
        block = fb.BlockLP({"p": fb.Variable(upper=10.0)}, [], fb.Proportional({"p": 2.0}))
        expression = fb.GroupFormula(block, fb.AddExpr((fb.Constant(2.0), fb.Constant(3.0))))
        self.assertEqual(fb.simplify_expression(expression), fb.ProportionalStep(fb.Constant(5.0), {"p": 2.0}))

    def test_projected_interval_keeps_roundoff_tolerance(self):
        expression = fb.IntervalObjective(fb.Constant(1.0 + 1e-9), fb.Constant(1.0), fb.ONE_EXPR, 1e-8)
        self.assertEqual(fb.simplify_expression(expression), fb.Constant(1.0 + .5e-9))

    def test_zero_division_is_retained_as_a_conditional_branch(self):
        invalid = fb.DivExpr(fb.Constant(1.0), fb.Constant(0.0))
        dynamic = fb.Condition(fb.SlotExpr(0, "check"), fb.Constant(7.0), invalid)
        self.assertEqual(fb.simplify_expression(dynamic), dynamic)
        selected = fb.Condition(fb.Constant(0.0), fb.Constant(7.0), invalid)
        self.assertEqual(fb.simplify_expression(selected), fb.Constant(7.0))


if __name__ == "__main__":
    unittest.main()
