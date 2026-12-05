"""Deterministic pricing with exact selection for interacting promotions."""

from dataclasses import dataclass
from functools import lru_cache
from itertools import combinations
from typing import Iterable, Literal


MAX_CART_UNITS = 128
MAX_CANDIDATES = 50_000
MAX_CANDIDATE_COMBINATIONS = 100_000
MAX_SEARCH_STATES = 100_000

PromotionRole = Literal["discount", "buy", "free", "bundle"]


class PricingComplexityError(RuntimeError):
    """Raised when an exact quote would exceed the configured work limits."""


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


@dataclass(frozen=True, slots=True)
class BuyXGetYFree:
    buy_quantity: int
    free_quantity: int
    sku: str | None = None
    category: str | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.buy_quantity, bool)
            or not isinstance(self.buy_quantity, int)
            or self.buy_quantity <= 0
        ):
            raise ValueError("buy_quantity must be a positive integer")
        if (
            isinstance(self.free_quantity, bool)
            or not isinstance(self.free_quantity, int)
            or self.free_quantity <= 0
        ):
            raise ValueError("free_quantity must be a positive integer")
        if (self.sku is None) == (self.category is None):
            raise ValueError("set exactly one of sku or category for BXGY")
        if self.sku is not None and (not isinstance(self.sku, str) or not self.sku.strip()):
            raise ValueError("BXGY sku must not be empty")
        if self.category is not None and (not isinstance(self.category, str) or not self.category.strip()):
            raise ValueError("BXGY category must not be empty")

    def applies_to(self, item: CartItem) -> bool:
        if self.sku is not None:
            return self.sku == item.sku
        return self.category == item.category


@dataclass(frozen=True, slots=True)
class BundlePrice:
    quantity: int
    bundle_price_cents: int
    sku: str | None = None
    category: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.quantity, bool) or not isinstance(self.quantity, int) or self.quantity < 2:
            raise ValueError("bundle quantity must be an integer of at least 2")
        if (
            isinstance(self.bundle_price_cents, bool)
            or not isinstance(self.bundle_price_cents, int)
            or self.bundle_price_cents < 0
        ):
            raise ValueError("bundle_price_cents must be a non-negative integer")
        if (self.sku is None) == (self.category is None):
            raise ValueError("set exactly one of sku or category for bundle pricing")
        if self.sku is not None and (not isinstance(self.sku, str) or not self.sku.strip()):
            raise ValueError("bundle sku must not be empty")
        if self.category is not None and (
            not isinstance(self.category, str) or not self.category.strip()
        ):
            raise ValueError("bundle category must not be empty")

    def applies_to(self, item: CartItem) -> bool:
        if self.sku is not None:
            return self.sku == item.sku
        return self.category == item.category


Discount = PercentageOff | FixedAmountOff
PromotionRule = Discount | BuyXGetYFree | BundlePrice


@dataclass(frozen=True, slots=True)
class Promotion:
    id: str
    discount: PromotionRule
    sku: str | None = None
    category: str | None = None
    priority: int = 0
    exclusive_group: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("promotion id must not be empty")
        is_group_rule = isinstance(self.discount, (BuyXGetYFree, BundlePrice))
        if is_group_rule:
            if self.sku is not None or self.category is not None:
                raise ValueError("group rule selectors belong on the rule")
        elif (self.sku is None) == (self.category is None):
            raise ValueError("set exactly one of sku or category")
        if self.sku is not None and (not isinstance(self.sku, str) or not self.sku.strip()):
            raise ValueError("sku must not be empty")
        if self.category is not None and (not isinstance(self.category, str) or not self.category.strip()):
            raise ValueError("category must not be empty")
        if isinstance(self.priority, bool) or not isinstance(self.priority, int):
            raise ValueError("priority must be an integer")
        if self.exclusive_group is not None and (
            not isinstance(self.exclusive_group, str) or not self.exclusive_group.strip()
        ):
            raise ValueError("exclusive_group must be a non-empty string when provided")
        if not isinstance(
            self.discount,
            (PercentageOff, FixedAmountOff, BuyXGetYFree, BundlePrice),
        ):
            raise TypeError("discount must be a supported promotion rule")

    def applies_to(self, item: CartItem) -> bool:
        if isinstance(self.discount, (BuyXGetYFree, BundlePrice)):
            return False
        if self.sku is not None:
            return self.sku == item.sku
        return self.category == item.category


