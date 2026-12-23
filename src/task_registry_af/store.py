from __future__ import annotations

import os
import re
import sqlite3
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .errors import ConflictError, NotFoundError, ValidationError
from .writer_lock import WriterLock

SCHEMA_VERSION = 5
HARNESS = "codex"
STATUSES = {
    "setting_up",
    "active",
    "idle",
    "blocked",
    "needs_user",
    "not_loaded",
    "system_error",
    "completed",
    "failed",
    "cancelled",
}
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
ROUTES = {"codex_app_send_message"}
DELIVERY_STATUSES = {"accepted", "rejected", "unknown"}
SOURCE_RELATIONS = {"delegated_from", "successor"}
WINDOWS_ABSOLUTE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
TASK_FIELDS = {
    "matter_id",
    "harness",
    "host",
    "task_id",
    "cwd",
    "status",
    "expected_stop",
    "source_harness",
    "source_host",
    "source_task_id",
    "source_relation",
}
OBSERVATION_FIELDS = {
    "status",
    "lifecycle_cursor",
    "evidence",
    "observed_at",
}
NUDGE_FIELDS = {
    "automation_run_id",
    "route",
    "delivery_status",
    "delivery_evidence",
    "lifecycle_cursor_after",
    "next_check_at",
    "sent_at",
}

