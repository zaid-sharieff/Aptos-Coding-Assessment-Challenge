"""Flask JSON API for the promotion and pricing engine."""

from __future__ import annotations

import atexit
import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any

from flask import Flask, current_app, g, jsonify, request
from werkzeug.exceptions import BadRequest, UnsupportedMediaType

from .database import SQLiteConnectionCache, connect, initialize_database
from .pricing_engine import CartItem, PricingComplexityError
from .promotion_rules import PromotionDefinition, parse_promotion_definition
from .pricing_service import PricingResult, price_order


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__)
    app.json.sort_keys = False
    app.config.from_mapping(
        DATABASE_PATH=os.environ.get("APTOS_DATABASE_PATH", "instance/pricing.db")
    )
    if test_config is not None:
        app.config.update(test_config)
    if app.config["DATABASE_PATH"] == ":memory:":
        raise ValueError("A file-backed SQLite database is required for request isolation")
    initialize_database(app.config["DATABASE_PATH"])
    connection_cache = SQLiteConnectionCache(app.config["DATABASE_PATH"])
    app.extensions["database_connection_cache"] = connection_cache
    if not app.testing:
        atexit.register(connection_cache.close_all)
    app.extensions["promotion_definition_cache"] = {}
    app.extensions["promotion_definition_cache_lock"] = Lock()

    @app.before_request
    def open_database() -> None:
        if current_app.testing:
            g.database = connect(current_app.config["DATABASE_PATH"])
        else:
            g.database = current_app.extensions["database_connection_cache"].get()

    @app.teardown_appcontext
    def close_database(_error: BaseException | None) -> None:
        database = g.pop("database", None)
        if database is not None:
            if _error is not None or database.in_transaction:
                database.rollback()
            if current_app.testing:
                database.close()

    @app.errorhandler(BadRequest)
    def handle_bad_request(error: BadRequest) -> tuple[Any, int]:
        return _error("invalid_json", error.description, 400)

    @app.errorhandler(UnsupportedMediaType)
    def handle_unsupported_media_type(error: UnsupportedMediaType) -> tuple[Any, int]:
        return _error("unsupported_media_type", error.description, 415)

    @app.errorhandler(404)
    def handle_route_not_found(error: Any) -> tuple[Any, int]:
        return _error("not_found", error.description, 404)

    @app.errorhandler(405)
    def handle_method_not_allowed(error: Any) -> tuple[Any, int]:
        return _error("method_not_allowed", error.description, 405)

    @app.errorhandler(sqlite3.IntegrityError)
    def handle_integrity_error(error: sqlite3.IntegrityError) -> tuple[Any, int]:
        current_app.logger.info("Database constraint rejected request: %s", error)
        return _error("conflict", "The request conflicts with persisted data.", 409)

    @app.errorhandler(sqlite3.OperationalError)
    def handle_database_unavailable(error: sqlite3.OperationalError) -> tuple[Any, int]:
        current_app.logger.error("SQLite operation failed: %s", error)
        return _error("database_unavailable", "The database is temporarily unavailable.", 503)

    @app.get("/health")
    def health() -> tuple[Any, int]:
        g.database.execute("SELECT 1").fetchone()
        return jsonify({"status": "ok"}), 200

    @app.get("/api/v1/rules/current")
    def current_rules() -> tuple[Any, int]:
        version = _current_rule_version()
        return jsonify(
            {
                "version_id": version["version_id"],
                "created_at": version["created_at"],
                "promotions": json.loads(version["rules_json"]),
            }
        ), 200

    @app.get("/api/v1/rules/<int:version_id>")
    def get_rule_version(version_id: int) -> tuple[Any, int]:
        version = g.database.execute(
            """
            SELECT version_id, created_at, rules_json
            FROM rule_versions
            WHERE version_id = ?
            """,
            (version_id,),
        ).fetchone()
        if version is None:
            return _error("rule_version_not_found", "Rule version was not found.", 404)
        return jsonify(
            {
                "version_id": version["version_id"],
                "created_at": version["created_at"],
                "promotions": json.loads(version["rules_json"]),
            }
        ), 200

    @app.post("/api/v1/rules/publish")
    def publish_rules() -> tuple[Any, int]:
        payload = _json_object()
        _check_object_fields(payload, {"promotions"}, "request")
        raw_promotions = payload.get("promotions")
        if not isinstance(raw_promotions, list):
            raise ValueError("'promotions' must be a JSON array")
        definitions = [parse_promotion_definition(value) for value in raw_promotions]
        if len({definition.id for definition in definitions}) != len(definitions):
            raise ValueError("promotion ids must be unique")

        rules_json = json.dumps(raw_promotions, sort_keys=True, separators=(",", ":"))
        connection = g.database
        connection.execute("BEGIN IMMEDIATE")
        try:
            cursor = connection.execute(
                "INSERT INTO rule_versions(created_at, rules_json) VALUES (?, ?)",
                (_now(), rules_json),
            )
            version_id = cursor.lastrowid
            connection.execute(
                """
                INSERT INTO current_rule_version(singleton, version_id) VALUES (1, ?)
                ON CONFLICT(singleton) DO UPDATE SET version_id = excluded.version_id
                """,
                (version_id,),
            )
            connection.commit()
        finally:
            if connection.in_transaction:
                connection.rollback()
        _cache_definitions(version_id, definitions)
        return jsonify(
            {
                "version_id": version_id,
                "promotions": raw_promotions,
                "status": "published",
            }
        ), 201

    @app.post("/api/v1/quotes")
    def create_quote() -> tuple[Any, int]:
        payload = _json_object()
        _check_object_fields(payload, {"customer_id", "cart"}, "request")
        customer_id = payload.get("customer_id")
        if customer_id is not None and (
            not isinstance(customer_id, str) or not customer_id.strip()
        ):
            raise ValueError("'customer_id' must be a non-empty string when provided")
        cart_data = payload.get("cart")
        if not isinstance(cart_data, list):
            raise ValueError("'cart' must be a JSON array")
        if not cart_data:
            raise ValueError("'cart' must contain at least one item")
        items = [_cart_item_from_json(value) for value in cart_data]

        version = _current_rule_version()
        definitions = _definitions_for_version(
            version["version_id"], version["rules_json"]
        )
        quote_id = str(uuid.uuid4())
        created_at = _now()
        evaluation_context = _customer_evaluation_context(customer_id, created_at)
        result = price_order(
            items,
            definitions,
            customer_id=customer_id,
            completed_visits_this_month=evaluation_context["visits_this_month"],
            recently_redeemed_promotion_ids=set(
                evaluation_context["recently_redeemed_promotion_ids"]
            ),
        )
        response_body = _quote_to_json(
            result,
            quote_id=quote_id,
            rule_version_id=version["version_id"],
            created_at=created_at,
            customer_id=customer_id,
        )
        _apply_order_discount(response_body, result)
        canonical_request = {
            "cart": cart_data,
            "customer_id": customer_id,
            "evaluation_context": evaluation_context,
        }
        response_json = json.dumps(response_body, separators=(",", ":"))
        g.database.execute(
            """
            INSERT INTO quotes(
                quote_id, customer_id, rule_version_id, request_json,
                response_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                quote_id,
                customer_id,
                version["version_id"],
                json.dumps(canonical_request, sort_keys=True, separators=(",", ":")),
                response_json,
                created_at,
            ),
        )
        return current_app.response_class(
            response_json, status=201, mimetype="application/json"
        )

    @app.get("/api/v1/quotes/<quote_id>")
    def get_quote(quote_id: str) -> tuple[Any, int]:
        row = g.database.execute(
            "SELECT response_json FROM quotes WHERE quote_id = ?", (quote_id,)
        ).fetchone()
        if row is None:
            return _error("quote_not_found", "Quote was not found.", 404)
        return jsonify(json.loads(row["response_json"])), 200

    @app.post("/api/v1/quotes/<quote_id>/replay")
    def replay_quote(quote_id: str) -> tuple[Any, int]:
        row = g.database.execute(
            """
            SELECT q.request_json, q.response_json, q.rule_version_id, v.rules_json
            FROM quotes AS q
            JOIN rule_versions AS v ON v.version_id = q.rule_version_id
            WHERE q.quote_id = ?
            """,
            (quote_id,),
        ).fetchone()
        if row is None:
            return _error("quote_not_found", "Quote was not found.", 404)

        saved_request = json.loads(row["request_json"])
        items = [_cart_item_from_json(value) for value in saved_request["cart"]]
        definitions = _definitions_for_version(
            row["rule_version_id"], row["rules_json"]
        )
        evaluation_context = saved_request["evaluation_context"]
        result = price_order(
            items,
            definitions,
            customer_id=saved_request["customer_id"],
            completed_visits_this_month=evaluation_context["visits_this_month"],
            recently_redeemed_promotion_ids=set(
                evaluation_context["recently_redeemed_promotion_ids"]
            ),
        )
        recalculated = _quote_to_json(
            result,
            quote_id=quote_id,
            rule_version_id=row["rule_version_id"],
            created_at=json.loads(row["response_json"])["created_at"],
            customer_id=saved_request["customer_id"],
        )
        _apply_order_discount(recalculated, result)
        original = json.loads(row["response_json"])
        if recalculated != original:
            current_app.logger.error("Persisted quote %s did not replay identically", quote_id)
            return _error("replay_mismatch", "Quote replay did not match its saved result.", 500)
        return jsonify({**original, "replayed": True}), 200

    @app.post("/api/v1/redemptions")
    def redeem_quote() -> tuple[Any, int]:
        payload = _json_object()
        _check_object_fields(payload, {"quote_id", "idempotency_key"}, "request")
        quote_id = payload.get("quote_id")
        idempotency_key = payload.get("idempotency_key")
        if not isinstance(quote_id, str) or not quote_id.strip():
            raise ValueError("'quote_id' must be a non-empty string")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("'idempotency_key' must be a non-empty string")

        quote_row = g.database.execute(
            "SELECT customer_id, rule_version_id, response_json FROM quotes WHERE quote_id = ?",
            (quote_id,),
        ).fetchone()
        if quote_row is None:
            return _error("quote_not_found", "Quote was not found.", 404)
        customer_id = quote_row["customer_id"]
        if customer_id is None:
            return _error(
                "customer_required",
                "A customer id is required to redeem a quote.",
                400,
            )

        connection = g.database
        connection.execute("BEGIN IMMEDIATE")
        try:
            prior_request = connection.execute(
                """
                SELECT quote_id, response_json FROM redemption_requests
                WHERE customer_id = ? AND idempotency_key = ?
                """,
                (customer_id, idempotency_key),
            ).fetchone()
            if prior_request is not None:
                if prior_request["quote_id"] != quote_id:
                    return _error(
                        "idempotency_conflict",
                        "The idempotency key was already used for another quote.",
                        409,
                    )
                connection.rollback()
                return jsonify(
                    {**json.loads(prior_request["response_json"]), "idempotent_replay": True}
                ), 200

            existing_quote_redemption = connection.execute(
                "SELECT 1 FROM redemption_requests WHERE quote_id = ?", (quote_id,)
            ).fetchone()
            if existing_quote_redemption is not None:
                return _error("quote_already_redeemed", "Quote was already redeemed.", 409)

            response_body = json.loads(quote_row["response_json"])
            selected_ids = {
                selection["promotion_id"]
                for selection in response_body["selected_promotions"]
            }
            version_row = connection.execute(
                "SELECT rules_json FROM rule_versions WHERE version_id = ?",
                (quote_row["rule_version_id"],),
            ).fetchone()
            definitions = _definitions_for_version(
                quote_row["rule_version_id"], version_row["rules_json"]
            )
            selected_rules = [
                definition for definition in definitions if definition.id in selected_ids
            ]
            now = datetime.now(timezone.utc)
            redeemed_at = now.isoformat()
            rolling_start = (now - timedelta(days=30)).isoformat()
            month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()

            for definition in selected_rules:
                if definition.nth_visit is not None:
                    visit_count = connection.execute(
                        """
                        SELECT COUNT(*) AS count FROM visits
                        WHERE customer_id = ? AND occurred_at >= ? AND occurred_at < ?
                        """,
                        (customer_id, month_start, redeemed_at),
                    ).fetchone()["count"]
                    if visit_count + 1 != definition.nth_visit:
                        return _error(
                            "quote_no_longer_eligible",
                            "The customer's visit count changed; request a new quote.",
                            409,
                        )
                if definition.once_per_customer_30_days:
                    prior_redemption = connection.execute(
                        """
                        SELECT 1 FROM redemptions
                        WHERE customer_id = ? AND promotion_id = ? AND redeemed_at >= ?
                        LIMIT 1
                        """,
                        (customer_id, definition.id, rolling_start),
                    ).fetchone()
                    if prior_redemption is not None:
                        return _error(
                            "quote_no_longer_eligible",
                            "The customer redeemed this promotion within the last 30 days.",
                            409,
                        )

            redemption_response = {
                "quote_id": quote_id,
                "customer_id": customer_id,
                "redeemed_at": redeemed_at,
                "promotion_ids": sorted(selected_ids),
                "status": "redeemed",
            }
            connection.execute(
                """
                INSERT INTO redemption_requests(
                    customer_id, idempotency_key, quote_id, redeemed_at, response_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    customer_id,
                    idempotency_key,
                    quote_id,
                    redeemed_at,
                    json.dumps(redemption_response, sort_keys=True, separators=(",", ":")),
                ),
            )
            for promotion_id in sorted(selected_ids):
                connection.execute(
                    """
                    INSERT INTO redemptions(
                        customer_id, promotion_id, quote_id, idempotency_key, redeemed_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (customer_id, promotion_id, quote_id, idempotency_key, redeemed_at),
                )
            connection.execute(
                "INSERT INTO visits(customer_id, occurred_at, quote_id) VALUES (?, ?, ?)",
                (customer_id, redeemed_at, quote_id),
            )
            connection.commit()
        finally:
            if connection.in_transaction:
                connection.rollback()
        return jsonify(redemption_response), 201

    @app.post("/api/v1/quotes/<quote_id>/returns")
    def return_quote_items(quote_id: str) -> tuple[Any, int]:
        payload = _json_object()
        _check_object_fields(payload, {"idempotency_key", "items"}, "request")
        idempotency_key = payload.get("idempotency_key")
        items_to_return = payload.get("items")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("'idempotency_key' must be a non-empty string")
        if not isinstance(items_to_return, list) or not items_to_return:
            raise ValueError("'items' must be a non-empty JSON array")

        quote_row = g.database.execute(
            "SELECT response_json FROM quotes WHERE quote_id = ?", (quote_id,)
        ).fetchone()
        if quote_row is None:
            return _error("quote_not_found", "Quote was not found.", 404)
        saved_quote = json.loads(quote_row["response_json"])
        requested_units = _parse_return_items(items_to_return, saved_quote["lines"])

        connection = g.database
        connection.execute("BEGIN IMMEDIATE")
        try:
            prior_request = connection.execute(
                """
                SELECT response_json FROM return_requests
                WHERE quote_id = ? AND idempotency_key = ?
                """,
                (quote_id, idempotency_key),
            ).fetchone()
            if prior_request is not None:
                connection.rollback()
                return jsonify(
                    {**json.loads(prior_request["response_json"]), "idempotent_replay": True}
                ), 200
            redeemed = connection.execute(
                "SELECT 1 FROM redemption_requests WHERE quote_id = ?", (quote_id,)
            ).fetchone()
            if redeemed is None:
                return _error("quote_not_redeemed", "Only redeemed quotes can be returned.", 409)

            refund_cents = 0
            for line_index, unit_index in requested_units:
                existing = connection.execute(
                    """
                    SELECT 1 FROM returned_units
                    WHERE quote_id = ? AND line_index = ? AND unit_index = ?
                    """,
                    (quote_id, line_index, unit_index),
                ).fetchone()
                if existing is not None:
                    return _error("unit_already_returned", "A requested unit was already returned.", 409)
                amount = saved_quote["lines"][line_index]["unit_totals_cents"][unit_index]
                refund_cents += amount

            return_response = {
                "quote_id": quote_id,
                "refund_cents": refund_cents,
                "returned_units": [
                    {"line_index": line_index, "unit_index": unit_index}
                    for line_index, unit_index in requested_units
                ],
            }
            for line_index, unit_index in requested_units:
                amount = saved_quote["lines"][line_index]["unit_totals_cents"][unit_index]
                connection.execute(
                    """
                    INSERT INTO returned_units(quote_id, line_index, unit_index, refund_cents)
                    VALUES (?, ?, ?, ?)
                    """,
                    (quote_id, line_index, unit_index, amount),
                )
            connection.execute(
                """
                INSERT INTO return_requests(quote_id, idempotency_key, response_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    quote_id,
                    idempotency_key,
                    json.dumps(return_response, sort_keys=True, separators=(",", ":")),
                    _now(),
                ),
            )
            connection.commit()
        finally:
            if connection.in_transaction:
                connection.rollback()
        return jsonify(return_response), 201

    @app.errorhandler(ValueError)
    def handle_invalid_input(error: ValueError) -> tuple[Any, int]:
        return _error("invalid_request", str(error), 400)

    @app.errorhandler(PricingComplexityError)
    def handle_pricing_complexity(error: PricingComplexityError) -> tuple[Any, int]:
        return _error("pricing_complexity", str(error), 422)

    return app