@dataclass(frozen=True, slots=True)
class PromotionOffer:
    promotion_id: str
    total_savings_cents: int
    priority: int


@dataclass(frozen=True, slots=True)
class PromotionAllocation:
    promotion_id: str
    role: PromotionRole
    quantity: int
    discount_cents: int


@dataclass(frozen=True, slots=True)
class PromotionUse:
    line_index: int
    role: PromotionRole
    quantity: int
    discount_cents: int


@dataclass(frozen=True, slots=True)
class PromotionSelection:
    promotion_id: str
    savings_cents: int
    uses: tuple[PromotionUse, ...]


@dataclass(frozen=True, slots=True)
class PricedLine:
    sku: str
    category: str
    quantity: int
    unit_price_cents: int
    subtotal_cents: int
    discount_cents: int
    total_cents: int
    applied_promotions: tuple[PromotionAllocation, ...]
    considered_offers: tuple[PromotionOffer, ...]
    unit_totals_cents: tuple[int, ...]

    @property
    def applied_promotion_id(self) -> str | None:
        promotion_ids = {allocation.promotion_id for allocation in self.applied_promotions}
        if len(promotion_ids) == 1:
            return next(iter(promotion_ids))
        return None


@dataclass(frozen=True, slots=True)
class Quote:
    subtotal_cents: int
    discount_cents: int
    total_cents: int
    lines: tuple[PricedLine, ...]
    selected_promotions: tuple[PromotionSelection, ...]
    algorithm: Literal["exact", "greedy"]


@dataclass(frozen=True, slots=True)
class _Unit:
    line_index: int
    item: CartItem


@dataclass(frozen=True, slots=True)
class _CandidateUse:
    unit_index: int
    role: PromotionRole
    discount_cents: int


@dataclass(frozen=True, slots=True)
class _Candidate:
    unit_mask: int
    savings_cents: int
    priority: int
    promotion_id: str
    uses: tuple[_CandidateUse, ...]
    exclusive_group: str | None = None


def price_cart(items: Iterable[CartItem], promotions: Iterable[Promotion]) -> Quote:
    """Return the maximum-saving valid set of non-overlapping promotions."""
    cart, rules, units = _prepare_input(items, promotions)
    group_rules = tuple(
        rule
        for rule in rules
        if isinstance(rule.discount, (BuyXGetYFree, BundlePrice))
    )
    independent, considered_offers = _select_independent(cart, units, rules)
    has_exclusive_groups = any(rule.exclusive_group is not None for rule in rules)
    if not group_rules and not has_exclusive_groups:
        selected = independent
    elif (
        len(group_rules) == 1
        and isinstance(group_rules[0].discount, BuyXGetYFree)
        and not has_exclusive_groups
    ):
        bxgy_promotion = group_rules[0]
        bxgy_selection = _select_single_bxgy(units, bxgy_promotion)
        eligible_mask = _bxgy_unit_mask(units, bxgy_promotion.discount)
        if not any(candidate.unit_mask & eligible_mask for candidate in independent):
            selected = independent + bxgy_selection
        else:
            candidates, considered_offers = _build_candidates(cart, units, rules)
            selected = _select_exact(candidates, len(units))
    else:
        candidates, considered_offers = _build_candidates(cart, units, rules)
        selected = _select_exact(candidates, len(units))
    return _build_quote(cart, units, considered_offers, selected, "exact")


def price_cart_greedy(items: Iterable[CartItem], promotions: Iterable[Promotion]) -> Quote:
    """Run the same promotion set through a greedy selector for comparison."""
    cart, rules, units = _prepare_input(items, promotions)
    if any(
        isinstance(rule.discount, (BuyXGetYFree, BundlePrice))
        or rule.exclusive_group is not None
        for rule in rules
    ):
        candidates, considered_offers = _build_candidates(cart, units, rules)
        selected = _select_greedy(candidates)
    else:
        selected, considered_offers = _select_independent(cart, units, rules)
    return _build_quote(cart, units, considered_offers, selected, "greedy")


