from __future__ import annotations


class RegistryError(Exception):
    """Base error with a stable agent-readable code."""

    code = "registry_error"


class ValidationError(RegistryError):
    code = "validation_error"


class ConflictError(RegistryError):
    code = "conflict"


class NotFoundError(RegistryError):
    code = "not_found"


class ActiveWriterError(RegistryError):
    code = "active_writer"


class UnsafeRecoveryError(RegistryError):
    code = "unsafe_recovery"
