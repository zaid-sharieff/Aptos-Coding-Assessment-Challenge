# Design: Promotion and Pricing Engine

> Review and personalize this design rationale before submission.

## Components and data model

```text
HTTP client -> Flask API/validation -> pricing service -> bounded exact selector
                     |                     |                  |
                     +-- per-thread SQLite connections -------+
                                           |
                  rule_versions/current_rule_version
                  quotes, visits, redemptions,
                  redemption_requests, returned_units, return_requests
```

`aptos_pricing` separates HTTP handling, persistence, rule parsing, orchestration, and the pure pricing engine. `scripts` contains the load harness and combined Docker checks; `tests` covers domain and API invariants. A quote stores its cart, response, customer eligibility snapshot, and immutable rule-version ID. Redemptions and returns use separate idempotency records and uniqueness constraints. Returned-unit rows store the exact refund amount from the saved quote.

Money is integer cents and rates are basis points. The engine represents physical units as bits and selects a maximum-saving set of non-overlapping applications. It compares normal discounts, buy-X-get-Y-free, bundles, exclusivity, and order thresholds; stable tie-breaks keep results deterministic. Greedy selection remains only as a test comparison: it is fast but can miss the global best price. Search limits return 422 instead of silently degrading to greedy.

## Consistency and failure handling

Rule publication inserts an immutable version and updates the current-version pointer in one `BEGIN IMMEDIATE` transaction. Quotes pin that version and their eligibility snapshot, so replay is stable after later publications. Redemption rechecks visit and rolling 30-day limits inside its write transaction. Unique keys make repeated requests idempotent; competing claims cannot both win. Partial returns require a redeemed quote and cannot refund one unit twice.

SQLite WAL permits concurrent readers but still serializes writes. Each production thread reuses its own SQLite connection; teardown rolls back any unfinished transaction, and connections close at process exit. Tests retain per-request connections to keep test databases isolated. WAL `synchronous=NORMAL` preserves consistency but a sudden OS/power failure can lose the latest committed writes. This is a single-host design, not multi-replica coordination.

| Failure | Handling |
|---|---|
| Invalid JSON, rules, or cart | Structured 4xx response; no rule version is published |
| Exact-search work limit exceeded | Structured 422; no partial or greedy quote |
| Duplicate/conflicting redemption or return | Transaction/unique constraint; conflict response or idempotent replay |
| SQLite unavailable or busy | 5-second busy timeout, then explicit 503 |
| Stale customer eligibility | Rechecked transactionally at redemption |
| Sudden host failure under NORMAL | SQLite remains consistent; newest commits may be lost |

## Performance experiments and limitations

The assessment workload is a 30-line cart with 500 active rules, targeting 200 RPS and p95 below 50 ms. Increasing Gunicorn workers alone did not solve it: earlier 4–16-worker runs ranged about 87–138 RPS, and 16 workers produced failures. Switching WAL to `synchronous=NORMAL` improved the best observed throughput, but repeated container runs varied and did not reliably meet both thresholds.

A 50-quote cProfile identified repeated SQLite connection setup/close as avoidable overhead: `Connection.close()` accounted for 0.248 seconds of a 1.03-second profile. After adding per-thread reuse, the same-sized profile took 0.524 seconds and no per-request connection closes remained. This improved the measured local quote path without changing pricing results. Three subsequent container runs measured 199.5 RPS / 30.68 ms p95, 169.8 / 34.63 ms, and 199.5 / 46.47 ms, with no failed requests. Latency passed, throughput did not consistently reach 200 RPS. The host and load generator share the laptop's 6-core/12-thread CPU, so contention may contribute; this has not been isolated from SQLite's serialized writes. The RTX 3050 is not used by this Python/SQLite workload.

## Deliberately left out

Payment settlement, authentication/rate limiting, distributed database coordination, and a frontend are outside this assessment implementation. Performance compliance is not claimed. With another week, I would benchmark from a separate load-generator host, profile the optimized Docker service under repeatable CPU limits, then decide whether SQLite remains adequate or a server database is justified.
