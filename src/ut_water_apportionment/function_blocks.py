"""Independent LP expressions, reduction, and context-aware emission."""
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from math import isfinite, isnan
from keyword import iskeyword
from time import monotonic
from typing import Mapping, TypeAlias

class SlotSign(Enum):
    NONNEGATIVE = 1
    NONPOSITIVE =-1
    ANY = 0


@dataclass(frozen=True)
class Slot:
    """A position in the runtime state array.

    source_index and source_factor declare an exact alias. For example,
    source_index=4, source_factor=-1 means the value is -state[4]. They let
    symbolic simplification recognize a coefficient and its negation.

    constant_value declares a value known when compiling, independent of the
    daily state. For example, a route that always has coefficient 1 can use
    constant_value=1. These declarations must hold on every execution day.

    With neither declaration, the value is state[index]. Constants take
    precedence over aliases. An alias uses its source directly.
    """
    index: int
    name: str  # For readable generated code and diagnostics.
    sign: SlotSign = SlotSign.ANY

    source_index: int | None = None
    source_factor: float = 1.0
    constant_value: float | None = None

    def __post_init__(self):
        # The runtime layout historically used integer sign metadata.
        object.__setattr__(self, "sign", SlotSign(self.sign))


Scalar: TypeAlias = float | Slot


@dataclass(frozen=True)
class Variable:
    lower: Scalar = 0.0
    upper: Scalar | None = None  # None means unbounded.


@dataclass(frozen=True)
class Constraint:
    """
    lower <= sum(coefficients[name] * variable[name]) <= upper

    None means that side is unbounded.
    """
    name: str
    coefficients: dict[str, Scalar]
    lower: Scalar | None = None
    upper: Scalar | None = None


@dataclass(frozen=True)
class Maximize:
    """An ordinary linear maximization objective."""
    coefficients: dict[str, Scalar]


@dataclass(frozen=True)
class Proportional:
    """
    Repeated proportional allocation with blocked-member removal.

    Values are reference cfs used to calculate the active proportions.
    They are not weights for a maximum-sum objective.
    """
    reference_cfs: dict[str, Scalar]


AllocationRule: TypeAlias = Maximize | Proportional


class EmissionContext:
    """Statement collection and name/scoping support for expression emission.

    A context caches reads within one unchanged runtime state. Use invalidate()
    after emitting a state mutation, or use a fresh context for each block.
    codegen.py supplies the runtime helpers listed in required_helpers.
    """

    def __init__(
        self, *, state_name: str = "state", factors_name: str = "factors",
        temporary_prefix: str = "_expr", indentation: str = "",
        helper_names: Mapping[str, str] | None = None,
    ):
        if not temporary_prefix.isidentifier() or iskeyword(temporary_prefix):
            raise ValueError("The temporary prefix must be a Python identifier")
        self.state_name = state_name
        self.factors_name = factors_name
        self.temporary_prefix = temporary_prefix
        self.indentation = indentation
        self.lines: list[str] = []
        self.required_helpers: set[str] = set()
        self.helper_names = {name: function.__name__ for name, function in EXPRESSION_HELPERS.items()}
        self.helper_names["solve_lp"] = "_solve_lp_objective"
        if helper_names is not None:
            unknown = set(helper_names) - set(self.helper_names)
            if unknown:
                raise ValueError(f"Unknown helper roles {sorted(unknown)!r}")
            self.helper_names.update(helper_names)
        self._cache = {}
        self._temporaries = set()
        self._next_index = 0
        self._depth = 0

    def new_temp(self) -> str:
        name = f"{self.temporary_prefix}_{self._next_index}"
        self._next_index += 1
        self._temporaries.add(name)
        return name

    def line(self, statement: str) -> None:
        self.lines.append(self.indentation + "    " * self._depth + statement)

    def extend(self, source: str) -> None:
        for line in source.splitlines():
            self.line(line)

    def bind(self, expression: str) -> str:
        name = self.new_temp()
        self.line(f"{name} = {expression}")
        return name

    def helper(self, role: str) -> str:
        if role not in self.helper_names:
            raise ValueError(f"Unknown runtime helper {role!r}")
        self.required_helpers.add(role)
        for dependency in _HELPER_DEPENDENCIES.get(role, ()):
            self.helper(dependency)
        return self.helper_names[role]

    def reference(self, expression: 'Expr') -> str:
        """Ask the expression to emit itself, then reuse its resulting value."""
        if expression.inline:
            return expression.emit_code(self)
        try:
            hash(expression)
            key = ("value", expression)
        except TypeError:
            key = ("identity", id(expression))
        if key in self._cache:
            return self._cache[key][1]
        code = expression.emit_code(self)
        value = code if code in self._temporaries else self.bind(code)
        # Retain the expression too, so an unhashable temporary object cannot
        # be collected and have its identity reused by another expression.
        self._cache[key] = (expression, value)
        return value

    def invalidate(self) -> None:
        """Discard cached reads while retaining unique temporary names."""
        self._cache.clear()

    @contextmanager
    def scope(self):
        """Create an indented branch whose calculations stay in that branch."""
        outer_cache = dict(self._cache)
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1
            self._cache = outer_cache

    @contextmanager
    def factor_scope(self, factors_name: str):
        """Bind factors for one expression without changing its siblings."""
        outer_name, outer_cache = self.factors_name, self._cache
        self.factors_name = factors_name
        self._cache = {}
        try:
            yield
        finally:
            self.factors_name = outer_name
            self._cache = outer_cache


class Expr(ABC):
    inline = False

    @abstractmethod
    def emit_code(self, context: EmissionContext) -> str:
        """Emit expression statements and return its Python value reference."""
        raise NotImplementedError


@dataclass(frozen=True)
class Constant(Expr):
    inline = True
    value: float

    def emit_code(self, context: EmissionContext) -> str:
        value = float(self.value)
        if isnan(value):
            raise ValueError("A constant cannot be NaN")
        if value == float("inf"):
            return 'float("inf")'
        if value == float("-inf"):
            return 'float("-inf")'
        return repr(value)

@dataclass(frozen=True)
class SlotExpr(Expr):
    index: int
    name: str = field(compare=False)  # Display labels do not change slot identity.
    sign: SlotSign = SlotSign.ANY

    def emit_code(self, context: EmissionContext) -> str:
        helper = context.helper("slot_value")
        return f"{helper}({context.state_name}, {self.index!r}, {self.name!r}, {self.sign.value!r})"

@dataclass(frozen=True)
class FactorExpr(Expr):
    name: str  # proportional factor; runtime factors are always nonnegative

    def emit_code(self, context: EmissionContext) -> str:
        helper = context.helper("factor_value")
        return f"{helper}({context.factors_name}, {self.name!r})"

@dataclass(frozen=True)
class AddExpr(Expr):
    terms: tuple[Expr, ...]

    def emit_code(self, context: EmissionContext) -> str:
        terms = [context.reference(term) for term in self.terms]
        if len(terms) == 0:
            return '0.0'
            #raise ValueError('AddExpr has no terms')
        return "(" + " + ".join(terms) + ")"

@dataclass(frozen=True)
class MulExpr(Expr):
    terms: tuple[Expr, ...]

    def emit_code(self, context: EmissionContext) -> str:
        factors = [context.reference(term) for term in self.terms]
        if len(factors) == 0:
            return '1.0'
            #raise ValueError('MulExpr has no terms')
        return "(" + " * ".join(factors) + ")"


@dataclass(frozen=True)
class DivExpr(Expr):
    numerator: Expr
    denominator: Expr

    def emit_code(self, context: EmissionContext) -> str:
        numerator = context.reference(self.numerator)
        denominator = context.reference(self.denominator)
        return f"({numerator} / {denominator})"


@dataclass(frozen=True)
class MinExpr(Expr):
    terms: tuple[Expr, ...]

    def emit_code(self, context: EmissionContext) -> str:
        terms = [context.reference(term) for term in self.terms]
        if len(terms) == 0:
            return 'float("inf")'
            #raise ValueError('MinExpr has no terms')
        if len(terms) == 1:
            return terms[0]
        return "min(" + ", ".join(terms) + ")"

@dataclass(frozen=True)
class MaxExpr(Expr):
    terms: tuple[Expr, ...]

    def emit_code(self, context: EmissionContext) -> str:
        terms = [context.reference(term) for term in self.terms]
        if len(terms) == 0:
            return 'float("-inf")'
            #raise ValueError('MaxExpr has no terms')
        if len(terms) == 1:
            return terms[0]
        return "max(" + ", ".join(terms) + ")"


