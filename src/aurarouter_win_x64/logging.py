"""Logging helper for the AuraRouter Windows x64 backend."""

from __future__ import annotations

import logging

from aurarouter.backend_runtime import get_backend_logger


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a logger prefixed with the AuraRouter backend Win-x64 namespace."""
    suffix = f"WinX64.{name}" if name else "WinX64"
    return get_backend_logger(suffix)
