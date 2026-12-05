# Aptos Promotion and Pricing Engine

This branch evolves the greedy baseline into an exact, bounded selector for SKU/category discounts and BXGY offers. It is still an algorithm milestone, not the complete assessment submission.

## Run

Requires Python 3.11 or newer. No third-party packages, Docker, or PostgreSQL are needed for this pure-Python milestone.

```powershell
python -m unittest discover -s tests -v
```

The test suite compares the optimizer with an independent brute-force solver over 100 fixed-seed small cart/rule cases. It also checks promotion- and cart-order stability, split-versus-merged quantities, money invariants, unit exclusivity, and that exact selection is never worse than greedy.

Example:

```python
from pricing_engine import BuyXGetYFree, CartItem, PercentageOff, Promotion, price_cart

quote = price_cart(
    [
        CartItem("shirt-1", "eligible", 2_000),
        CartItem("shirt-2", "eligible", 2_000),
        CartItem("cap", "eligible", 1_000),
    ],
    [
        Promotion("shirt-1-sale", PercentageOff(4_000), sku="shirt-1"),
        Promotion("shirt-2-sale", PercentageOff(4_000), sku="shirt-2"),
        Promotion("buy-two-free-one", BuyXGetYFree(2, 1, category="eligible")),
    ],
)
print(quote.total_cents)
```

## Pricing and selection

Money uses integer cents; percentage values use basis points (`4_000` means 40%). Fixed and percentage discounts target one SKU or category. BXGY selects a group of `buy_quantity + free_quantity` matching units; the cheapest `free_quantity` units in that group are free. Every cart unit can participate in at most one promotion, including as a BXGY purchase unit.

`price_cart` creates valid promotion applications and uses memoized dynamic programming over the remaining cart-unit bitmask to find the maximum total saving. Equal-price solutions are resolved deterministically by promotion priority, ID, and unit positions. The quote includes per-line allocations and selected promotion uses. `price_cart_greedy` is retained as a comparison tool, not as the default algorithm.

Exact promotion selection is combinatorial. The implementation bounds the input to 128 units, 50,000 candidates, 100,000 generated BXGY groups, and 100,000 search states. Exceeding a bound raises `PricingComplexityError`; it does not return a potentially incorrect greedy quote. Percentage discounts are rounded down to whole cents per unit.

## Scope and next work

Included: item fixed/percentage discounts, SKU/category selectors, cheapest-free BXGY, exact versus greedy comparison, deterministic decisions, and a pricing trace.

Not implemented: bundle-price and order-level rules, customer/visit limits, stacking/exclusivity configuration, persistence/versioned replay, HTTP API, service-level concurrency, deployment, or a full 30-line/500-rule latency certification. These need focused designs and tests before the assessment can be considered complete.

See [DESIGN.md](./DESIGN.md) for the current algorithm-phase design draft. The candidate must review and personalize that reasoning before using it as the final assessment design document.
