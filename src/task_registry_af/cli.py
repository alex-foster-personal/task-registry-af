from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn, TextIO

from .config import CFG, parse_port
from .errors import RegistryError, ValidationError
from .server import RegistryServer, validate_loopback_host
from .store import DELIVERY_STATUSES, ROUTES, STATUSES, RegistryStore
from .writer_lock import WriterLock


class RegistryArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValidationError(message)


def _parser() -> RegistryArgumentParser:
    parser = RegistryArgumentParser(
        prog="task-registry-af",
        description="Local Codex task identity and lifecycle registry",
    )
    parser.add_argument("--db", type=Path, default=CFG.database_path)
    parser.add_argument("--json", action="store_true", help="Emit compact JSON")
    commands = parser.add_subparsers(
        dest="command", required=True, parser_class=RegistryArgumentParser
    )

    commands.add_parser("init", help="Create or verify the database schema")
    commands.add_parser("health", help="Verify SQLite integrity and lock state")

    task = commands.add_parser("task", help="Create, list, or show task bindings")
    task_commands = task.add_subparsers(
        dest="task_command", required=True, parser_class=RegistryArgumentParser
    )
    add = task_commands.add_parser("add", help="Register one exact Codex task")
    add.add_argument("--matter", required=True)
    add.add_argument("--host", required=True)
    add.add_argument("--task-id", required=True)
    add.add_argument("--cwd", required=True)
    add.add_argument("--status", choices=sorted(STATUSES), required=True)
    add.add_argument("--expected-stop", required=True)
    add.add_argument("--source-harness")
    add.add_argument("--source-host")
    add.add_argument("--source-task-id")
    add.add_argument("--source-relation", choices=("delegated_from", "successor"))
    task_list = task_commands.add_parser("list", help="List registered tasks")
    task_list.add_argument("--status", choices=sorted(STATUSES))
    show = task_commands.add_parser("show", help="Read a task and its evidence history")
    show.add_argument("registry_id")

    observe = commands.add_parser("observe", help="Append a lifecycle observation")
    observe.add_argument("registry_id")
    observe.add_argument("--status", choices=sorted(STATUSES), required=True)
    observe.add_argument("--cursor", required=True)
    observe.add_argument("--evidence", required=True)
    observe.add_argument("--observed-at")

    nudge = commands.add_parser("nudge", help="Record an already-attempted nudge")
    nudge_commands = nudge.add_subparsers(
        dest="nudge_command", required=True, parser_class=RegistryArgumentParser
    )
    record = nudge_commands.add_parser("record", help="Record delivery evidence")
    record.add_argument("registry_id")
    record.add_argument("--automation-run", required=True)
    record.add_argument("--route", choices=sorted(ROUTES), required=True)
    record.add_argument("--delivery-status", choices=sorted(DELIVERY_STATUSES), required=True)
    record.add_argument("--delivery-evidence", required=True)
    record.add_argument("--cursor-after")
    record.add_argument("--next-check", required=True)
    record.add_argument("--sent-at")

    lock = commands.add_parser("lock", help="Inspect or recover the writer lock")
    lock_commands = lock.add_subparsers(
        dest="lock_command", required=True, parser_class=RegistryArgumentParser
    )
    lock_commands.add_parser("status", help="Inspect the writer lock")
    lock_commands.add_parser("recover", help="Remove only a proven stale same-host lock")

    serve = commands.add_parser("serve", help="Serve the loopback HTTP API and UI")
    serve.add_argument("--host")
    serve.add_argument("--port", type=lambda value: parse_port(value, "--port"))
    return parser


def _task_payload(arguments: argparse.Namespace) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "matter_id": arguments.matter,
        "harness": "codex",
        "host": arguments.host,
        "task_id": arguments.task_id,
        "cwd": arguments.cwd,
        "status": arguments.status,
        "expected_stop": arguments.expected_stop,
    }
    if arguments.source_harness is not None:
        payload["source_harness"] = arguments.source_harness
    if arguments.source_host is not None:
        payload["source_host"] = arguments.source_host
    if arguments.source_task_id is not None:
        payload["source_task_id"] = arguments.source_task_id
    if arguments.source_relation is not None:
        payload["source_relation"] = arguments.source_relation
    return payload


def _run(arguments: argparse.Namespace) -> Any:
    database_path = arguments.db
    if arguments.command == "lock":
        writer_lock = WriterLock.for_database(database_path.expanduser().resolve())
        if arguments.lock_command == "status":
            return writer_lock.status()
        if arguments.lock_command == "recover":
            return writer_lock.recover()
        raise AssertionError(f"unhandled lock command: {arguments.lock_command}")

    if arguments.command == "serve":
        host = arguments.host if arguments.host is not None else CFG.host
        port = arguments.port if arguments.port is not None else CFG.server_port()
        validate_loopback_host(host)
        server = RegistryServer((host, port), database_path)
        url_host = f"[{host}]" if ":" in host else host
        url = f"http://{url_host}:{server.server_address[1]}"
        print(
            json.dumps({"status": "serving", "url": url, "database": str(database_path)}),
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return {"status": "stopped", "url": url}
        finally:
            server.server_close()

    store = RegistryStore(database_path)
    if arguments.command == "init":
        return store.health()
    if arguments.command == "health":
        return store.health()
    if arguments.command == "task":
        if arguments.task_command == "add":
            return store.create_task(_task_payload(arguments))
        if arguments.task_command == "list":
            return {"tasks": store.list_tasks(arguments.status)}
        if arguments.task_command == "show":
            return store.get_task(arguments.registry_id)
        raise AssertionError(f"unhandled task command: {arguments.task_command}")
    if arguments.command == "observe":
        payload = {
            "status": arguments.status,
            "lifecycle_cursor": arguments.cursor,
            "evidence": arguments.evidence,
        }
        if arguments.observed_at is not None:
            payload["observed_at"] = arguments.observed_at
        return store.record_observation(arguments.registry_id, payload)
    if arguments.command == "nudge":
        if arguments.nudge_command != "record":
            raise AssertionError(f"unhandled nudge command: {arguments.nudge_command}")
        payload = {
            "automation_run_id": arguments.automation_run,
            "route": arguments.route,
            "delivery_status": arguments.delivery_status,
            "delivery_evidence": arguments.delivery_evidence,
            "next_check_at": arguments.next_check,
        }
        if arguments.cursor_after is not None:
            payload["lifecycle_cursor_after"] = arguments.cursor_after
        if arguments.sent_at is not None:
            payload["sent_at"] = arguments.sent_at
        return store.record_nudge(arguments.registry_id, payload)
    raise AssertionError(f"unhandled command: {arguments.command}")


def _emit(value: Any, compact: bool, output: TextIO = sys.stdout) -> None:
    indent = None if compact else 2
    print(json.dumps(value, indent=indent, sort_keys=True), file=output)


def main(argv: Sequence[str] | None = None) -> int:
    raw_arguments = list(argv) if argv is not None else sys.argv[1:]
    compact = "--json" in raw_arguments
    try:
        parser = _parser()
        arguments = parser.parse_args(raw_arguments)
        result = _run(arguments)
    except (RegistryError, RuntimeError, ValueError, OSError, sqlite3.Error) as error:
        code = error.code if isinstance(error, RegistryError) else "runtime_error"
        _emit({"error": {"code": code, "message": str(error)}}, compact, sys.stderr)
        return 1
    if result is not None:
        _emit(result, arguments.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
