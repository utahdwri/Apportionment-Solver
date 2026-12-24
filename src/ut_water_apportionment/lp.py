"""Solver iteration kernels and state updates around independent LP blocks."""
from dataclasses import dataclass, field

from .function_blocks import (
    AllocationRule, BlockLP as ExpressionBlockLP, Constraint, Expr, Maximize,
    Proportional, Scalar, Slot, SlotSign, Variable,
)


@dataclass(frozen=True)
class BlockLP(ExpressionBlockLP):
    """An LP with the target increments that the solver commits to state."""
    updates: dict[str, dict[Slot, Scalar]] = field(default_factory=dict)
    # Net measurement rows used to prove feasibility, including recursive witnesses.
    net_directions: dict[str, frozenset[int]] = field(default_factory=dict)


@dataclass(frozen=True)
class DirectCalculationKernel:
    model: BlockLP

    @property
    def name(self):
        return next(iter(self.model.variables))

@dataclass(frozen=True)
class ProportionalCalculationKernel:
    model: BlockLP

    @property
    def targets(self):
        return tuple(self.model.rule.reference_cfs)

@dataclass(frozen=True)
class ExpressionKernel:
    model: BlockLP
    expression: Expr

    @property
    def targets(self):
        rule = self.model.rule
        return tuple(rule.coefficients if isinstance(rule, Maximize) else rule.reference_cfs)

@dataclass(frozen=True)
class LPKernel:
    model: BlockLP

CompiledKernel = DirectCalculationKernel | ProportionalCalculationKernel | ExpressionKernel | LPKernel
