import random
import unittest
from functools import lru_cache
from itertools import combinations
from typing import Iterable
from unittest.mock import patch

from aptos_pricing.pricing_engine import (
    BundlePrice,
    BuyXGetYFree,
    CartItem,
    FixedAmountOff,
    PercentageOff,
    Promotion,
    PricingComplexityError,
    price_cart,
    price_cart_greedy,
)


def _oracle_rule_matches(promotion: Promotion, item: CartItem) -> bool:
    if isinstance(promotion.discount, (BuyXGetYFree, BundlePrice)):
        rule = promotion.discount
        if rule.sku is not None:
            return rule.sku == item.sku
        return rule.category == item.category
    if promotion.sku is not None:
        return promotion.sku == item.sku
    return promotion.category == item.category


def _brute_force_best_discount(
    items: Iterable[CartItem], promotions: Iterable[Promotion]
) -> int:
    cart = tuple(items)
    rules = tuple(promotions)
    units = tuple(item for item in cart for _ in range(item.quantity))

    @lru_cache(maxsize=None)
    def solve(
        available_mask: int, group_choices: tuple[tuple[str, str], ...]
    ) -> int:
        if available_mask == 0:
            return 0

        first_unit_bit = available_mask & -available_mask
        first_unit = first_unit_bit.bit_length() - 1
        item = units[first_unit]
        best = solve(available_mask ^ first_unit_bit, group_choices)

        for promotion in rules:
            if not _oracle_rule_matches(promotion, item):
                continue
            choices = dict(group_choices)
            if promotion.exclusive_group is not None:
                previous = choices.get(promotion.exclusive_group)
                if previous not in (None, promotion.id):
                    continue
                choices[promotion.exclusive_group] = promotion.id
            updated_group_choices = tuple(sorted(choices.items()))

            if isinstance(promotion.discount, BuyXGetYFree):
                rule = promotion.discount
                eligible_others = tuple(
                    index
                    for index, other in enumerate(units)
                    if index != first_unit
                    and available_mask & (1 << index)
                    and _oracle_rule_matches(promotion, other)
                )
                group_size = rule.buy_quantity + rule.free_quantity
                for other_units in combinations(eligible_others, group_size - 1):
                    group = (first_unit, *other_units)
                    free_units = sorted(
                        group,
                        key=lambda index: (units[index].unit_price_cents, index),
                    )[: rule.free_quantity]
                    saving = sum(units[index].unit_price_cents for index in free_units)
                    group_mask = sum(1 << index for index in group)
                    best = max(
                        best,
                        saving + solve(
                            available_mask ^ group_mask,
                            updated_group_choices,
                        ),
                    )
                continue

            if isinstance(promotion.discount, BundlePrice):
                rule = promotion.discount
                eligible_others = tuple(
                    index
                    for index, other in enumerate(units)
                    if index != first_unit
                    and available_mask & (1 << index)
                    and _oracle_rule_matches(promotion, other)
                )
                for other_units in combinations(eligible_others, rule.quantity - 1):
                    group = (first_unit, *other_units)
                    saving = max(
                        0,
                        sum(units[index].unit_price_cents for index in group)
                        - rule.bundle_price_cents,
                    )
                    group_mask = sum(1 << index for index in group)
                    best = max(
                        best,
                        saving + solve(
                            available_mask ^ group_mask,
                            updated_group_choices,
                        ),
                    )
                continue

            if isinstance(promotion.discount, PercentageOff):
                saving = (
                    item.unit_price_cents * promotion.discount.basis_points // 10_000
                )
            else:
                saving = min(promotion.discount.amount_cents, item.unit_price_cents)
            best = max(
                best,
                saving
                + solve(available_mask ^ first_unit_bit, updated_group_choices),
            )
        return best

    return solve((1 << len(units)) - 1, ())