def _json_object() -> dict[str, Any]:
    if not request.is_json:
        raise UnsupportedMediaType("Content-Type must be application/json")
    payload = request.get_json()
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object")
    return payload


def _check_object_fields(
    payload: dict[str, Any], allowed: set[str], context: str
) -> None:
    unexpected = sorted(set(payload) - allowed)
    if unexpected:
        raise ValueError(f"Unsupported {context} field(s): {', '.join(unexpected)}")


def _cart_item_from_json(value: Any) -> CartItem:
    if not isinstance(value, dict):
        raise ValueError("Each cart item must be a JSON object")
    unexpected = sorted(set(value) - {"sku", "category", "unit_price_cents", "quantity"})
    if unexpected:
        raise ValueError(f"Unsupported cart field(s): {', '.join(unexpected)}")
    return CartItem(
        sku=value.get("sku"),
        category=value.get("category"),
        unit_price_cents=value.get("unit_price_cents"),
        quantity=value.get("quantity", 1),
    )


def _current_rule_version() -> sqlite3.Row:
    row = g.database.execute(
        """
        SELECT v.version_id, v.created_at, v.rules_json
        FROM current_rule_version AS c
        JOIN rule_versions AS v ON v.version_id = c.version_id
        WHERE c.singleton = 1
        """
    ).fetchone()
    if row is None:
        raise RuntimeError("No current rule version is configured")
    return row


