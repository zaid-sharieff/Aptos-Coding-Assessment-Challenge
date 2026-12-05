import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from aptos_pricing.app import create_app
from aptos_pricing.database import connect


class PricingApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = str(Path(self.temporary_directory.name) / "pricing.db")
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE_PATH": self.database_path,
            }
        )
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_health_endpoint_checks_database(self) -> None:
        response = self.client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "ok"})

    def test_production_app_reuses_a_database_connection_per_thread(self) -> None:
        production_app = create_app(
            {"DATABASE_PATH": str(Path(self.temporary_directory.name) / "production.db")}
        )
        connection_cache = production_app.extensions["database_connection_cache"]
        try:
            with patch("aptos_pricing.database.connect", wraps=connect) as connect_spy:
                with production_app.test_client() as client:
                    self.assertEqual(client.get("/health").status_code, 200)
                    self.assertEqual(client.get("/health").status_code, 200)
                main_thread_connection = connection_cache.get()
                self.assertIs(main_thread_connection, connection_cache.get())
                self.assertEqual(connect_spy.call_count, 1)

            barrier = Barrier(2)

            def get_connection_id() -> int:
                connection = connection_cache.get()
                barrier.wait(timeout=5)
                return id(connection)

            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(get_connection_id) for _ in range(2)]
                connection_ids = [future.result() for future in futures]
            self.assertEqual(len(set(connection_ids)), 2)
        finally:
            connection_cache.close_all()

    def test_publish_quote_retrieve_and_replay_use_pinned_rule_version(self) -> None:
        published = self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "shirt-sale",
                        "type": "percentage_off",
                        "basis_points": 2_500,
                        "sku": "shirt",
                    }
                ]
            },
        )
        self.assertEqual(published.status_code, 201)
        version_id = published.get_json()["version_id"]
        history = self.client.get(f"/api/v1/rules/{version_id}")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.get_json()["version_id"], version_id)

        quote_response = self.client.post(
            "/api/v1/quotes",
            json={
                "customer_id": "customer-1",
                "cart": [
                    {
                        "sku": "shirt",
                        "category": "clothing",
                        "unit_price_cents": 2_000,
                        "quantity": 2,
                    }
                ],
            },
        )
        self.assertEqual(quote_response.status_code, 201)
        quote = quote_response.get_json()
        self.assertEqual(quote["rule_version_id"], version_id)
        self.assertEqual(quote["discount_cents"], 1_000)
        self.assertEqual(quote["total_cents"], 3_000)

        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "shirt-sale",
                        "type": "fixed_amount_off",
                        "amount_cents": 100,
                        "sku": "shirt",
                    }
                ]
            },
        )

        restarted_app = create_app(
            {
                "TESTING": True,
                "DATABASE_PATH": self.database_path,
            }
        )
        with restarted_app.test_client() as restarted_client:
            saved = restarted_client.get(f"/api/v1/quotes/{quote['quote_id']}")
            replay = restarted_client.post(
                f"/api/v1/quotes/{quote['quote_id']}/replay"
            )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json()["rule_version_id"], version_id)
        self.assertEqual(replay.get_json()["discount_cents"], 1_000)
        self.assertTrue(replay.get_json()["replayed"])
        self.assertEqual(
            {key: value for key, value in replay.get_json().items() if key != "replayed"},
            saved.get_json(),
        )

    def test_invalid_rule_and_missing_json_have_structured_errors(self) -> None:
        before = self.client.get("/api/v1/rules/current").get_json()["version_id"]
        invalid_rule = self.client.post(
            "/api/v1/rules/publish",
            json={"promotions": [{"id": "unknown", "type": "mystery"}]},
        )
        missing_json = self.client.post("/api/v1/quotes", data="not json")
        after = self.client.get("/api/v1/rules/current").get_json()["version_id"]

        self.assertEqual(invalid_rule.status_code, 400)
        self.assertEqual(invalid_rule.get_json()["error"]["code"], "invalid_request")
        self.assertEqual(before, after)
        self.assertEqual(missing_json.status_code, 415)
        self.assertEqual(
            missing_json.get_json()["error"]["code"],
            "unsupported_media_type",
        )

    def test_quote_input_errors_are_reported_as_client_errors(self) -> None:
        response = self.client.post(
            "/api/v1/quotes",
            json={
                "cart": [
                    {
                        "sku": "shirt",
                        "category": "clothing",
                        "unit_price_cents": -1,
                    }
                ]
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "invalid_request")

        unknown_request_field = self.client.post(
            "/api/v1/quotes",
            json={
                "cart": [
                    {
                        "sku": "shirt",
                        "category": "clothing",
                        "unit_price_cents": 1_000,
                    }
                ],
                "unexpected": True,
            },
        )
        unknown_cart_field = self.client.post(
            "/api/v1/quotes",
            json={
                "cart": [
                    {
                        "sku": "shirt",
                        "category": "clothing",
                        "unit_price_cents": 1_000,
                        "unknown": "value",
                    }
                ]
            },
        )
        self.assertEqual(unknown_request_field.status_code, 400)
        self.assertEqual(unknown_cart_field.status_code, 400)

    def test_unknown_quote_returns_not_found(self) -> None:
        response = self.client.get("/api/v1/quotes/not-a-quote")
        route_response = self.client.get("/missing")
        method_response = self.client.post("/health", json={})

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"]["code"], "quote_not_found")
        self.assertEqual(route_response.get_json()["error"]["code"], "not_found")
        self.assertEqual(method_response.get_json()["error"]["code"], "method_not_allowed")

    def test_order_threshold_discount_is_allocated_in_integer_cents(self) -> None:
        publish = self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "order-ten-percent",
                        "type": "order_threshold",
                        "minimum_subtotal_cents": 5_000,
                        "discount_type": "percentage_off",
                        "basis_points": 1_000,
                    }
                ]
            },
        )
        self.assertEqual(publish.status_code, 201)

        quote = self.client.post(
            "/api/v1/quotes",
            json={
                "cart": [
                    {
                        "sku": "a",
                        "category": "general",
                        "unit_price_cents": 3_000,
                    },
                    {
                        "sku": "b",
                        "category": "general",
                        "unit_price_cents": 3_000,
                    },
                ]
            },
        )
        body = quote.get_json()

        self.assertEqual(quote.status_code, 201)
        self.assertEqual(body["discount_cents"], 600)
        self.assertEqual(body["total_cents"], 5_400)
        self.assertEqual(
            [line["order_discount_cents"] for line in body["lines"]],
            [300, 300],
        )
        self.assertEqual(
            [line["unit_totals_cents"] for line in body["lines"]],
            [[2_700], [2_700]],
        )
        self.assertEqual(body["promotion_trace"][0]["status"], "applied")

    def test_order_discount_remainder_uses_stable_sku_tie_break(self) -> None:
        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "one-cent",
                        "type": "order_threshold",
                        "minimum_subtotal_cents": 0,
                        "discount_type": "fixed_amount_off",
                        "amount_cents": 1,
                    }
                ]
            },
        )
        response = self.client.post(
            "/api/v1/quotes",
            json={
                "cart": [
                    {"sku": "b", "category": "general", "unit_price_cents": 1},
                    {"sku": "a", "category": "general", "unit_price_cents": 1},
                    {"sku": "c", "category": "general", "unit_price_cents": 1},
                ]
            },
        )
        lines_by_sku = {
            line["sku"]: line for line in response.get_json()["lines"]
        }

        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            {sku: line["order_discount_cents"] for sku, line in lines_by_sku.items()},
            {"a": 1, "b": 0, "c": 0},
        )

    def test_order_threshold_uses_original_subtotal_and_post_item_total(self) -> None:
        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "item-sale",
                        "type": "fixed_amount_off",
                        "amount_cents": 2_500,
                        "sku": "a",
                    },
                    {
                        "id": "order-sale",
                        "type": "order_threshold",
                        "minimum_subtotal_cents": 9_000,
                        "discount_type": "percentage_off",
                        "basis_points": 1_000,
                    },
                ]
            },
        )
        response = self.client.post(
            "/api/v1/quotes",
            json={
                "cart": [
                    {"sku": "a", "category": "general", "unit_price_cents": 5_000},
                    {"sku": "b", "category": "general", "unit_price_cents": 5_000},
                ]
            },
        )
        body = response.get_json()

        self.assertEqual(body["subtotal_cents"], 10_000)
        self.assertEqual(body["discount_cents"], 3_250)
        self.assertEqual(body["order_discount_cents"], 750)
        self.assertEqual(body["total_cents"], 6_750)

    def test_order_promotion_competes_with_same_group_item_promotion(self) -> None:
        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "item-deal",
                        "type": "percentage_off",
                        "basis_points": 10_000,
                        "sku": "a",
                        "exclusive_group": "campaign",
                    },
                    {
                        "id": "order-deal",
                        "type": "order_threshold",
                        "minimum_subtotal_cents": 0,
                        "discount_type": "fixed_amount_off",
                        "amount_cents": 1_200,
                        "exclusive_group": "campaign",
                    },
                ]
            },
        )
        response = self.client.post(
            "/api/v1/quotes",
            json={
                "cart": [
                    {"sku": "a", "category": "general", "unit_price_cents": 1_000},
                    {"sku": "b", "category": "general", "unit_price_cents": 1_000},
                ]
            },
        )
        body = response.get_json()
        trace = {entry["promotion_id"]: entry for entry in body["promotion_trace"]}

        self.assertEqual(body["discount_cents"], 1_200)
        self.assertEqual(
            {entry["promotion_id"] for entry in body["selected_promotions"]},
            {"order-deal"},
        )
        self.assertEqual(trace["item-deal"]["reason"], "exclusive_group_winner")
        self.assertEqual(trace["item-deal"]["winning_promotion_id"], "order-deal")

    def test_api_trace_explains_exclusive_group_rejection(self) -> None:
        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "half-a",
                        "type": "percentage_off",
                        "basis_points": 5_000,
                        "sku": "a",
                        "exclusive_group": "one-campaign",
                    },
                    {
                        "id": "free-b",
                        "type": "percentage_off",
                        "basis_points": 10_000,
                        "sku": "b",
                        "exclusive_group": "one-campaign",
                    },
                ]
            },
        )
        response = self.client.post(
            "/api/v1/quotes",
            json={
                "cart": [
                    {"sku": "a", "category": "general", "unit_price_cents": 1_000},
                    {"sku": "b", "category": "general", "unit_price_cents": 1_000},
                ]
            },
        )
        body = response.get_json()
        trace = {entry["promotion_id"]: entry for entry in body["promotion_trace"]}

        self.assertEqual(response.status_code, 201)
        self.assertEqual(trace["free-b"]["status"], "applied")
        self.assertEqual(trace["half-a"]["status"], "rejected")
        self.assertEqual(trace["half-a"]["reason"], "exclusive_group_winner")
        self.assertEqual(trace["half-a"]["winning_promotion_id"], "free-b")

    def test_api_supports_bundle_price_rule(self) -> None:
        publish = self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "bundle",
                        "type": "bundle_price",
                        "quantity": 2,
                        "bundle_price_cents": 1_000,
                        "category": "bundle",
                    }
                ]
            },
        )
        self.assertEqual(publish.status_code, 201)
        quote = self.client.post(
            "/api/v1/quotes",
            json={
                "cart": [
                    {"sku": "a", "category": "bundle", "unit_price_cents": 300},
                    {"sku": "b", "category": "bundle", "unit_price_cents": 900},
                ]
            },
        )
        body = quote.get_json()

        self.assertEqual(quote.status_code, 201)
        self.assertEqual(body["discount_cents"], 200)
        self.assertEqual(body["total_cents"], 1_000)
        self.assertEqual(
            [line["applied_promotions"][0]["role"] for line in body["lines"]],
            ["bundle", "bundle"],
        )

    def test_nth_visit_rule_uses_successfully_redeemed_visits(self) -> None:
        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "second-visit",
                        "type": "percentage_off",
                        "basis_points": 5_000,
                        "sku": "item",
                        "nth_visit": 2,
                    }
                ]
            },
        )
        cart = {
            "customer_id": "customer-visit",
            "cart": [
                {
                    "sku": "item",
                    "category": "general",
                    "unit_price_cents": 1_000,
                }
            ],
        }

        first_quote = self.client.post("/api/v1/quotes", json=cart).get_json()
        self.assertEqual(first_quote["discount_cents"], 0)
        self.assertEqual(
            first_quote["promotion_trace"][0]["reason"],
            "nth_visit_not_met",
        )
        first_redemption = self.client.post(
            "/api/v1/redemptions",
            json={
                "quote_id": first_quote["quote_id"],
                "idempotency_key": "visit-1",
            },
        )
        replayed_redemption = self.client.post(
            "/api/v1/redemptions",
            json={
                "quote_id": first_quote["quote_id"],
                "idempotency_key": "visit-1",
            },
        )
        self.assertEqual(first_redemption.status_code, 201)
        self.assertEqual(replayed_redemption.status_code, 200)
        self.assertTrue(replayed_redemption.get_json()["idempotent_replay"])

        second_quote = self.client.post("/api/v1/quotes", json=cart).get_json()
        self.assertEqual(second_quote["discount_cents"], 500)
        redeemed = self.client.post(
            "/api/v1/redemptions",
            json={
                "quote_id": second_quote["quote_id"],
                "idempotency_key": "visit-2",
            },
        )
        self.assertEqual(redeemed.status_code, 201)

        third_quote = self.client.post("/api/v1/quotes", json=cart).get_json()
        self.assertEqual(third_quote["discount_cents"], 0)
        self.assertEqual(
            third_quote["promotion_trace"][0]["reason"],
            "nth_visit_not_met",
        )

    def test_stale_nth_visit_quote_cannot_be_redeemed_twice(self) -> None:
        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "first-visit",
                        "type": "fixed_amount_off",
                        "amount_cents": 100,
                        "sku": "item",
                        "nth_visit": 1,
                    }
                ]
            },
        )
        cart = {
            "customer_id": "customer-first-visit",
            "cart": [
                {
                    "sku": "item",
                    "category": "general",
                    "unit_price_cents": 1_000,
                }
            ],
        }
        quotes = [
            self.client.post("/api/v1/quotes", json=cart).get_json()
            for _ in range(2)
        ]
        self.assertEqual([quote["discount_cents"] for quote in quotes], [100, 100])
        first = self.client.post(
            "/api/v1/redemptions",
            json={"quote_id": quotes[0]["quote_id"], "idempotency_key": "nth-1"},
        )
        stale = self.client.post(
            "/api/v1/redemptions",
            json={"quote_id": quotes[1]["quote_id"], "idempotency_key": "nth-2"},
        )

        self.assertEqual(first.status_code, 201)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.get_json()["error"]["code"], "quote_no_longer_eligible")

    def test_redemption_records_multiple_selected_promotions(self) -> None:
        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "sale-a",
                        "type": "fixed_amount_off",
                        "amount_cents": 100,
                        "sku": "a",
                    },
                    {
                        "id": "sale-b",
                        "type": "fixed_amount_off",
                        "amount_cents": 100,
                        "sku": "b",
                    },
                ]
            },
        )
        quote = self.client.post(
            "/api/v1/quotes",
            json={
                "customer_id": "customer-multi",
                "cart": [
                    {"sku": "a", "category": "general", "unit_price_cents": 1_000},
                    {"sku": "b", "category": "general", "unit_price_cents": 1_000},
                ],
            },
        ).get_json()

        redeemed = self.client.post(
            "/api/v1/redemptions",
            json={
                "quote_id": quote["quote_id"],
                "idempotency_key": "multi-claim",
            },
        )

        self.assertEqual(redeemed.status_code, 201)
        self.assertEqual(redeemed.get_json()["promotion_ids"], ["sale-a", "sale-b"])

    def test_thirty_day_redemption_limit_is_checked_when_quoting(self) -> None:
        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "limited-sale",
                        "type": "fixed_amount_off",
                        "amount_cents": 250,
                        "sku": "item",
                        "once_per_customer_30_days": True,
                    }
                ]
            },
        )
        cart = {
            "customer_id": "customer-limited",
            "cart": [
                {
                    "sku": "item",
                    "category": "general",
                    "unit_price_cents": 1_000,
                }
            ],
        }
        first_quote = self.client.post("/api/v1/quotes", json=cart).get_json()
        self.assertEqual(first_quote["discount_cents"], 250)
        redeemed = self.client.post(
            "/api/v1/redemptions",
            json={
                "quote_id": first_quote["quote_id"],
                "idempotency_key": "limited-1",
            },
        )
        self.assertEqual(redeemed.status_code, 201)
        replay = self.client.post(
            f"/api/v1/quotes/{first_quote['quote_id']}/replay"
        )
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json()["discount_cents"], 250)

        next_quote = self.client.post("/api/v1/quotes", json=cart).get_json()
        self.assertEqual(next_quote["discount_cents"], 0)
        self.assertEqual(
            next_quote["promotion_trace"][0]["reason"],
            "redeemed_within_30_days",
        )

    def test_concurrent_redemptions_allow_only_one_limited_promotion_claim(self) -> None:
        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "once-sale",
                        "type": "fixed_amount_off",
                        "amount_cents": 100,
                        "sku": "item",
                        "once_per_customer_30_days": True,
                    }
                ]
            },
        )
        cart = {
            "customer_id": "customer-concurrent",
            "cart": [
                {
                    "sku": "item",
                    "category": "general",
                    "unit_price_cents": 1_000,
                }
            ],
        }
        quote_ids = [
            self.client.post("/api/v1/quotes", json=cart).get_json()["quote_id"]
            for _ in range(2)
        ]

        def redeem(index: int) -> int:
            with self.app.test_client() as client:
                response = client.post(
                    "/api/v1/redemptions",
                    json={
                        "quote_id": quote_ids[index],
                        "idempotency_key": f"claim-{index}",
                    },
                )
                return response.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(pool.map(redeem, range(2)))

        self.assertEqual(statuses, [201, 409])

    def test_partial_return_uses_saved_unit_price_and_is_idempotent(self) -> None:
        self.client.post(
            "/api/v1/rules/publish",
            json={
                "promotions": [
                    {
                        "id": "half-order",
                        "type": "order_threshold",
                        "minimum_subtotal_cents": 0,
                        "discount_type": "percentage_off",
                        "basis_points": 5_000,
                    }
                ]
            },
        )
        quote = self.client.post(
            "/api/v1/quotes",
            json={
                "customer_id": "customer-return",
                "cart": [
                    {
                        "sku": "item",
                        "category": "general",
                        "unit_price_cents": 1_000,
                        "quantity": 2,
                    }
                ],
            },
        ).get_json()
        self.client.post(
            "/api/v1/redemptions",
            json={"quote_id": quote["quote_id"], "idempotency_key": "redeem-return"},
        )

        request_body = {
            "idempotency_key": "return-1",
            "items": [{"line_index": 0, "unit_indexes": [0]}],
        }
        first_return = self.client.post(
            f"/api/v1/quotes/{quote['quote_id']}/returns",
            json=request_body,
        )
        replay = self.client.post(
            f"/api/v1/quotes/{quote['quote_id']}/returns",
            json=request_body,
        )
        duplicate_unit = self.client.post(
            f"/api/v1/quotes/{quote['quote_id']}/returns",
            json={
                "idempotency_key": "return-2",
                "items": [{"line_index": 0, "unit_indexes": [0]}],
            },
        )

        self.assertEqual(first_return.status_code, 201)
        self.assertEqual(first_return.get_json()["refund_cents"], 500)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.get_json()["idempotent_replay"])
        self.assertEqual(duplicate_unit.status_code, 409)


if __name__ == "__main__":
    unittest.main()