def _prepare_input(
    items: Iterable[CartItem], promotions: Iterable[Promotion]
) -> tuple[tuple[CartItem, ...], tuple[Promotion, ...], tuple[_Unit, ...]]:
    cart = tuple(items)
    rules = tuple(promotions)
    if any(not isinstance(item, CartItem) for item in cart):
        raise TypeError("items must contain CartItem values")
    if any(not isinstance(rule, Promotion) for rule in rules):
        raise TypeError("promotions must contain Promotion values")
    if len({rule.id for rule in rules}) != len(rules):
        raise ValueError("promotion ids must be unique")

    unit_count = sum(item.quantity for item in cart)
    if unit_count > MAX_CART_UNITS:
        raise PricingComplexityError(
            f"exact pricing supports at most {MAX_CART_UNITS} cart units"
        )
    units = tuple(
        _Unit(line_index, item)
        for line_index, item in enumerate(cart)
        for _ in range(item.quantity)
    )
    return cart, rules, units


def _build_candidates(
    cart: tuple[CartItem, ...],
    units: tuple[_Unit, ...],
    promotions: tuple[Promotion, ...],
) -> tuple[tuple[_Candidate, ...], tuple[tuple[PromotionOffer, ...], ...]]:
    candidates: list[_Candidate] = []
    best_single_unit_candidates: dict[tuple[int, str], _Candidate] = {}
    combination_count = 0
    unit_indexes_by_line: list[list[int]] = [[] for _ in cart]
    offers_by_line: list[list[PromotionOffer]] = [[] for _ in cart]
    line_indexes_by_sku: dict[str, list[int]] = {}
    line_indexes_by_category: dict[str, list[int]] = {}
    for line_index, item in enumerate(cart):
        line_indexes_by_sku.setdefault(item.sku, []).append(line_index)
        line_indexes_by_category.setdefault(item.category, []).append(line_index)
    for unit_index, unit in enumerate(units):
        unit_indexes_by_line[unit.line_index].append(unit_index)

    def add(candidate: _Candidate) -> None:
        if candidate.savings_cents <= 0:
            return
        if len(candidates) >= MAX_CANDIDATES:
            raise PricingComplexityError(
                f"promotion search exceeds {MAX_CANDIDATES} candidates"
            )
        candidates.append(candidate)

    for promotion in promotions:
        if isinstance(promotion.discount, (BuyXGetYFree, BundlePrice)):
            rule = promotion.discount
            group_size = (
                rule.buy_quantity + rule.free_quantity
                if isinstance(rule, BuyXGetYFree)
                else rule.quantity
            )
            matching_units = tuple(
                index for index, unit in enumerate(units) if rule.applies_to(unit.item)
            )
            if group_size > len(matching_units):
                continue
            for group in combinations(matching_units, group_size):
                combination_count += 1
                if combination_count > MAX_CANDIDATE_COMBINATIONS:
                    raise PricingComplexityError(
                        "promotion search exceeds "
                        f"{MAX_CANDIDATE_COMBINATIONS} promotion groups"
                    )
                if isinstance(rule, BuyXGetYFree):
                    free_units = tuple(
                        sorted(
                            group,
                            key=lambda index: (units[index].item.unit_price_cents, index),
                        )[: rule.free_quantity]
                    )
                    free_unit_set = set(free_units)
                    buy_units = tuple(index for index in group if index not in free_unit_set)
                    uses = tuple(
                        _CandidateUse(index, "buy", 0) for index in buy_units
                    ) + tuple(
                        _CandidateUse(index, "free", units[index].item.unit_price_cents)
                        for index in free_units
                    )
                    savings = sum(use.discount_cents for use in uses)
                else:
                    bundle_subtotal = sum(
                        units[index].item.unit_price_cents for index in group
                    )
                    savings = max(0, bundle_subtotal - rule.bundle_price_cents)
                    uses = tuple(
                        _CandidateUse(index, "bundle", discount)
                        for index, discount in _allocate_bundle_discount(
                            group, units, savings, bundle_subtotal
                        )
                    )
                mask = sum(1 << index for index in group)
                add(
                    _Candidate(
                        unit_mask=mask,
                        savings_cents=savings,
                        priority=promotion.priority,
                        promotion_id=promotion.id,
                        uses=uses,
                        exclusive_group=promotion.exclusive_group,
                    )
                )
            continue

        for line_index in _matching_line_indexes(
            promotion, line_indexes_by_sku, line_indexes_by_category
        ):
            item = cart[line_index]
            savings = _single_unit_savings(promotion.discount, item.unit_price_cents)
            offers_by_line[line_index].append(
                PromotionOffer(promotion.id, savings * item.quantity, promotion.priority)
            )
            for index in unit_indexes_by_line[line_index]:
                candidate = _Candidate(
                    unit_mask=1 << index,
                    savings_cents=savings,
                    priority=promotion.priority,
                    promotion_id=promotion.id,
                    uses=(_CandidateUse(index, "discount", savings),),
                    exclusive_group=promotion.exclusive_group,
                )
                candidate_key = (
                    candidate.unit_mask,
                    candidate.promotion_id
                    if candidate.exclusive_group is not None
                    else "",
                )
                current = best_single_unit_candidates.get(candidate_key)
                if current is None or _candidate_sort_key(candidate) < _candidate_sort_key(current):
                    best_single_unit_candidates[candidate_key] = candidate
    for candidate in best_single_unit_candidates.values():
        add(candidate)
    for offers in offers_by_line:
        offers.sort(
            key=lambda offer: (
                -offer.total_savings_cents,
                -offer.priority,
                offer.promotion_id,
            )
        )
    return tuple(candidates), tuple(tuple(offers) for offers in offers_by_line)


