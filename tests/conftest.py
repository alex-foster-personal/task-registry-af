from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "registry.sqlite3"


@pytest.fixture
def task_payload() -> dict[str, str]:
    return {
        "matter_id": "example-matter/one",
        "harness": "codex",
        "host": "example-host",
        "task_id": "00000000-0000-4000-8000-000000000001",
        "cwd": "/srv/example/project",
        "status": "active",
        "expected_stop": "completed or needs_user",
    }
