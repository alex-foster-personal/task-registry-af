from __future__ import annotations

import fcntl
import json
import os
import socket
import subprocess
import uuid
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

from .errors import ActiveWriterError, UnsafeRecoveryError


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class LockOwner:
    pid: int
    host: str
    process_start: str
    acquired_at: str
    token: str

    @classmethod
    def from_json(cls, raw: object) -> LockOwner:
        if not isinstance(raw, dict):
            raise TypeError("writer lock must contain a JSON object")
        required = {"pid", "host", "process_start", "acquired_at", "token"}
        if set(raw) != required:
            raise ValueError(f"writer lock keys must be exactly {sorted(required)}")
        if not isinstance(raw["pid"], int) or raw["pid"] <= 0:
            raise ValueError("writer lock pid must be a positive integer")
        strings = {key: raw[key] for key in required - {"pid"}}
        if any(not isinstance(value, str) or not value for value in strings.values()):
            raise ValueError("writer lock string fields must be non-empty")
        return cls(
            pid=raw["pid"],
            host=strings["host"],
            process_start=strings["process_start"],
            acquired_at=strings["acquired_at"],
            token=strings["token"],
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "pid": self.pid,
            "host": self.host,
            "process_start": self.process_start,
            "acquired_at": self.acquired_at,
            "token": self.token,
        }


class WriterLease(AbstractContextManager["WriterLease"]):
    """One acquisition with ownership isolated from other threads."""

    def __init__(self, path: Path, owner: LockOwner, guard_descriptor: int) -> None:
        self.path = path
        self.owner = owner
        self.guard_descriptor = guard_descriptor
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        error: Exception | None = None
        try:
            try:
                current = LockOwner.from_json(
                    json.loads(self.path.read_text(encoding="utf-8"))
                )
            except (OSError, TypeError, ValueError, json.JSONDecodeError) as caught:
                error = ActiveWriterError(f"writer lock changed while held: {self.path}")
                error.__cause__ = caught
            else:
                if current.token != self.owner.token:
                    error = ActiveWriterError(
                        f"writer lock ownership changed while held: {self.path}"
                    )
                else:
                    self.path.unlink()
        finally:
            fcntl.flock(self.guard_descriptor, fcntl.LOCK_UN)
            os.close(self.guard_descriptor)
            self._released = True
        if error is not None:
            raise error

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.release()


class WriterLock:
    """Inspectable single-writer lock with OS-guarded stale recovery."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.guard_path = path.with_name(f"{path.name}.guard")

    @classmethod
    def for_database(cls, database_path: Path) -> WriterLock:
        return cls(database_path.with_name(f"{database_path.name}.writer.lock"))

    @staticmethod
    def process_start(pid: int) -> str | None:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            # The start time is compared as text, so every caller must format it the same way.
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
        if result.returncode != 0:
            return None
        value = result.stdout.strip()
        return value if value else None

    def current_process_start(self) -> str:
        return self.process_start(os.getpid()) or "unavailable"

    def _read_owner(self) -> LockOwner:
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return LockOwner.from_json(raw)

    def status(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"state": "absent", "path": str(self.path)}
        try:
            owner = self._read_owner()
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
            return {
                "state": "malformed",
                "path": str(self.path),
                "reason": str(error),
            }
        if owner.host != socket.gethostname():
            state = "foreign-host"
        else:
            current_start = self.process_start(owner.pid)
            if current_start is None:
                state = "stale"
            elif owner.process_start == "unavailable" or current_start == owner.process_start:
                state = "active"
            else:
                state = "stale"
        return {"state": state, "path": str(self.path), "owner": owner.as_dict()}

    def _acquire_guard(self) -> int:
        self.guard_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.guard_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            os.close(descriptor)
            raise ActiveWriterError(
                f"writer guard is held; concurrent mutation refused: {self.guard_path}"
            ) from error
        return descriptor

    @staticmethod
    def _release_guard(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    def acquire(self) -> WriterLease:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        guard_descriptor = self._acquire_guard()
        owner = LockOwner(
            pid=os.getpid(),
            host=socket.gethostname(),
            process_start=self.current_process_start(),
            acquired_at=_utc_now(),
            token=str(uuid.uuid4()),
        )
        try:
            descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as error:
            state = self.status()["state"]
            self._release_guard(guard_descriptor)
            raise ActiveWriterError(
                f"active writer lock conflict in state {state}; inspect or recover {self.path}"
            ) from error
        except BaseException:
            self._release_guard(guard_descriptor)
            raise
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(owner.as_dict(), handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            self.path.unlink(missing_ok=True)
            self._release_guard(guard_descriptor)
            raise
        return WriterLease(self.path, owner, guard_descriptor)

    def recover(self) -> dict[str, str]:
        guard_descriptor = self._acquire_guard()
        try:
            state = self.status()
            if state["state"] == "absent":
                return {"result": "absent", "path": str(self.path)}
            if state["state"] == "active":
                raise UnsafeRecoveryError(f"active writer owns {self.path}; recovery refused")
            if state["state"] == "foreign-host":
                raise UnsafeRecoveryError(
                    f"foreign-host writer owns {self.path}; recovery refused"
                )
            if state["state"] == "malformed":
                raise UnsafeRecoveryError(
                    f"malformed writer lock at {self.path}; recovery refused"
                )
            descriptor = os.open(self.path, os.O_RDONLY)
            try:
                opened = os.fstat(descriptor)
                current = self.path.stat()
                confirmed = self.status()
                if confirmed["state"] != "stale" or (opened.st_dev, opened.st_ino) != (
                    current.st_dev,
                    current.st_ino,
                ):
                    raise UnsafeRecoveryError(
                        f"writer lock changed during recovery: {self.path}"
                    )
                self.path.unlink()
            finally:
                os.close(descriptor)
            return {"result": "recovered", "path": str(self.path)}
        finally:
            self._release_guard(guard_descriptor)