def _select_independent(
    cart: tuple[CartItem, ...],
    units: tuple[_Unit, ...],
    promotions: tuple[Promotion, ...],
) -> tuple[tuple[_Candidate, ...], tuple[tuple[PromotionOffer, ...], ...]]:
    unit_indexes_by_line: list[list[int]] = [[] for _ in cart]
    offers_by_line: list[list[PromotionOffer]] = [[] for _ in cart]
    best_by_line: list[tuple[tuple[int, int, str], Promotion, int] | None] = [
        None for _ in cart
    ]
    line_indexes_by_sku: dict[str, list[int]] = {}
    line_indexes_by_category: dict[str, list[int]] = {}
    for line_index, item in enumerate(cart):
        line_indexes_by_sku.setdefault(item.sku, []).append(line_index)
        line_indexes_by_category.setdefault(item.category, []).append(line_index)
    for unit_index, unit in enumerate(units):
        unit_indexes_by_line[unit.line_index].append(unit_index)

    for promotion in promotions:
        if isinstance(promotion.discount, (BuyXGetYFree, BundlePrice)):
            continue
        for line_index in _matching_line_indexes(
            promotion, line_indexes_by_sku, line_indexes_by_category
        ):
            item = cart[line_index]
            savings = _single_unit_savings(promotion.discount, item.unit_price_cents)
            offers_by_line[line_index].append(
                PromotionOffer(promotion.id, savings * item.quantity, promotion.priority)
            )
            if savings == 0:
                continue
            rank = (-savings, -promotion.priority, promotion.id)
            current = best_by_line[line_index]
            if current is None or rank < current[0]:
                best_by_line[line_index] = (rank, promotion, savings)

    selections = []
    for line_index, best in enumerate(best_by_line):
        if best is None:
            continue
        _, promotion, savings = best
        line_unit_indexes = unit_indexes_by_line[line_index]
        selections.append(
            _Candidate(
                unit_mask=sum(1 << index for index in line_unit_indexes),
                savings_cents=savings * len(line_unit_indexes),
                priority=promotion.priority,
                promotion_id=promotion.id,
                uses=tuple(
                    _CandidateUse(index, "discount", savings)
                    for index in line_unit_indexes
                ),
                exclusive_group=promotion.exclusive_group,
            )
        )
    for offers in offers_by_line:
        offers.sort(
            key=lambda offer: (
                -offer.total_savings_cents,
                -offer.priority,
                offer.promotion_id,
            )
        )
    return tuple(selections), tuple(tuple(offers) for offers in offers_by_line)