@dataclass(frozen=True)
class Condition(Expr):
    """When reducing a BlockLP to a simpler expression, sometimes the sign of a
    coeficient matters, and we will have two different expressions depending on the
    value at runtime."""
    value_to_check: Expr
    value_if_nonnegative: Expr
    value_if_negative: Expr

    def emit_code(self, context: EmissionContext) -> str:
        check = context.reference(self.value_to_check)
        result = context.new_temp()
        context.line(f"if {check} >= 0.0:")
        with context.scope():
            positive = context.reference(self.value_if_nonnegative)
            context.line(f"{result} = {positive}")
        context.line("else:")
        with context.scope():
            negative = context.reference(self.value_if_negative)
            context.line(f"{result} = {negative}")
        return result


@dataclass(frozen=True)
class BlockLP(Expr):
    variables: dict[str, Variable]
    constraints: list[Constraint]
    rule: AllocationRule

    def emit_code(self, context: EmissionContext) -> str:
        bounds = []
        for name, variable in self.variables.items():
            lower = context.reference(scalar_expr(variable.lower))
            upper = optional_code(variable.upper, context)
            bounds.append(f"{name!r}: ({lower}, {upper})")
        rows = []
        for row in self.constraints:
            coefficients = mapping_code(row.coefficients, context)
            lower = optional_code(row.lower, context)
            upper = optional_code(row.upper, context)
            rows.append(f"({row.name!r}, {coefficients}, {lower}, {upper})")
        if isinstance(self.rule, Maximize):
            options = "weights=" + mapping_code(self.rule.coefficients, context)
        else:
            defaults = mapping_code(self.rule.reference_cfs, context)
            select = context.helper("select_factors")
            options = f"proportions={select}({context.factors_name}, {defaults})"
        solver = context.helper("solve_lp")
        return f"{solver}({{{', '.join(bounds)}}}, [{', '.join(rows)}], {options})"


ZERO_EXPR = Constant(0.0)
ONE_EXPR = Constant(1.0)
NEG_ONE_EXPR = Constant(-1.0)



def scalar_expr(value: Scalar, factor: float = 1.0) -> Expr:
    """Canonical expression for a scalar, including its declared exact aliases."""
    if not isinstance(value, Slot):
        return Constant(float(factor) * float(value))
    if value.constant_value is not None:
        return Constant(float(factor) * float(value.constant_value))
    if value.source_index is not None and value.source_factor == 0.0:
        return ZERO_EXPR
    index, sign = value.index, value.sign
    if value.source_index is not None:
        index = value.source_index
        if value.source_factor < 0:
            sign = SlotSign(-sign.value)
        factor *= value.source_factor
    return _multiply(Constant(float(factor)), SlotExpr(index, value.name, sign))


def optional_code(value: Scalar | None, context: EmissionContext) -> str:
    return "None" if value is None else context.reference(scalar_expr(value))


def mapping_code(values: Mapping[str, Scalar], context: EmissionContext) -> str:
    terms = (
        f"{name!r}: {context.reference(scalar_expr(value))}"
        for name, value in values.items()
    )
    return "{" + ", ".join(terms) + "}"


def negate(value: Expr) -> Expr:
    if isinstance(value, Constant):
        return Constant(-value.value)
    return MulExpr((NEG_ONE_EXPR, value))


@dataclass(frozen=True)
class IntervalObjective(Expr):
    """Check the projected feasible interval and return its best objective."""

    lower: Expr
    upper: Expr
    weight: Expr
    tolerance: float = 0.0

    def emit_code(self, context: EmissionContext) -> str:
        lower = context.reference(self.lower)
        upper = context.reference(self.upper)
        weight = context.reference(self.weight)
        helper = context.helper("interval_objective")
        return f"{helper}({lower}, {upper}, {weight}, {self.tolerance!r})"


class BoundPolicy(Enum):
    CAPACITY = "capacity"    # Nonnegative coefficient, strict feasibility.
    PROJECTED = "projected"  # Signed coefficient, projection tolerance.
    GROUP = "group"          # Nonnegative increment, scaled roundoff checks.


@dataclass(frozen=True)
class LinearBound(Expr):
    """One endpoint of intercept + coefficient*g <= rhs.

    Only group rows have an intercept. Keep it separate for the scale
    calculation when two large, nearly equal capacities cancel.
    """
    coefficient: Expr
    rhs: Expr
    upper: bool = True
    policy: BoundPolicy = BoundPolicy.CAPACITY
    intercept: Expr = ZERO_EXPR

    def __post_init__(self):
        if self.policy != BoundPolicy.PROJECTED and not self.upper:
            raise ValueError("Only projected rows support lower bounds")
        if self.policy != BoundPolicy.GROUP and self.intercept != ZERO_EXPR:
            raise ValueError("Only group rows support an intercept")

    def emit_code(self, context: EmissionContext) -> str:
        c = context.reference(self.coefficient)
        rhs = context.reference(self.rhs)
        intercept = context.reference(self.intercept)
        helper = context.helper("linear_bound")
        return f"{helper}({c}, {rhs}, {self.upper}, {self.policy.value!r}, {intercept})"


def _slot_value(state, index, name, sign):
    value = float(state[index])
    if not isfinite(value):
        raise ValueError(f"Non-finite state value for {name!r}")
    if (sign > 0 and value < 0) or (sign < 0 and value > 0):
        raise ValueError(f"State value violates the declared sign for {name!r}")
    return value


def _factor_value(factors, name):
    if factors is None:
        raise ValueError("A FactorExpr needs a factors mapping")
    value = float(factors.get(name, 0.0))
    if not isfinite(value) or value < 0:
        raise ValueError(f"Invalid proportional factor for {name!r}")
    return value


def _select_factors(factors, defaults):
    selected = defaults if factors is None else factors
    if set(selected) - set(defaults):
        raise ValueError("Proportional factors contain an unknown target")
    values = {name: _factor_value(selected, name) for name in defaults}
    if not any(values.values()):
        raise ValueError("At least one proportional factor must be positive")
    return values


def _interval_objective(lower, upper, weight, tolerance=0.0):
    if lower > upper and isfinite(lower) and isfinite(upper):
        if lower - upper <= tolerance * max(1.0, abs(lower), abs(upper)):
            lower = upper = lower / 2.0 + upper / 2.0
    if any(isnan(value) for value in (lower, upper, weight)) or not isfinite(weight):
        raise ValueError("Invalid interval or objective")
    if lower > upper or lower == float("inf") or upper == float("-inf"):
        raise ValueError("LP is infeasible")
    if weight == 0:
        return 0.0
    endpoint = upper if weight > 0 else lower
    if not isfinite(endpoint):
        raise ValueError("LP is unbounded")
    return weight * endpoint


def _signed_bound(coefficient: Expr, positive: Expr, zero: Expr, negative: Expr) -> Expr:
    """Choose by sign, keeping a possible division inside its selected branch."""
    if isinstance(coefficient, Constant):
        if coefficient.value == 0:
            return zero
        return positive if coefficient.value > 0 else negative
    return Condition(coefficient, Condition(negate(coefficient), zero, positive), negative)


@dataclass(frozen=True)
class ProportionalStep(Expr):
    """Bind default shares for one scalar expression without leaking the scope."""

    expression: Expr
    reference_cfs: dict[str, Scalar]

    def emit_code(self, context: EmissionContext) -> str:
        defaults = mapping_code(self.reference_cfs, context)
        select = context.helper("select_factors")
        factors = context.bind(f"{select}({context.factors_name}, {defaults})")
        with context.factor_scope(factors):
            return context.reference(self.expression)


def _monotone_targets(block: BlockLP) -> set[str]:
    """Targets whose reduction to their proportional floor preserves feasibility."""
    if not isinstance(block.rule, Proportional):
        return set()
    safe = {name for name in block.rule.reference_cfs
            if scalar_expr(block.variables[name].lower) == ZERO_EXPR}
    for row in block.constraints:
        for name, value in row.coefficients.items():
            if name not in safe:
                continue
            signs = _signs(scalar_expr(value))
            if ((row.upper is not None and -1 in signs)
                    or (row.lower is not None and 1 in signs)):
                safe.remove(name)
    return safe


