import unittest
from itertools import combinations
from unittest.mock import patch

from pricing_engine import (
    BuyXGetYFree,
    CartItem,
    FixedAmountOff,
    PercentageOff,
    Promotion,
    PricingComplexityError,
    price_cart,
    price_cart_greedy,
)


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

        with patch("pricing_engine.MAX_SEARCH_STATES", 1):
            with self.assertRaisesRegex(PricingComplexityError, "states"):
                price_cart(items, promotions)


if __name__ == "__main__":
    unittest.main()
