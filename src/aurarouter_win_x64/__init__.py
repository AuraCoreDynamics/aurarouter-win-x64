"""AuraRouter Windows x64 Backend Package."""

from __future__ import annotations

from pathlib import Path

from .payload import (
    PACKAGE_NAME,
    get_backend_bin_dir,
    setup_backend_runtime_environment,
)

__all__ = ["PACKAGE_NAME", "get_bin_dir", "setup_runtime_environment"]


def get_bin_dir() -> Path:
    """Return the absolute path to the bundled binaries directory for the current platform."""
    return get_backend_bin_dir(__file__, PACKAGE_NAME)


def setup_runtime_environment() -> None:
    """Configure runtime library and PATH search paths for this backend."""
    setup_backend_runtime_environment(get_bin_dir())
