import pytest

from app.services.split_engine import RuleInput, plan_split, validate_rule_set

NGN = 100


def test_brief_example():
    """600,000 income: 10% somewhere, 100,000 mother, 50,000 brother, save 200,000."""
    rules = [
        RuleInput("tithe", "percentage", 1, basis_points=1000),
        RuleInput("mother", "fixed", 2, amount_kobo=100_000 * NGN),
        RuleInput("brother", "fixed", 3, amount_kobo=50_000 * NGN),
        RuleInput("save", "fixed", 4, amount_kobo=200_000 * NGN),
    ]
    plan = plan_split(600_000 * NGN, rules)
    assert [a.amount_kobo for a in plan.allocations] == [60_000 * NGN, 100_000 * NGN, 50_000 * NGN, 200_000 * NGN]
    assert plan.remainder_kobo == 190_000 * NGN
    assert plan.allocated_kobo + plan.remainder_kobo == plan.base_kobo


def test_percentages_round_down_and_dust_stays_in_remainder():
    rules = [RuleInput(f"r{i}", "percentage", i, basis_points=3333) for i in range(3)]
    plan = plan_split(100_001, rules)  # 33.33% of 100,001 = 33,330.33 -> 33,330
    assert [a.amount_kobo for a in plan.allocations] == [33_330, 33_330, 33_330]
    assert plan.remainder_kobo == 11


def test_rule_that_does_not_fit_is_skipped_whole_and_later_rules_still_run():
    rules = [
        RuleInput("big", "fixed", 1, amount_kobo=800),
        RuleInput("too_big", "fixed", 2, amount_kobo=500),
        RuleInput("small", "fixed", 3, amount_kobo=150),
    ]
    plan = plan_split(1_000, rules)
    assert [(a.rule_id, a.status, a.reason) for a in plan.allocations] == [
        ("big", "allocated", None), ("too_big", "skipped", "insufficient_funds"), ("small", "allocated", None)]
    assert plan.remainder_kobo == 50


def test_priority_order_and_minimum():
    rules = [RuleInput("second", "fixed", 5, amount_kobo=500), RuleInput("first", "fixed", 1, amount_kobo=99)]
    plan = plan_split(1_000, rules, min_amount_kobo=100)
    assert plan.allocations[0].rule_id == "first" and plan.allocations[0].reason == "below_minimum"
    assert plan.allocations[1].amount_kobo == 500


@pytest.mark.parametrize("base", [0, 1, 99, 100, 12_345, 600_000_00, 10**12])
def test_conservation_property(base):
    rules = [RuleInput("a", "percentage", 1, basis_points=3700), RuleInput("b", "fixed", 2, amount_kobo=4_321),
             RuleInput("c", "percentage", 3, basis_points=6300)]
    plan = plan_split(base, rules)
    assert plan.allocated_kobo + plan.remainder_kobo == base
    assert all(a.amount_kobo >= 0 for a in plan.allocations) and plan.remainder_kobo >= 0


def test_validate_rule_set():
    over = [RuleInput("a", "percentage", 1, basis_points=6000), RuleInput("b", "percentage", 2, basis_points=5000)]
    assert validate_rule_set(over, None)
    fixed = [RuleInput("a", "fixed", 1, amount_kobo=700), RuleInput("b", "percentage", 2, basis_points=5000)]
    assert validate_rule_set(fixed, 1_000)
    assert not validate_rule_set(fixed, 2_000)


def test_vetoed_rule_leaves_money_for_later_rules_and_records_what_was_available():
    rules = [
        RuleInput("mum", "fixed", 1, amount_kobo=500),
        RuleInput("save", "fixed", 2, amount_kobo=800),
        RuleInput("tithe", "percentage", 3, basis_points=1000),
    ]
    plan = plan_split(1000, rules, check=lambda r, amount: "tier_limit" if r.rule_id == "mum" else None)
    mum, save, tithe = plan.allocations
    assert (mum.status, mum.reason, mum.available_kobo) == ("skipped", "tier_limit", 1000)
    assert (save.amount_kobo, save.available_kobo) == (800, 1000)  # mum's veto freed the money
    assert (tithe.requested_kobo, tithe.amount_kobo, tithe.available_kobo) == (100, 100, 200)


def test_equal_priority_runs_the_earlier_created_rule_first():
    from datetime import datetime
    older = RuleInput("b-older", "fixed", 1, amount_kobo=600, created_at=datetime(2026, 1, 1))
    newer = RuleInput("a-newer", "fixed", 1, amount_kobo=600, created_at=datetime(2026, 6, 1))
    plan = plan_split(1000, [newer, older])
    assert [(a.rule_id, a.status) for a in plan.allocations] == [("b-older", "allocated"), ("a-newer", "skipped")]
