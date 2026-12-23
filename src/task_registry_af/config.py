from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .errors import ValidationError


def parse_port(value: str, label: str) -> int:
    try:
        port = int(value)
    except ValueError as error:
        raise ValidationError(f"{label} must be an integer from 0 through 65535") from error
    if not 0 <= port <= 65_535:
        raise ValidationError(f"{label} must be an integer from 0 through 65535")
    return port


@dataclass(frozen=True)
class Config:
    database_path: Path
    host: str
    port_text: str
    max_request_bytes: int

    def server_port(self) -> int:
        return parse_port(self.port_text, "TASK_REGISTRY_AF_PORT")


_DEFAULT_DATABASE = Path("~/.local/share/task-registry-af/registry.sqlite3")
CFG = Config(
    database_path=Path(os.environ.get("TASK_REGISTRY_AF_DB", _DEFAULT_DATABASE)).expanduser(),
    host=os.environ.get("TASK_REGISTRY_AF_HOST", "127.0.0.1"),
    port_text=os.environ.get("TASK_REGISTRY_AF_PORT", "8765"),
    max_request_bytes=65_536,
)
