"""Run unit, containerized HTTP, and assessment performance checks."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


HEALTH_TIMEOUT_SECONDS = 120


def _docker_command(root: Path) -> tuple[str, dict[str, str]]:
    environment = os.environ.copy()
    docker = shutil.which("docker")
    if docker is None:
        candidates = []
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(
                Path(local_app_data)
                / "Programs"
                / "DockerDesktop"
                / "resources"
                / "bin"
                / "docker.exe"
            )
        program_files = os.environ.get("ProgramFiles")
        if program_files:
            candidates.append(
                Path(program_files)
                / "Docker"
                / "Docker"
                / "resources"
                / "bin"
                / "docker.exe"
            )
        docker_path = next((path for path in candidates if path.is_file()), None)
        if docker_path is None:
            raise RuntimeError(
                "Docker CLI was not found. Start Docker Desktop and ensure its CLI is installed."
            )
        docker = str(docker_path)

    docker_directory = str(Path(docker).resolve().parent)
    environment["PATH"] = docker_directory + os.pathsep + environment.get("PATH", "")
    version = subprocess.run(
        [docker, "version"],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if version.returncode != 0:
        details = version.stderr.strip() or version.stdout.strip()
        raise RuntimeError(
            "Docker Engine is unavailable. Start Docker Desktop and retry."
            + (f"\n{details}" if details else "")
        )
    return docker, environment


def _request_json(
    base_url: str, method: str, path: str, body: dict[str, object] | None = None
) -> tuple[int, dict[str, object] | None]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {} if body is None else {"Content-Type": "application/json"}
    request = Request(
        base_url + path,
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=5) as response:
            status = response.status
            content = response.read()
    except HTTPError as error:
        status = error.code
        content = error.read()
    return status, json.loads(content) if content else None


def _wait_for_api(base_url: str, container_name: str) -> None:
    deadline = time.monotonic() + HEALTH_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            status, health = _request_json(base_url, "GET", "/health")
        except (ConnectionError, URLError, TimeoutError):
            time.sleep(0.25)
            continue
        if status == 200 and health == {"status": "ok"}:
            print("Container health check: PASS")
            return
        time.sleep(0.25)
    raise RuntimeError(
        f"Container {container_name} did not become healthy within "
        f"{HEALTH_TIMEOUT_SECONDS} seconds."
    )


def _expect(
    label: str,
    status: int,
    expected_status: int,
    body: dict[str, object] | None,
    condition: bool,
) -> None:
    if status != expected_status or not condition:
        raise RuntimeError(
            f"{label} failed: HTTP {status}, response={body!r}"
        )
    print(f"{label}: PASS")


def _check_http_workflow(base_url: str) -> None:
    status, published = _request_json(
        base_url,
        "POST",
        "/api/v1/rules/publish",
        {
            "promotions": [
                {
                    "id": "container-smoke-sale",
                    "type": "percentage_off",
                    "basis_points": 2_500,
                    "sku": "item",
                }
            ]
        },
    )
    _expect(
        "Rule publication",
        status,
        201,
        published,
        published is not None and isinstance(published.get("version_id"), int),
    )

    status, quote = _request_json(
        base_url,
        "POST",
        "/api/v1/quotes",
        {
            "customer_id": "container-check-customer",
            "cart": [
                {
                    "sku": "item",
                    "category": "general",
                    "unit_price_cents": 1_000,
                    "quantity": 2,
                }
            ],
        },
    )
    _expect(
        "Quote",
        status,
        201,
        quote,
        quote is not None
        and quote.get("discount_cents") == 500
        and quote.get("total_cents") == 1_500,
    )
    if quote is None:
        raise RuntimeError("Quote endpoint returned no JSON response")
    quote_id = quote["quote_id"]
    if not isinstance(quote_id, str):
        raise RuntimeError("Quote response did not contain a string quote_id")

    status, saved_quote = _request_json(
        base_url, "GET", f"/api/v1/quotes/{quote_id}"
    )
    _expect(
        "Quote retrieval",
        status,
        200,
        saved_quote,
        saved_quote is not None and saved_quote.get("total_cents") == 1_500,
    )

    status, replay = _request_json(
        base_url, "POST", f"/api/v1/quotes/{quote_id}/replay"
    )
    _expect(
        "Quote replay",
        status,
        200,
        replay,
        replay is not None
        and replay.get("replayed") is True
        and replay.get("discount_cents") == 500,
    )

    redemption_request = {
        "quote_id": quote_id,
        "idempotency_key": "container-check-redemption",
    }
    status, redemption = _request_json(
        base_url, "POST", "/api/v1/redemptions", redemption_request
    )
    _expect(
        "Redemption",
        status,
        201,
        redemption,
        redemption is not None and redemption.get("status") == "redeemed",
    )
    status, redemption_replay = _request_json(
        base_url, "POST", "/api/v1/redemptions", redemption_request
    )
    _expect(
        "Idempotent redemption",
        status,
        200,
        redemption_replay,
        redemption_replay is not None
        and redemption_replay.get("idempotent_replay") is True,
    )

    return_request = {
        "idempotency_key": "container-check-return",
        "items": [{"line_index": 0, "unit_indexes": [0]}],
    }
    return_path = f"/api/v1/quotes/{quote_id}/returns"
    status, returned = _request_json(
        base_url, "POST", return_path, return_request
    )
    _expect(
        "Partial return",
        status,
        201,
        returned,
        returned is not None and returned.get("refund_cents") == 750,
    )
    status, return_replay = _request_json(
        base_url, "POST", return_path, return_request
    )
    _expect(
        "Idempotent return",
        status,
        200,
        return_replay,
        return_replay is not None
        and return_replay.get("idempotent_replay") is True,
    )


def _available_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    print("== Unit tests ==")
    unit_tests = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=root,
        check=False,
    )
    if unit_tests.returncode != 0:
        return unit_tests.returncode

    docker, environment = _docker_command(root)
    print("\n== Build Docker image ==")
    build = subprocess.run(
        [docker, "compose", "build", "api"],
        cwd=root,
        env=environment,
        check=False,
    )
    if build.returncode != 0:
        return build.returncode

    port = _available_port()
    base_url = f"http://127.0.0.1:{port}"
    container_name = f"aptos-check-{uuid.uuid4().hex[:12]}"
    print("\n== Start isolated API container ==")
    start = subprocess.run(
        [
            docker,
            "compose",
            "run",
            "--detach",
            "--rm",
            "--no-deps",
            "--name",
            container_name,
            "--publish",
            f"127.0.0.1:{port}:8000",
            "--env",
            "APTOS_DATABASE_PATH=/tmp/pricing.db",
            "api",
        ],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if start.returncode != 0:
        details = start.stderr.strip() or start.stdout.strip()
        print(f"Failed to start container: {details}", file=sys.stderr)
        return start.returncode

    try:
        print(f"Started container {container_name}")
        _wait_for_api(base_url, container_name)
        print("\n== HTTP functional checks ==")
        _check_http_workflow(base_url)

        print("\n== Assessment performance harness ==")
        performance = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.assessment_harness",
                "--url",
                base_url,
                "--allow-persistent-test-data",
            ],
            cwd=root,
            env=environment,
            check=False,
        )
        if performance.returncode != 0:
            print("Container checks completed with a performance-target failure.")
            return performance.returncode
        print("All container checks passed.")
        return 0
    finally:
        cleanup = subprocess.run(
            [docker, "stop", container_name],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        if cleanup.returncode != 0:
            details = cleanup.stderr.strip() or cleanup.stdout.strip()
            print(
                f"Could not stop temporary container {container_name}: {details}",
                file=sys.stderr,
            )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as error:
        print(f"Container checks failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error
