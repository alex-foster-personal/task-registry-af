from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from task_registry_af.server import RegistryServer


def _http_json(url: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def _cli(db_path: Path, *args: str) -> dict[str, Any]:
    env = {**os.environ, "TASK_REGISTRY_AF_DB": str(db_path)}
    result = subprocess.run(
        [sys.executable, "-m", "task_registry_af.cli", "--json", *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return json.loads(result.stdout)


def _cli_raw(
    db_path: Path, *args: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "TASK_REGISTRY_AF_DB": str(db_path), **(extra_env or {})}
    return subprocess.run(
        [sys.executable, "-m", "task_registry_af.cli", *args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def test_cli_and_http_operate_on_same_real_database(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    server = RegistryServer(("127.0.0.1", 0), db_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        created = _http_json(f"{base_url}/api/v1/tasks", "POST", task_payload)
        shown = _cli(db_path, "task", "show", created["registry_id"])
        assert shown == _http_json(f"{base_url}/api/v1/tasks/{created['registry_id']}")

        observed = _cli(
            db_path,
            "observe",
            created["registry_id"],
            "--status",
            "idle",
            "--cursor",
            "cursor:1",
            "--evidence",
            "example idle evidence",
        )
        assert observed["status"] == "idle"
        assert _http_json(f"{base_url}/api/v1/tasks/{created['registry_id']}")["status"] == "idle"

        receipt = _http_json(
            f"{base_url}/api/v1/tasks/{created['registry_id']}/nudges",
            "POST",
            {
                "automation_run_id": "example-run-1",
                "route": "codex_app_send_message",
                "delivery_status": "accepted",
                "delivery_evidence": "example delivery one",
                "next_check_at": "2030-01-01T13:00:00Z",
            },
        )
        shown_again = _cli(db_path, "task", "show", created["registry_id"])
        assert shown_again["nudge_receipts"][0]["receipt_id"] == receipt["receipt_id"]
        health = _http_json(f"{base_url}/api/v1/health")
        assert health["status"] == "ok"
        assert health["quick_check"] == "ok"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)


def test_http_errors_are_structured(db_path: Path) -> None:
    server = RegistryServer(("127.0.0.1", 0), db_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/api/v1/tasks",
            data=b"{}",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as captured:
            urllib.request.urlopen(request, timeout=30)
        assert captured.value.code == 400
        assert json.load(captured.value)["error"]["code"] == "validation_error"

        unknown_field = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/api/v1/tasks",
            data=json.dumps({"matter_typo": "wrong"}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as captured_unknown:
            urllib.request.urlopen(unknown_field, timeout=30)
        unknown_error = json.load(captured_unknown.value)
        assert captured_unknown.value.code == 400
        assert "unknown fields" in unknown_error["error"]["message"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)


def test_http_rejects_dns_rebinding_and_cross_origin_mutation(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    server = RegistryServer(("127.0.0.1", 0), db_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        rebinding = urllib.request.Request(
            f"{base_url}/api/v1/health",
            headers={"Host": "attacker.example"},
        )
        with pytest.raises(urllib.error.HTTPError) as captured_rebinding:
            urllib.request.urlopen(rebinding, timeout=30)
        assert captured_rebinding.value.code == 400

        cross_origin = urllib.request.Request(
            f"{base_url}/api/v1/tasks",
            data=json.dumps(task_payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Origin": "https://attacker.example"},
        )
        with pytest.raises(urllib.error.HTTPError) as captured_origin:
            urllib.request.urlopen(cross_origin, timeout=30)
        assert captured_origin.value.code == 400
        assert "cross-origin" in json.load(captured_origin.value)["error"]["message"]
        assert _http_json(f"{base_url}/api/v1/tasks") == {"tasks": []}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)


def test_http_can_start_and_recover_stale_writer_before_database_open(db_path: Path) -> None:
    lock_path = db_path.with_name(f"{db_path.name}.writer.lock")
    lock_path.write_text(
        json.dumps(
            {
                "pid": 999_999_999,
                "host": socket.gethostname(),
                "process_start": "unavailable",
                "acquired_at": "2030-01-01T09:00:00Z",
                "token": "stale-http-start",
            }
        ),
        encoding="utf-8",
    )
    server = RegistryServer(("127.0.0.1", 0), db_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert _http_json(f"{base_url}/api/v1/locks/writer")["state"] == "stale"
        recovered = _http_json(
            f"{base_url}/api/v1/locks/writer/recover", "POST", {}
        )
        assert recovered["result"] == "recovered"
        assert _http_json(f"{base_url}/api/v1/health")["status"] == "ok"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)


def test_cli_usage_errors_are_structured_json(db_path: Path) -> None:
    result = _cli_raw(db_path, "--json", "task", "add")

    assert result.returncode != 0
    assert result.stdout == ""
    error = json.loads(result.stderr)
    assert error["error"]["code"] == "validation_error"
    assert "required" in error["error"]["message"]


def test_invalid_port_environment_is_lazy_and_structured(db_path: Path) -> None:
    environment = {"TASK_REGISTRY_AF_PORT": "not-a-port"}

    health = _cli_raw(db_path, "--json", "health", extra_env=environment)
    assert health.returncode == 0
    assert json.loads(health.stdout)["status"] == "ok"
    assert health.stderr == ""

    serve = _cli_raw(db_path, "--json", "serve", extra_env=environment)
    assert serve.returncode != 0
    assert serve.stdout == ""
    error = json.loads(serve.stderr)
    assert error["error"]["code"] == "validation_error"
    assert "TASK_REGISTRY_AF_PORT" in error["error"]["message"]
    assert "Traceback" not in serve.stderr

    for invalid_port in ("-1", "65536"):
        explicit = _cli_raw(
            db_path,
            "--json",
            "serve",
            "--port",
            invalid_port,
        )
        assert explicit.returncode != 0
        assert explicit.stdout == ""
        explicit_error = json.loads(explicit.stderr)
        assert explicit_error["error"]["code"] == "validation_error"
        assert "--port" in explicit_error["error"]["message"]
        assert "Traceback" not in explicit.stderr


def test_malformed_schema_error_is_structured_json(db_path: Path) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE schema_migrations(wrong_column TEXT)")

    result = _cli_raw(db_path, "--json", "health")
    assert result.returncode != 0
    assert result.stdout == ""
    error = json.loads(result.stderr)
    assert error["error"]["code"] == "runtime_error"
    assert "schema manifest mismatch" in error["error"]["message"]
    assert "Traceback" not in result.stderr


def test_server_refuses_non_loopback_bind(db_path: Path) -> None:
    with pytest.raises(ValueError, match="loopback"):
        RegistryServer(("0.0.0.0", 0), db_path)


def test_cli_can_diagnose_and_recover_stale_lock_before_database_open(db_path: Path) -> None:
    lock_path = db_path.with_name(f"{db_path.name}.writer.lock")
    lock_path.write_text(
        json.dumps(
            {
                "pid": 999_999_999,
                "host": socket.gethostname(),
                "process_start": "unavailable",
                "acquired_at": "2030-01-01T09:00:00Z",
                "token": "stale-before-open",
            }
        ),
        encoding="utf-8",
    )

    assert _cli(db_path, "lock", "status")["state"] == "stale"
    assert _cli(db_path, "lock", "recover")["result"] == "recovered"
    assert _cli(db_path, "lock", "recover")["result"] == "absent"


def test_ui_uses_only_parity_http_endpoints(db_path: Path) -> None:
    server = RegistryServer(("127.0.0.1", 0), db_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base_url}/", timeout=30) as response:
            html = response.read().decode("utf-8")
        with urllib.request.urlopen(f"{base_url}/app.js", timeout=30) as response:
            javascript = response.read().decode("utf-8")
        assert "Task binding" in html
        assert "Lifecycle observation" in html
        assert "Nudge receipt" in html
        assert "Source relation" in html
        called = set(re.findall(r"""\bapi\(\s*["`]([^"`]+)["`]""", javascript))
        assert javascript.count("fetch(") == 1
        assert called == {
            "/api/v1/health",
            "/api/v1/tasks",
            "/api/v1/tasks/${registryId}",
            "/api/v1/tasks/${selectedRegistryId}/observations",
            "/api/v1/tasks/${selectedRegistryId}/nudges",
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)


def test_default_database_is_under_the_user_data_directory(tmp_path: Path) -> None:
    env = {key: value for key, value in os.environ.items() if key != "TASK_REGISTRY_AF_DB"}
    env["HOME"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "task_registry_af", "--json", "health"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )

    expected = tmp_path / ".local/share/task-registry-af/registry.sqlite3"
    assert json.loads(result.stdout)["database"] == str(expected.resolve())


def test_server_serves_ipv6_loopback(db_path: Path) -> None:
    try:
        server = RegistryServer(("::1", 0), db_path)
    except OSError:
        pytest.skip("IPv6 loopback is unavailable")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://[::1]:{server.server_address[1]}/api/v1/health"
        assert _http_json(url)["status"] == "ok"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)


def test_unreadable_database_is_structured_json(db_path: Path) -> None:
    db_path.write_bytes(b"this is not a sqlite database\n" * 8)

    result = _cli_raw(db_path, "--json", "health")

    assert result.returncode != 0
    assert result.stdout == ""
    assert json.loads(result.stderr)["error"]["code"] == "runtime_error"


@pytest.mark.parametrize("body", [b"\xff", b"[" * 60_000])
def test_http_rejects_undecodable_json_as_validation_error(db_path: Path, body: bytes) -> None:
    server = RegistryServer(("127.0.0.1", 0), db_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/api/v1/tasks",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as captured:
            urllib.request.urlopen(request, timeout=30)
        assert captured.value.code == 400
        assert json.load(captured.value)["error"]["code"] == "validation_error"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)
