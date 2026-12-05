# Algorithm Design Draft

> This draft describes the implementation and the candidate's stated plan to evolve a simple greedy baseline into a stronger algorithm. The candidate must review, personalize, and own the final design reasoning before submission.

## Component flow

```text
CartItem[] + Promotion[]
          |
          v
  Input validation
          |
          v
 Expand quantities into unit slots
          |
          v
 Generate valid applications
 (single-unit discounts and BXGY groups)
          |
          v
 Exact disjoint-set selection
 (memoized remaining-unit bitmask)
          |
          v
 Quote + per-line allocation + decision trace
```

The current boundary is a pure Python function. It has no database, network service, cache, or shared mutable state. This keeps the algorithm testable independently; service and persistence decisions remain future work.

## Data model and consistency

`CartItem` carries a SKU, category, unit price in cents, and quantity. `Promotion` contains either a fixed/percentage discount scoped to one SKU or category, or a `BuyXGetYFree` rule scoped to one SKU or category. A BXGY application consumes a group of `X + Y` matching units and discounts the cheapest `Y` units in that group.

The optimizer represents each physical item unit by a bit position. A candidate application has a bitmask of all units it consumes and a non-negative saving. The exact selector chooses a maximum-saving set of candidates whose masks are pairwise disjoint. Therefore:

- A unit cannot be discounted twice or counted in two BXGY groups.
- Each line's discount cannot exceed its subtotal.
- Integer cents and per-unit rounding avoid floating-point monetary drift.
- Candidate enumeration and tie-breaking are deterministic for the same input.
- The final quote reconciles selected-promotion savings with line discounts.

## Failure modes and trade-offs

Invalid domain values and duplicate promotion IDs fail during validation. Exact selection is combinatorial, so fixed limits cap expanded units, candidate count, BXGY groups, and memoized search states. Crossing any limit raises `PricingComplexityError`; the engine does not disguise the failure by returning a greedy or partial answer.

Greedy selection is available as a comparison baseline. An adversarial test shows it choosing a 1,000-cent BXGY application instead of two independent 800-cent shirt discounts; exact selection finds the 1,600-cent combination. The exact method costs more and is not yet certified against the assessment's full cart/rule latency target.

## Deliberately left out

This algorithm milestone does not define persistence, quote versioning/replay, customer reservation consistency, an HTTP API, concurrent service behavior, order-level promotions, bundles, configurable stacking, or deployment. Each introduces separate state or allocation semantics that should be added with its own invariants and failure-mode tests rather than folded into this core implicitly.
