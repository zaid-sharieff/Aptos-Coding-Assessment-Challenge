# Aptos Promotion and Pricing Engine

This project implements the Aptos P3 promotion engine as a Flask JSON API backed by SQLite. It has no frontend and does not require PostgreSQL. Rule evaluation stays in Python; SQLite stores immutable rule versions, quotes, visits, redemptions, and returns.

## Project layout

```text
aptos_pricing/   Application package: API, persistence, rules, and pricing
tests/           Unit and API tests
scripts/         Assessment load test and combined Docker checks
docs/            Architecture and design notes
Dockerfile       Container image definition
compose.yaml     Local API service and persistent database volume
wsgi.py          Gunicorn application entry point
```

## Run locally on Windows

Requires Python 3.11 or newer.

```powershell
python -m pip install -r requirements.txt
waitress-serve --listen=127.0.0.1:8080 --call aptos_pricing.app:create_app
```

The API listens at `http://127.0.0.1:8080`. The default database is `instance/pricing.db`; set `APTOS_DATABASE_PATH` to choose another file. Do not use an independent database file per worker.

## Tests and performance harness

```powershell
python -m unittest discover -s tests -v
python -m scripts.assessment_harness
python -m scripts.container_checks
```

`scripts.container_checks` runs the unit suite, builds the Docker image, starts an isolated container with a temporary database, checks the API over HTTP, and runs the performance harness. Docker Desktop must be running. The temporary container is removed when checks finish; no Docker SDK or additional Python package is required.

The harness schedules the 30-line/500-rule workload at 200 requests per second and reports achieved throughput and p95 latency. It exits unsuccessfully if the target is missed. To test a separately running server, pass its base URL:

```powershell
python -m scripts.assessment_harness --url http://127.0.0.1:8000 --allow-persistent-test-data
```

The HTTP mode publishes a 500-rule benchmark version and creates quotes. Use it only against a disposable database; the explicit flag prevents accidental mutation of a working database.

Production requests reuse a SQLite connection per thread to avoid per-request connection setup and close overhead. In a 50-quote local profile, total profiled time fell from 1.03 seconds to 0.524 seconds after this change. Three subsequent container runs achieved 199.5 RPS / 30.68 ms p95, 169.8 / 34.63 ms, and 199.5 / 46.47 ms, with no failed requests. **Latency passed, but throughput did not reach 200 RPS, so overall performance compliance is not claimed.**

## API

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/health` | Check API and database availability |
| `GET` | `/api/v1/rules/current` | Read the currently published rule set |
| `GET` | `/api/v1/rules/<version_id>` | Read an immutable historical rule set |
| `POST` | `/api/v1/rules/publish` | Validate and atomically publish a new rule set |
| `POST` | `/api/v1/quotes` | Price a cart and save the quote |
| `GET` | `/api/v1/quotes/<quote_id>` | Read a saved quote |
| `POST` | `/api/v1/quotes/<quote_id>/replay` | Recalculate with the quote's original rules and saved customer context |
| `POST` | `/api/v1/redemptions` | Redeem a quote using an idempotency key |
| `POST` | `/api/v1/quotes/<quote_id>/returns` | Return specific units from a redeemed quote |

Example rule publication (PowerShell):

```powershell
@'
{"promotions":[{"id":"shirt-sale","type":"percentage_off","basis_points":2500,"sku":"shirt"}]}
'@ | curl.exe -X POST http://127.0.0.1:8080/api/v1/rules/publish `
  -H "Content-Type: application/json" --data-binary "@-"
```

Example quote:

```powershell
@'
{"customer_id":"customer-1","cart":[{"sku":"shirt","category":"clothing","unit_price_cents":2000,"quantity":2}]}
'@ | curl.exe -X POST http://127.0.0.1:8080/api/v1/quotes `
  -H "Content-Type: application/json" --data-binary "@-"
```

All amounts are integer cents. Percentage values are basis points (`2500` is 25%). Invalid JSON/rules/cart data return structured 4xx errors; an exact-search complexity limit returns 422 rather than a greedy or partial result.

## Promotion rules and decisions

Rule JSON is published as a complete set. Supported `type` values:

- `percentage_off`: `basis_points` and exactly one of `sku` or `category`.
- `fixed_amount_off`: `amount_cents` and exactly one of `sku` or `category`.
- `buy_x_get_y_free`: `buy_quantity`, `free_quantity`, and exactly one of `sku` or `category`; the cheapest free units are discounted.
- `bundle_price`: `quantity` (at least two), `bundle_price_cents`, and exactly one of `sku` or `category`. Each matching group is priced at the bundle amount.
- `order_threshold`: `minimum_subtotal_cents`, `discount_type` (`percentage_off` or `fixed_amount_off`), and the corresponding discount value.

Rules may also specify an integer `priority`, an `exclusive_group`, an exact `nth_visit`, or `once_per_customer_30_days: true`.

The optimizer chooses the maximum valid saving. Priority and promotion ID break equal-saving ties; priority does not override a larger saving. An exclusivity group allows multiple uses of the same promotion but prevents a different promotion in that group from applying anywhere else in the order. The order-threshold rule uses the original cart subtotal for its threshold, applies after item/bundle discounts, and at most one order-level rule is applied per order. An order-level rule in an exclusivity group is compared against item-rule alternatives from that same group.

Bundle savings are allocated proportionally to unit prices in integer cents. Order-level savings are allocated proportionally to each unit's post-item-discount price. Largest remainders receive leftover cents, with SKU and then quote position used for deterministic ties. The quote stores final per-unit totals; partial returns must identify unit indexes and refund those saved amounts rather than reprice against current rules.

Visit counts use successful quote redemptions in the current UTC calendar month. An `nth_visit` promotion applies only when the quoted purchase would be exactly that visit; redemption rechecks the count to reject stale quotes. The 30-day rule uses a rolling UTC window and is also rechecked transactionally at redemption.

Each quote contains a promotion trace with applied/rejected status and a reason. Quotes are pinned to an immutable rule version and customer-eligibility snapshot, so replay is stable after later rule publications.

## Storage and deployment

SQLite uses WAL mode, `synchronous=NORMAL`, foreign keys, a busy timeout, and transactional redemption. `NORMAL` preserves transaction consistency but may lose the latest committed writes after sudden power or operating-system failure. `BEGIN IMMEDIATE` plus unique constraints protects competing redemption and return requests. This is a **single-host** design: all workers must use the same SQLite file on a local shared volume. SQLite is not a distributed database, and separate per-replica files do not coordinate state.

Docker Compose runs one API service with a Gunicorn worker per CPU available to the container and a persistent named database volume:

```powershell
docker compose up --build
```

The Compose setup does not require a separate database container. On Windows without Docker, run Waitress locally and use the same API and automated tests.

## Known limits and next steps

- SQLite is single-host; writes are serialized. `synchronous=NORMAL` can lose the latest committed writes after sudden power or OS failure.
- Exact search has explicit complexity limits; exceeding them returns 422 rather than a partial or greedy result.
- The 200 RPS target has not been met consistently on the development laptop. With another week, I would benchmark from a separate load-generator host, profile under repeatable CPU limits, then decide whether a server database or further pricing-path optimization is justified.

## Design note

See [DESIGN.md](./docs/DESIGN.md) for the architecture, algorithmic trade-offs, consistency rules, and measured limitations. The candidate should review and personalize that explanation before submission.
