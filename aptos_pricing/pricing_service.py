"""Pricing orchestration for promotion eligibility and order-level discounts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .pricing_engine import (
    BundlePrice,
    BuyXGetYFree,
    CartItem,
    FixedAmountOff,
    PercentageOff,
    Promotion,
    Quote,
    price_cart,
)
from .promotion_rules import PromotionDefinition


@dataclass(frozen=True, slots=True)
class PricingResult:
    quote: Quote
    order_promotion: PromotionDefinition | None
    order_discount_cents: int
    promotion_trace: tuple[dict[str, object], ...]


def price_order(
    items: Iterable[CartItem],
    definitions: Iterable[PromotionDefinition],
    *,
    customer_id: str | None,
    completed_visits_this_month: int,
    recently_redeemed_promotion_ids: set[str],
) -> PricingResult:
    cart = tuple(items)
    rules = tuple(definitions)
    gate_reasons: dict[str, str] = {}
    eligible: list[PromotionDefinition] = []
    units_by_sku: dict[str, int] = {}
    units_by_category: dict[str, int] = {}
    for item in cart:
        units_by_sku[item.sku] = units_by_sku.get(item.sku, 0) + item.quantity
        units_by_category[item.category] = (
            units_by_category.get(item.category, 0) + item.quantity
        )
    eligible_unit_counts = {
        definition.id: _eligible_unit_count(
            definition.engine_promotion, units_by_sku, units_by_category
        )
        for definition in rules
    }

    for definition in rules:
        if (
            definition.nth_visit is not None
            and customer_id is None
        ) or (
            definition.once_per_customer_30_days
            and customer_id is None
        ):
            gate_reasons[definition.id] = "customer_id_required"
        elif (
            definition.nth_visit is not None
            and completed_visits_this_month + 1 != definition.nth_visit
        ):
            gate_reasons[definition.id] = "nth_visit_not_met"
        elif (
            definition.once_per_customer_30_days
            and definition.id in recently_redeemed_promotion_ids
        ):
            gate_reasons[definition.id] = "redeemed_within_30_days"
        else:
            eligible.append(definition)

    subtotal = sum(item.unit_price_cents * item.quantity for item in cart)
    item_rules = tuple(
        definition.engine_promotion
        for definition in eligible
        if definition.engine_promotion is not None
    )
    order_rules_by_group: dict[str | None, list[PromotionDefinition]] = {}
    for definition in eligible:
        if definition.order_discount is None:
            continue
        if definition.minimum_subtotal_cents is None:
            raise RuntimeError("Order threshold promotion is missing its threshold")
        if subtotal >= definition.minimum_subtotal_cents:
            order_rules_by_group.setdefault(definition.exclusive_group, []).append(
                definition
            )
        else:
            gate_reasons[definition.id] = "threshold_not_met"

    base_quote = price_cart(cart, item_rules)
    best_quote = base_quote
    best_order_rule: PromotionDefinition | None = None
    best_order_saving = 0
    best_key = _result_tie_key(base_quote, None, eligible)

    for exclusive_group, order_rules in sorted(
        order_rules_by_group.items(),
        key=lambda entry: (entry[0] is not None, entry[0] or ""),
    ):
        if exclusive_group is not None and any(
            rule.exclusive_group == exclusive_group for rule in item_rules
        ):
            compatible_item_rules = tuple(
                rule for rule in item_rules if rule.exclusive_group != exclusive_group
            )
            quote = price_cart(cart, compatible_item_rules)
        else:
            quote = base_quote

        chosen_rule: PromotionDefinition | None = None
        chosen_saving = 0
        for rule in order_rules:
            saving = _order_discount_savings(rule, quote.total_cents)
            if saving <= 0:
                continue
            if chosen_rule is None or (
                -saving,
                -rule.priority,
                rule.id,
            ) < (
                -chosen_saving,
                -chosen_rule.priority,
                chosen_rule.id,
            ):
                chosen_rule = rule
                chosen_saving = saving

        if chosen_rule is None:
            continue
        key = _result_tie_key(quote, chosen_rule, eligible)
        total_saving = quote.discount_cents + chosen_saving
        if (
            total_saving > best_quote.discount_cents + best_order_saving
            or (
                total_saving == best_quote.discount_cents + best_order_saving
                and key < best_key
            )
        ):
            best_quote = quote
            best_order_rule = chosen_rule
            best_order_saving = chosen_saving
            best_key = key

    applied_ids = {selection.promotion_id for selection in best_quote.selected_promotions}
    if best_order_rule is not None:
        applied_ids.add(best_order_rule.id)

    selected_by_group = {
        definition.exclusive_group: definition.id
        for definition in eligible
        if definition.exclusive_group is not None and definition.id in applied_ids
    }
    trace = []
    for definition in rules:
        if definition.id in applied_ids:
            trace.append(
                {
                    "promotion_id": definition.id,
                    "status": "applied",
                    "reason": "selected_by_optimizer",
                    "discount_cents": (
                        best_order_saving
                        if best_order_rule is not None
                        and definition.id == best_order_rule.id
                        else next(
                            (
                                selection.savings_cents
                                for selection in best_quote.selected_promotions
                                if selection.promotion_id == definition.id
                            ),
                            0,
                        )
                    ),
                }
            )
            continue

        reason = gate_reasons.get(definition.id)
        winner = selected_by_group.get(definition.exclusive_group)
        if reason is None and winner is not None:
            reason = "exclusive_group_winner"
        if reason is None and definition.order_discount is not None:
            if definition.minimum_subtotal_cents is not None and subtotal < definition.minimum_subtotal_cents:
                reason = "threshold_not_met"
            else:
                reason = "not_selected_by_optimizer"
        if reason is None:
            reason = _ineligible_item_reason(
                eligible_unit_counts[definition.id],
                definition.engine_promotion,
            )
        trace.append(
            {
                "promotion_id": definition.id,
                "status": "rejected",
                "reason": reason,
                "winning_promotion_id": winner,
            }
        )

    return PricingResult(
        quote=best_quote,
        order_promotion=best_order_rule,
        order_discount_cents=best_order_saving,
        promotion_trace=tuple(
            sorted(trace, key=lambda entry: str(entry["promotion_id"]))
        ),
    )


def _order_discount_savings(
    definition: PromotionDefinition, amount_cents: int
) -> int:
    discount = definition.order_discount
    if isinstance(discount, PercentageOff):
        return amount_cents * discount.basis_points // 10_000
    if isinstance(discount, FixedAmountOff):
        return min(amount_cents, discount.amount_cents)
    raise RuntimeError("Order threshold promotion has no supported discount")


def _result_tie_key(
    quote: Quote,
    order_rule: PromotionDefinition | None,
    definitions: tuple[PromotionDefinition, ...] | list[PromotionDefinition],
) -> tuple[tuple[int, str], ...]:
    priorities = {definition.id: definition.priority for definition in definitions}
    selected = [
        (-priorities.get(selection.promotion_id, 0), selection.promotion_id)
        for selection in quote.selected_promotions
    ]
    if order_rule is not None:
        selected.append((-order_rule.priority, order_rule.id))
    return tuple(sorted(selected))


def _ineligible_item_reason(
    eligible_units: int, promotion: Promotion | None
) -> str:
    if promotion is None:
        return "not_selected_by_optimizer"
    discount = promotion.discount
    if isinstance(discount, (BuyXGetYFree, BundlePrice)):
        required_units = (
            discount.buy_quantity + discount.free_quantity
            if isinstance(discount, BuyXGetYFree)
            else discount.quantity
        )
        if eligible_units < required_units:
            return "insufficient_eligible_units"
        return "not_selected_by_optimizer"
    if eligible_units == 0:
        return "no_matching_cart_item"
    return "not_selected_by_optimizer"


def _eligible_unit_count(
    promotion: Promotion | None,
    units_by_sku: dict[str, int],
    units_by_category: dict[str, int],
) -> int:
    if promotion is None:
        return 0
    if isinstance(promotion.discount, (BuyXGetYFree, BundlePrice)):
        selector = promotion.discount
        if selector.sku is not None:
            return units_by_sku.get(selector.sku, 0)
        if selector.category is not None:
            return units_by_category.get(selector.category, 0)
        return 0
    if promotion.sku is not None:
        return units_by_sku.get(promotion.sku, 0)
    if promotion.category is not None:
        return units_by_category.get(promotion.category, 0)
    return 0
