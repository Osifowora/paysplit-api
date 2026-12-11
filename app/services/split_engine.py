"""The split engine: a pure function from (income, rules) to allocations.

Rules:
- Amounts are integer kobo. Percentages are basis points (1000 = 10%) of the
  whole income base, rounded DOWN to the kobo.
- Rules are applied in priority order (1 first, then the earlier-created rule).
- Each rule is checked against what is left after earlier *successful*
  allocations. A rule that no longer fits is skipped whole (never paid
  partially), and later rules are still tried.
- An optional `check` can veto a rule (destination unavailable, daily limit);
  a vetoed rule takes nothing, so later rules still see the money.
- Amounts below the provider minimum are skipped.
- Whatever is not allocated (including rounding dust) is the remainder and
  stays in the collection account. allocated + remainder == base, always.
"""
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class RuleInput:
    rule_id: str
    kind: str  # fixed | percentage
    priority: int
    amount_kobo: int | None = None
    basis_points: int | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class Allocation:
    rule_id: str
    requested_kobo: int
    amount_kobo: int  # 0 when skipped
    status: str  # allocated | skipped
    reason: str | None = None
    available_kobo: int = 0  # what was left when this rule's turn came


@dataclass
class SplitPlan:
    base_kobo: int
    allocations: list[Allocation] = field(default_factory=list)

    @property
    def allocated_kobo(self) -> int:
        return sum(a.amount_kobo for a in self.allocations)

    @property
    def remainder_kobo(self) -> int:
        return self.base_kobo - self.allocated_kobo


def requested_amount(rule: RuleInput, base_kobo: int) -> int:
    if rule.kind == "fixed":
        return int(rule.amount_kobo or 0)
    if rule.kind == "percentage":
        return (base_kobo * int(rule.basis_points or 0)) // 10_000
    raise ValueError(f"unknown rule kind {rule.kind!r}")


def plan_split(base_kobo: int, rules: list[RuleInput], min_amount_kobo: int = 100,
               check: Callable[[RuleInput, int], str | None] | None = None) -> SplitPlan:
    if base_kobo < 0:
        raise ValueError("base must not be negative")
    plan = SplitPlan(base_kobo=base_kobo)
    remaining = base_kobo
    ordered = sorted(rules, key=lambda r: (r.priority, r.created_at or datetime.min, r.rule_id))
    for rule in ordered:
        want = requested_amount(rule, base_kobo)
        if want <= 0:
            reason = "zero_amount"
        elif want < min_amount_kobo:
            reason = "below_minimum"
        elif want > remaining:
            reason = "insufficient_funds"
        else:
            reason = check(rule, want) if check else None
        if reason:
            plan.allocations.append(Allocation(rule.rule_id, want, 0, "skipped", reason, remaining))
        else:
            plan.allocations.append(Allocation(rule.rule_id, want, want, "allocated", None, remaining))
            remaining -= want
    assert plan.allocated_kobo + plan.remainder_kobo == base_kobo
    assert plan.remainder_kobo == remaining >= 0
    return plan


def validate_rule_set(rules: list[RuleInput], expected_income_kobo: int | None) -> list[str]:
    """Problems with a rule set, checked when rules are saved."""
    problems = []
    total_bp = sum(r.basis_points or 0 for r in rules if r.kind == "percentage")
    if total_bp > 10_000:
        problems.append(f"Percentage rules add up to {total_bp / 100:.2f}%, more than 100%")
    if expected_income_kobo:
        needed = sum(requested_amount(r, expected_income_kobo) for r in rules)
        if needed > expected_income_kobo:
            problems.append(
                f"Rules need {needed} kobo but the expected income is {expected_income_kobo} kobo"
            )
    return problems
