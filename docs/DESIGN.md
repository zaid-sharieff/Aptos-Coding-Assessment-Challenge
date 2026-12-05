# Design: Promotion and Pricing Engine

> Candidate review required: this document records the current implementation and trade-offs. Personalize the reasoning and ensure it reflects your own understanding before submission.

## Architecture

```text
JSON client
    |
    v
Flask routes, validation, and error mapping
    |
    v
Pricing service ------ Promotion optimizer
    |                         |
    +-----------+-------------+
                v
SQLite: immutable rule versions, quotes,
customer visits, redemptions, and returns
```

The HTTP layer validates JSON and converts it to domain values. The pricing service evaluates customer eligibility, compares order-level alternatives with item-level results, and creates a decision trace. The pure pricing engine selects item, BXGY, and bundle applications. SQLite stores the full request/response and eligibility snapshot needed for replay and returns.

## Pricing model

Money uses integer cents; percentages use basis points. Each physical cart unit is represented by a bit in a candidate-application mask. The exact selector chooses a maximum-saving set of disjoint masks. BXGY consumes all buy and free units; bundles consume the required quantity and discount the bundle's aggregate price difference. A unit cannot be reused.

An exclusive group records which promotion ID was selected for that group. Multiple uses of that same ID are allowed; a different ID in the group is rejected. The exact search considers both unit availability and those group choices. Equal-saving solutions use priority, promotion ID, and unit positions as deterministic tie-breaks.

Order-threshold rules test the original merchandise subtotal and are applied after the selected item/bundle discounts. At most one order-level rule is applied. If an order rule shares an exclusive group with item rules, the service reprices the cart with the conflicting group removed and compares the resulting total. This preserves the best valid combination under the implemented stacking rules.

Bundle-level discounts are allocated proportionally to unit prices. Order-level discounts are allocated proportionally to each unit's remaining price after item discounts. Integer division is followed by largest-remainder cent allocation with stable SKU and quote-position tie-breaks. The API stores per-unit final totals so a return refunds the saved price for the exact returned unit, not a recalculation under later rules.

Exact promotion selection is combinatorial. The engine has explicit bounds on expanded cart units, candidate applications, generated groups, and search states. Crossing a bound returns a structured 422 error; the service never hides it by switching to a greedy or partial result.

## Customer and rule consistency

Each publish operation inserts an immutable JSON rule version and moves the current-version pointer in one `BEGIN IMMEDIATE` transaction. Quotes save the selected version, original cart, response, and the customer-eligibility snapshot. Replay recalculates from those saved facts and verifies that the response is identical.

Only successful redemptions count as visits. The quote checks whether the next redemption would be the specified visit in the current UTC calendar month. Redemption rechecks the count inside its write transaction, so two quotes cannot both claim the same nth visit. The rolling 30-day limit is likewise checked when quoting and rechecked at redemption. Idempotency keys and unique constraints protect repeated or concurrent claims.

Returns require a redeemed quote and explicit line/unit indexes. Returned units and idempotent return requests are written transactionally; a unit cannot be returned twice. This models refund allocation, not payment settlement.

## SQLite and deployment

SQLite is appropriate for the local assessment deployment without PostgreSQL. WAL mode allows readers alongside a writer, while writes remain serialized. `synchronous=NORMAL` improves write throughput while preserving transaction consistency, but a sudden power or operating-system failure may lose the latest committed writes. All workers on one host must share the same database file and volume. This design does not provide multi-host coordination; each replica must not have an independent SQLite file. The Compose service uses a persistent named volume, and the API's rule/quote logic remains independent of Docker. Gunicorn starts one worker per CPU in the container's affinity mask.

## Testing and measured limitations

The standard-library `unittest` suite checks the optimizer, bundle allocation, API contracts, rule-version replay, exact cents, visit and redemption behavior, idempotency, concurrent claims, and partial returns. `scripts/assessment_harness.py` exercises a 30-line cart and 500 active rules, either in-process or against a running HTTP service.

The in-process measurement on the current Windows development environment is 101.2 requests per second with p95 476.49 ms. Recent container runs used WAL `synchronous=NORMAL` and 12 CPU-affinity-sized Gunicorn workers. Results varied: with 32 load-generator clients, throughput ranged from 147.4–196.6 requests per second and p95 from 36.37–91.02 ms; with 12 and 24 clients, results were 198.6 RPS / 56.09 ms and 198.1 RPS / 49.92 ms, respectively. There were no failed requests, but the 200 RPS / p95-under-50-ms target is not consistently met.

## Explicit semantic choices

- The order threshold uses the cart subtotal before all discounts.
- Only one order-level promotion is applied to an order; item promotions can stack unless an exclusivity group prevents it.
- The nth visit is the exact next successful redemption number in the current UTC calendar month.
- The 30-day limit is a rolling UTC interval and is enforced at redemption, not merely at quote time.
- Returns use saved per-unit net prices; no promotion is recalculated when units are returned.
