from __future__ import annotations

import sqlite3
import stat
import uuid
from pathlib import Path

import pytest

from task_registry_af.errors import ConflictError, ValidationError
from task_registry_af.store import SCHEMA_VERSION, RegistryStore


def test_database_file_is_owner_only(db_path: Path) -> None:
    RegistryStore(db_path)

    mode = stat.S_IMODE(db_path.stat().st_mode)
    assert mode == 0o600


def test_future_schema_is_rejected_without_database_mutation(db_path: Path) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO schema_migrations(version) VALUES (999)")
        connection.execute("CREATE TABLE future_only(value TEXT)")
        before = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        before_journal = connection.execute("PRAGMA journal_mode").fetchone()[0]

    with pytest.raises(RuntimeError, match="schema manifest mismatch"):
        RegistryStore(db_path)

    with sqlite3.connect(db_path) as connection:
        after = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        after_journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
    assert after == before
    assert after_journal == before_journal


def test_current_version_marker_cannot_bypass_schema_manifest(db_path: Path) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, '2030-01-01T00:00:00Z')",
            (SCHEMA_VERSION,),
        )
        connection.execute("CREATE VIEW unmanaged_view AS SELECT 1 AS value")
        before = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        before_journal = connection.execute("PRAGMA journal_mode").fetchone()[0]

    with pytest.raises(RuntimeError, match="schema manifest mismatch"):
        RegistryStore(db_path)

    with sqlite3.connect(db_path) as connection:
        after = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        after_journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
    assert after == before
    assert after_journal == before_journal


def test_schema_migration_history_must_be_exact(db_path: Path) -> None:
    RegistryStore(db_path)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (1, '2029-12-31T00:00:00Z')"
        )

    with pytest.raises(RuntimeError, match=r"schema versions \[1, 5\].*expected \[5\]"):
        RegistryStore(db_path)


def test_unmanaged_view_is_rejected_without_database_mutation(db_path: Path) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE VIEW unmanaged_view AS SELECT 1 AS value")
        before = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        before_journal = connection.execute("PRAGMA journal_mode").fetchone()[0]

    with pytest.raises(RuntimeError, match="schema manifest mismatch.*unmanaged_view"):
        RegistryStore(db_path)

    with sqlite3.connect(db_path) as connection:
        after = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        after_journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
    assert after == before
    assert after_journal == before_journal