def _simplify_easy(input: BlockLP) -> Expr:
    """Return an equivalent expression, preserving unsupported LPs as BlockLP.

    Implemented cases are one-variable maximization (including signed daily
    coefficients) and monotone proportional steps with zero lower bounds.
    Coupled counterflow/group LPs remain executable LP expressions.
    """
    names = set(input.variables)
    targets = (
        input.rule.coefficients if isinstance(input.rule, Maximize)
        else input.rule.reference_cfs
    )
    if not names or set(targets) - names:
        raise ValueError("The block needs variables and valid target names")
    if any(set(row.coefficients) - names for row in input.constraints):
        raise ValueError("A constraint contains an unknown variable")

    if isinstance(input.rule, Maximize) and len(names) == 1:
        name = next(iter(input.variables))
        variable = input.variables[name]
        lowers = [scalar_expr(variable.lower)]
        uppers = [] if variable.upper is None else [scalar_expr(variable.upper)]
        for row in input.constraints:
            coefficient = scalar_expr(row.coefficients.get(name, 0.0))
            if row.upper is not None:
                bound = scalar_expr(row.upper)
                ratio = DivExpr(bound, coefficient)
                # For a zero coefficient, LinearBound checks 0 <= bound.
                zero_check = LinearBound(ZERO_EXPR, bound)
                uppers.append(_signed_bound(coefficient, ratio, zero_check, Constant(float("inf"))))
                lowers.append(_signed_bound(coefficient, Constant(float("-inf")), negate(zero_check), ratio))
            if row.lower is not None:
                bound = scalar_expr(row.lower)
                ratio = DivExpr(bound, coefficient)
                zero_check = LinearBound(ZERO_EXPR, negate(bound))
                lowers.append(_signed_bound(coefficient, ratio, negate(zero_check), Constant(float("-inf"))))
                uppers.append(_signed_bound(coefficient, Constant(float("inf")), zero_check, ratio))
        return IntervalObjective(
            maximum(*lowers), minimum(*uppers),
            scalar_expr(input.rule.coefficients.get(name, 0.0)),
        )

    if not isinstance(input.rule, Proportional) or set(targets) != names:
        return input
    if _monotone_targets(input) != names:
        return input
    # The direct capacity builder only emits upper rows.
    if any(row.lower is not None for row in input.constraints):
        return input
    limits = [
        LinearBound(FactorExpr(name), scalar_expr(variable.upper))
        for name, variable in input.variables.items() if variable.upper is not None
    ]
    for row in input.constraints:
        if row.upper is None:
            continue
        coefficient = AddExpr(tuple(
            MulExpr((scalar_expr(value), FactorExpr(name)))
            for name, value in row.coefficients.items()
        ))
        limits.append(LinearBound(coefficient, scalar_expr(row.upper)))
    return ProportionalStep(
        IntervalObjective(ZERO_EXPR, minimum(*limits), ONE_EXPR),
        dict(input.rule.reference_cfs),
    )





@dataclass(frozen=True)
class SimplifyOptions:
    max_rows: int = 5000
    max_variables: int | None = 200
    timeout_seconds: float | None = 5.0
    max_runtime_rows: int = 32

    def __post_init__(self):
        if self.max_rows < 1 or self.max_runtime_rows < 1:
            raise ValueError("Row budgets must be positive")
        if self.max_variables is not None and self.max_variables < 0:
            raise ValueError("The variable budget cannot be negative")
        if self.timeout_seconds is not None:
            if not isfinite(self.timeout_seconds) or self.timeout_seconds < 0:
                raise ValueError("The time budget must be finite and nonnegative")



@dataclass(frozen=True)
class ProjectedRow:
    """witness * w + coefficient * objective <= rhs after projection."""
    witness: Expr
    coefficient: Expr
    rhs: Expr


@dataclass(frozen=True)
class ReducedLP(Expr):
    """A reduced expression with the original LP as its numeric fallback.

    ArithmeticError signals an unsafe reduction at runtime. Feasibility and
    unboundedness errors remain visible and do not trigger another solve.
    """
    original: BlockLP
    expression: Expr

    def emit_code(self, context: EmissionContext) -> str:
        if isinstance(self.original.rule, Proportional):
            defaults = mapping_code(self.original.rule.reference_cfs, context)
            select = context.helper("select_factors")
            factors = context.bind(f"{select}({context.factors_name}, {defaults})")
        else:
            factors = context.factors_name
        with context.factor_scope(factors):
            result = context.new_temp()
            context.line("try:")
            with context.scope():
                value = context.reference(self.expression)
                context.line(f"{result} = {value}")
            context.line("except ArithmeticError:")
            with context.scope():
                fallback = context.reference(self.original)
                context.line(f"{result} = {fallback}")
            return result


@dataclass(frozen=True)
class ProjectedLP(ReducedLP):
    """The general projection, represented by an expression tree."""


@dataclass(frozen=True)
class GroupFormula(ReducedLP):
    """The two-route group projection, represented by an expression tree."""


@dataclass(frozen=True)
class WitnessProjection(Expr):
    """Eliminate the last witness numerically when its sign changes daily."""
    rows: tuple[ProjectedRow, ...]

    def emit_code(self, context: EmissionContext) -> str:
        rows = []
        for row in self.rows:
            values = [context.reference(expr) for expr in (row.witness, row.coefficient, row.rhs)]
            rows.append("(" + ", ".join(values) + ")")
        helper = context.helper("project_maximum")
        return f"{helper}([{', '.join(rows)}])"


@dataclass(frozen=True)
class PositiveExpr(Expr):
    """Require a safe positive divisor, falling back for zero or tiny values."""
    expression: Expr
    minimum: float = 1e-12

    def emit_code(self, context: EmissionContext) -> str:
        value = context.reference(self.expression)
        helper = context.helper("positive_value")
        return f"{helper}({value}, {self.minimum!r})"


@dataclass(frozen=True)
class NonnegativeExpr(Expr):
    """Check a route capacity and clamp negative roundoff to zero."""
    expression: Expr
    tolerance: float = 1e-7

    def emit_code(self, context: EmissionContext) -> str:
        value = context.reference(self.expression)
        helper = context.helper("nonnegative_value")
        return f"{helper}({value}, {self.tolerance!r})"


@dataclass(frozen=True)
class PositivePartLimit(Expr):
    """Bound fixed_slope*g + sum(max(0, b + a*g)) <= capacity.

    Each term is (intercept b, slope a). This piecewise bound is kept as a
    node rather than hidden inside generated source.
    """
    capacity: Expr
    fixed_slope: Expr
    terms: tuple[tuple[Expr, Expr], ...]

    def emit_code(self, context: EmissionContext) -> str:
        capacity = context.reference(self.capacity)
        fixed_slope = context.reference(self.fixed_slope)
        terms = [f"({context.reference(b)}, {context.reference(a)})" for b, a in self.terms]
        helper = context.helper("positive_part_limit")
        return f"{helper}({capacity}, {fixed_slope}, [{', '.join(terms)}])"


class _ProjectionDeclined(Exception):
    pass


@dataclass(frozen=True)
class _Row:
    coefficients: tuple[tuple[str, Expr], ...]
    rhs: Expr


def _expr_key(expr):
    return repr(expr)


def _multiply(*values):
    coefficient = 1.0
    factors = []
    for value in values:
        terms = value.terms if isinstance(value, MulExpr) else (value,)
        for term in terms:
            if isinstance(term, Constant):
                coefficient *= term.value
            else:
                factors.append(term)
    if coefficient == 0.0:
        return ZERO_EXPR
    factors.sort(key=_expr_key)
    if coefficient != 1.0 or not factors:
        factors.insert(0, Constant(coefficient))
    return factors[0] if len(factors) == 1 else MulExpr(tuple(factors))


def _add(*values):
    constant = 0.0
    grouped = {}
    for value in values:
        terms = value.terms if isinstance(value, AddExpr) else (value,)
        for term in terms:
            if isinstance(term, Constant):
                constant += term.value
                continue
            factor = 1.0
            core = term
            if isinstance(term, MulExpr) and isinstance(term.terms[0], Constant):
                factor = term.terms[0].value
                rest = term.terms[1:]
                core = rest[0] if len(rest) == 1 else MulExpr(rest)
            grouped[core] = grouped.get(core, 0.0) + factor
    result = [_multiply(Constant(factor), core) for core, factor in grouped.items() if factor]
    if constant:
        result.append(Constant(constant))
    result.sort(key=_expr_key)
    if not result:
        return ZERO_EXPR
    return result[0] if len(result) == 1 else AddExpr(tuple(result))