class PriceCartTests(unittest.TestCase):
    def test_selects_largest_savings_per_line_and_tracks_alternatives(self) -> None:
        quote = price_cart(
            [
                CartItem("shirt-1", "shirts", 2_000, quantity=2),
                CartItem("shoe-1", "shoes", 1_000),
            ],
            [
                Promotion("shirt-percent", PercentageOff(2_500), category="shirts"),
                Promotion("shirt-fixed", FixedAmountOff(400), category="shirts"),
                Promotion("shoe-percent", PercentageOff(5_000), category="shoes"),
            ],
        )

        self.assertEqual(quote.subtotal_cents, 5_000)
        self.assertEqual(quote.discount_cents, 1_500)
        self.assertEqual(quote.total_cents, 3_500)
        self.assertEqual(
            [line.applied_promotion_id for line in quote.lines],
            ["shirt-percent", "shoe-percent"],
        )
        self.assertEqual(
            [offer.promotion_id for offer in quote.lines[0].considered_offers],
            ["shirt-percent", "shirt-fixed"],
        )

    def test_sku_and_category_promotions_only_match_their_target(self) -> None:
        quote = price_cart(
            [CartItem("shirt-1", "shirts", 1_000), CartItem("shirt-2", "shirts", 1_000)],
            [
                Promotion("one-shirt", FixedAmountOff(300), sku="shirt-1"),
                Promotion("all-shirts", PercentageOff(1_000), category="shirts"),
            ],
        )

        self.assertEqual(
            [line.applied_promotion_id for line in quote.lines],
            ["one-shirt", "all-shirts"],
        )

    def test_equal_savings_use_priority_then_identifier(self) -> None:
        item = [CartItem("item", "general", 1_000)]
        promotions = [
            Promotion("z-low-priority", FixedAmountOff(200), sku="item", priority=1),
            Promotion("z-high-priority", FixedAmountOff(200), sku="item", priority=2),
            Promotion("a-high-priority", PercentageOff(2_000), sku="item", priority=2),
        ]

        quote = price_cart(item, promotions)
        reversed_quote = price_cart(item, reversed(promotions))

        self.assertEqual(quote.lines[0].applied_promotion_id, "a-high-priority")
        self.assertEqual(
            quote.lines[0].applied_promotion_id,
            reversed_quote.lines[0].applied_promotion_id,
        )

    def test_cart_line_order_does_not_change_best_price(self) -> None:
        items = [
            CartItem("shirt-1", "eligible", 2_300),
            CartItem("shirt-2", "eligible", 1_700),
            CartItem("cap", "eligible", 1_000),
        ]
        promotions = [
            Promotion("shirt-1-sale", PercentageOff(5_000), sku="shirt-1"),
            Promotion("shirts-fixed", FixedAmountOff(300), category="eligible"),
            Promotion("buy-two-free-one", BuyXGetYFree(2, 1, category="eligible")),
        ]

        quote = price_cart(items, promotions)
        reordered_quote = price_cart(list(reversed(items)), promotions)

        self.assertEqual(
            (quote.subtotal_cents, quote.discount_cents, quote.total_cents),
            (
                reordered_quote.subtotal_cents,
                reordered_quote.discount_cents,
                reordered_quote.total_cents,
            ),
        )
        self.assertEqual(
            {
                line.sku: (line.discount_cents, line.applied_promotions)
                for line in quote.lines
            },
            {
                line.sku: (line.discount_cents, line.applied_promotions)
                for line in reordered_quote.lines
            },
        )

    def test_splitting_a_quantity_preserves_item_only_price(self) -> None:
        promotions = [
            Promotion("shirt-percent", PercentageOff(2_500), category="shirts"),
            Promotion("shirt-fixed", FixedAmountOff(400), sku="shirt"),
        ]
        merged_quote = price_cart(
            [CartItem("shirt", "shirts", 1_500, quantity=3)],
            promotions,
        )
        split_quote = price_cart(
            [CartItem("shirt", "shirts", 1_500) for _ in range(3)],
            promotions,
        )

        self.assertEqual(
            (merged_quote.subtotal_cents, merged_quote.discount_cents, merged_quote.total_cents),
            (split_quote.subtotal_cents, split_quote.discount_cents, split_quote.total_cents),
        )

    def test_fixed_discount_is_capped_at_line_price(self) -> None:
        quote = price_cart(
            [CartItem("cheap-item", "general", 99)],
            [Promotion("large-discount", FixedAmountOff(500), sku="cheap-item")],
        )

        self.assertEqual(quote.discount_cents, 99)
        self.assertEqual(quote.total_cents, 0)

    def test_zero_cent_percentage_offer_is_traced_but_not_applied(self) -> None:
        quote = price_cart(
            [CartItem("tiny-item", "general", 1)],
            [Promotion("tiny-discount", PercentageOff(1), sku="tiny-item")],
        )

        self.assertIsNone(quote.lines[0].applied_promotion_id)
        self.assertEqual(quote.lines[0].considered_offers[0].total_savings_cents, 0)
        self.assertEqual(quote.total_cents, 1)

    def test_duplicate_promotion_ids_are_rejected(self) -> None:
        rule = Promotion("same-id", FixedAmountOff(100), sku="item")
        with self.assertRaisesRegex(ValueError, "ids must be unique"):
            price_cart([CartItem("item", "general", 1_000)], [rule, rule])

    def test_invalid_cart_values_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "positive integer"):
            CartItem("item", "general", 1_000, quantity=0)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            Promotion("unscoped", FixedAmountOff(100))
        with self.assertRaisesRegex(ValueError, "10000"):
            PercentageOff(10_001)

    def test_exact_search_beats_greedy_for_cross_line_tradeoff(self) -> None:
        items = [
            CartItem("shirt-1", "eligible", 2_000),
            CartItem("shirt-2", "eligible", 2_000),
            CartItem("cap", "eligible", 1_000),
        ]
        promotions = [
            Promotion(
                "shirt-1-sale",
                PercentageOff(4_000),
                sku="shirt-1",
            ),
            Promotion(
                "shirt-2-sale",
                PercentageOff(4_000),
                sku="shirt-2",
            ),
            Promotion(
                "buy-two-free-one",
                BuyXGetYFree(2, 1, category="eligible"),
            ),
        ]

        exact_quote = price_cart(items, promotions)
        greedy_quote = price_cart_greedy(items, promotions)

        self.assertEqual(exact_quote.discount_cents, 1_600)
        self.assertEqual(exact_quote.total_cents, 3_400)
        self.assertEqual(greedy_quote.discount_cents, 1_000)
        self.assertEqual(greedy_quote.total_cents, 4_000)
        self.assertEqual(
            {selection.promotion_id for selection in exact_quote.selected_promotions},
            {"shirt-1-sale", "shirt-2-sale"},
        )
        self.assertEqual(
            {selection.promotion_id for selection in greedy_quote.selected_promotions},
            {"buy-two-free-one"},
        )

    def test_bxgy_gives_the_cheapest_unit_free_and_tracks_roles(self) -> None:
        quote = price_cart(
            [
                CartItem("item-a", "eligible", 2_500),
                CartItem("item-b", "eligible", 1_000),
                CartItem("item-c", "eligible", 4_000),
            ],
            [Promotion("buy-two-free-one", BuyXGetYFree(2, 1, category="eligible"))],
        )

        self.assertEqual(quote.discount_cents, 1_000)
        self.assertEqual(quote.total_cents, 6_500)
        self.assertEqual(quote.lines[1].applied_promotions[0].role, "free")
        self.assertEqual(quote.lines[1].applied_promotions[0].discount_cents, 1_000)
        self.assertEqual(
            [use.role for use in quote.selected_promotions[0].uses],
            ["buy", "free", "buy"],
        )

    def test_bundle_price_allocates_discount_proportionally_in_cents(self) -> None:
        quote = price_cart(
            [
                CartItem("low", "bundle", 300),
                CartItem("high", "bundle", 700),
            ],
            [
                Promotion(
                    "bundle",
                    BundlePrice(2, 800, category="bundle"),
                )
            ],
        )

        self.assertEqual(quote.discount_cents, 200)
        self.assertEqual(quote.total_cents, 800)
        self.assertEqual([line.discount_cents for line in quote.lines], [60, 140])
        self.assertEqual(
            [line.applied_promotions[0].role for line in quote.lines],
            ["bundle", "bundle"],
        )

    def test_bundle_rounding_reconciles_exact_discount(self) -> None:
        quote = price_cart(
            [
                CartItem("a", "bundle", 1),
                CartItem("b", "bundle", 1),
                CartItem("c", "bundle", 1),
            ],
            [Promotion("bundle", BundlePrice(3, 1, category="bundle"))],
        )

        self.assertEqual(quote.discount_cents, 2)
        self.assertEqual(sum(line.discount_cents for line in quote.lines), 2)
        self.assertEqual(quote.total_cents, 1)

    def test_exact_selection_compares_bundle_and_item_promotions(self) -> None:
        items = [
            CartItem("a", "bundle", 1_000),
            CartItem("b", "bundle", 1_000),
            CartItem("c", "bundle", 1_000),
        ]
        promotions = [
            Promotion("bundle", BundlePrice(3, 1_500, category="bundle")),
            Promotion("free-a", PercentageOff(10_000), sku="a"),
            Promotion("free-b", PercentageOff(10_000), sku="b"),
        ]

        quote = price_cart(items, promotions)
        reordered_quote = price_cart(list(reversed(items)), reversed(promotions))

        self.assertEqual(quote.discount_cents, 2_000)
        self.assertEqual(
            {selection.promotion_id for selection in quote.selected_promotions},
            {"free-a", "free-b"},
        )
        self.assertEqual(quote.total_cents, reordered_quote.total_cents)

    def test_exclusive_group_selects_one_promotion_globally(self) -> None:
        quote = price_cart(
            [
                CartItem("a", "general", 1_000),
                CartItem("b", "general", 1_000),
            ],
            [
                Promotion(
                    "a-half",
                    PercentageOff(5_000),
                    sku="a",
                    exclusive_group="campaign",
                ),
                Promotion(
                    "b-free",
                    PercentageOff(10_000),
                    sku="b",
                    exclusive_group="campaign",
                ),
            ],
        )

        self.assertEqual(quote.discount_cents, 1_000)
        self.assertEqual(
            {selection.promotion_id for selection in quote.selected_promotions},
            {"b-free"},
        )

    def test_same_promotion_in_exclusive_group_can_apply_to_many_units(self) -> None:
        quote = price_cart(
            [
                CartItem("a", "general", 1_000),
                CartItem("b", "general", 1_000),
            ],
            [
                Promotion(
                    "all-half",
                    PercentageOff(5_000),
                    category="general",
                    exclusive_group="campaign",
                ),
                Promotion(
                    "b-quarter",
                    PercentageOff(2_500),
                    sku="b",
                    exclusive_group="campaign",
                ),
            ],
        )

        self.assertEqual(quote.discount_cents, 1_000)
        self.assertEqual(
            {selection.promotion_id for selection in quote.selected_promotions},
            {"all-half"},
        )

    def test_bxgy_can_apply_twice_without_reusing_units(self) -> None:
        quote = price_cart(
            [
                CartItem("item-1", "eligible", 900),
                CartItem("item-2", "eligible", 800),
                CartItem("item-3", "eligible", 700),
                CartItem("item-4", "eligible", 600),
                CartItem("item-5", "eligible", 500),
                CartItem("item-6", "eligible", 400),
            ],
            [Promotion("buy-two-free-one", BuyXGetYFree(2, 1, category="eligible"))],
        )

        self.assertEqual(quote.discount_cents, 1_100)
        self.assertEqual(
            sum(use.quantity for use in quote.selected_promotions[0].uses if use.role == "free"),
            2,
        )
        self.assertEqual(
            sum(use.quantity for use in quote.selected_promotions[0].uses if use.role == "buy"),
            4,
        )

    def test_single_bxgy_fast_path_matches_exhaustive_grouping(self) -> None:
        prices = (11, 2, 9, 5, 7, 3, 13)

        def exhaustive_savings(
            remaining: tuple[int, ...], group_size: int, free_quantity: int
        ) -> int:
            if len(remaining) < group_size:
                return 0
            best = 0
            for group in combinations(remaining, group_size):
                group_set = set(group)
                leftover = tuple(index for index in remaining if index not in group_set)
                saving = sum(sorted(prices[index] for index in group)[:free_quantity])
                best = max(
                    best,
                    saving + exhaustive_savings(leftover, group_size, free_quantity),
                )
            return best

        items = [CartItem(f"item-{index}", "eligible", price) for index, price in enumerate(prices)]
        for buy_quantity, free_quantity in ((1, 1), (2, 1), (1, 2), (2, 2), (3, 1)):
            group_size = buy_quantity + free_quantity
            with self.subTest(buy=buy_quantity, free=free_quantity):
                quote = price_cart(
                    items,
                    [
                        Promotion(
                            "buy-get",
                            BuyXGetYFree(buy_quantity, free_quantity, category="eligible"),
                        )
                    ],
                )
                self.assertEqual(
                    quote.discount_cents,
                    exhaustive_savings(tuple(range(len(prices))), group_size, free_quantity),
                )

    def test_cart_unit_search_limit_fails_explicitly(self) -> None:
        with self.assertRaisesRegex(PricingComplexityError, "at most"):
            price_cart([CartItem("item", "general", 100, quantity=129)], [])

    def test_exact_search_state_limit_fails_without_greedy_fallback(self) -> None:
        items = [
            CartItem("item-1", "eligible", 1_000),
            CartItem("item-2", "eligible", 800),
        ]
        promotions = [
            Promotion("bxgy", BuyXGetYFree(1, 1, category="eligible")),
            Promotion("item-sale", PercentageOff(1_000), sku="item-1"),
        ]

        with patch("aptos_pricing.pricing_engine.MAX_SEARCH_STATES", 1):
            with self.assertRaisesRegex(PricingComplexityError, "states"):
                price_cart(items, promotions)

    def test_seeded_small_carts_match_brute_force_and_preserve_invariants(self) -> None:
        rng = random.Random(20261205)
        percentages = (0, 100, 1_000, 2_500, 5_000, 10_000)
        fixed_amounts = (1, 50, 200, 800, 2_000)

        for case_number in range(100):
            items = [
                CartItem(
                    "sku-0",
                    "eligible",
                    rng.randint(1, 1_500),
                    quantity=rng.randint(1, 2),
                ),
                CartItem(
                    "sku-1",
                    "eligible",
                    rng.randint(1, 1_500),
                    quantity=rng.randint(1, 2),
                ),
                CartItem("sku-2", "other", rng.randint(1, 1_500)),
            ]
            for extra_item in range(rng.randint(0, 2)):
                items.append(
                    CartItem(
                        f"sku-{extra_item + 3}",
                        rng.choice(("eligible", "other")),
                        rng.randint(1, 1_500),
                        quantity=rng.randint(1, 2),
                    )
                )
            promotions = [
                Promotion(
                    f"percent-{case_number}",
                    PercentageOff(rng.choice(percentages)),
                    sku="sku-0",
                    priority=rng.randint(-2, 2),
                ),
                Promotion(
                    f"fixed-{case_number}",
                    FixedAmountOff(rng.choice(fixed_amounts)),
                    category="eligible",
                    priority=rng.randint(-2, 2),
                ),
                Promotion(
                    f"bxgy-{case_number}",
                    BuyXGetYFree(
                        rng.choice((1, 2)),
                        1,
                        category="eligible",
                    ),
                    priority=rng.randint(-2, 2),
                ),
            ]
            for extra_number in range(rng.randint(0, 3)):
                promotion_id = f"extra-{case_number}-{extra_number}"
                kind = rng.choice(("percent", "fixed", "bxgy"))
                if kind == "bxgy":
                    promotions.append(
                        Promotion(
                            promotion_id,
                            BuyXGetYFree(
                                1,
                                1,
                                sku=rng.choice(("sku-0", "sku-1")),
                            ),
                            priority=rng.randint(-2, 2),
                        )
                    )
                    continue
                discount = (
                    PercentageOff(rng.choice(percentages))
                    if kind == "percent"
                    else FixedAmountOff(rng.choice(fixed_amounts))
                )
                if rng.choice((True, False)):
                    promotions.append(
                        Promotion(
                            promotion_id,
                            discount,
                            sku=rng.choice(tuple(item.sku for item in items)),
                            priority=rng.randint(-2, 2),
                        )
                    )
                else:
                    promotions.append(
                        Promotion(
                            promotion_id,
                            discount,
                            category=rng.choice(("eligible", "other")),
                            priority=rng.randint(-2, 2),
                        )
                    )

            with self.subTest(case=case_number):
                quote = price_cart(items, promotions)
                greedy_quote = price_cart_greedy(items, promotions)
                expected_discount = _brute_force_best_discount(items, promotions)

                self.assertEqual(quote.discount_cents, expected_discount)
                self.assertGreaterEqual(quote.discount_cents, greedy_quote.discount_cents)
                self.assertEqual(
                    quote.subtotal_cents,
                    quote.discount_cents + quote.total_cents,
                )
                self.assertGreaterEqual(quote.discount_cents, 0)
                self.assertLessEqual(quote.discount_cents, quote.subtotal_cents)
                self.assertGreaterEqual(quote.total_cents, 0)
                self.assertEqual(
                    quote.subtotal_cents,
                    sum(item.unit_price_cents * item.quantity for item in items),
                )
                self.assertEqual(
                    quote.discount_cents,
                    sum(line.discount_cents for line in quote.lines),
                )
                self.assertEqual(
                    quote.discount_cents,
                    sum(selection.savings_cents for selection in quote.selected_promotions),
                )
                for item, line in zip(items, quote.lines):
                    consumed_quantity = sum(
                        allocation.quantity for allocation in line.applied_promotions
                    )
                    self.assertLessEqual(consumed_quantity, item.quantity)

                shuffled_promotions = promotions.copy()
                rng.shuffle(shuffled_promotions)
                self.assertEqual(quote, price_cart(items, shuffled_promotions))

    def test_seeded_bundles_and_exclusive_groups_match_brute_force(self) -> None:
        rng = random.Random(20261206)
        for case_number in range(40):
            items = [
                CartItem(
                    f"sku-{index}",
                    "eligible",
                    rng.randint(100, 1_500),
                )
                for index in range(3)
            ]
            promotions = [
                Promotion(
                    f"percent-{case_number}",
                    PercentageOff(rng.choice((2_500, 5_000, 10_000))),
                    sku="sku-0",
                    exclusive_group="limited",
                    priority=rng.randint(0, 2),
                ),
                Promotion(
                    f"fixed-{case_number}",
                    FixedAmountOff(rng.randint(100, 800)),
                    sku="sku-1",
                    exclusive_group="limited",
                    priority=rng.randint(0, 2),
                ),
                Promotion(
                    f"bundle-{case_number}",
                    BundlePrice(2, rng.randint(400, 1_600), category="eligible"),
                    priority=rng.randint(0, 2),
                ),
                Promotion(
                    f"bxgy-{case_number}",
                    BuyXGetYFree(1, 1, category="eligible"),
                    exclusive_group="group-offer",
                    priority=rng.randint(0, 2),
                ),
            ]

            with self.subTest(case=case_number):
                quote = price_cart(items, promotions)
                self.assertEqual(
                    quote.discount_cents,
                    _brute_force_best_discount(items, promotions),
                )
                self.assertEqual(
                    quote.discount_cents,
                    sum(line.discount_cents for line in quote.lines),
                )
                for line in quote.lines:
                    self.assertEqual(sum(line.unit_totals_cents), line.total_cents)


if __name__ == "__main__":
    unittest.main()
