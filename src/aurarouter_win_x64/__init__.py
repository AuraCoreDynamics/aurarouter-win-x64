"""AuraRouter Windows x64 Backend Package."""

from __future__ import annotations

from pathlib import Path

from aurarouter.backend_runtime import (
    get_backend_bin_dir,
    setup_backend_runtime_environment,
)

PACKAGE_NAME = "aurarouter-win-x64"


def get_bin_dir() -> Path:
    """Return the absolute path to the bundled binaries directory for the current platform."""
    return get_backend_bin_dir(__file__, PACKAGE_NAME)


def setup_runtime_environment() -> None:
    """Configure runtime library and PATH search paths for this backend."""
    setup_backend_runtime_environment(get_bin_dir())