def minimum(*terms: Expr) -> Expr:
    return _fold_extremum(MinExpr, terms)


def maximum(*terms: Expr) -> Expr:
    return _fold_extremum(MaxExpr, terms)


def _signs(expr):
    if isinstance(expr, Constant):
        if expr.value > 0:
            return frozenset((1,))
        if expr.value < 0:
            return frozenset((-1,))
        return frozenset((0,))
    if isinstance(expr, SlotExpr):
        return {
            SlotSign.NONNEGATIVE: frozenset((0, 1)),
            SlotSign.NONPOSITIVE: frozenset((-1, 0)),
            SlotSign.ANY: frozenset((-1, 0, 1)),
        }[expr.sign]
    if isinstance(expr, FactorExpr):
        return frozenset((0, 1))
    if isinstance(expr, MulExpr):
        signs = frozenset((1,))
        for factor in expr.terms:
            signs = frozenset(a * b for a in signs for b in _signs(factor))
        return signs
    if isinstance(expr, AddExpr):
        parts = [_signs(term) for term in expr.terms]
        if all(s <= {0, 1} for s in parts):
            return frozenset((1,)) if any(s == {1} for s in parts) else frozenset((0, 1))
        if all(s <= {-1, 0} for s in parts):
            return frozenset((-1,)) if any(s == {-1} for s in parts) else frozenset((-1, 0))
    return frozenset((-1, 0, 1))


possible_signs = _signs


def _row(coefficients, rhs):
    terms = tuple(sorted((name, value) for name, value in coefficients.items() if value != ZERO_EXPR))
    return _Row(terms, rhs)


def _normalize(row):
    # A constant pivot is safe even when daily coefficients become zero.
    pivot = next((abs(e.value) for _, e in row.coefficients if isinstance(e, Constant)), 1.0)
    if pivot == 1.0:
        return row
    scale = Constant(1.0 / pivot)
    return _row({n: _multiply(scale, c) for n, c in row.coefficients}, _multiply(scale, row.rhs))


def _merge(rows):
    grouped = {}
    for raw in rows:
        row = _normalize(raw)
        if not row.coefficients and isinstance(row.rhs, Constant) and row.rhs.value >= 0:
            continue
        grouped.setdefault(row.coefficients, []).append(row.rhs)
    return [_Row(coefficients, minimum(*bounds)) for coefficients, bounds in grouped.items()]


def _combine(left, left_scale, right, right_scale, eliminate):
    coefficients = {}
    for row, scale in ((left, left_scale), (right, right_scale)):
        for name, value in row.coefficients:
            if name != eliminate:
                coefficients[name] = _add(coefficients.get(name, ZERO_EXPR), _multiply(scale, value))
    return _row(coefficients, _add(_multiply(left_scale, left.rhs), _multiply(right_scale, right.rhs)))


def _replace_fixed(row, fixed):
    rhs = row.rhs
    coefficients = {}
    for name, value in row.coefficients:
        if name in fixed:
            rhs = _add(rhs, _multiply(NEG_ONE_EXPR, value, fixed[name]))
        else:
            coefficients[name] = value
    return _row(coefficients, rhs)


def _initial_projection(block, objective):
    rows, equalities = [], []
    variables = dict(block.variables)
    fixed = {
        name: scalar_expr(v.lower) for name, v in variables.items()
        if v.upper is not None and scalar_expr(v.lower) == scalar_expr(v.upper)
    }
    for constraint in block.constraints:
        coefficients = {n: _multiply(scalar_expr(v)) for n, v in constraint.coefficients.items()}
        if constraint.lower is not None and constraint.lower == constraint.upper:
            equalities.append(_row(coefficients, scalar_expr(constraint.upper)))
            continue
        if constraint.upper is not None:
            rows.append(_row(coefficients, scalar_expr(constraint.upper)))
        if constraint.lower is not None:
            rows.append(_row({n: _multiply(NEG_ONE_EXPR, c) for n, c in coefficients.items()},
                             _multiply(NEG_ONE_EXPR, scalar_expr(constraint.lower))))
    if isinstance(block.rule, Maximize):
        coefficients = {n: _multiply(scalar_expr(c)) for n, c in block.rule.coefficients.items()}
        coefficients[objective] = NEG_ONE_EXPR
        equalities.append(_row(coefficients, ZERO_EXPR))
    rows = [_replace_fixed(r, fixed) for r in rows]
    equalities = [_replace_fixed(r, fixed) for r in equalities]
    for name in fixed:
        del variables[name]

    # A monotone proportional target can be fixed at its requested floor.
    # Reducing it to factor*g can only release upper capacities or improve
    # lower constraints. This avoids projecting every independent diversion.
    easy = _monotone_targets(block) - fixed.keys()

    def substitute_floor(row):
        coefficients = {}
        floor_terms = []
        for name, coefficient in row.coefficients:
            if name in easy:
                floor_terms.append(_multiply(coefficient, FactorExpr(name)))
            else:
                coefficients[name] = coefficient
        if floor_terms:
            coefficients[objective] = _add(coefficients.get(objective, ZERO_EXPR), *floor_terms)
        return _row(coefficients, row.rhs)

    rows = [substitute_floor(row) for row in rows]
    equalities = [substitute_floor(row) for row in equalities]
    for name in easy:
        variable = variables.pop(name)
        if variable.upper is not None:
            rows.append(_row({objective: FactorExpr(name)}, scalar_expr(variable.upper)))

    # Columns include group/account/measurement rows and the objective equality.
    signatures = {}
    for name, variable in variables.items():
        if scalar_expr(variable.lower) != ZERO_EXPR:
            continue
        signature = tuple(dict(r.coefficients).get(name, ZERO_EXPR) for r in (*rows, *equalities))
        signatures.setdefault(signature, []).append(name)
    aggregates = [tuple(sorted(names)) for names in signatures.values() if len(names) > 1]
    replacement = {}
    aggregate_bounds = {}
    occupied = set(block.variables) | {objective}
    for members in aggregates:
        name = "__aggregate_" + str(len(aggregate_bounds))
        while name in occupied:
            name += "_"
        occupied.add(name)
        bounds = [variables[member].upper for member in members]
        aggregate_bounds[name] = None if any(b is None for b in bounds) else _add(*(scalar_expr(b) for b in bounds))
        for member in members:
            replacement[member] = name

    def aggregate_row(row):
        coefficients = {}
        for name, value in row.coefficients:
            # Equal original columns have one common coefficient of their sum.
            coefficients[replacement.get(name, name)] = value
        return _row(coefficients, row.rhs)

    rows = [aggregate_row(r) for r in rows]
    equalities = [aggregate_row(r) for r in equalities]
    remaining = set(variables) - set(replacement)
    for name in remaining:
        variable = variables[name]
        rows.append(_row({name: NEG_ONE_EXPR}, _multiply(NEG_ONE_EXPR, scalar_expr(variable.lower))))
        if variable.upper is not None:
            rows.append(_row({name: ONE_EXPR}, scalar_expr(variable.upper)))
    for name, upper in aggregate_bounds.items():
        remaining.add(name)
        rows.append(_row({name: NEG_ONE_EXPR}, ZERO_EXPR))
        if upper is not None:
            rows.append(_row({name: ONE_EXPR}, upper))
    if isinstance(block.rule, Proportional):
        floors = {}
        for name in block.rule.reference_cfs:
            if name in easy:
                continue
            factor = FactorExpr(name)
            if name in fixed:
                rows.append(_row({objective: factor}, fixed[name]))
                continue
            aggregate = replacement.get(name, name)
            floors[aggregate] = _add(floors.get(aggregate, ZERO_EXPR), factor)
            if name in replacement and variables[name].upper is not None:
                rows.append(_row({objective: factor}, scalar_expr(variables[name].upper)))
        for name, factor in floors.items():
            rows.append(_row({name: NEG_ONE_EXPR, objective: factor}, ZERO_EXPR))
        rows.append(_row({objective: NEG_ONE_EXPR}, ZERO_EXPR))
    return _merge(rows), equalities, remaining, tuple(fixed), tuple(aggregates)