SCHEMA_SQL = """
CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE tasks (
    registry_id TEXT PRIMARY KEY,
    matter_id TEXT NOT NULL,
    harness TEXT NOT NULL CHECK (harness = 'codex'),
    host TEXT NOT NULL,
    task_id TEXT NOT NULL,
    cwd TEXT NOT NULL,
    source_harness TEXT,
    source_host TEXT,
    source_task_id TEXT,
    source_relation TEXT CHECK (
        source_relation IN ('delegated_from', 'successor')
    ),
    status TEXT NOT NULL CHECK (
        status IN (
            'setting_up', 'active', 'idle', 'blocked', 'needs_user',
            'not_loaded', 'system_error', 'completed', 'failed', 'cancelled'
        )
    ),
    expected_stop TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (harness, host, task_id),
    FOREIGN KEY (source_harness, source_host, source_task_id)
        REFERENCES tasks(harness, host, task_id),
    CHECK (
        (source_harness IS NULL AND source_host IS NULL AND source_task_id IS NULL
            AND source_relation IS NULL)
        OR
        (source_harness IS NOT NULL AND source_host IS NOT NULL
            AND source_task_id IS NOT NULL AND source_relation IS NOT NULL)
    )
);

CREATE UNIQUE INDEX one_active_task_per_matter
ON tasks (matter_id)
WHERE status NOT IN ('completed', 'failed', 'cancelled');

CREATE TABLE lifecycle_observations (
    observation_id TEXT PRIMARY KEY,
    registry_id TEXT NOT NULL REFERENCES tasks(registry_id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (
        status IN (
            'setting_up', 'active', 'idle', 'blocked', 'needs_user',
            'not_loaded', 'system_error', 'completed', 'failed', 'cancelled'
        )
    ),
    lifecycle_cursor TEXT NOT NULL,
    evidence TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (registry_id, lifecycle_cursor)
);

CREATE TABLE nudge_receipts (
    receipt_id TEXT PRIMARY KEY,
    registry_id TEXT NOT NULL REFERENCES tasks(registry_id) ON DELETE CASCADE,
    automation_run_id TEXT NOT NULL,
    route TEXT NOT NULL CHECK (route = 'codex_app_send_message'),
    delivery_status TEXT NOT NULL CHECK (
        delivery_status IN ('accepted', 'rejected', 'unknown')
    ),
    delivery_evidence TEXT NOT NULL,
    lifecycle_cursor_after TEXT,
    next_check_at TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (registry_id, automation_run_id)
);

CREATE TRIGGER tasks_require_successor_insert
BEFORE INSERT ON tasks
WHEN EXISTS (SELECT 1 FROM tasks WHERE matter_id = NEW.matter_id)
 AND (NEW.source_relation IS NULL OR NEW.source_relation != 'successor')
BEGIN
    SELECT RAISE(ABORT, 'existing matter requires successor lineage');
END;

CREATE TRIGGER tasks_validate_successor_insert
BEFORE INSERT ON tasks
WHEN NEW.source_relation = 'successor'
 AND NOT EXISTS (
    SELECT 1 FROM tasks AS source
    WHERE source.harness = NEW.source_harness
      AND source.host = NEW.source_host
      AND source.task_id = NEW.source_task_id
      AND source.matter_id = NEW.matter_id
      AND source.status IN ('completed', 'failed', 'cancelled')
 )
BEGIN
    SELECT RAISE(ABORT, 'invalid successor source');
END;

CREATE TRIGGER tasks_validate_delegation_insert
BEFORE INSERT ON tasks
WHEN NEW.source_relation = 'delegated_from'
 AND NOT EXISTS (
    SELECT 1 FROM tasks AS source
    WHERE source.harness = NEW.source_harness
      AND source.host = NEW.source_host
      AND source.task_id = NEW.source_task_id
      AND source.matter_id != NEW.matter_id
 )
BEGIN
    SELECT RAISE(ABORT, 'invalid delegated source');
END;

CREATE TRIGGER tasks_identity_lineage_immutable
BEFORE UPDATE OF matter_id, harness, host, task_id,
    source_harness, source_host, source_task_id, source_relation ON tasks
WHEN OLD.matter_id IS NOT NEW.matter_id
  OR OLD.harness IS NOT NEW.harness
  OR OLD.host IS NOT NEW.host
  OR OLD.task_id IS NOT NEW.task_id
  OR OLD.source_harness IS NOT NEW.source_harness
  OR OLD.source_host IS NOT NEW.source_host
  OR OLD.source_task_id IS NOT NEW.source_task_id
  OR OLD.source_relation IS NOT NEW.source_relation
BEGIN
    SELECT RAISE(ABORT, 'task identity and lineage are immutable');
END;

CREATE TRIGGER tasks_terminal_status_immutable
BEFORE UPDATE OF status ON tasks
WHEN OLD.status IN ('completed', 'failed', 'cancelled')
 AND NEW.status != OLD.status
BEGIN
    SELECT RAISE(ABORT, 'terminal task status is immutable');
END;

CREATE TRIGGER tasks_status_requires_observation
BEFORE UPDATE OF status, updated_at ON tasks
WHEN (NEW.status IS NOT OLD.status OR NEW.updated_at IS NOT OLD.updated_at)
 AND (
    OLD.status NOT IN ('completed', 'failed', 'cancelled')
    OR NEW.status IS OLD.status
 )
 AND NOT EXISTS (
    SELECT 1 FROM lifecycle_observations AS observation
    WHERE observation.registry_id = NEW.registry_id
      AND observation.status = NEW.status
      AND observation.recorded_at = NEW.updated_at
      AND observation.rowid = (
          SELECT MAX(latest.rowid)
          FROM lifecycle_observations AS latest
          WHERE latest.registry_id = NEW.registry_id
      )
 )
BEGIN
    SELECT RAISE(ABORT, 'status change requires latest lifecycle observation');
END;

CREATE TRIGGER lifecycle_observations_apply_status
AFTER INSERT ON lifecycle_observations
BEGIN
    UPDATE tasks
    SET status = NEW.status, updated_at = NEW.recorded_at
    WHERE registry_id = NEW.registry_id;
END;

CREATE TRIGGER lifecycle_observations_no_update
BEFORE UPDATE ON lifecycle_observations
BEGIN
    SELECT RAISE(ABORT, 'lifecycle observations are append-only');
END;

CREATE TRIGGER lifecycle_observations_no_delete
BEFORE DELETE ON lifecycle_observations
BEGIN
    SELECT RAISE(ABORT, 'lifecycle observations are append-only');
END;

CREATE TRIGGER nudge_receipts_reject_terminal_insert
BEFORE INSERT ON nudge_receipts
WHEN EXISTS (
    SELECT 1 FROM tasks
    WHERE registry_id = NEW.registry_id
      AND status IN ('completed', 'failed', 'cancelled')
)
BEGIN
    SELECT RAISE(ABORT, 'terminal task cannot receive nudge receipt');
END;

CREATE TRIGGER nudge_receipts_no_update
BEFORE UPDATE ON nudge_receipts
BEGIN
    SELECT RAISE(ABORT, 'nudge receipts are append-only');
END;

CREATE TRIGGER nudge_receipts_no_delete
BEFORE DELETE ON nudge_receipts
BEGIN
    SELECT RAISE(ABORT, 'nudge receipts are append-only');
END;

CREATE TRIGGER tasks_no_delete
BEFORE DELETE ON tasks
BEGIN
    SELECT RAISE(ABORT, 'registered tasks cannot be deleted');
END;
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _required_string(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{key} must be a non-empty string")
    return value.strip()


def _optional_string(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{key} must be null or a non-empty string")
    return value.strip()


def _reject_unknown_fields(payload: Mapping[str, Any], allowed: set[str]) -> None:
    unknown = sorted(str(key) for key in payload if key not in allowed)
    if unknown:
        raise ValidationError(f"unknown fields: {', '.join(unknown)}")


def _canonical_task_id(value: str, field: str = "task_id") -> str:
    try:
        canonical = str(uuid.UUID(value))
    except ValueError as error:
        raise ValidationError(f"{field} must be an exact UUID task ID") from error
    if value.lower() != canonical:
        raise ValidationError(f"{field} must use canonical UUID formatting")
    return canonical


def _timestamp(value: str, field: str) -> str:
    parsed_value = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(parsed_value)
    except ValueError as error:
        raise ValidationError(f"{field} must be an ISO 8601 timestamp") from error
    if parsed.tzinfo is None:
        raise ValidationError(f"{field} must include a timezone")
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _normalized_schema_sql(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _schema_manifest(connection: sqlite3.Connection) -> dict[tuple[str, str], str]:
    rows = connection.execute(
        """
        SELECT type, name, sql FROM sqlite_master
        WHERE type IN ('table', 'view', 'trigger', 'index')
          AND name NOT LIKE 'sqlite_%'
        ORDER BY type, name
        """
    ).fetchall()
    return {
        (str(row["type"]), str(row["name"])): _normalized_schema_sql(row["sql"])
        for row in rows
    }


def _expected_schema_manifest() -> dict[tuple[str, str], str]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript(SCHEMA_SQL)
        return _schema_manifest(connection)
    finally:
        connection.close()


EXPECTED_SCHEMA_MANIFEST = _expected_schema_manifest()


class RegistryStore:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path.expanduser().resolve()
        self.writer_lock = WriterLock.for_database(self.database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._secure_database_file()
        self._ensure_schema()

    def _secure_database_file(self) -> None:
        descriptor = os.open(self.database_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _ensure_schema(self) -> None:
        with self.writer_lock.acquire(), self._connect() as connection:
            actual_manifest = _schema_manifest(connection)
            is_new_database = not actual_manifest
            if not is_new_database and actual_manifest != EXPECTED_SCHEMA_MANIFEST:
                expected_keys = set(EXPECTED_SCHEMA_MANIFEST)
                actual_keys = set(actual_manifest)
                missing = sorted(expected_keys - actual_keys)
                unexpected = sorted(actual_keys - expected_keys)
                altered = sorted(
                    key
                    for key in expected_keys & actual_keys
                    if EXPECTED_SCHEMA_MANIFEST[key] != actual_manifest[key]
                )
                details = []
                for label, objects in (
                    ("missing", missing),
                    ("unexpected", unexpected),
                    ("altered", altered),
                ):
                    if objects:
                        names = ", ".join(f"{kind}:{name}" for kind, name in objects)
                        details.append(f"{label} [{names}]")
                raise RuntimeError(f"schema manifest mismatch: {'; '.join(details)}")

            if not is_new_database:
                versions = [
                    int(row["version"])
                    for row in connection.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    ).fetchall()
                ]
                if versions != [SCHEMA_VERSION]:
                    raise RuntimeError(
                        f"database schema versions {versions} are unsupported; "
                        f"expected [{SCHEMA_VERSION}]"
                    )
            journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            if journal_mode.lower() != "wal":
                changed_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if changed_mode.lower() != "wal":
                    raise RuntimeError(
                        f"failed to enable WAL journal mode, SQLite returned {changed_mode}"
                    )
            if is_new_database:
                connection.executescript(SCHEMA_SQL)
                connection.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (SCHEMA_VERSION, _utc_now()),
                )

    def health(self) -> dict[str, Any]:
        with self._connect() as connection:
            integrity = connection.execute("PRAGMA quick_check").fetchone()[0]
            version = connection.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone()[0]
            tasks = connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        return {
            "status": "ok" if integrity == "ok" else "unhealthy",
            "database": str(self.database_path),
            "schema_version": version,
            "quick_check": integrity,
            "task_count": tasks,
            "writer_lock": self.writer_lock.status(),
        }

    def create_task(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        _reject_unknown_fields(payload, TASK_FIELDS)
        matter_id = _required_string(payload, "matter_id")
        harness = _required_string(payload, "harness")
        if harness != HARNESS:
            raise ValidationError(f"harness must be {HARNESS}; other harnesses are unsupported")
        host = _required_string(payload, "host")
        task_id = _canonical_task_id(_required_string(payload, "task_id"))
        cwd = _required_string(payload, "cwd")
        if not (cwd.startswith("/") or WINDOWS_ABSOLUTE_PATH.match(cwd)):
            raise ValidationError("cwd must be an absolute POSIX or Windows path")
        status = _required_string(payload, "status")
        if status not in STATUSES:
            raise ValidationError(f"status must be one of {sorted(STATUSES)}")
        expected_stop = _required_string(payload, "expected_stop")

        source_harness = _optional_string(payload, "source_harness")
        source_host = _optional_string(payload, "source_host")
        source_task_id = _optional_string(payload, "source_task_id")
        source_relation = _optional_string(payload, "source_relation")
        source_values = (source_harness, source_host, source_task_id, source_relation)
        if any(source_values) and not all(source_values):
            raise ValidationError(
                "source_harness, source_host, source_task_id, and source_relation "
                "must all be supplied"
            )
        if source_harness is not None:
            if source_harness != HARNESS:
                raise ValidationError(f"source_harness must be {HARNESS}")
            assert (
                source_host is not None
                and source_task_id is not None
                and source_relation is not None
            )
            if source_relation not in SOURCE_RELATIONS:
                raise ValidationError(
                    f"source_relation must be one of {sorted(SOURCE_RELATIONS)}"
                )
            source_task_id = _canonical_task_id(source_task_id, "source_task_id")
            if (source_harness, source_host, source_task_id) == (harness, host, task_id):
                raise ValidationError("source lineage cannot reference itself")

        registry_id = str(uuid.uuid4())
        now = _utc_now()
        try:
            with self.writer_lock.acquire(), self._connect() as connection:
                prior_count = connection.execute(
                    "SELECT COUNT(*) FROM tasks WHERE matter_id = ?", (matter_id,)
                ).fetchone()[0]
                if source_harness is None and prior_count:
                    active_prior = connection.execute(
                        """
                        SELECT 1 FROM tasks
                        WHERE matter_id = ? AND status NOT IN ('completed', 'failed', 'cancelled')
                        LIMIT 1
                        """,
                        (matter_id,),
                    ).fetchone()
                    if active_prior is not None:
                        raise ConflictError(
                            f"matter already has an active task: {matter_id}"
                        )
                    raise ConflictError(
                        f"successor lineage is required for existing matter: {matter_id}"
                    )
                if source_harness is not None:
                    source = connection.execute(
                        """
                        SELECT matter_id, status FROM tasks
                        WHERE harness = ? AND host = ? AND task_id = ?
                        """,
                        (source_harness, source_host, source_task_id),
                    ).fetchone()
                    if source is None:
                        raise ConflictError(
                            "source task is not registered with the exact supplied identity"
                        )
                    if source_relation == "successor":
                        if source["status"] not in TERMINAL_STATUSES:
                            raise ConflictError(
                                f"source task must be terminal, found {source['status']}"
                            )
                        if source["matter_id"] != matter_id:
                            raise ConflictError(
                                "source task matter does not match successor matter"
                            )
                    elif source_relation == "delegated_from":
                        if source["matter_id"] == matter_id:
                            raise ConflictError(
                                "delegated source must belong to another matter"
                            )
                        if prior_count:
                            raise ConflictError(
                                "existing matter requires successor lineage, not delegation"
                            )
                    else:
                        raise AssertionError(f"unhandled source relation: {source_relation}")
                connection.execute(
                    """
                    INSERT INTO tasks(
                        registry_id, matter_id, harness, host, task_id, cwd,
                        source_harness, source_host, source_task_id, source_relation, status,
                        expected_stop, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        registry_id,
                        matter_id,
                        harness,
                        host,
                        task_id,
                        cwd,
                        source_harness,
                        source_host,
                        source_task_id,
                        source_relation,
                        status,
                        expected_stop,
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError as error:
            message = str(error)
            if "tasks.harness, tasks.host, tasks.task_id" in message:
                raise ConflictError(
                    f"exact task identity already exists: {harness}/{host}/{task_id}"
                ) from error
            if "tasks.matter_id" in message:
                raise ConflictError(f"matter already has an active task: {matter_id}") from error
            raise ConflictError(f"task violates a registry invariant: {message}") from error
        return self.get_task(registry_id)

    def list_tasks(self, status: str | None = None) -> list[dict[str, Any]]:
        if status is not None and status not in STATUSES:
            raise ValidationError(f"status must be one of {sorted(STATUSES)}")
        query = "SELECT * FROM tasks"
        arguments: tuple[str, ...] = ()
        if status is not None:
            query += " WHERE status = ?"
            arguments = (status,)
        query += " ORDER BY updated_at DESC, registry_id"
        with self._connect() as connection:
            rows = connection.execute(query, arguments).fetchall()
        return [self._task_from_row(row) for row in rows]

    def get_task(self, registry_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM tasks WHERE registry_id = ?", (registry_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"task not found: {registry_id}")
            observations = connection.execute(
                """
                SELECT * FROM lifecycle_observations
                WHERE registry_id = ? ORDER BY observed_at, recorded_at, observation_id
                """,
                (registry_id,),
            ).fetchall()
            receipts = connection.execute(
                """
                SELECT * FROM nudge_receipts
                WHERE registry_id = ? ORDER BY sent_at, recorded_at, receipt_id
                """,
                (registry_id,),
            ).fetchall()
        task = self._task_from_row(row)
        task["observations"] = [dict(item) for item in observations]
        task["nudge_receipts"] = [
            {**dict(item), "replayed": False} for item in receipts
        ]
        return task

    def record_observation(
        self, registry_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        _reject_unknown_fields(payload, OBSERVATION_FIELDS)
        status = _required_string(payload, "status")
        if status not in STATUSES:
            raise ValidationError(f"status must be one of {sorted(STATUSES)}")
        lifecycle_cursor = _required_string(payload, "lifecycle_cursor")
        evidence = _required_string(payload, "evidence")
        observed_at_raw = _optional_string(payload, "observed_at")
        observed_at = _timestamp(observed_at_raw, "observed_at") if observed_at_raw else _utc_now()
        observation_id = str(uuid.uuid4())
        recorded_at = _utc_now()

        try:
            with self.writer_lock.acquire(), self._connect() as connection:
                current = connection.execute(
                    "SELECT status FROM tasks WHERE registry_id = ?", (registry_id,)
                ).fetchone()
                if current is None:
                    raise NotFoundError(f"task not found: {registry_id}")
                if current["status"] in TERMINAL_STATUSES and status != current["status"]:
                    raise ConflictError(
                        f"terminal task {registry_id} cannot transition from "
                        f"{current['status']} to {status}; create a successor with lineage"
                    )
                connection.execute(
                    """
                    INSERT INTO lifecycle_observations(
                        observation_id, registry_id, status, lifecycle_cursor,
                        evidence, observed_at, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        observation_id,
                        registry_id,
                        status,
                        lifecycle_cursor,
                        evidence,
                        observed_at,
                        recorded_at,
                    ),
                )
        except sqlite3.IntegrityError as error:
            if (
                "lifecycle_observations.registry_id, "
                "lifecycle_observations.lifecycle_cursor"
            ) in str(error):
                raise ConflictError(
                    f"lifecycle cursor already recorded for task {registry_id}: "
                    f"{lifecycle_cursor}"
                ) from error
            if "tasks.matter_id" in str(error):
                raise ConflictError(
                    "status transition would create two active tasks for one matter"
                ) from error
            raise
        return {
            "observation_id": observation_id,
            "registry_id": registry_id,
            "status": status,
            "lifecycle_cursor": lifecycle_cursor,
            "evidence": evidence,
            "observed_at": observed_at,
            "recorded_at": recorded_at,
        }

    def record_nudge(self, registry_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        _reject_unknown_fields(payload, NUDGE_FIELDS)
        automation_run_id = _required_string(payload, "automation_run_id")
        route = _required_string(payload, "route")
        if route not in ROUTES:
            raise ValidationError(f"route must be one of {sorted(ROUTES)}")
        delivery_status = _required_string(payload, "delivery_status")
        if delivery_status not in DELIVERY_STATUSES:
            raise ValidationError(
                f"delivery_status must be one of {sorted(DELIVERY_STATUSES)}"
            )
        delivery_evidence = _required_string(payload, "delivery_evidence")
        lifecycle_cursor_after = _optional_string(payload, "lifecycle_cursor_after")
        next_check_at = _timestamp(_required_string(payload, "next_check_at"), "next_check_at")
        sent_at_raw = _optional_string(payload, "sent_at")
        sent_at = _timestamp(sent_at_raw, "sent_at") if sent_at_raw else None
        comparable = {
            "automation_run_id": automation_run_id,
            "route": route,
            "delivery_status": delivery_status,
            "delivery_evidence": delivery_evidence,
            "lifecycle_cursor_after": lifecycle_cursor_after,
            "next_check_at": next_check_at,
        }

        with self.writer_lock.acquire(), self._connect() as connection:
            task = connection.execute(
                "SELECT status FROM tasks WHERE registry_id = ?", (registry_id,)
            ).fetchone()
            if task is None:
                raise NotFoundError(f"task not found: {registry_id}")
            existing = connection.execute(
                """
                SELECT * FROM nudge_receipts
                WHERE registry_id = ? AND automation_run_id = ?
                """,
                (registry_id, automation_run_id),
            ).fetchone()
            if existing is not None:
                existing_dict = dict(existing)
                mismatch = any(existing_dict[key] != value for key, value in comparable.items())
                if sent_at is not None and existing_dict["sent_at"] != sent_at:
                    mismatch = True
                if mismatch:
                    raise ConflictError(
                        "automation run already recorded a different nudge receipt for this task"
                    )
                return {**existing_dict, "replayed": True}
            if task["status"] in TERMINAL_STATUSES:
                raise ConflictError(f"terminal task {registry_id} cannot be nudged")

            receipt_id = str(uuid.uuid4())
            sent_at = sent_at or _utc_now()
            recorded_at = _utc_now()
            connection.execute(
                """
                INSERT INTO nudge_receipts(
                    receipt_id, registry_id, automation_run_id, route, delivery_status,
                    delivery_evidence, lifecycle_cursor_after, next_check_at, sent_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    registry_id,
                    automation_run_id,
                    route,
                    delivery_status,
                    delivery_evidence,
                    lifecycle_cursor_after,
                    next_check_at,
                    sent_at,
                    recorded_at,
                ),
            )
        return {
            "receipt_id": receipt_id,
            "registry_id": registry_id,
            **comparable,
            "sent_at": sent_at,
            "recorded_at": recorded_at,
            "replayed": False,
        }

    @staticmethod
    def _task_from_row(row: sqlite3.Row) -> dict[str, Any]:
        source = None
        if row["source_task_id"] is not None:
            source = {
                "harness": row["source_harness"],
                "host": row["source_host"],
                "task_id": row["source_task_id"],
                "relation": row["source_relation"],
            }
        task: dict[str, Any] = {
            "registry_id": row["registry_id"],
            "matter_id": row["matter_id"],
            "harness": row["harness"],
            "host": row["host"],
            "task_id": row["task_id"],
            "cwd": row["cwd"],
            "source": source,
            "status": row["status"],
            "expected_stop": row["expected_stop"],
            "terminal": row["status"] in TERMINAL_STATUSES,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        return task