def _matching_line_indexes(
    promotion: Promotion,
    line_indexes_by_sku: dict[str, list[int]],
    line_indexes_by_category: dict[str, list[int]],
) -> list[int]:
    if isinstance(promotion.discount, (BuyXGetYFree, BundlePrice)):
        sku = promotion.discount.sku
        category = promotion.discount.category
    else:
        sku = promotion.sku
        category = promotion.category
    if sku is not None:
        return line_indexes_by_sku.get(sku, [])
    if category is not None:
        return line_indexes_by_category.get(category, [])
    return []


def _bxgy_unit_mask(units: tuple[_Unit, ...], rule: BuyXGetYFree) -> int:
    return sum(
        1 << index
        for index, unit in enumerate(units)
        if rule.applies_to(unit.item)
    )


def _select_single_bxgy(
    units: tuple[_Unit, ...], promotion: Promotion
) -> tuple[_Candidate, ...]:
    rule = promotion.discount
    if not isinstance(rule, BuyXGetYFree):
        raise TypeError("promotion must contain a BuyXGetYFree rule")
    eligible_units = sorted(
        (
            index
            for index, unit in enumerate(units)
            if rule.applies_to(unit.item)
        ),
        key=lambda index: (-units[index].item.unit_price_cents, index),
    )
    group_size = rule.buy_quantity + rule.free_quantity
    group_count = len(eligible_units) // group_size
    selections = []
    for group_index in range(group_count):
        start = group_index * group_size
        group = tuple(eligible_units[start : start + group_size])
        free_units = tuple(
            sorted(
                group,
                key=lambda index: (units[index].item.unit_price_cents, index),
            )[: rule.free_quantity]
        )
        free_unit_set = set(free_units)
        buy_units = tuple(index for index in group if index not in free_unit_set)
        uses = tuple(_CandidateUse(index, "buy", 0) for index in buy_units) + tuple(
            _CandidateUse(index, "free", units[index].item.unit_price_cents)
            for index in free_units
        )
        selections.append(
            _Candidate(
                unit_mask=sum(1 << index for index in group),
                savings_cents=sum(use.discount_cents for use in uses),
                priority=promotion.priority,
                promotion_id=promotion.id,
                uses=uses,
                exclusive_group=promotion.exclusive_group,
            )
        )
    return tuple(selections)


def _allocate_bundle_discount(
    group: tuple[int, ...],
    units: tuple[_Unit, ...],
    discount_cents: int,
    subtotal_cents: int,
) -> tuple[tuple[int, int], ...]:
    if discount_cents == 0:
        return tuple((unit_index, 0) for unit_index in group)

    allocations = []
    allocated_total = 0
    for unit_index in group:
        price = units[unit_index].item.unit_price_cents
        numerator = discount_cents * price
        allocated = numerator // subtotal_cents
        remainder = numerator % subtotal_cents
        allocations.append([unit_index, allocated, remainder])
        allocated_total += allocated

    leftover = discount_cents - allocated_total
    allocation_order = sorted(
        range(len(allocations)),
        key=lambda index: (
            -allocations[index][2],
            units[allocations[index][0]].item.sku,
            units[allocations[index][0]].line_index,
            allocations[index][0],
        ),
    )
    for index in allocation_order[:leftover]:
        allocations[index][1] += 1
    return tuple((entry[0], entry[1]) for entry in allocations)


def _single_unit_savings(discount: Discount, unit_price_cents: int) -> int:
    if isinstance(discount, PercentageOff):
        return unit_price_cents * discount.basis_points // 10_000
    return min(discount.amount_cents, unit_price_cents)


