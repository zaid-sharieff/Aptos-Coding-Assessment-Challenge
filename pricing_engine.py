"""A small, deterministic greedy pricing engine."""

from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True, slots=True)
class CartItem:
    sku: str
    category: str
    unit_price_cents: int
    quantity: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.sku, str) or not self.sku.strip():
            raise ValueError("sku must not be empty")
        if not isinstance(self.category, str) or not self.category.strip():
            raise ValueError("category must not be empty")
        if (
            isinstance(self.unit_price_cents, bool)
            or not isinstance(self.unit_price_cents, int)
            or self.unit_price_cents <= 0
        ):
            raise ValueError("unit_price_cents must be a positive integer")
        if isinstance(self.quantity, bool) or not isinstance(self.quantity, int) or self.quantity <= 0:
            raise ValueError("quantity must be a positive integer")


@dataclass(frozen=True, slots=True)
class PercentageOff:
    basis_points: int

    def __post_init__(self) -> None:
        if (
            isinstance(self.basis_points, bool)
            or not isinstance(self.basis_points, int)
            or not 0 <= self.basis_points <= 10_000
        ):
            raise ValueError("basis_points must be an integer from 0 to 10000")


@dataclass(frozen=True, slots=True)
class FixedAmountOff:
    amount_cents: int

    def __post_init__(self) -> None:
        if isinstance(self.amount_cents, bool) or not isinstance(self.amount_cents, int) or self.amount_cents <= 0:
            raise ValueError("amount_cents must be a positive integer")


Discount = PercentageOff | FixedAmountOff


@dataclass(frozen=True, slots=True)
class Promotion:
    id: str
    discount: Discount
    sku: str | None = None
    category: str | None = None
    priority: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("promotion id must not be empty")
        if (self.sku is None) == (self.category is None):
            raise ValueError("set exactly one of sku or category")
        if self.sku is not None and (not isinstance(self.sku, str) or not self.sku.strip()):
            raise ValueError("sku must not be empty")
        if self.category is not None and (not isinstance(self.category, str) or not self.category.strip()):
            raise ValueError("category must not be empty")
        if isinstance(self.priority, bool) or not isinstance(self.priority, int):
            raise ValueError("priority must be an integer")
        if not isinstance(self.discount, (PercentageOff, FixedAmountOff)):
            raise TypeError("discount must be PercentageOff or FixedAmountOff")

    def applies_to(self, item: CartItem) -> bool:
        if self.sku is not None:
            return self.sku == item.sku
        return self.category == item.category


@dataclass(frozen=True, slots=True)
class PromotionOffer:
    promotion_id: str
    total_savings_cents: int
    priority: int


@dataclass(frozen=True, slots=True)
class PricedLine:
    sku: str
    category: str
    quantity: int
    unit_price_cents: int
    subtotal_cents: int
    discount_cents: int
    total_cents: int
    applied_promotion_id: str | None
    considered_offers: tuple[PromotionOffer, ...]


@dataclass(frozen=True, slots=True)
class Quote:
    subtotal_cents: int
    discount_cents: int
    total_cents: int
    lines: tuple[PricedLine, ...]


def price_cart(items: Iterable[CartItem], promotions: Iterable[Promotion]) -> Quote:
    """Apply the best eligible single-item promotion independently to each line."""
    cart = tuple(items)
    rules = tuple(promotions)
    if any(not isinstance(item, CartItem) for item in cart):
        raise TypeError("items must contain CartItem values")
    if any(not isinstance(rule, Promotion) for rule in rules):
        raise TypeError("promotions must contain Promotion values")
    if len({rule.id for rule in rules}) != len(rules):
        raise ValueError("promotion ids must be unique")

    priced_lines = tuple(_price_line(item, rules) for item in cart)
    subtotal = sum(line.subtotal_cents for line in priced_lines)
    discount = sum(line.discount_cents for line in priced_lines)
    return Quote(
        subtotal_cents=subtotal,
        discount_cents=discount,
        total_cents=subtotal - discount,
        lines=priced_lines,
    )


def _price_line(item: CartItem, promotions: tuple[Promotion, ...]) -> PricedLine:
    offers = []
    for promotion in promotions:
        if not promotion.applies_to(item):
            continue
        if isinstance(promotion.discount, PercentageOff):
            per_unit_savings = item.unit_price_cents * promotion.discount.basis_points // 10_000
        else:
            per_unit_savings = min(promotion.discount.amount_cents, item.unit_price_cents)
        offers.append(
            PromotionOffer(
                promotion_id=promotion.id,
                total_savings_cents=per_unit_savings * item.quantity,
                priority=promotion.priority,
            )
        )

    offers.sort(
        key=lambda offer: (
            -offer.total_savings_cents,
            -offer.priority,
            offer.promotion_id,
        )
    )
    winner = next((offer for offer in offers if offer.total_savings_cents > 0), None)
    subtotal = item.unit_price_cents * item.quantity
    discount = winner.total_savings_cents if winner is not None else 0
    return PricedLine(
        sku=item.sku,
        category=item.category,
        quantity=item.quantity,
        unit_price_cents=item.unit_price_cents,
        subtotal_cents=subtotal,
        discount_cents=discount,
        total_cents=subtotal - discount,
        applied_promotion_id=winner.promotion_id if winner is not None else None,
        considered_offers=tuple(offers),
    )