def _definitions_for_version(
    version_id: int, rules_json: str
) -> tuple[PromotionDefinition, ...]:
    cache: dict[int, tuple[PromotionDefinition, ...]] = current_app.extensions[
        "promotion_definition_cache"
    ]
    lock: Lock = current_app.extensions["promotion_definition_cache_lock"]
    with lock:
        cached = cache.get(version_id)
    if cached is not None:
        return cached
    definitions = tuple(
        parse_promotion_definition(value) for value in json.loads(rules_json)
    )
    with lock:
        return cache.setdefault(version_id, definitions)


def _cache_definitions(
    version_id: int, definitions: list[PromotionDefinition]
) -> None:
    cache: dict[int, tuple[PromotionDefinition, ...]] = current_app.extensions[
        "promotion_definition_cache"
    ]
    lock: Lock = current_app.extensions["promotion_definition_cache_lock"]
    with lock:
        cache[version_id] = tuple(definitions)


def _customer_evaluation_context(customer_id: str | None, evaluated_at: str) -> dict[str, Any]:
    if customer_id is None:
        return {
            "visits_this_month": 0,
            "recently_redeemed_promotion_ids": [],
        }

    instant = datetime.fromisoformat(evaluated_at)
    month_start = instant.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rolling_start = instant - timedelta(days=30)
    visit_count = g.database.execute(
        """
        SELECT COUNT(*) AS count FROM visits
        WHERE customer_id = ? AND occurred_at >= ? AND occurred_at < ?
        """,
        (customer_id, month_start.isoformat(), evaluated_at),
    ).fetchone()["count"]
    recent_promotions = g.database.execute(
        """
        SELECT DISTINCT promotion_id FROM redemptions
        WHERE customer_id = ? AND redeemed_at >= ?
        ORDER BY promotion_id
        """,
        (customer_id, rolling_start.isoformat()),
    ).fetchall()
    return {
        "visits_this_month": visit_count,
        "recently_redeemed_promotion_ids": [
            row["promotion_id"] for row in recent_promotions
        ],
    }


