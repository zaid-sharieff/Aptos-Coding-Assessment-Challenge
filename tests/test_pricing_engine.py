import unittest

from pricing_engine import (
    CartItem,
    FixedAmountOff,
    PercentageOff,
    Promotion,
    price_cart,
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
        quote = price_cart(
            [CartItem("item", "general", 1_000)],
            [
                Promotion("z-low-priority", FixedAmountOff(200), sku="item", priority=1),
                Promotion("z-high-priority", FixedAmountOff(200), sku="item", priority=2),
                Promotion("a-high-priority", PercentageOff(2_000), sku="item", priority=2),
            ],
        )

        self.assertEqual(quote.lines[0].applied_promotion_id, "a-high-priority")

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


if __name__ == "__main__":
    unittest.main()