def test_exact_identity_and_one_active_owner_per_matter(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    first = store.create_task(task_payload)

    with pytest.raises(ConflictError, match="exact task identity"):
        store.create_task({**task_payload, "matter_id": "another-matter"})

    with pytest.raises(ConflictError, match="active task"):
        store.create_task(
            {
                **task_payload,
                "task_id": "00000000-0000-4000-8000-000000000002",
            }
        )

    assert first["task_id"] == task_payload["task_id"]
    assert first["harness"] == "codex"


def test_terminal_predecessor_can_have_exact_successor_lineage(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    predecessor = store.create_task(task_payload)
    store.record_observation(
        predecessor["registry_id"],
        {
            "status": "completed",
            "lifecycle_cursor": "cursor:2",
            "evidence": "final response observed",
        },
    )

    successor = store.create_task(
        {
            **task_payload,
            "task_id": "00000000-0000-4000-8000-000000000002",
            "source_harness": "codex",
            "source_host": "example-host",
            "source_task_id": task_payload["task_id"],
            "source_relation": "successor",
        }
    )

    assert successor["source"] == {
        "harness": "codex",
        "host": "example-host",
        "task_id": task_payload["task_id"],
        "relation": "successor",
    }


def test_partial_or_self_lineage_fails(db_path: Path, task_payload: dict[str, str]) -> None:
    store = RegistryStore(db_path)

    with pytest.raises(ValidationError, match="all be supplied"):
        store.create_task({**task_payload, "source_task_id": task_payload["task_id"]})

    with pytest.raises(ValidationError, match="cannot reference itself"):
        store.create_task(
            {
                **task_payload,
                "source_harness": "codex",
                "source_host": "example-host",
                "source_task_id": task_payload["task_id"],
                "source_relation": "successor",
            }
        )

    with pytest.raises(ValidationError, match="unknown fields.*source_taskid"):
        store.create_task({**task_payload, "source_taskid": task_payload["task_id"]})


def test_lineage_must_name_terminal_source_in_same_matter(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    nonexistent_source = {
        **task_payload,
        "task_id": "00000000-0000-4000-8000-000000000002",
        "source_harness": "codex",
        "source_host": "example-host",
        "source_task_id": "00000000-0000-4000-8000-00000000000c",
        "source_relation": "successor",
    }
    with pytest.raises(ConflictError, match="source task is not registered"):
        store.create_task(nonexistent_source)

    active_source = store.create_task(task_payload)
    with pytest.raises(ConflictError, match="source task must be terminal"):
        store.create_task(
            {
                **nonexistent_source,
                "source_task_id": active_source["task_id"],
            }
        )


def test_lineage_cannot_cross_matter_or_be_omitted_for_successor(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    predecessor = store.create_task(task_payload)
    store.record_observation(
        predecessor["registry_id"],
        {
            "status": "completed",
            "lifecycle_cursor": "cursor:3",
            "evidence": "predecessor completed",
        },
    )

    with pytest.raises(ConflictError, match="successor lineage is required"):
        store.create_task(
            {
                **task_payload,
                "task_id": "00000000-0000-4000-8000-000000000002",
            }
        )

    with pytest.raises(ConflictError, match="source task matter does not match"):
        store.create_task(
            {
                **task_payload,
                "matter_id": "different-matter",
                "task_id": "00000000-0000-4000-8000-000000000002",
                "source_harness": "codex",
                "source_host": "example-host",
                "source_task_id": predecessor["task_id"],
                "source_relation": "successor",
            }
        )


def test_active_cross_matter_delegation_preserves_exact_parent_lineage(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    controller = store.create_task({**task_payload, "matter_id": "example-matter/controller"})

    worker = store.create_task(
        {
            **task_payload,
            "matter_id": "example-matter/worker",
            "task_id": "00000000-0000-4000-8000-000000000002",
            "source_harness": "codex",
            "source_host": "example-host",
            "source_task_id": controller["task_id"],
            "source_relation": "delegated_from",
        }
    )

    assert controller["status"] == "active"
    assert worker["status"] == "active"
    assert worker["source"] == {
        "harness": "codex",
        "host": "example-host",
        "task_id": controller["task_id"],
        "relation": "delegated_from",
    }

    with pytest.raises(ConflictError, match="delegated source must belong to another matter"):
        store.create_task(
            {
                **task_payload,
                "matter_id": "example-matter/controller",
                "task_id": "00000000-0000-4000-8000-00000000000c",
                "source_harness": "codex",
                "source_host": "example-host",
                "source_task_id": controller["task_id"],
                "source_relation": "delegated_from",
            }
        )


def test_sqlite_rejects_fabricated_or_relation_invalid_lineage(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    controller = store.create_task({**task_payload, "matter_id": "example-matter/sql"})

    def direct_insert(
        connection: sqlite3.Connection,
        *,
        matter_id: str,
        source_task_id: str | None,
        source_relation: str | None,
    ) -> None:
        has_source = source_task_id is not None
        connection.execute(
            """
            INSERT INTO tasks(
                registry_id, matter_id, harness, host, task_id, cwd,
                source_harness, source_host, source_task_id, source_relation,
                status, expected_stop, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                matter_id,
                "codex",
                "example-host",
                str(uuid.uuid4()),
                "/srv/example/project",
                "codex" if has_source else None,
                "example-host" if has_source else None,
                source_task_id,
                source_relation,
                "active",
                "completed or needs_user",
                "2030-01-01T00:00:00Z",
                "2030-01-01T00:00:00Z",
            ),
        )

    with sqlite3.connect(db_path) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="requires successor"):
            direct_insert(
                connection,
                matter_id="example-matter/sql",
                source_task_id=None,
                source_relation=None,
            )
        with pytest.raises(sqlite3.IntegrityError, match="invalid delegated source"):
            direct_insert(
                connection,
                matter_id="example-matter/unregistered",
                source_task_id="00000000-0000-4000-8000-00000000000c",
                source_relation="delegated_from",
            )
        with pytest.raises(sqlite3.IntegrityError, match="delegated source"):
            direct_insert(
                connection,
                matter_id="example-matter/sql",
                source_task_id=controller["task_id"],
                source_relation="delegated_from",
            )
        with pytest.raises(sqlite3.IntegrityError, match="successor source"):
            direct_insert(
                connection,
                matter_id="example-matter/sql",
                source_task_id=controller["task_id"],
                source_relation="successor",
            )

    assert store.health()["quick_check"] == "ok"


def test_sqlite_rejects_identity_lineage_mutation_and_terminal_revival(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    task = store.create_task(task_payload)

    with (
        sqlite3.connect(db_path) as connection,
        pytest.raises(sqlite3.IntegrityError, match="identity and lineage are immutable"),
    ):
        connection.execute(
            "UPDATE tasks SET matter_id = ? WHERE registry_id = ?",
            ("forged-matter", task["registry_id"]),
        )

    store.record_observation(
        task["registry_id"],
        {
            "status": "completed",
            "lifecycle_cursor": "cursor:end",
            "evidence": "terminal response observed",
        },
    )
    with (
        sqlite3.connect(db_path) as connection,
        pytest.raises(sqlite3.IntegrityError, match="terminal task status is immutable"),
    ):
        connection.execute(
            "UPDATE tasks SET status = 'active' WHERE registry_id = ?",
            (task["registry_id"],),
        )


def test_sqlite_evidence_rows_are_append_only(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    task = store.create_task(task_payload)
    observation = store.record_observation(
        task["registry_id"],
        {
            "status": "active",
            "lifecycle_cursor": "cursor:append",
            "evidence": "original lifecycle evidence",
        },
    )
    receipt = store.record_nudge(
        task["registry_id"],
        {
            "automation_run_id": "append-only-run",
            "route": "codex_app_send_message",
            "delivery_status": "unknown",
            "delivery_evidence": "original delivery evidence",
            "next_check_at": "2030-01-01T12:00:00Z",
        },
    )

    statements = (
        (
            "UPDATE lifecycle_observations SET evidence = 'forged' WHERE observation_id = ?",
            observation["observation_id"],
            "lifecycle observations are append-only",
        ),
        (
            "DELETE FROM lifecycle_observations WHERE observation_id = ?",
            observation["observation_id"],
            "lifecycle observations are append-only",
        ),
        (
            "UPDATE nudge_receipts SET delivery_evidence = 'forged' WHERE receipt_id = ?",
            receipt["receipt_id"],
            "nudge receipts are append-only",
        ),
        (
            "DELETE FROM nudge_receipts WHERE receipt_id = ?",
            receipt["receipt_id"],
            "nudge receipts are append-only",
        ),
        (
            "DELETE FROM tasks WHERE registry_id = ?",
            task["registry_id"],
            "registered tasks cannot be deleted",
        ),
    )
    with sqlite3.connect(db_path) as connection:
        for statement, identifier, message in statements:
            with pytest.raises(sqlite3.IntegrityError, match=message):
                connection.execute(statement, (identifier,))


def test_sqlite_status_changes_require_evidence_and_terminal_tasks_reject_nudges(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    task = store.create_task(task_payload)
    recorded_at = "2030-01-01T10:00:00Z"

    with sqlite3.connect(db_path) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(
            sqlite3.IntegrityError, match="status change requires latest lifecycle observation"
        ):
            connection.execute(
                "UPDATE tasks SET status = 'completed', updated_at = ? WHERE registry_id = ?",
                (recorded_at, task["registry_id"]),
            )

        connection.execute(
            """
            INSERT INTO lifecycle_observations(
                observation_id, registry_id, status, lifecycle_cursor,
                evidence, observed_at, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                task["registry_id"],
                "completed",
                "direct:terminal",
                "terminal state observed through direct SQL",
                recorded_at,
                recorded_at,
            ),
        )
        with pytest.raises(
            sqlite3.IntegrityError, match="terminal task cannot receive nudge receipt"
        ):
            connection.execute(
                """
                INSERT INTO nudge_receipts(
                    receipt_id, registry_id, automation_run_id, route, delivery_status,
                    delivery_evidence, lifecycle_cursor_after, next_check_at,
                    sent_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    task["registry_id"],
                    "terminal-direct-run",
                    "codex_app_send_message",
                    "unknown",
                    "must not persist",
                    None,
                    "2030-01-01T12:00:00Z",
                    recorded_at,
                    recorded_at,
                ),
            )

    detail = store.get_task(task["registry_id"])
    assert detail["status"] == "completed"
    assert detail["observations"][-1]["lifecycle_cursor"] == "direct:terminal"
    assert detail["nudge_receipts"] == []


def test_sqlite_rejects_historical_observation_replay(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    task = store.create_task(task_payload)
    idle = store.record_observation(
        task["registry_id"],
        {
            "status": "idle",
            "lifecycle_cursor": "cursor:idle",
            "evidence": "worker became idle",
        },
    )
    store.record_observation(
        task["registry_id"],
        {
            "status": "active",
            "lifecycle_cursor": "cursor:resumed",
            "evidence": "worker resumed",
        },
    )

    with (
        sqlite3.connect(db_path) as connection,
        pytest.raises(
            sqlite3.IntegrityError, match="status change requires latest lifecycle observation"
        ),
    ):
        connection.execute(
            "UPDATE tasks SET status = 'idle', updated_at = ? WHERE registry_id = ?",
            (idle["recorded_at"], task["registry_id"]),
        )

    detail = store.get_task(task["registry_id"])
    assert detail["status"] == "active"
    assert len(detail["observations"]) == 2


def test_lifecycle_cursor_cannot_be_replayed_through_store_or_sqlite(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    task = store.create_task(task_payload)
    store.record_observation(
        task["registry_id"],
        {
            "status": "idle",
            "lifecycle_cursor": "cursor:repeat",
            "evidence": "worker became idle",
        },
    )
    store.record_observation(
        task["registry_id"],
        {
            "status": "active",
            "lifecycle_cursor": "cursor:latest",
            "evidence": "worker resumed",
        },
    )

    with pytest.raises(ConflictError, match="lifecycle cursor already recorded"):
        store.record_observation(
            task["registry_id"],
            {
                "status": "idle",
                "lifecycle_cursor": "cursor:repeat",
                "evidence": "replayed historical evidence",
            },
        )

    with (
        sqlite3.connect(db_path) as connection,
        pytest.raises(
            sqlite3.IntegrityError,
            match=r"lifecycle_observations\.registry_id, lifecycle_observations\.lifecycle_cursor",
        ),
    ):
        connection.execute(
            """
            INSERT INTO lifecycle_observations(
                observation_id, registry_id, status, lifecycle_cursor,
                evidence, observed_at, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                task["registry_id"],
                "idle",
                "cursor:repeat",
                "direct replay attempt",
                "2030-01-01T12:00:00Z",
                "2030-01-01T12:00:00Z",
            ),
        )

    detail = store.get_task(task["registry_id"])
    assert detail["status"] == "active"
    assert len(detail["observations"]) == 2


def test_observation_atomically_updates_status_and_history(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    task = store.create_task(task_payload)

    observation = store.record_observation(
        task["registry_id"],
        {
            "status": "needs_user",
            "lifecycle_cursor": "cursor:4",
            "evidence": "example question for Example Person",
        },
    )
    detail = store.get_task(task["registry_id"])

    assert observation["status"] == "needs_user"
    assert detail["status"] == "needs_user"
    assert detail["observations"][-1]["lifecycle_cursor"] == "cursor:4"
    assert detail["observations"][-1]["evidence"] == "example question for Example Person"

    with pytest.raises(ValidationError, match="unknown fields.*observed_at_typo"):
        store.record_observation(
            task["registry_id"],
            {
                "status": "active",
                "lifecycle_cursor": "cursor:5",
                "evidence": "must not be recorded",
                "observed_at_typo": "2030-01-01T12:00:00Z",
            },
        )


def test_nudge_receipt_is_idempotent_per_automation_run(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    task = store.create_task(task_payload)
    payload = {
        "automation_run_id": "example-run-2",
        "route": "codex_app_send_message",
        "delivery_status": "accepted",
        "delivery_evidence": "example delivery two",
        "lifecycle_cursor_after": "cursor:5",
        "next_check_at": "2030-01-01T12:00:00Z",
    }

    first = store.record_nudge(task["registry_id"], payload)
    replay = store.record_nudge(task["registry_id"], payload)

    assert first["replayed"] is False
    assert replay["replayed"] is True
    assert replay["receipt_id"] == first["receipt_id"]
    assert len(store.get_task(task["registry_id"])["nudge_receipts"]) == 1

    with pytest.raises(ConflictError, match="different nudge receipt"):
        store.record_nudge(task["registry_id"], {**payload, "delivery_status": "rejected"})

    with pytest.raises(ValidationError, match="unknown fields.*sent_at_typo"):
        store.record_nudge(task["registry_id"], {**payload, "sent_at_typo": "2030-01-01"})


def test_identical_nudge_replay_survives_terminal_transition(
    db_path: Path, task_payload: dict[str, str]
) -> None:
    store = RegistryStore(db_path)
    task = store.create_task(task_payload)
    payload = {
        "automation_run_id": "example-run-3",
        "route": "codex_app_send_message",
        "delivery_status": "accepted",
        "delivery_evidence": "example delivery three",
        "next_check_at": "2030-01-01T12:00:00Z",
    }
    first = store.record_nudge(task["registry_id"], payload)
    store.record_observation(
        task["registry_id"],
        {
            "status": "completed",
            "lifecycle_cursor": "cursor:end",
            "evidence": "terminal response observed",
        },
    )

    replay = store.record_nudge(task["registry_id"], payload)
    assert replay["replayed"] is True
    assert replay["receipt_id"] == first["receipt_id"]
    with pytest.raises(ConflictError, match="different nudge receipt"):
        store.record_nudge(task["registry_id"], {**payload, "delivery_status": "rejected"})
    with pytest.raises(ConflictError, match="terminal task"):
        store.record_nudge(task["registry_id"], {**payload, "automation_run_id": "new-run"})