def _parse_return_items(
    payload: list[Any], quote_lines: list[dict[str, Any]]
) -> list[tuple[int, int]]:
    requested: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for entry in payload:
        if not isinstance(entry, dict):
            raise ValueError("Each returned item must be a JSON object")
        unexpected = sorted(set(entry) - {"line_index", "unit_indexes"})
        if unexpected:
            raise ValueError(f"Unsupported return field(s): {', '.join(unexpected)}")
        line_index = entry.get("line_index")
        unit_indexes = entry.get("unit_indexes")
        if (
            isinstance(line_index, bool)
            or not isinstance(line_index, int)
            or not 0 <= line_index < len(quote_lines)
        ):
            raise ValueError("line_index must refer to a quote line")
        if not isinstance(unit_indexes, list) or not unit_indexes:
            raise ValueError("unit_indexes must be a non-empty JSON array")
        unit_count = len(quote_lines[line_index]["unit_totals_cents"])
        for unit_index in unit_indexes:
            if (
                isinstance(unit_index, bool)
                or not isinstance(unit_index, int)
                or not 0 <= unit_index < unit_count
            ):
                raise ValueError("unit_indexes contains an invalid unit index")
            unit_key = (line_index, unit_index)
            if unit_key in seen:
                raise ValueError("A unit may only be returned once per request")
            seen.add(unit_key)
            requested.append(unit_key)
    return requested