def _classify(rows, name):
    positive, negative, zero = [], [], []
    for row in rows:
        coefficient = dict(row.coefficients).get(name, ZERO_EXPR)
        signs = _signs(coefficient)
        if signs == {0}:
            zero.append(row)
        elif signs <= {0, 1}:
            positive.append((row, coefficient))
        elif signs <= {-1, 0}:
            negative.append((row, coefficient))
        else:
            return None
    # A strict opposing coefficient preserves each row when another coefficient
    # becomes zero. Otherwise leave this column for numeric final projection.
    strict_positive = any(_signs(c) == {1} for _, c in positive)
    strict_negative = any(_signs(c) == {-1} for _, c in negative)
    if any(0 in _signs(c) for _, c in positive) and not strict_negative:
        return None
    if any(0 in _signs(c) for _, c in negative) and not strict_positive:
        return None
    return positive, negative, zero


def _expression_is_nonnegative(expression: Expr) -> bool:
    if _signs(expression) <= {0, 1}:
        return True
    if isinstance(expression, DivExpr):
        denominator = expression.denominator
        return (
            isinstance(denominator, Constant)
            and isfinite(denominator.value)
            and denominator.value > 0
            and _expression_is_nonnegative(expression.numerator)
        )
    if isinstance(expression, (AddExpr, MulExpr, MinExpr)):
        return all(_expression_is_nonnegative(term) for term in expression.terms)
    if isinstance(expression, MaxExpr):
        return any(_expression_is_nonnegative(term) for term in expression.terms)
    return False


def _expression_is_finite(expression: Expr) -> bool:
    if isinstance(expression, Constant):
        return isfinite(expression.value)
    if isinstance(expression, (SlotExpr, FactorExpr)):
        # Their emitted readers already check that the value is finite.
        return True
    if isinstance(expression, DivExpr):
        denominator = expression.denominator
        return (
            isinstance(denominator, Constant)
            and isfinite(denominator.value)
            and abs(denominator.value) >= 1
            and _expression_is_finite(expression.numerator)
        )
    if isinstance(expression, (MinExpr, MaxExpr)):
        return bool(expression.terms) and all(
            _expression_is_finite(term) for term in expression.terms
        )
    # Finite inputs to addition/multiplication can still overflow.
    return False


def _fold_extremum(expression_type, terms: tuple[Expr, ...]) -> Expr:
    operation = min if expression_type is MinExpr else max
    identity = float("inf") if expression_type is MinExpr else float("-inf")
    flattened = []
    for term in terms:
        flattened.extend(term.terms if isinstance(term, expression_type) else (term,))
    constants = [term.value for term in flattened if isinstance(term, Constant)]
    if any(isnan(value) for value in constants):
        return expression_type(tuple(flattened))
    # Preserve first occurrence and evaluation order, even for unhashable LPs.
    remaining, seen = [], set()
    for term in flattened:
        if isinstance(term, Constant):
            continue
        try:
            if term in seen:
                continue
            seen.add(term)
        except TypeError:
            if term in remaining:
                continue
        remaining.append(term)
    bound = operation(constants) if constants else identity
    if bound != identity or not remaining:
        remaining.insert(0, Constant(bound))
    if len(remaining) == 1:
        return remaining[0]
    return expression_type(tuple(remaining))


def _needs_fallback(expression: Expr) -> bool:
    """Whether reduction guards can still request the original numeric LP."""
    if isinstance(expression, (Constant, SlotExpr, FactorExpr)):
        return False
    if isinstance(expression, (AddExpr, MulExpr, MinExpr, MaxExpr)):
        return any(_needs_fallback(term) for term in expression.terms)
    if isinstance(expression, DivExpr):
        return not (isinstance(expression.denominator, Constant)
                    and isfinite(expression.denominator.value) and expression.denominator.value != 0
                    and not _needs_fallback(expression.numerator))
    if isinstance(expression, Condition):
        return any(_needs_fallback(value) for value in (
            expression.value_to_check, expression.value_if_nonnegative, expression.value_if_negative))
    if isinstance(expression, IntervalObjective):
        return any(_needs_fallback(value) for value in (expression.lower, expression.upper, expression.weight))
    if isinstance(expression, NonnegativeExpr):
        return _needs_fallback(expression.expression)
    return True


def _simplify_bound(bound: LinearBound) -> Expr:
    c = simplify_expression(bound.coefficient)
    rhs = simplify_expression(bound.rhs)
    intercept = simplify_expression(bound.intercept)
    policy = bound.policy
    checked = LinearBound(c, rhs, bound.upper, policy, intercept)
    if all(isinstance(x, Constant) for x in (c, rhs, intercept)):
        try:
            return Constant(_linear_bound(c.value, rhs.value, bound.upper, policy.value, intercept.value))
        except (ArithmeticError, ValueError):
            return checked  # Keep errors inside their runtime branch.
    if not isinstance(c, Constant) or not isfinite(c.value) or not _expression_is_finite(rhs):
        return checked
    if policy == BoundPolicy.GROUP:
        if intercept != ZERO_EXPR or c.value <= 1e-12 or not _expression_is_nonnegative(rhs):
            return checked
    elif policy == BoundPolicy.CAPACITY and c.value < 0:
        return checked
    if c.value == 0:
        return Constant(float("inf") if bound.upper else float("-inf")) if _expression_is_nonnegative(rhs) else checked
    if (c.value > 0) != bound.upper:
        return Constant(float("inf") if bound.upper else float("-inf"))
    ratio = simplify_expression(DivExpr(rhs, c))
    return ratio if _expression_is_finite(ratio) else checked


def simplify_expression(expression: Expr) -> Expr:
    """Fold expression nodes and remove interval checks when proven redundant."""
    if isinstance(expression, AddExpr):
        return _add(*(simplify_expression(term) for term in expression.terms))
    if isinstance(expression, MulExpr):
        return _multiply(*(simplify_expression(term) for term in expression.terms))
    if isinstance(expression, DivExpr):
        numerator = simplify_expression(expression.numerator)
        denominator = simplify_expression(expression.denominator)
        if isinstance(denominator, Constant) and denominator.value == 1:
            return numerator
        if isinstance(numerator, Constant) and isinstance(denominator, Constant):
            if isfinite(numerator.value) and isfinite(denominator.value) and denominator.value != 0:
                return Constant(numerator.value / denominator.value)
        return DivExpr(numerator, denominator)
    if isinstance(expression, (MinExpr, MaxExpr)):
        terms = tuple(simplify_expression(term) for term in expression.terms)
        return _fold_extremum(type(expression), terms)
    if isinstance(expression, Condition):
        check = simplify_expression(expression.value_to_check)
        if isinstance(check, Constant) and not isnan(check.value):
            branch = expression.value_if_nonnegative if check.value >= 0 else expression.value_if_negative
            return simplify_expression(branch)
        return Condition(
            check,
            simplify_expression(expression.value_if_nonnegative),
            simplify_expression(expression.value_if_negative),
        )
    if isinstance(expression, LinearBound):
        return _simplify_bound(expression)
    if isinstance(expression, ProportionalStep):
        return ProportionalStep(
            simplify_expression(expression.expression), expression.reference_cfs,
        )
    if isinstance(expression, IntervalObjective):
        lower = simplify_expression(expression.lower)
        upper = simplify_expression(expression.upper)
        weight = simplify_expression(expression.weight)
        if (
            lower == ZERO_EXPR
            and isinstance(weight, Constant)
            and isfinite(weight.value)
            and weight.value > 0
            and _expression_is_nonnegative(upper)
            and _expression_is_finite(upper)
        ):
            return _multiply(weight, upper)
        if all(isinstance(value, Constant) for value in (lower, upper, weight)):
            try:
                return Constant(_interval_objective(lower.value, upper.value, weight.value, expression.tolerance))
            except ValueError:
                pass
        return IntervalObjective(lower, upper, weight, expression.tolerance)
    if isinstance(expression, WitnessProjection):
        rows = tuple(ProjectedRow(
            simplify_expression(row.witness), simplify_expression(row.coefficient),
            simplify_expression(row.rhs),
        ) for row in expression.rows)
        if any(row.witness != ZERO_EXPR for row in rows):
            return WitnessProjection(rows)
        # No witness remains. These are scalar interval bounds, not an LP.
        lowers, uppers = [], []
        for row in rows:
            c, rhs = row.coefficient, row.rhs
            signs = _signs(c)
            # Keep at least one checked endpoint per row, even for 0*g <= rhs.
            # That endpoint still validates zero coefficients and overflow.
            if -1 in signs:
                lowers.append(LinearBound(c, rhs, False, BoundPolicy.PROJECTED))
            if 1 in signs or -1 not in signs:
                uppers.append(LinearBound(c, rhs, True, BoundPolicy.PROJECTED))
        return simplify_expression(IntervalObjective(
            maximum(*lowers), minimum(*uppers), ONE_EXPR, tolerance=1e-8))
    if isinstance(expression, (PositiveExpr, NonnegativeExpr)):
        value = simplify_expression(expression.expression)
        if isinstance(value, Constant):
            try:
                checked = (_positive_value(value.value, expression.minimum)
                           if isinstance(expression, PositiveExpr)
                           else _nonnegative_value(value.value, expression.tolerance))
                return Constant(checked)
            except (ArithmeticError, ValueError):
                pass
        if isinstance(expression, PositiveExpr):
            return PositiveExpr(value, expression.minimum)
        if _expression_is_nonnegative(value) and _expression_is_finite(value):
            return value
        return NonnegativeExpr(value, expression.tolerance)
    if isinstance(expression, PositivePartLimit):
        capacity = simplify_expression(expression.capacity)
        fixed_slope = simplify_expression(expression.fixed_slope)
        terms = tuple((simplify_expression(b), simplify_expression(a)) for b, a in expression.terms)
        values = (capacity, fixed_slope, *(value for term in terms for value in term))
        if all(isinstance(value, Constant) for value in values):
            try:
                return Constant(_positive_part_limit(capacity.value, fixed_slope.value,
                                                     [(b.value, a.value) for b, a in terms]))
            except (ArithmeticError, ValueError):
                pass
        return PositivePartLimit(capacity, fixed_slope, terms)
    if isinstance(expression, ReducedLP):
        reduced = simplify_expression(expression.expression)
        if not _needs_fallback(reduced):
            if isinstance(expression.original.rule, Proportional):
                return ProportionalStep(reduced, expression.original.rule.reference_cfs)
            return reduced
        return type(expression)(expression.original, reduced)
    return expression