def _candidate_sort_key(candidate: _Candidate) -> tuple[int, int, str, int]:
    return (
        -candidate.savings_cents,
        -candidate.priority,
        candidate.promotion_id,
        candidate.unit_mask,
    )


def _selection_signature(candidates: tuple[_Candidate, ...]) -> tuple[tuple[int, str, int], ...]:
    return tuple(
        sorted(
            (-candidate.priority, candidate.promotion_id, candidate.unit_mask)
            for candidate in candidates
        )
    )


def _select_exact(candidates: tuple[_Candidate, ...], unit_count: int) -> tuple[_Candidate, ...]:
    best_single_unit_candidates: dict[int, _Candidate] = {}
    independent = True
    for candidate in candidates:
        if candidate.exclusive_group is not None:
            independent = False
            break
        if candidate.unit_mask & (candidate.unit_mask - 1):
            independent = False
            break
        current = best_single_unit_candidates.get(candidate.unit_mask)
        if current is None or _candidate_sort_key(candidate) < _candidate_sort_key(current):
            best_single_unit_candidates[candidate.unit_mask] = candidate
    if independent:
        return tuple(sorted(best_single_unit_candidates.values(), key=_candidate_sort_key))

    candidates_by_unit: list[list[_Candidate]] = [[] for _ in range(unit_count)]
    for candidate in candidates:
        remaining_units = candidate.unit_mask
        while remaining_units:
            unit_bit = remaining_units & -remaining_units
            unit_index = unit_bit.bit_length() - 1
            candidates_by_unit[unit_index].append(candidate)
            remaining_units ^= unit_bit
    for choices in candidates_by_unit:
        choices.sort(key=_candidate_sort_key)

    exclusive_groups = tuple(
        sorted(
            {
                candidate.exclusive_group
                for candidate in candidates
                if candidate.exclusive_group is not None
            }
        )
    )
    group_indexes = {group: index for index, group in enumerate(exclusive_groups)}
    empty_group_choices = tuple(None for _ in exclusive_groups)
    visited_states = 0

    @lru_cache(maxsize=None)
    def solve(
        available_mask: int, group_choices: tuple[str | None, ...]
    ) -> tuple[int, tuple[_Candidate, ...]]:
        nonlocal visited_states
        if available_mask == 0:
            return 0, ()
        visited_states += 1
        if visited_states > MAX_SEARCH_STATES:
            raise PricingComplexityError(
                f"exact search exceeds {MAX_SEARCH_STATES} states"
            )

        first_unit_bit = available_mask & -available_mask
        first_unit = first_unit_bit.bit_length() - 1
        best_savings, best_selection = solve(
            available_mask ^ first_unit_bit, group_choices
        )

        for candidate in candidates_by_unit[first_unit]:
            if candidate.unit_mask & available_mask != candidate.unit_mask:
                continue
            next_group_choices = group_choices
            if candidate.exclusive_group is not None:
                group_index = group_indexes[candidate.exclusive_group]
                chosen_promotion = group_choices[group_index]
                if chosen_promotion not in (None, candidate.promotion_id):
                    continue
                if chosen_promotion is None:
                    updated_choices = list(group_choices)
                    updated_choices[group_index] = candidate.promotion_id
                    next_group_choices = tuple(updated_choices)
            remainder_savings, remainder_selection = solve(
                available_mask ^ candidate.unit_mask, next_group_choices
            )
            candidate_savings = candidate.savings_cents + remainder_savings
            candidate_selection = remainder_selection + (candidate,)
            if candidate_savings > best_savings or (
                candidate_savings == best_savings
                and _selection_signature(candidate_selection)
                < _selection_signature(best_selection)
            ):
                best_savings = candidate_savings
                best_selection = candidate_selection
        return best_savings, best_selection

    full_mask = (1 << unit_count) - 1
    return solve(full_mask, empty_group_choices)[1]