def _quote_to_json(
    result: PricingResult,
    *,
    quote_id: str,
    rule_version_id: int,
    created_at: str,
    customer_id: str | None,
) -> dict[str, Any]:
    quote = result.quote
    return {
        "quote_id": quote_id,
        "customer_id": customer_id,
        "rule_version_id": rule_version_id,
        "created_at": created_at,
        "algorithm": quote.algorithm,
        "subtotal_cents": quote.subtotal_cents,
        "discount_cents": quote.discount_cents,
        "total_cents": quote.total_cents,
        "order_discount_cents": result.order_discount_cents,
        "lines": [
            {
                "sku": line.sku,
                "category": line.category,
                "quantity": line.quantity,
                "unit_price_cents": line.unit_price_cents,
                "subtotal_cents": line.subtotal_cents,
                "discount_cents": line.discount_cents,
                "total_cents": line.total_cents,
                "order_discount_cents": 0,
                "unit_totals_cents": list(line.unit_totals_cents),
                "applied_promotions": [
                    {
                        "promotion_id": allocation.promotion_id,
                        "role": allocation.role,
                        "quantity": allocation.quantity,
                        "discount_cents": allocation.discount_cents,
                    }
                    for allocation in line.applied_promotions
                ],
                "considered_offers": [
                    {
                        "promotion_id": offer.promotion_id,
                        "total_savings_cents": offer.total_savings_cents,
                        "priority": offer.priority,
                    }
                    for offer in line.considered_offers
                ],
            }
            for line in quote.lines
        ],
        "selected_promotions": [
            {
                "promotion_id": selection.promotion_id,
                "savings_cents": selection.savings_cents,
                "uses": [
                    {
                        "line_index": use.line_index,
                        "role": use.role,
                        "quantity": use.quantity,
                        "discount_cents": use.discount_cents,
                    }
                    for use in selection.uses
                ],
            }
            for selection in quote.selected_promotions
        ],
        "promotion_trace": list(result.promotion_trace),
    }


