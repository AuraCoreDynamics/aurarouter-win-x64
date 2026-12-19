"""CPU diagnostics for the AuraRouter Windows x64 backend."""

from __future__ import annotations

import platform
from typing import Any

from .logging import get_logger

logger = get_logger("diagnostics")


def run_diagnostic() -> dict[str, Any]:
    """Check CPU capabilities for optimized inference."""
    logger.info("Starting CPU diagnostics...")
    results: dict[str, Any] = {
        "arch": platform.machine(),
        "processor": platform.processor(),
        "system_ram_gb": 0.0,
    }
    try:
        import psutil

        results["system_ram_gb"] = round(psutil.virtual_memory().total / (1024**3), 2)
        logger.debug("System RAM: %s GB", results["system_ram_gb"])
    except ImportError:
        logger.warning("psutil not installed, RAM info unavailable.")

    logger.info("CPU Diagnostic complete: %s / %s", results["arch"], results["processor"])
    return results
