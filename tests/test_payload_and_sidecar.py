#!/usr/bin/env python3
"""Unit and payload integrity tests for aurarouter-win-x64."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from aurarouter_win_x64 import metadata, payload  # noqa: E402


def test_pack_unpack_verify_and_determinism(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    exe_name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    (stage / exe_name).write_bytes(b"SERVER_BIN" * 500)
    (stage / "ggml.dll").write_bytes(b"CPU_KERNEL" * 600)
    (stage / "llama.dll").write_bytes(b"LLAMA_CORE" * 700)
    # Bloat file should be excluded automatically
    (stage / "llama-cli-impl.dll").write_bytes(b"BLOAT_CLI" * 200)

    bin_a = tmp_path / "bin_a"
    bin_b = tmp_path / "bin_b"
    m_a = payload.pack_directory(
        stage,
        bin_a,
        platform_id="win-x64",
        flavor="Windows CPU",
        llama_cpp_build="b13171",
        chunk_size=2048,
    )
    m_b = payload.pack_directory(
        stage,
        bin_b,
        platform_id="win-x64",
        flavor="Windows CPU",
        llama_cpp_build="b13171",
        chunk_size=2048,
    )

    assert m_a["bundle_sha256"] == m_b["bundle_sha256"]
    layer_names = [layer["name"] for layer in m_a["layers"]]
    assert layer_names == ["engine"]
    all_packed_files = [f["name"] for lyr in m_a["layers"] for f in lyr["files"]]
    assert "llama-cli-impl.dll" not in all_packed_files
    assert "llama.dll" in all_packed_files

    res = payload.verify_payload(bin_a, payload.PACKAGE_NAME, "win-x64", verify_hashes=True)
    assert res["status"] == "ok"
    assert res["verified_files"] == 3
    assert (bin_a / exe_name).is_file()

    # Corrupt one chunk and ensure verify_payload rejects it
    first_chunk = bin_a / m_a["layers"][0]["chunks"][0]["file"]
    first_chunk.write_bytes(b"tampered-bytes")
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        payload.verify_payload(bin_a, payload.PACKAGE_NAME, "win-x64", verify_hashes=True)


def test_example_profiles_valid_yaml() -> None:
    cfg = yaml.safe_load((REPO_ROOT / "examples" / "auraconfig.cpu.yaml").read_text(encoding="utf-8"))
    assert "models" in cfg and "roles" in cfg
    assert set(["router", "coding", "reasoning", "reviewer"]).issubset(cfg["roles"].keys())


def test_cli_info_and_branch_binary_smoke() -> None:
    plat = payload.detect_platform()
    bin_dir = REPO_ROOT / "src" / "aurarouter_win_x64" / "bin" / plat
    manifest_file = bin_dir / "payload.manifest.json"
    if not manifest_file.is_file():
        pytest.skip(f"No bundled payload for {plat}")

    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest["format_version"] == 2
    assert manifest["compression"] == "xz"

    verified = payload.verify_payload(bin_dir, payload.PACKAGE_NAME, plat, verify_hashes=True)
    assert verified["status"] == "ok"

    exe_name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    exe_path = Path(verified["extracted_dir"]) / exe_name
    payload.setup_backend_runtime_environment(Path(verified["extracted_dir"]))
    proc = subprocess.run([str(exe_path), "--version"], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    assert metadata.METADATA["package_name"] == "aurarouter-win-x64"
