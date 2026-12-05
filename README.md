# Aptos Promotion and Pricing Engine

This is the first milestone of the assessment solution: a small, dependency-free pricing core that uses a greedy best-offer choice for independent item lines.

## Run

Requires Python 3.11 or newer. From this directory:

```powershell
python -m unittest discover -s tests -v
```

The engine can also be used from Python:

```python
from pricing_engine import CartItem, FixedAmountOff, Promotion, price_cart

quote = price_cart(
    [CartItem("shirt-1", "shirts", unit_price_cents=2500, quantity=2)],
    [Promotion("shirt-sale", FixedAmountOff(500), category="shirts")],
)
print(quote.total_cents)
```

All monetary values are integer cents. Percentage values use basis points (`2500` means 25%). Each promotion targets exactly one SKU or category. For every cart line, the engine evaluates eligible promotions and chooses the one with the greatest total line savings; ties are broken by higher priority and then promotion ID. The quote includes the alternatives considered and the selected promotion for each line.

## Scope of this milestone

Included: fixed-amount and percentage discounts, SKU/category targeting, greedy best-offer selection, deterministic tie-breaking, and a per-line pricing trace.

Not included yet: cross-line promotions (such as BXGY or bundles), order-level discounts, customer/visit limits, persistence, an HTTP API, load testing, and deployment files. Because this milestone has no cross-line interactions, its per-line choices do not compete for cart items. A later milestone will introduce interacting offers, show the limitation of a greedy choice, and improve the selection algorithm.

This is an incremental development baseline, not the completed assessment submission. The final design document and remaining assessment requirements still need to be completed and reviewed by the candidate.
