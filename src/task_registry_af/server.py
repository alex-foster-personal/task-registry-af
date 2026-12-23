from __future__ import annotations

import ipaddress
import json
import mimetypes
import socket
import sqlite3
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import CFG
from .errors import NotFoundError, RegistryError, ValidationError
from .store import RegistryStore
from .writer_lock import WriterLock

STATIC_ROOT = Path(__file__).with_name("apps_static")


def validate_loopback_host(host: str) -> None:
    if host == "localhost":
        return
    try:
        address = ipaddress.ip_address(host)
    except ValueError as error:
        raise ValueError("HTTP host must be localhost or a loopback IP address") from error
    if not address.is_loopback:
        raise ValueError("HTTP host must be localhost or a loopback IP address")


class RegistryServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], database_path: Path) -> None:
        validate_loopback_host(address[0])
        self.database_path = database_path.expanduser().resolve()
        self.writer_lock = WriterLock.for_database(self.database_path)
        self._store: RegistryStore | None = None
        self._store_init_lock = threading.Lock()
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, RegistryRequestHandler)

    @property
    def store(self) -> RegistryStore:
        if self._store is not None:
            return self._store
        with self._store_init_lock:
            if self._store is None:
                self._store = RegistryStore(self.database_path)
        return self._store


class RegistryRequestHandler(BaseHTTPRequestHandler):
    server: RegistryServer

    def log_message(self, format_string: str, *arguments: object) -> None:
        print(
            f"task-registry http: {self.address_string()} {format_string % arguments}",
            file=sys.stderr,
        )

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'",
        )
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, status: HTTPStatus, payload: Any) -> None:
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, error: Exception) -> None:
        if isinstance(error, ValidationError):
            status = HTTPStatus.BAD_REQUEST
        elif isinstance(error, NotFoundError):
            status = HTTPStatus.NOT_FOUND
        elif isinstance(error, RegistryError):
            status = HTTPStatus.CONFLICT
        else:
            status = HTTPStatus.INTERNAL_SERVER_ERROR
        code = error.code if isinstance(error, RegistryError) else "internal_error"
        message = str(error) if isinstance(error, RegistryError) else "internal server error"
        if not isinstance(error, RegistryError):
            print(f"task-registry internal error: {error!r}", file=sys.stderr)
        self._send_json(status, {"error": {"code": code, "message": message}})

    def _read_json(self) -> dict[str, Any]:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise ValidationError("Content-Type must be application/json")
        length_value = self.headers.get("Content-Length")
        if length_value is None:
            raise ValidationError("Content-Length is required")
        try:
            length = int(length_value)
        except ValueError as error:
            raise ValidationError("Content-Length must be an integer") from error
        if length < 0 or length > CFG.max_request_bytes:
            raise ValidationError(f"request body must be at most {CFG.max_request_bytes} bytes")
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError) as error:
            raise ValidationError("request body must contain valid JSON") from error
        if not isinstance(payload, dict):
            raise ValidationError("request JSON must be an object")
        return payload

    def _validate_request_origin(self) -> None:
        host_header = self.headers.get("Host")
        if host_header is None:
            raise ValidationError("Host header is required")
        parsed_host = urlparse(f"//{host_header}")
        if parsed_host.hostname is None or parsed_host.username is not None:
            raise ValidationError("Host header must name a loopback address")
        try:
            validate_loopback_host(parsed_host.hostname)
        except ValueError as error:
            raise ValidationError("Host header must name a loopback address") from error

        origin = self.headers.get("Origin")
        if origin is None:
            return
        parsed_origin = urlparse(origin)
        if parsed_origin.scheme != "http" or parsed_origin.netloc.lower() != host_header.lower():
            raise ValidationError("cross-origin browser requests are not allowed")

    def _send_static(self, asset_name: str) -> None:
        allowed = {"index.html", "app.js", "styles.css"}
        if asset_name not in allowed:
            raise NotFoundError(f"static asset not found: {asset_name}")
        path = STATIC_ROOT / asset_name
        if not path.is_file():
            raise RuntimeError(f"required static asset is missing: {path}")
        body = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        try:
            self._validate_request_origin()
            if parsed.path == "/":
                self._send_static("index.html")
                return
            if parsed.path in {"/app.js", "/styles.css"}:
                self._send_static(parsed.path.removeprefix("/"))
                return
            if parsed.path == "/api/v1/health":
                self._send_json(HTTPStatus.OK, self.server.store.health())
                return
            if parsed.path == "/api/v1/tasks":
                query = parse_qs(parsed.query, keep_blank_values=True)
                unknown = set(query) - {"status"}
                if unknown:
                    raise ValidationError(f"unknown query parameters: {sorted(unknown)}")
                status = query.get("status", [None])[0]
                self._send_json(
                    HTTPStatus.OK, {"tasks": self.server.store.list_tasks(status)}
                )
                return
            if parsed.path == "/api/v1/locks/writer":
                self._send_json(HTTPStatus.OK, self.server.writer_lock.status())
                return
            prefix = "/api/v1/tasks/"
            if parsed.path.startswith(prefix) and "/" not in parsed.path[len(prefix) :]:
                registry_id = parsed.path[len(prefix) :]
                self._send_json(HTTPStatus.OK, self.server.store.get_task(registry_id))
                return
            raise NotFoundError(f"route not found: {parsed.path}")
        except (RegistryError, RuntimeError, OSError, ValueError, sqlite3.Error) as error:
            self._send_error(error)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            self._validate_request_origin()
            if parsed.query:
                raise ValidationError("POST routes do not accept query parameters")
            if parsed.path == "/api/v1/tasks":
                created = self.server.store.create_task(self._read_json())
                self._send_json(HTTPStatus.CREATED, created)
                return
            if parsed.path == "/api/v1/locks/writer/recover":
                payload = self._read_json()
                if payload:
                    raise ValidationError("writer lock recovery body must be an empty object")
                recovered = self.server.writer_lock.recover()
                self._send_json(HTTPStatus.OK, recovered)
                return
            prefix = "/api/v1/tasks/"
            if parsed.path.startswith(prefix):
                remainder = parsed.path[len(prefix) :]
                parts = remainder.split("/")
                if len(parts) == 2 and parts[1] == "observations":
                    observation = self.server.store.record_observation(parts[0], self._read_json())
                    self._send_json(HTTPStatus.CREATED, observation)
                    return
                if len(parts) == 2 and parts[1] == "nudges":
                    receipt = self.server.store.record_nudge(parts[0], self._read_json())
                    status = HTTPStatus.OK if receipt["replayed"] else HTTPStatus.CREATED
                    self._send_json(status, receipt)
                    return
            raise NotFoundError(f"route not found: {parsed.path}")
        except (RegistryError, RuntimeError, OSError, ValueError, sqlite3.Error) as error:
            self._send_error(error)

    def do_OPTIONS(self) -> None:
        self._send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"error": {"code": "method_not_allowed", "message": "CORS is not enabled"}},
        )