def simplify(input: BlockLP, options: SimplifyOptions = SimplifyOptions()) -> Expr:
    return simplify_expression(_reduce_lp(input, options))


def _reduce_lp(input: BlockLP, options: SimplifyOptions = SimplifyOptions()) -> Expr:
    """Project decision variables out, retaining exact numeric LP fallback.

    Preprocessing substitutes fixed values and aggregates interchangeable
    zero-lower-bound columns. Strict equality pivots are substituted before
    min-pair Fourier-Motzkin elimination. Identical inequality left sides
    merge by their minimum right side. Only constant pivots normalize rows.
    One final witness can remain for bounded numeric row pairing at runtime.
    """
    block = input

    started = monotonic()
    fixed, aggregates = (), ()
    maximum_rows = 0

    def check_budget(rows, equalities):
        nonlocal maximum_rows
        maximum_rows = max(maximum_rows, len(rows) + len(equalities))
        if maximum_rows > options.max_rows:
            raise _ProjectionDeclined(f"Symbolic projection has {maximum_rows} rows (budget {options.max_rows})")
        if options.timeout_seconds is not None and monotonic() - started >= options.timeout_seconds:
            raise _ProjectionDeclined("Symbolic projection exceeded its time budget")

    # Preserve the direct and monotone paths, including signed scalar branches.
    easy = _simplify_easy(block)
    if easy is not block:
        return easy
    objective = "__objective__"
    while objective in block.variables:
        objective += "_"
    try:
        def check_time():
            if options.timeout_seconds is not None and monotonic() - started >= options.timeout_seconds:
                raise _ProjectionDeclined("Symbolic projection exceeded its time budget")

        check_time()
        group = _compile_two_route(block, check_time)
        if group is not None:
            return GroupFormula(block, group)

        rows, equalities, remaining, fixed, aggregates = _initial_projection(block, objective)
        check_budget(rows, equalities)
        if options.max_variables is not None and len(remaining) > options.max_variables:
            raise _ProjectionDeclined(f"Projection has {len(remaining)} variables (budget {options.max_variables})")
        witness = None
        while remaining:
            # A substituted equality may now constrain only the scalar
            # objective. Keep both sides without blocking witness projection.
            unresolved = []
            for equality in equalities:
                if all(name == objective for name, _ in equality.coefficients):
                    rows.append(equality)
                    rows.append(_row(
                        {n: _multiply(NEG_ONE_EXPR, c) for n, c in equality.coefficients},
                        _multiply(NEG_ONE_EXPR, equality.rhs),
                    ))
                else:
                    unresolved.append(equality)
            equalities = unresolved
            rows = _merge(rows)
            check_budget(rows, equalities)
            pivots = []
            for index, equality in enumerate(equalities):
                for name, coefficient in equality.coefficients:
                    if name in remaining and _signs(coefficient) in ({1}, {-1}):
                        pivots.append((len(equality.coefficients), name, index, coefficient))
            if pivots:
                _, name, index, coefficient = min(pivots, key=lambda p: p[:3])
                pivot = equalities[index]
                sign = next(iter(_signs(coefficient)))
                scale = coefficient if sign > 0 else _multiply(NEG_ONE_EXPR, coefficient)

                def substitute(row):
                    value = dict(row.coefficients).get(name, ZERO_EXPR)
                    if value == ZERO_EXPR:
                        return row
                    beta = _multiply(Constant(-sign), value)
                    return _combine(row, scale, pivot, beta, name)

                rows = _merge([substitute(r) for r in rows])
                equalities = [substitute(r) for i, r in enumerate(equalities) if i != index]
            else:
                choices = []
                for name in sorted(remaining):
                    classified = _classify(rows, name)
                    if classified is not None:
                        positive, negative, zero = classified
                        pairs = len(positive) * len(negative)
                        choices.append((pairs + len(zero), name, classified))
                if not choices:
                    if len(remaining) != 1 or equalities:
                        raise _ProjectionDeclined("Projected coefficients have unresolved runtime signs")
                    witness = next(iter(remaining))
                    if sum(witness in dict(r.coefficients) for r in rows) > options.max_runtime_rows:
                        raise _ProjectionDeclined("Too many rows for final runtime witness projection")
                    break
                _, name, (positive, negative, zero) = min(choices, key=lambda c: c[:2])
                pairs = len(positive) * len(negative)
                if len(zero) + pairs > options.max_rows * 4:
                    raise _ProjectionDeclined(f"Projection exceeded row budget eliminating {name!r}")
                projected = list(zero)
                for upper, a in positive:
                    for lower, b in negative:
                        projected.append(_combine(upper, _multiply(NEG_ONE_EXPR, b), lower, a, name))
                        if len(projected) % 32 == 0:
                            # Check time during a large pairing step as well.
                            if options.timeout_seconds is not None and monotonic() - started >= options.timeout_seconds:
                                raise _ProjectionDeclined("Symbolic projection exceeded its time budget")
                rows = _merge(projected)
            remaining.remove(name)
        for equality in equalities:
            if any(name != objective for name, _ in equality.coefficients):
                raise _ProjectionDeclined("An equality still contains witness variables")
            rows.append(equality)
            rows.append(_row({n: _multiply(NEG_ONE_EXPR, c) for n, c in equality.coefficients},
                             _multiply(NEG_ONE_EXPR, equality.rhs)))
        rows = _merge(rows)
        check_budget(rows, ())
        projected = tuple(
            ProjectedRow(dict(r.coefficients).get(witness, ZERO_EXPR),
                         dict(r.coefficients).get(objective, ZERO_EXPR), r.rhs)
            for r in rows
        )
        return ProjectedLP(block, WitnessProjection(projected))
    except _ProjectionDeclined as error:
        return block


def _linear_bound(coefficient, rhs, upper, policy, intercept=0.0):
    """Apply the numeric conventions of the originating inequality."""
    if policy == "group":
        if isnan(rhs) or not isfinite(intercept) or not isfinite(coefficient) or coefficient < -1e-7:
            raise ArithmeticError("Invalid group formula arithmetic")
        residual = rhs - intercept
        scale = max(1.0, abs(rhs) if isfinite(rhs) else 1.0, abs(intercept))
        # Preserve the group compiler's existing small-slope convention.
        active = coefficient > 1e-12
        candidate = residual / coefficient if active else residual
        if candidate < -1e-7 * scale:
            raise ValueError("Group formula is infeasible")
        return max(0.0, candidate) if active else float("inf")
    if policy == "capacity":
        if not isfinite(coefficient) or not isfinite(rhs) or coefficient < 0:
            raise ValueError("Invalid capacity row")
    elif not isfinite(coefficient) or not isfinite(rhs):
        raise ArithmeticError("Projected arithmetic overflowed")
    if coefficient == 0:
        if rhs < (-1e-8 if policy == "projected" else 0.0):
            raise ValueError("LP is infeasible")
    elif (coefficient > 0) == upper:
        return rhs / coefficient
    return float("inf") if upper else float("-inf")