def _select_greedy(candidates: tuple[_Candidate, ...]) -> tuple[_Candidate, ...]:
    selected = []
    used_units = 0
    exclusive_choices: dict[str, str] = {}
    for candidate in sorted(candidates, key=_candidate_sort_key):
        if candidate.unit_mask & used_units:
            continue
        if candidate.exclusive_group is not None:
            chosen_promotion = exclusive_choices.get(candidate.exclusive_group)
            if chosen_promotion not in (None, candidate.promotion_id):
                continue
            exclusive_choices[candidate.exclusive_group] = candidate.promotion_id
        selected.append(candidate)
        used_units |= candidate.unit_mask
    return tuple(selected)


def _build_quote(
    cart: tuple[CartItem, ...],
    units: tuple[_Unit, ...],
    considered_offers: tuple[tuple[PromotionOffer, ...], ...],
    selected: tuple[_Candidate, ...],
    algorithm: Literal["exact", "greedy"],
) -> Quote:
    line_uses: dict[tuple[int, str, PromotionRole], list[int]] = {}
    selection_uses: dict[tuple[str, int, PromotionRole], list[int]] = {}
    selection_savings: dict[str, int] = {}
    unit_discounts: dict[int, int] = {}

    for candidate in selected:
        selection_savings[candidate.promotion_id] = (
            selection_savings.get(candidate.promotion_id, 0) + candidate.savings_cents
        )
        for use in candidate.uses:
            unit_discounts[use.unit_index] = (
                unit_discounts.get(use.unit_index, 0) + use.discount_cents
            )
            line_index = units[use.unit_index].line_index
            line_key = (line_index, candidate.promotion_id, use.role)
            line_totals = line_uses.setdefault(line_key, [0, 0])
            line_totals[0] += 1
            line_totals[1] += use.discount_cents

            selection_key = (candidate.promotion_id, line_index, use.role)
            selection_totals = selection_uses.setdefault(selection_key, [0, 0])
            selection_totals[0] += 1
            selection_totals[1] += use.discount_cents

    priced_lines = []
    for line_index, item in enumerate(cart):
        allocations = tuple(
            PromotionAllocation(
                promotion_id=promotion_id,
                role=role,
                quantity=totals[0],
                discount_cents=totals[1],
            )
            for (allocation_line, promotion_id, role), totals in sorted(
                line_uses.items(),
                key=lambda entry: (entry[0][0], entry[0][1], entry[0][2]),
            )
            if allocation_line == line_index
        )
        subtotal = item.unit_price_cents * item.quantity
        discount = sum(allocation.discount_cents for allocation in allocations)
        if discount > subtotal:
            raise RuntimeError("pricing invariant violated: discount exceeds line subtotal")
        priced_lines.append(
            PricedLine(
                sku=item.sku,
                category=item.category,
                quantity=item.quantity,
                unit_price_cents=item.unit_price_cents,
                subtotal_cents=subtotal,
                discount_cents=discount,
                total_cents=subtotal - discount,
                applied_promotions=allocations,
                considered_offers=considered_offers[line_index],
                unit_totals_cents=tuple(
                    units[index].item.unit_price_cents
                    - unit_discounts.get(index, 0)
                    for index in range(len(units))
                    if units[index].line_index == line_index
                ),
            )
        )

    selected_promotions = []
    for promotion_id in sorted(selection_savings):
        uses = tuple(
            PromotionUse(
                line_index=line_index,
                role=role,
                quantity=totals[0],
                discount_cents=totals[1],
            )
            for (selected_id, line_index, role), totals in sorted(
                selection_uses.items(),
                key=lambda entry: (entry[0][1], entry[0][2]),
            )
            if selected_id == promotion_id
        )
        selected_promotions.append(
            PromotionSelection(
                promotion_id=promotion_id,
                savings_cents=selection_savings[promotion_id],
                uses=uses,
            )
        )

    subtotal = sum(line.subtotal_cents for line in priced_lines)
    discount = sum(line.discount_cents for line in priced_lines)
    if discount != sum(selection_savings.values()):
        raise RuntimeError("pricing invariant violated: selected savings do not reconcile")
    return Quote(
        subtotal_cents=subtotal,
        discount_cents=discount,
        total_cents=subtotal - discount,
        lines=tuple(priced_lines),
        selected_promotions=tuple(selected_promotions),
        algorithm=algorithm,
    )
