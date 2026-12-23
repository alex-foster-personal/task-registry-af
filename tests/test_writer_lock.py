from __future__ import annotations

import json
import os
import socket
import threading
from pathlib import Path

import pytest

from task_registry_af.errors import ActiveWriterError, UnsafeRecoveryError
from task_registry_af.writer_lock import WriterLock


def test_live_writer_lock_fails_closed(db_path: Path) -> None:
    lock = WriterLock.for_database(db_path)
    lock.path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "process_start": lock.current_process_start(),
                "acquired_at": "2030-01-01T09:00:00Z",
                "token": "live-owner",
            }
        ),
        encoding="utf-8",
    )

    assert lock.status()["state"] == "active"
    with pytest.raises(ActiveWriterError, match="active writer"):
        lock.acquire()
    with pytest.raises(UnsafeRecoveryError, match="active writer"):
        lock.recover()


def test_stale_writer_lock_recovery_is_idempotent(db_path: Path) -> None:
    lock = WriterLock.for_database(db_path)
    lock.path.write_text(
        json.dumps(
            {
                "pid": 999_999_999,
                "host": socket.gethostname(),
                "process_start": "unavailable",
                "acquired_at": "2030-01-01T09:00:00Z",
                "token": "stale-owner",
            }
        ),
        encoding="utf-8",
    )

    assert lock.status()["state"] == "stale"
    assert lock.recover()["result"] == "recovered"
    assert lock.recover()["result"] == "absent"


def test_foreign_or_malformed_writer_lock_is_not_deleted(db_path: Path) -> None:
    lock = WriterLock.for_database(db_path)
    lock.path.write_text(
        json.dumps(
            {
                "pid": 999_999_999,
                "host": "other.example.com",
                "process_start": "unavailable",
                "acquired_at": "2030-01-01T09:00:00Z",
                "token": "foreign-owner",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(UnsafeRecoveryError, match="foreign-host"):
        lock.recover()

    lock.path.write_text("not-json", encoding="utf-8")
    with pytest.raises(UnsafeRecoveryError, match="malformed"):
        lock.recover()


def test_concurrent_lock_objects_cannot_corrupt_owner_or_leave_lock(db_path: Path) -> None:
    first = WriterLock.for_database(db_path)
    second = WriterLock.for_database(db_path)
    attempted = threading.Event()
    errors: list[ActiveWriterError] = []

    def contend() -> None:
        attempted.set()
        try:
            with second.acquire():
                pass
        except ActiveWriterError as error:
            errors.append(error)

    with first.acquire():
        contender = threading.Thread(target=contend)
        contender.start()
        assert attempted.wait(timeout=30)
        contender.join(timeout=30)
        assert not contender.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], ActiveWriterError)
        assert first.status()["state"] == "active"

    with second.acquire():
        assert second.status()["state"] == "active"
    assert second.status()["state"] == "absent"


def test_recovery_cannot_delete_lock_held_under_guard(db_path: Path) -> None:
    writer = WriterLock.for_database(db_path)
    recovery = WriterLock.for_database(db_path)

    with writer.acquire():
        with pytest.raises(ActiveWriterError, match="guard"):
            recovery.recover()
        assert writer.status()["state"] == "active"
    assert writer.status()["state"] == "absent"