def _intersect_interval(lower, upper, coefficient, rhs):
    bound = _linear_bound(coefficient, rhs, coefficient >= 0, "projected")
    if coefficient < 0:
        return max(lower, bound), upper
    return lower, min(upper, bound)


def _project_maximum(rows):
    lower, upper = float("-inf"), float("inf")
    positive, negative = [], []
    for witness, coefficient, rhs in rows:
        if not all(isfinite(v) for v in (witness, coefficient, rhs)):
            raise ArithmeticError("Projected arithmetic overflowed")
        if witness == 0.0:
            lower, upper = _intersect_interval(lower, upper, coefficient, rhs)
            continue
        divisor = abs(witness)
        if divisor < 1e-12:
            raise ArithmeticError("Final witness coefficient is too small to normalize safely")
        row = coefficient / divisor, rhs / divisor
        (positive if witness > 0 else negative).append(row)
    for upper_coefficient, upper_rhs in positive:
        for lower_coefficient, lower_rhs in negative:
            lower, upper = _intersect_interval(lower, upper, upper_coefficient + lower_coefficient,
                                               upper_rhs + lower_rhs)
    return _interval_objective(lower, upper, 1.0, tolerance=1e-8)


def _positive_value(value, minimum):
    if not isfinite(value) or value <= minimum:
        raise ArithmeticError("Route coefficient is too small to divide safely")
    return value


def _nonnegative_value(value, tolerance):
    if isnan(value) or value < -tolerance:
        raise ValueError("Negative or invalid route capacity")
    return max(0.0, value)


def _positive_part_limit(capacity, fixed_slope, terms):
    """Largest g >= 0 with fixed_slope*g + sum(max(0,b+a*g)) <= capacity."""
    if isnan(capacity) or not isfinite(fixed_slope) or fixed_slope < -1e-7:
        raise ArithmeticError("Invalid positive-part formula")
    value, slope, breaks = 0.0, max(0.0, fixed_slope), []
    for intercept, term_slope in terms:
        if isnan(intercept) or not isfinite(term_slope) or term_slope < -1e-7:
            raise ArithmeticError("Invalid positive-part term")
        term_slope = max(0.0, term_slope)
        if intercept >= 0.0:
            value += intercept
            slope += term_slope
        elif term_slope > 1e-12:
            breaks.append((-intercept / term_slope, term_slope))
    if not isfinite(value) or not isfinite(slope):
        raise ArithmeticError("Positive-part arithmetic overflowed")
    scale = max(1.0, abs(capacity) if isfinite(capacity) else 1.0, abs(value))
    if value > capacity + 1e-7 * scale:
        raise ValueError("Group route is infeasible at zero")
    current = 0.0
    for point, added_slope in sorted(breaks):
        point = max(point, current)
        if slope > 1e-12:
            projected = value + slope * (point - current)
            if projected > capacity:
                return current + max(0.0, capacity - value) / slope
            value = projected
        current = point
        slope += added_slope
    if slope <= 1e-12:
        return float("inf")
    return current + max(0.0, capacity - value) / slope


EXPRESSION_HELPERS = {
    "slot_value": _slot_value,
    "factor_value": _factor_value,
    "select_factors": _select_factors,
    "linear_bound": _linear_bound,
    "interval_objective": _interval_objective,
    "intersect_interval": _intersect_interval,
    "project_maximum": _project_maximum,
    "positive_value": _positive_value,
    "nonnegative_value": _nonnegative_value,
    "positive_part_limit": _positive_part_limit,
}

_HELPER_DEPENDENCIES = {
    "select_factors": ("factor_value",),
    "intersect_interval": ("linear_bound",),
    "project_maximum": ("intersect_interval", "interval_objective"),
}


