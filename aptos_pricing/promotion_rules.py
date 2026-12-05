"""Validated API promotion definitions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .pricing_engine import (
    BundlePrice,
    BuyXGetYFree,
    FixedAmountOff,
    PercentageOff,
    Promotion,
)


@dataclass(frozen=True, slots=True)
class PromotionDefinition:
    id: str
    engine_promotion: Promotion | None
    minimum_subtotal_cents: int | None
    order_discount: PercentageOff | FixedAmountOff | None
    priority: int
    exclusive_group: str | None
    nth_visit: int | None
    once_per_customer_30_days: bool


def parse_promotion_definition(value: Any) -> PromotionDefinition:
    if not isinstance(value, dict):
        raise ValueError("Each promotion must be a JSON object")
    promotion_id = value.get("id")
    kind = value.get("type")
    if not isinstance(promotion_id, str) or not promotion_id.strip():
        raise ValueError("promotion id must not be empty")
    priority = value.get("priority", 0)
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise ValueError("priority must be an integer")
    exclusive_group = value.get("exclusive_group")
    if exclusive_group is not None and (
        not isinstance(exclusive_group, str) or not exclusive_group.strip()
    ):
        raise ValueError("exclusive_group must be a non-empty string when provided")
    nth_visit = value.get("nth_visit")
    if nth_visit is not None and (
        isinstance(nth_visit, bool) or not isinstance(nth_visit, int) or nth_visit <= 0
    ):
        raise ValueError("nth_visit must be a positive integer when provided")
    once_per_customer = value.get("once_per_customer_30_days", False)
    if not isinstance(once_per_customer, bool):
        raise ValueError("once_per_customer_30_days must be a boolean")

    common_fields = {
        "id",
        "type",
        "priority",
        "exclusive_group",
        "nth_visit",
        "once_per_customer_30_days",
    }
    sku = value.get("sku")
    category = value.get("category")
    engine_promotion: Promotion | None = None
    minimum_subtotal: int | None = None
    order_discount: PercentageOff | FixedAmountOff | None = None

    if kind == "percentage_off":
        _check_fields(value, common_fields | {"sku", "category", "basis_points"})
        engine_promotion = Promotion(
            promotion_id,
            PercentageOff(value.get("basis_points")),
            sku=sku,
            category=category,
            priority=priority,
            exclusive_group=exclusive_group,
        )
    elif kind == "fixed_amount_off":
        _check_fields(value, common_fields | {"sku", "category", "amount_cents"})
        engine_promotion = Promotion(
            promotion_id,
            FixedAmountOff(value.get("amount_cents")),
            sku=sku,
            category=category,
            priority=priority,
            exclusive_group=exclusive_group,
        )
    elif kind == "buy_x_get_y_free":
        _check_fields(
            value,
            common_fields | {"sku", "category", "buy_quantity", "free_quantity"},
        )
        engine_promotion = Promotion(
            promotion_id,
            BuyXGetYFree(
                value.get("buy_quantity"),
                value.get("free_quantity"),
                sku=sku,
                category=category,
            ),
            priority=priority,
            exclusive_group=exclusive_group,
        )
    elif kind == "bundle_price":
        _check_fields(
            value,
            common_fields | {"sku", "category", "quantity", "bundle_price_cents"},
        )
        engine_promotion = Promotion(
            promotion_id,
            BundlePrice(
                value.get("quantity"),
                value.get("bundle_price_cents"),
                sku=sku,
                category=category,
            ),
            priority=priority,
            exclusive_group=exclusive_group,
        )
    elif kind == "order_threshold":
        _check_fields(
            value,
            common_fields
            | {
                "minimum_subtotal_cents",
                "discount_type",
                "basis_points",
                "amount_cents",
            },
        )
        if sku is not None or category is not None:
            raise ValueError("order_threshold cannot have a SKU or category selector")
        minimum_subtotal = value.get("minimum_subtotal_cents")
        if (
            isinstance(minimum_subtotal, bool)
            or not isinstance(minimum_subtotal, int)
            or minimum_subtotal < 0
        ):
            raise ValueError("minimum_subtotal_cents must be a non-negative integer")
        discount_type = value.get("discount_type")
        if discount_type == "percentage_off":
            if "amount_cents" in value:
                raise ValueError("percentage order discounts cannot set amount_cents")
            order_discount = PercentageOff(value.get("basis_points"))
        elif discount_type == "fixed_amount_off":
            if "basis_points" in value:
                raise ValueError("fixed order discounts cannot set basis_points")
            order_discount = FixedAmountOff(value.get("amount_cents"))
        else:
            raise ValueError(
                "discount_type must be 'percentage_off' or 'fixed_amount_off'"
            )
    else:
        raise ValueError(f"Unsupported promotion type: {kind!r}")

    return PromotionDefinition(
        id=promotion_id,
        engine_promotion=engine_promotion,
        minimum_subtotal_cents=minimum_subtotal,
        order_discount=order_discount,
        priority=priority,
        exclusive_group=exclusive_group,
        nth_visit=nth_visit,
        once_per_customer_30_days=once_per_customer,
    )


def _check_fields(value: dict[str, Any], allowed: set[str]) -> None:
    unexpected = sorted(set(value) - allowed)
    if unexpected:
        raise ValueError(f"Unsupported promotion field(s): {', '.join(unexpected)}")
