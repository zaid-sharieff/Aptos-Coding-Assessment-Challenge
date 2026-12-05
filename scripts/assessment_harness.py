"""HTTP API load check for the 30-line, 500-rule assessment workload."""

from __future__ import annotations

import argparse
import json
import statistics
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from aptos_pricing.app import create_app


def build_workload() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    cart = [
        {
            "sku": f"sku-{index}",
            "category": f"category-{index % 5}",
            "unit_price_cents": 1_000 + index * 37,
            "quantity": 1,
        }
        for index in range(30)
    ]
    promotions = []
    for index in range(500):
        sku_index = index % len(cart)
        if index % 2:
            promotions.append(
                {
                    "id": f"rule-{index:03d}",
                    "type": "percentage_off",
                    "basis_points": 500 + (index % 5) * 500,
                    "sku": f"sku-{sku_index}",
                    "priority": index % 4,
                }
            )
        else:
            promotions.append(
                {
                    "id": f"rule-{index:03d}",
                    "type": "fixed_amount_off",
                    "amount_cents": 100 + (index % 7) * 25,
                    "sku": f"sku-{sku_index}",
                    "priority": index % 4,
                }
            )
    return cart, promotions


def run_load_test(
    request_count: int, workers: int, target_rps: int, base_url: str | None
) -> int:
    cart, promotions = build_workload()
    payload = {"cart": cart}
    if base_url is None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            app = create_app(
                {
                    "TESTING": True,
                    "DATABASE_PATH": str(Path(temporary_directory) / "assessment.db"),
                }
            )
            with app.test_client() as setup_client:
                publish = setup_client.post(
                    "/api/v1/rules/publish", json={"promotions": promotions}
                )
                if publish.status_code != 201:
                    raise RuntimeError(f"Rule publication failed: {publish.get_json()}")

            def send_quote() -> int:
                with app.test_client() as client:
                    response = client.post("/api/v1/quotes", json=payload)
                    response.get_json()
                    return response.status_code

            return _run_requests(request_count, workers, target_rps, send_quote)

    publish_status, _ = _http_post(
        base_url.rstrip("/") + "/api/v1/rules/publish",
        {"promotions": promotions},
    )
    if publish_status != 201:
        raise RuntimeError(f"Rule publication failed with HTTP {publish_status}")

    def send_http_quote() -> int:
        status, _ = _http_post(base_url.rstrip("/") + "/api/v1/quotes", payload)
        return status

    return _run_requests(request_count, workers, target_rps, send_http_quote)


def _run_requests(
    request_count: int,
    workers: int,
    target_rps: int,
    send_quote: Callable[[], int],
) -> int:
    start_time = time.perf_counter()
    latencies: list[float] = []
    statuses: list[int] = []
    result_lock = Lock()

    def send_request(index: int) -> None:
        scheduled = start_time + index / target_rps
        delay = scheduled - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
        request_start = time.perf_counter()
        status = send_quote()
        elapsed = time.perf_counter() - request_start
        with result_lock:
            statuses.append(status)
            latencies.append(elapsed)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(send_request, index)
            for index in range(request_count)
        ]
        for future in futures:
            future.result()
    elapsed_total = time.perf_counter() - start_time

    ordered_latencies = sorted(latencies)
    p95_index = max(0, int(len(ordered_latencies) * 0.95) - 1)
    p95_ms = ordered_latencies[p95_index] * 1_000
    throughput = request_count / elapsed_total
    failed = sum(status != 201 for status in statuses)
    print(f"requests={request_count} workers={workers} target_rps={target_rps}")
    print(f"actual_rps={throughput:.1f} p95_ms={p95_ms:.2f} failed={failed}")
    print(f"mean_ms={statistics.mean(latencies) * 1_000:.2f}")
    if failed or throughput < target_rps or p95_ms >= 50:
        print("RESULT: FAIL (target is 200 requests/second and p95 below 50 ms)")
        return 1
    print("RESULT: PASS")
    return 0


def _http_post(url: str, payload: dict[str, Any]) -> tuple[int, bytes]:
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=1_000)
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--rps", type=int, default=200)
    parser.add_argument(
        "--url",
        help="Send requests over HTTP to a running API instead of using Flask's test client",
    )
    parser.add_argument(
        "--allow-persistent-test-data",
        action="store_true",
        help="Confirm that the target uses a disposable database; the harness publishes rules and creates quotes",
    )
    args = parser.parse_args()
    if args.requests <= 0 or args.workers <= 0 or args.rps <= 0:
        parser.error("--requests, --workers, and --rps must be positive")
    if args.url and not args.allow_persistent_test_data:
        parser.error(
            "--url publishes a benchmark rule set and creates quotes; use a disposable database and pass --allow-persistent-test-data"
        )
    return run_load_test(args.requests, args.workers, args.rps, args.url)


if __name__ == "__main__":
    raise SystemExit(main())