def _compile_two_route(model, check_time):
    """Recognize and compile the existing two-route parent-group pattern.

    The recognizer remains local. The resulting bounds use ordinary Expr
    children and share the final expression simplifier and emission context.
    """
    class FormulaUnsupported(Exception):
        pass

    check_formula_compile_time = check_time

    def _constant(value: Scalar) -> float | None:
        if isinstance(value, Slot):
            constant = value.constant_value
            return None if constant is None else float(constant)
        return float(value)


    def _scalar_key(value: Scalar):
        """Structural identity used only while recognizing the compact pattern."""
        if isinstance(value, Slot):
            if value.constant_value is not None:
                return ('constant', float(value.constant_value))
            if value.source_index is not None:
                return ('slot', int(value.source_index), float(value.source_factor))
            return ('slot', int(value.index), 1.0)
        return ('constant', float(value))


    def _is_zero_lower(value: Scalar) -> bool:
        constant = _constant(value)
        return constant is not None and constant == 0.0


    def _is_exact(value: Scalar, expected: float) -> bool:
        constant = _constant(value)
        return constant is not None and constant == expected


    def _is_structurally_nonnegative(value: Scalar) -> bool:
        constant = _constant(value)
        if constant is not None:
            return constant >= 0.0
        return isinstance(value, Slot) and value.sign == SlotSign.NONNEGATIVE


    @dataclass(frozen=True)
    class _Parent:
        name: str
        children: tuple[str, ...]
        remaining: Scalar
        fixed_coefficients: dict[int, Scalar]
        choice_rows: tuple[int, ...]
        route_children: dict[int, tuple[str, ...]]


    @dataclass(frozen=True)
    class _RouteComponent:
        rows: tuple[int, int]
        parents: tuple[_Parent, ...]
        route_coefficients: dict[int, Scalar]


    def _targets(model: BlockLP) -> tuple[str, ...] | None:
        if isinstance(model.rule, Proportional):
            targets = tuple(model.rule.reference_cfs)
            return targets
        if isinstance(model.rule, Maximize):
            if len(model.rule.coefficients) != 1:
                return None
            name, coefficient = next(iter(model.rule.coefficients.items()))
            if isinstance(coefficient, Slot):
                return None
            if not isfinite(float(coefficient)) or float(coefficient) <= 0:
                return None
            return (name,)
        return None


    def _recognize(model: BlockLP):
        """Determine whether the model has the the special structure that allows simplified compiling."""

        targets = _targets(model)
        if not targets:
            raise FormulaUnsupported('not a scalar target block')
        target_set = set(targets)

        # Every target will be replaced by its proportional floor.  This is exact
        # only for zero-lower, monotone target variables outside the special
        # parent-feasibility equalities.
        for name in targets:
            if name not in model.variables or not _is_zero_lower(model.variables[name].lower):
                raise FormulaUnsupported('parent formula requires zero target lower bounds')

        parent_rows = {}
        witness_parent: dict[str, str] = {}
        parent_constraints = set()

        for row_index, constraint in enumerate(model.constraints):
            check_formula_compile_time()
            if not constraint.name.startswith('parent_feasibility['):
                continue
            if constraint.lower is None or constraint.upper is None:
                raise FormulaUnsupported('parent feasibility must be an equality')
            if _scalar_key(constraint.lower) != _scalar_key(constraint.upper):
                raise FormulaUnsupported('parent feasibility sides differ')

            parents = [
                name for name, coefficient in constraint.coefficients.items()
                if name in target_set and _is_exact(coefficient, -1.0)
            ]
            if len(parents) != 1:
                raise FormulaUnsupported('parent feasibility must contain one target parent')
            parent = parents[0]
            children = []
            for name, coefficient in constraint.coefficients.items():
                if name == parent:
                    continue
                if name in target_set or not _is_exact(coefficient, 1.0):
                    raise FormulaUnsupported('unsupported parent-feasibility coefficient')
                if name in witness_parent:
                    raise FormulaUnsupported('child witness belongs to multiple parents')
                witness_parent[name] = parent
                children.append(name)
            if not children:
                raise FormulaUnsupported('parent has no feasibility children')
            if parent in parent_rows:
                raise FormulaUnsupported("Multiple feasibility equalities for one parent")
            parent_rows[parent] = (tuple(children), constraint.lower)
            parent_constraints.add(row_index)

        if not parent_rows:
            raise FormulaUnsupported('no parent-feasibility equalities')

        # This specialized projection owns all non-target variables.  Counterflow
        # and other unrelated witnesses should continue through the generic formula
        # compiler instead.
        non_targets = set(model.variables) - target_set
        if non_targets != set(witness_parent):
            raise FormulaUnsupported('unrelated witness variables are present')

        for name in non_targets:
            variable = model.variables[name]
            if not _is_zero_lower(variable.lower):
                raise FormulaUnsupported('child witness has a nonzero lower bound')

        # All remaining rows must be monotone upper-capacity rows.  This guarantees
        # that fixing each target at its proportional floor is feasibility-optimal.
        for row_index, constraint in enumerate(model.constraints):
            check_formula_compile_time()
            if row_index in parent_constraints:
                continue
            if constraint.lower is not None or constraint.upper is None:
                raise FormulaUnsupported('parent formula supports upper-capacity rows only')
            for name, coefficient in constraint.coefficients.items():
                if not _is_structurally_nonnegative(coefficient):
                    raise FormulaUnsupported(
                        f'non-monotone coefficient in {constraint.name!r}'
                    )

        parents: dict[str, _Parent] = {}
        for parent_name, (children, remaining) in parent_rows.items():
            check_formula_compile_time()
            fixed_coefficients: dict[int, Scalar] = {}
            choice_rows = []
            route_children: dict[int, tuple[str, ...]] = {}

            for row_index, constraint in enumerate(model.constraints):
                check_formula_compile_time()
                if row_index in parent_constraints:
                    continue
                child_coefficients = [constraint.coefficients.get(child, 0.0) for child in children]
                keys = {_scalar_key(value) for value in child_coefficients}
                if len(keys) == 1:
                    value = child_coefficients[0]
                    if not _is_exact(value, 0.0):
                        fixed_coefficients[row_index] = value
                    continue

                # A flexible route row must be zero for some children and one
                # common positive coefficient for the others.
                nonzero = [value for value in child_coefficients if not _is_exact(value, 0.0)]
                if not nonzero:
                    continue
                nonzero_keys = {_scalar_key(value) for value in nonzero}
                if len(nonzero_keys) != 1 or not _is_structurally_nonnegative(nonzero[0]):
                    raise FormulaUnsupported('child route coefficients are not interchangeable')
                selected = tuple(
                    child for child, value in zip(children, child_coefficients)
                    if not _is_exact(value, 0.0)
                )
                choice_rows.append(row_index)
                route_children[row_index] = selected

            if len(choice_rows) not in (0, 2):
                raise FormulaUnsupported('parent children do not form a two-route split')
            if len(choice_rows) == 2:
                row_a, row_b = choice_rows
                set_a = set(route_children[row_a])
                set_b = set(route_children[row_b])
                if not set_a or not set_b or set_a & set_b or set_a | set_b != set(children):
                    raise FormulaUnsupported('two-route children do not form a partition')

            parents[parent_name] = _Parent(
                parent_name,
                children,
                remaining,
                fixed_coefficients,
                tuple(choice_rows),
                route_children,
            )

        # Flexible parents sharing a route are one feasibility component.  This
        # compiler handles components containing exactly two route rows.
        pair_by_row: dict[int, frozenset[int]] = {}
        parents_by_pair: dict[frozenset[int], list[_Parent]] = {}
        for parent in parents.values():
            if not parent.choice_rows:
                continue
            pair = frozenset(parent.choice_rows)
            for row_index in pair:
                previous = pair_by_row.get(row_index)
                if previous is not None and previous != pair:
                    raise FormulaUnsupported('overlapping route pairs require a general flow projection')
                pair_by_row[row_index] = pair
            parents_by_pair.setdefault(pair, []).append(parent)

        components = []
        for pair, members in parents_by_pair.items():
            rows = tuple(sorted(pair))
            coefficients = {}
            for row_index in rows:
                coefficient = None
                for parent in members:
                    for child in parent.route_children[row_index]:
                        value = model.constraints[row_index].coefficients[child]
                        if coefficient is None:
                            coefficient = value
                        elif _scalar_key(coefficient) != _scalar_key(value):
                            raise FormulaUnsupported('shared route uses differing child coefficients')
                if coefficient is None:
                    raise FormulaUnsupported('empty shared route')
                coefficients[row_index] = coefficient
            components.append(_RouteComponent(rows, tuple(members), coefficients))

        return targets, parents, tuple(components), parent_constraints, pair_by_row


    try:
        check_formula_compile_time()
        targets, parents, components, parent_constraints, pair_by_row = _recognize(model)
    except FormulaUnsupported:
        return None

    if isinstance(model.rule, Proportional):
        factors = {name: FactorExpr(name) for name in targets}
    else:
        factors = {name: Constant(1.0 / float(model.rule.coefficients[name])) for name in targets}
    remaining = {name: scalar_expr(parent.remaining) for name, parent in parents.items()}
    limits = []

    def group_limit(capacity, intercept, slope):
        return LinearBound(slope, capacity, policy=BoundPolicy.GROUP, intercept=intercept)

    def child_capacity(children):
        return _add(*(Constant(float("inf")) if model.variables[child].upper is None
                      else scalar_expr(model.variables[child].upper) for child in children))

    for name in targets:
        check_formula_compile_time()
        variable = model.variables[name]
        if variable.upper is not None:
            limits.append(group_limit(scalar_expr(variable.upper), ZERO_EXPR, factors[name]))
    for name, parent in parents.items():
        limits.append(group_limit(child_capacity(parent.children), remaining[name], factors[name]))

    def fixed_row_terms(row_index, excluded_parents=frozenset()):
        constraint = model.constraints[row_index]
        intercepts, slopes = [], []
        for name in targets:
            coefficient = scalar_expr(constraint.coefficients.get(name, 0.0))
            slopes.append(_multiply(coefficient, factors[name]))
        for name, parent in parents.items():
            if name in excluded_parents:
                continue
            coefficient = scalar_expr(parent.fixed_coefficients.get(row_index, 0.0))
            intercepts.append(_multiply(coefficient, remaining[name]))
            slopes.append(_multiply(coefficient, factors[name]))
        return _add(*intercepts), _add(*slopes)

    for row_index, constraint in enumerate(model.constraints):
        check_formula_compile_time()
        if row_index in parent_constraints or row_index in pair_by_row:
            continue
        intercept, slope = fixed_row_terms(row_index)
        limits.append(group_limit(scalar_expr(constraint.upper), intercept, slope))

    for component in components:
        check_formula_compile_time()
        row_a, row_b = component.rows
        members = {parent.name for parent in component.parents}
        intercept_a, slope_a = fixed_row_terms(row_a, members)
        intercept_b, slope_b = fixed_row_terms(row_b, members)
        coefficient_a = PositiveExpr(scalar_expr(component.route_coefficients[row_a]))
        coefficient_b = PositiveExpr(scalar_expr(component.route_coefficients[row_b]))
        capacity_a = NonnegativeExpr(DivExpr(
            _add(scalar_expr(model.constraints[row_a].upper), negate(intercept_a)), coefficient_a))
        capacity_b = NonnegativeExpr(DivExpr(
            _add(scalar_expr(model.constraints[row_b].upper), negate(intercept_b)), coefficient_b))
        slope_a, slope_b = DivExpr(slope_a, coefficient_a), DivExpr(slope_b, coefficient_b)
        demands, slopes, forced_a, forced_b = [], [], [], []
        for parent in component.parents:
            demand, factor = remaining[parent.name], factors[parent.name]
            demands.append(demand)
            slopes.append(factor)
            forced_a.append((_add(demand, negate(child_capacity(parent.route_children[row_b]))), factor))
            forced_b.append((_add(demand, negate(child_capacity(parent.route_children[row_a]))), factor))
        limits.extend((
            group_limit(_add(capacity_a, capacity_b), _add(*demands), _add(*slopes, slope_a, slope_b)),
            PositivePartLimit(capacity_a, slope_a, tuple(forced_a)),
            PositivePartLimit(capacity_b, slope_b, tuple(forced_b)),
        ))
    check_formula_compile_time()
    return IntervalObjective(ZERO_EXPR, minimum(*limits), ONE_EXPR)

