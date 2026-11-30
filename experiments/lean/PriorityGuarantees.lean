import Std

/-!
Run `lean PriorityGuarantees.lean` to verify these statements.

Award vectors and weights use exact integer units. A finite rational comparison
can be represented by clearing the denominators of both award vectors and of
the weights. Priority ranks are ordered from senior to junior.
-/
namespace PriorityGuarantees

abbrev Award (Transaction : Type) := Transaction → Nat

/-- A strictly senior award is protected. In the same class, an award is
protected if its original award per unit of weight is at most the target's.
Weights must be positive for the ratio interpretation. -/
def protectedAgainst {Transaction : Type} (rank weight : Transaction → Nat)
    (current : Award Transaction) (target other : Transaction) : Prop :=
  rank other < rank target ∨
  (rank other = rank target ∧ current other * weight target ≤ current target * weight other)

/-- Every feasible improvement must reduce a protected award. -/
def FollowsPriority {Transaction : Type} (feasible : Award Transaction → Prop)
    (rank weight : Transaction → Nat) (current : Award Transaction) : Prop :=
  ∀ candidate, feasible candidate → ∀ target, current target < candidate target →
    ∃ other, protectedAgainst rank weight current target other ∧ candidate other < current other

/-- Certification can instead maximize each target over the same feasible set,
with lower bounds preserving all its protected awards. -/
def HasTargetBounds {Transaction : Type} (feasible : Award Transaction → Prop)
    (rank weight : Transaction → Nat) (current : Award Transaction) : Prop :=
  ∀ target candidate, feasible candidate →
    (∀ other, protectedAgainst rank weight current target other → current other ≤ candidate other) →
    candidate target ≤ current target

theorem targetBounds_iff_followsPriority {Transaction : Type}
    (feasible : Award Transaction → Prop) (rank weight : Transaction → Nat)
    (current : Award Transaction) :
    HasTargetBounds feasible rank weight current ↔ FollowsPriority feasible rank weight current := by
  classical
  constructor
  · intro bounds candidate valid target improves
    by_cases hasCut : ∃ other, protectedAgainst rank weight current target other ∧
        candidate other < current other
    · exact hasCut
    · have preserved : ∀ other, protectedAgainst rank weight current target other →
          current other ≤ candidate other := by
        intro other isProtected
        exact Nat.le_of_not_gt (fun cut => hasCut ⟨other, isProtected, cut⟩)
      exact False.elim (Nat.not_lt_of_ge (bounds target candidate valid preserved) improves)
  · intro follows target candidate valid preserved
    apply Nat.le_of_not_gt
    intro improves
    obtain ⟨other, isProtected, cut⟩ := follows candidate valid target improves
    exact Nat.not_lt_of_ge (preserved other isProtected) cut

/-- A certificate for each target class that preserves the whole earlier prefix
is sufficient for global priority, provided each certificate ranges over the
same feasible set. An earlier cut itself already justifies the improvement. -/
theorem orderedClassCertificates {Transaction : Type}
    (feasible : Award Transaction → Prop) (rank weight : Transaction → Nat)
    (current : Award Transaction)
    (classBound : ∀ target candidate, feasible candidate →
      (∀ other, rank other < rank target → current other ≤ candidate other) →
      (∀ other, rank other = rank target →
        current other * weight target ≤ current target * weight other →
        current other ≤ candidate other) →
      candidate target ≤ current target) :
    FollowsPriority feasible rank weight current := by
  apply (targetBounds_iff_followsPriority feasible rank weight current).mp
  intro target candidate valid preserved
  exact classBound target candidate valid
    (fun other senior => preserved other (Or.inl senior))
    (fun other peer share => preserved other (Or.inr ⟨peer, share⟩))

/-! A reduced model of the spill example in `check_spill_priority.py`.
Once the 10 cfs spill credit is included, each path has 10 cfs at its source
and the shared diversion is capped at 10 cfs. Here false is A and true is B. -/

def diversionFeasible (award : Award Bool) : Prop :=
  award false + award true ≤ 10

def awards (a b : Nat) : Award Bool :=
  fun transaction => if transaction then b else a

def strictRank : Bool → Nat :=
  fun transaction => if transaction then 2 else 1

def tiedRank : Bool → Nat :=
  fun _ => 1

def equalWeight : Bool → Nat :=
  fun _ => 10

theorem additiveReplay_fails_strict_priority :
    ¬ FollowsPriority diversionFeasible strictRank equalWeight (awards 0 10) := by
  intro follows
  obtain ⟨other, isProtected, cut⟩ :=
    follows (awards 10 0) (by simp [diversionFeasible, awards]) false (by decide)
  cases other
  · exact (by decide : ¬ awards 10 0 false < awards 0 10 false) cut
  · simp [protectedAgainst, strictRank] at isProtected

theorem additiveReplay_fails_equal_priority :
    ¬ FollowsPriority diversionFeasible tiedRank equalWeight (awards 0 10) := by
  intro follows
  obtain ⟨other, isProtected, cut⟩ :=
    follows (awards 5 5) (by simp [diversionFeasible, awards]) false (by decide)
  cases other
  · exact (by decide : ¬ awards 5 5 false < awards 0 10 false) cut
  · simp [protectedAgainst, tiedRank, equalWeight, awards] at isProtected

theorem seniorFirst_followsPriority :
    FollowsPriority diversionFeasible strictRank equalWeight (awards 10 0) := by
  intro candidate valid target improves
  unfold diversionFeasible at valid
  cases target
  · simp [awards] at improves
    omega
  · simp [awards] at improves
    exact ⟨false, by left; decide, by simp [awards]; omega⟩

theorem equalShares_followsPriority :
    FollowsPriority diversionFeasible tiedRank equalWeight (awards 5 5) := by
  intro candidate valid target improves
  unfold diversionFeasible at valid
  cases target
  · simp [awards] at improves
    exact ⟨true, by right; decide, by simp [awards]; omega⟩
  · simp [awards] at improves
    exact ⟨false, by right; decide, by simp [awards]; omega⟩

end PriorityGuarantees