def _apply_order_discount(response_body: dict[str, Any], result: PricingResult) -> None:
    rule = result.order_promotion
    order_discount = result.order_discount_cents
    if rule is None:
        return

    units: list[tuple[int, int, str, int, int]] = []
    total_before_order_discount = 0
    for line_index, line in enumerate(response_body["lines"]):
        for unit_index, amount in enumerate(line["unit_totals_cents"]):
            units.append((line_index, unit_index, line["sku"], amount, 0))
            total_before_order_discount += amount
    if order_discount > total_before_order_discount:
        raise RuntimeError("order discount exceeds the pre-order total")

    allocations: dict[tuple[int, int], int] = {}
    if order_discount and total_before_order_discount:
        remainders = []
        allocated_total = 0
        for line_index, unit_index, sku, amount, _ in units:
            numerator = order_discount * amount
            allocated = numerator // total_before_order_discount
            remainder = numerator % total_before_order_discount
            allocations[(line_index, unit_index)] = allocated
            allocated_total += allocated
            remainders.append((-remainder, sku, line_index, unit_index))
        leftover = order_discount - allocated_total
        for _, _, line_index, unit_index in sorted(remainders)[:leftover]:
            allocations[(line_index, unit_index)] += 1

    uses = []
    for line_index, line in enumerate(response_body["lines"]):
        order_line_discount = sum(
            allocations.get((line_index, unit_index), 0)
            for unit_index in range(line["quantity"])
        )
        if order_line_discount:
            line["applied_promotions"].append(
                {
                    "promotion_id": rule.id,
                    "role": "order_discount",
                    "quantity": line["quantity"],
                    "discount_cents": order_line_discount,
                }
            )
            uses.append(
                {
                    "line_index": line_index,
                    "role": "order_discount",
                    "quantity": line["quantity"],
                    "discount_cents": order_line_discount,
                }
            )
        line["order_discount_cents"] = order_line_discount
        line["unit_totals_cents"] = [
            amount - allocations.get((line_index, unit_index), 0)
            for unit_index, amount in enumerate(line["unit_totals_cents"])
        ]
        line["discount_cents"] += order_line_discount
        line["total_cents"] = sum(line["unit_totals_cents"])
        line["applied_promotions"].sort(
            key=lambda allocation: (allocation["promotion_id"], allocation["role"])
        )

    response_body["discount_cents"] += order_discount
    response_body["total_cents"] -= order_discount
    response_body["selected_promotions"].append(
        {
            "promotion_id": rule.id,
            "savings_cents": order_discount,
            "uses": uses,
        }
    )
    response_body["selected_promotions"].sort(
        key=lambda selection: selection["promotion_id"]
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _error(code: str, message: str, status: int) -> tuple[Any, int]:
    return jsonify({"error": {"code": code, "message": message}}), status


if __name__ == "__main__":
    create_app().run()
