#!/usr/bin/env python3
"""End-to-end validation harness for aurarouter-win-x64 sidecar."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

PKG_MOD = "aurarouter_win_x64"
PKG_NAME = "aurarouter-win-x64"


def _discover_gguf(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Explicit --model-path not found: {p}")
        return p

    env_path = os.environ.get("AURAROUTER_TEST_GGUF", "").strip()
    if env_path:
        p = Path(env_path).expanduser().resolve()
        if p.is_file():
            return p

    candidates: list[Path] = []
    models_dir = Path.home() / ".auracore" / "models"
    if models_dir.is_dir():
        candidates.extend(models_dir.rglob("*.gguf"))

    ollama_blobs = Path.home() / ".ollama" / "models" / "blobs"
    if ollama_blobs.is_dir():
        for blob in ollama_blobs.glob("sha256-*"):
            if blob.is_file() and blob.stat().st_size >= 50 * 1024 * 1024:
                try:
                    with blob.open("rb") as fh:
                        if fh.read(4) == b"GGUF":
                            candidates.append(blob)
                except OSError:
                    pass

    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_size)
    return candidates[0]


def main() -> int:
    parser = argparse.ArgumentParser(description=f"Validate {PKG_NAME} sidecar end-to-end")
    parser.add_argument("--model-path", default=None, help="Path to a GGUF model file")
    parser.add_argument(
        "--mode",
        choices=("auto", "cpu", "extract-only"),
        default="auto",
        help="Validation depth",
    )
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    payload_mod = importlib.import_module(f"{PKG_MOD}.payload")
    pkg_mod = importlib.import_module(PKG_MOD)
    diag_mod = importlib.import_module(f"{PKG_MOD}.diagnostics")
    meta_mod = importlib.import_module(f"{PKG_MOD}.metadata")

    plat = payload_mod.detect_platform()
    bin_dir = REPO_ROOT / "src" / PKG_MOD / "bin" / plat
    report: dict[str, Any] = {
        "package": PKG_NAME,
        "platform": plat,
        "metadata": dict(meta_mod.METADATA),
        "mode_requested": args.mode,
    }

    verify_res = payload_mod.verify_payload(bin_dir, PKG_NAME, plat, verify_hashes=True)
    report["payload_verify"] = verify_res

    pkg_mod.setup_runtime_environment()
    diag_res = diag_mod.run_diagnostic()
    report["diagnostics"] = diag_res

    extracted_dir = Path(verify_res["extracted_dir"])
    exe_name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    exe_path = extracted_dir / exe_name
    ver_proc = subprocess.run(
        [str(exe_path), "--version"],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    report["llama_server_version"] = (ver_proc.stdout or ver_proc.stderr).strip()

    if args.mode == "extract-only":
        report["inference"] = {"status": "skipped", "reason": "extract-only"}
        if args.json_out:
            args.json_out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
        return 0

    gguf_path = _discover_gguf(args.model_path)
    if gguf_path is None:
        raise RuntimeError("No local GGUF model found; pass --model-path or set AURAROUTER_TEST_GGUF")
    report["model_path"] = str(gguf_path)

    profile_name = "auraconfig.cpu.yaml"
    profile_path = REPO_ROOT / "examples" / profile_name
    raw_yaml = profile_path.read_text(encoding="utf-8").replace(
        "${AURAROUTER_TEST_GGUF}", str(gguf_path).replace("\\", "/")
    )

    from aurarouter.config import ConfigLoader
    from aurarouter.fabric import ComputeFabric
    from aurarouter.providers.llamacpp import _cache as llamacpp_cache

    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as tf:
        tf.write(raw_yaml)
        tmp_cfg_path = Path(tf.name)

    os.environ["AURAROUTER_BACKEND"] = PKG_NAME
    try:
        cfg = ConfigLoader(config_path=str(tmp_cfg_path))
        fabric = ComputeFabric(cfg)

        t0 = time.perf_counter()
        coding_res = fabric.execute(
            "coding",
            "Write a single-line Python lambda that squares x. Reply with only the code.",
        )
        coding_s = time.perf_counter() - t0

        t1 = time.perf_counter()
        reasoning_res = fabric.execute(
            "reasoning",
            "What is 17 + 25? Reply with just the number.",
        )
        reasoning_s = time.perf_counter() - t1

        if not coding_res or not getattr(coding_res, "text", "").strip():
            raise RuntimeError("Empty coding response from AuraRouter ComputeFabric")
        if not reasoning_res or not getattr(reasoning_res, "text", "").strip():
            raise RuntimeError("Empty reasoning response from AuraRouter ComputeFabric")

        report["inference"] = {
            "status": "passed",
            "execution_mode": "cpu",
            "profile": profile_name,
            "coding_elapsed_s": round(coding_s, 3),
            "coding_preview": coding_res.text.strip()[:120],
            "reasoning_elapsed_s": round(reasoning_s, 3),
            "reasoning_preview": reasoning_res.text.strip()[:120],
        }
    finally:
        llamacpp_cache.shutdown()
        os.environ.pop("AURAROUTER_BACKEND", None)
        tmp_cfg_path.unlink(missing_ok=True)

    if args.json_out:
        args.json_out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
