"""Self-contained XZ payload builder, verifier, and runtime extractor.

Zero third-party dependencies (Python >= 3.12 standard library only).
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import json
import logging
import lzma
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Sequence

PACKAGE_NAME = "aurarouter-win-x64"
DEFAULT_CHUNK_SIZE = 95 * 1024 * 1024
_LZMA_BLOCK_SIZE = 48 * 1024 * 1024
_HASH_CHUNK_BYTES = 1024 * 1024
_MANIFEST_NAME = "payload.manifest.json"
_EXTRACT_MARKER = ".aurarouter_extracted"
_EXTRACT_LOCK = ".aurarouter_extract.lock"
_STALE_LOCK_SECONDS = 300.0

EXCLUDED_ARTIFACT_SUBSTRINGS = (
    "cli-impl",
    "bench-impl",
    "batched-bench-impl",
    "perplexity-impl",
    "quantize-impl",
    "completion-impl",
    "fit-params-impl",
)
EXCLUDED_ARTIFACT_SUFFIXES = (".pdb", ".ilk", ".exp", ".lib", ".a")

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}
_DLL_DIR_HANDLES: dict[str, Any] = {}


def get_backend_logger(name: str = PACKAGE_NAME) -> logging.Logger:
    cleaned = name.strip(".")
    if not cleaned:
        return logging.getLogger("AuraRouter.Backend")
    if cleaned.startswith("AuraRouter.Backend"):
        return logging.getLogger(cleaned)
    return logging.getLogger(f"AuraRouter.Backend.{cleaned}")


def detect_platform() -> str:
    machine = platform.machine().lower()
    if sys.platform == "win32" and machine in ("amd64", "x86_64"):
        return "win-x64"
    if sys.platform == "linux" and machine == "x86_64":
        return "linux-x64"
    if sys.platform == "darwin" and machine == "arm64":
        return "macos-arm64"
    if sys.platform == "darwin" and machine == "x86_64":
        return "macos-x64"
    raise RuntimeError(f"Unsupported platform: {sys.platform}/{machine}")


def is_excluded_artifact(name: str) -> bool:
    lower = name.lower()
    if any(sub in lower for sub in EXCLUDED_ARTIFACT_SUBSTRINGS):
        return True
    if any(lower.endswith(sfx) for sfx in EXCLUDED_ARTIFACT_SUFFIXES):
        return True
    return False


def classify_layer(filename: str) -> str:
    del filename
    return "engine"


def _sha256_bytes(data: bytes | memoryview) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _xz_filters_for_platform(platform_id: str) -> list[dict[str, Any]]:
    preset = 4
    dict_size = 32 * 1024 * 1024
    if platform_id.endswith("arm64"):
        return [
            {"id": lzma.FILTER_ARM64},
            {"id": lzma.FILTER_LZMA2, "preset": preset, "dict_size": dict_size},
        ]
    if platform_id.endswith("x64"):
        return [
            {"id": lzma.FILTER_X86},
            {"id": lzma.FILTER_LZMA2, "preset": preset, "dict_size": dict_size},
        ]
    return [{"id": lzma.FILTER_LZMA2, "preset": preset, "dict_size": dict_size}]


def _compress_xz_block(args: tuple[memoryview, list[dict[str, Any]]]) -> bytes:
    block, filters = args
    return lzma.compress(
        block,
        format=lzma.FORMAT_XZ,
        check=lzma.CHECK_CRC64,
        filters=filters,
    )


def _compress_tar_xz(tar_bytes: bytes, platform_id: str) -> bytes:
    if not tar_bytes:
        return b""
    filters = _xz_filters_for_platform(platform_id)
    view = memoryview(tar_bytes)
    blocks = [view[i : i + _LZMA_BLOCK_SIZE] for i in range(0, len(view), _LZMA_BLOCK_SIZE)]
    if len(blocks) == 1:
        return _compress_xz_block((blocks[0], filters))
    workers = min(len(blocks), max(1, min(8, os.cpu_count() or 4)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        parts = list(pool.map(_compress_xz_block, [(blk, filters) for blk in blocks]))
    return b"".join(parts)


def _build_deterministic_tar(files: Sequence[Path]) -> tuple[bytes, list[dict[str, Any]]]:
    tar_buf = io.BytesIO()
    file_entries: list[dict[str, Any]] = []
    with tarfile.open(fileobj=tar_buf, mode="w:") as tf:
        for path in sorted(files, key=lambda p: p.name):
            ti = tarfile.TarInfo(name=path.name)
            ti.uid = 0
            ti.gid = 0
            ti.uname = ""
            ti.gname = ""
            ti.mtime = 0
            if path.is_symlink():
                target = os.readlink(path)
                ti.type = tarfile.SYMTYPE
                ti.linkname = target
                ti.size = 0
                ti.mode = 0o777
                tf.addfile(ti)
                file_entries.append(
                    {
                        "name": path.name,
                        "size": 0,
                        "sha256": None,
                        "symlink_to": target,
                    }
                )
            else:
                raw = path.read_bytes()
                ti.type = tarfile.REGTYPE
                ti.size = len(raw)
                lower = path.name.lower()
                is_exec = (
                    lower == "llama-server"
                    or lower.endswith((".exe", ".dll", ".dylib"))
                    or ".so" in lower
                )
                ti.mode = 0o755 if is_exec else 0o644
                tf.addfile(ti, io.BytesIO(raw))
                file_entries.append(
                    {
                        "name": path.name,
                        "size": len(raw),
                        "sha256": _sha256_bytes(raw),
                        "symlink_to": None,
                    }
                )
    return tar_buf.getvalue(), file_entries


def _clean_bin_dir_payloads(bin_dir: Path) -> None:
    if not bin_dir.exists():
        return
    for entry in list(bin_dir.iterdir()):
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def pack_directory(
    stage_dir: Path,
    bin_dir: Path,
    *,
    platform_id: str,
    flavor: str = "",
    llama_cpp_build: str = "",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> dict[str, Any]:
    """Pack staged binaries into deterministic ``.tar.xz`` chunks + manifest."""
    if not stage_dir.is_dir():
        raise FileNotFoundError(f"Staging directory does not exist: {stage_dir}")

    staged_files = [
        p
        for p in sorted(stage_dir.iterdir(), key=lambda x: x.name)
        if (p.is_file() or p.is_symlink()) and not is_excluded_artifact(p.name)
    ]
    if not staged_files:
        raise RuntimeError(f"No eligible artifacts found in {stage_dir}")

    layers_meta: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="payload_xz_") as tmp_dir_str:
        tmp_out = Path(tmp_dir_str)
        layer_name = "engine"
        tar_bytes, file_entries = _build_deterministic_tar(staged_files)
        xz_bytes = _compress_tar_xz(tar_bytes, platform_id)

        chunk_entries: list[dict[str, Any]] = []
        if len(xz_bytes) > chunk_size:
            idx = 0
            for offset in range(0, len(xz_bytes), chunk_size):
                part = xz_bytes[offset : offset + chunk_size]
                cname = f"{layer_name}.tar.xz.{idx:02d}"
                (tmp_out / cname).write_bytes(part)
                chunk_entries.append(
                    {
                        "file": cname,
                        "size": len(part),
                        "sha256": _sha256_bytes(part),
                    }
                )
                idx += 1
        else:
            cname = f"{layer_name}.tar.xz"
            (tmp_out / cname).write_bytes(xz_bytes)
            chunk_entries.append(
                {
                    "file": cname,
                    "size": len(xz_bytes),
                    "sha256": _sha256_bytes(xz_bytes),
                }
            )

        layers_meta.append(
            {
                "name": layer_name,
                "raw_bytes": sum(f["size"] for f in file_entries),
                "compressed_bytes": len(xz_bytes),
                "chunks": chunk_entries,
                "files": file_entries,
            }
        )

        canonical_layers = json.dumps(layers_meta, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        manifest: dict[str, Any] = {
            "format_version": 2,
            "compression": "xz",
            "platform": platform_id,
            "flavor": flavor,
            "llama_cpp_build": llama_cpp_build,
            "bundle_sha256": _sha256_bytes(canonical_layers),
            "layers": layers_meta,
        }
        (tmp_out / _MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )

        bin_dir.mkdir(parents=True, exist_ok=True)
        _clean_bin_dir_payloads(bin_dir)
        for out_file in sorted(tmp_out.iterdir(), key=lambda p: p.name):
            shutil.move(str(out_file), str(bin_dir / out_file.name))

    return manifest


def _get_thread_lock(target_dir: Path) -> threading.Lock:
    key = target_dir.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _is_dir_writable(path: Path) -> bool:
    if not path.exists():
        return False
    probe = path / f".write_test_{os.getpid()}_{threading.get_ident()}"
    try:
        probe.touch()
        probe.unlink()
        return True
    except OSError:
        return False


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = getattr(ctypes, "windll", None)
        if kernel32 is not None and hasattr(kernel32, "kernel32"):
            handle = kernel32.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259
                return True
            finally:
                kernel32.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_lock_stale(lock_path: Path, now: float | None = None) -> bool:
    current_ts = time.time() if now is None else now
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if not raw:
        try:
            return (current_ts - lock_path.stat().st_mtime) > _STALE_LOCK_SECONDS
        except OSError:
            return False
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        try:
            return (current_ts - lock_path.stat().st_mtime) > _STALE_LOCK_SECONDS
        except OSError:
            return False
    if not isinstance(payload, dict):
        return False
    lock_ts = payload.get("ts")
    if isinstance(lock_ts, (int, float)) and (current_ts - float(lock_ts)) > _STALE_LOCK_SECONDS:
        return True
    lock_pid = payload.get("pid")
    if isinstance(lock_pid, int) and lock_pid > 0 and not _is_pid_alive(lock_pid):
        return True
    return False


def _acquire_file_lock(lock_path: Path, timeout_s: float = 120.0) -> int:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if _is_lock_stale(lock_path):
                try:
                    lock_path.unlink(missing_ok=True)
                    continue
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out reclaiming stale extraction lock: {lock_path}"
                        )
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for extraction lock: {lock_path}")
            time.sleep(0.05)
            continue
        meta = json.dumps({"pid": os.getpid(), "ts": time.time()}).encode("utf-8")
        try:
            os.write(fd, meta)
        except OSError:
            os.close(fd)
            lock_path.unlink(missing_ok=True)
            raise
        return fd


def _release_file_lock(fd: int, lock_path: Path) -> None:
    try:
        os.close(fd)
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


class _ChunkedReader(io.RawIOBase):
    """Stream bytes sequentially across chunked payload files."""

    def __init__(self, chunks: Sequence[Path]) -> None:
        self._chunks = list(chunks)
        self._index = 0
        self._fh: io.BufferedReader | None = None

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        view = memoryview(b).cast("B")
        total = 0
        while total < len(view):
            if self._fh is None:
                if self._index >= len(self._chunks):
                    break
                self._fh = self._chunks[self._index].open("rb")
                self._index += 1
            n = self._fh.readinto(view[total:])
            if not n:
                self._fh.close()
                self._fh = None
                continue
            total += n
        return total

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        super().close()


def _clear_extracted_files(target_dir: Path) -> None:
    for entry in list(target_dir.iterdir()):
        name = entry.name
        if name in (_EXTRACT_LOCK, _EXTRACT_MARKER, _MANIFEST_NAME):
            continue
        if (
            name == "payload.tar.gz"
            or name.startswith("payload.tar.gz.")
            or name.endswith(".tar.xz")
            or ".tar.xz." in name
        ):
            continue
        if name.endswith(".tmp") and name.startswith(_EXTRACT_MARKER):
            continue
        if entry.is_symlink() or entry.is_file():
            entry.unlink()
        elif entry.is_dir():
            shutil.rmtree(entry)


def _is_v2_ready(
    target_dir: Path,
    binary_name: str,
    signature: str,
    manifest: dict[str, Any],
) -> bool:
    if not (target_dir / binary_name).exists():
        return False
    marker = target_dir / _EXTRACT_MARKER
    if not marker.exists():
        return False
    try:
        if marker.read_text(encoding="utf-8").strip() != signature:
            return False
    except OSError:
        return False
    for layer in manifest.get("layers", []):
        for fentry in layer.get("files", []):
            if fentry.get("symlink_to"):
                continue
            fpath = target_dir / str(fentry.get("name") or "")
            if not fpath.exists():
                return False
            exp_size = fentry.get("size")
            if isinstance(exp_size, int) and fpath.stat().st_size != exp_size:
                return False
    return True


def _extract_v2_layers(
    bin_dir: Path,
    manifest: dict[str, Any],
    target_dir: Path,
    logger: logging.Logger,
) -> None:
    for layer in manifest.get("layers", []):
        layer_name = str(layer.get("name") or "layer")
        chunks: list[Path] = []
        for entry in layer.get("chunks", []):
            fname = str(entry.get("file") or "")
            cpath = bin_dir / fname
            if not cpath.is_file():
                raise FileNotFoundError(f"Missing payload chunk {fname!r} in {bin_dir}")
            expected_sha = str(entry.get("sha256") or "")
            if expected_sha and _sha256_file(cpath) != expected_sha:
                raise RuntimeError(f"Corrupt payload chunk {fname!r}: SHA-256 mismatch")
            chunks.append(cpath)
        if not chunks:
            continue
        logger.info("Extracting v2 layer %s (%d chunk(s)) to %s...", layer_name, len(chunks), target_dir)
        reader = _ChunkedReader(chunks)
        try:
            with io.BufferedReader(reader) as buffered:
                with lzma.open(buffered, "rb") as lzf:
                    with tarfile.open(fileobj=lzf, mode="r|") as tf:
                        tf.extractall(target_dir, filter="data")
        finally:
            reader.close()


def ensure_extracted(
    bin_dir: Path,
    package_name: str = PACKAGE_NAME,
    plat: str | None = None,
    *,
    target_dir: Path | None = None,
) -> Path:
    """Safely assemble and extract v2 ``.tar.xz`` (or v1 ``.tar.gz``) payloads."""
    logger = get_backend_logger(package_name)
    resolved_plat = plat or detect_platform()
    binary_name = "llama-server.exe" if sys.platform == "win32" else "llama-server"

    manifest_path = bin_dir / _MANIFEST_NAME
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        signature = json.dumps(
            {
                "kind": "v2",
                "bundle_sha256": manifest.get("bundle_sha256", ""),
                "manifest_sha256": _sha256_file(manifest_path),
            },
            separators=(",", ":"),
        )
        dest_dir = target_dir or (
            bin_dir
            if _is_dir_writable(bin_dir)
            else Path.home() / ".auracore" / "aurarouter" / "bin" / package_name / resolved_plat
        )
        dest_dir.mkdir(parents=True, exist_ok=True)
        with _get_thread_lock(dest_dir):
            if _is_v2_ready(dest_dir, binary_name, signature, manifest):
                return dest_dir
            lock_path = dest_dir / _EXTRACT_LOCK
            fd = _acquire_file_lock(lock_path)
            try:
                if _is_v2_ready(dest_dir, binary_name, signature, manifest):
                    return dest_dir
                _clear_extracted_files(dest_dir)
                _extract_v2_layers(bin_dir, manifest, dest_dir, logger)
                tmp_marker = dest_dir / f"{_EXTRACT_MARKER}.{os.getpid()}.tmp"
                tmp_marker.write_text(signature, encoding="utf-8")
                os.replace(tmp_marker, dest_dir / _EXTRACT_MARKER)
            finally:
                _release_file_lock(fd, lock_path)
        return dest_dir

    # Backward fallback for v1 payload.tar.gz / payload.tar.gz.00+
    single_archive = bin_dir / "payload.tar.gz"
    chunks = sorted(bin_dir.glob("payload.tar.gz.[0-9][0-9]"))
    if not single_archive.exists() and not chunks:
        return bin_dir

    entries = (
        [[single_archive.name, single_archive.stat().st_size, _sha256_file(single_archive)]]
        if single_archive.exists()
        else [[c.name, c.stat().st_size, _sha256_file(c)] for c in chunks]
    )
    signature = json.dumps({"kind": "v1", "entries": entries}, separators=(",", ":"))
    dest_dir = target_dir or (
        bin_dir
        if _is_dir_writable(bin_dir)
        else Path.home() / ".auracore" / "aurarouter" / "bin" / package_name / resolved_plat
    )
    dest_dir.mkdir(parents=True, exist_ok=True)
    with _get_thread_lock(dest_dir):
        marker = dest_dir / _EXTRACT_MARKER
        if (dest_dir / binary_name).exists() and marker.exists():
            try:
                if marker.read_text(encoding="utf-8").strip() == signature:
                    return dest_dir
            except OSError:
                pass
        lock_path = dest_dir / _EXTRACT_LOCK
        fd = _acquire_file_lock(lock_path)
        try:
            _clear_extracted_files(dest_dir)
            if single_archive.exists():
                with tarfile.open(single_archive, "r:gz") as tf:
                    tf.extractall(dest_dir, filter="data")
            else:
                reader = _ChunkedReader(chunks)
                try:
                    with io.BufferedReader(reader) as buffered:
                        with tarfile.open(fileobj=buffered, mode="r|gz") as tf:
                            tf.extractall(dest_dir, filter="data")
                finally:
                    reader.close()
            tmp_marker = dest_dir / f"{_EXTRACT_MARKER}.{os.getpid()}.tmp"
            tmp_marker.write_text(signature, encoding="utf-8")
            os.replace(tmp_marker, dest_dir / _EXTRACT_MARKER)
        finally:
            _release_file_lock(fd, lock_path)
    return dest_dir


def verify_payload(
    bin_dir: Path,
    package_name: str = PACKAGE_NAME,
    plat: str | None = None,
    *,
    verify_hashes: bool = True,
) -> dict[str, Any]:
    """Verify chunk SHA-256s, extract payload, and validate every extracted file."""
    manifest_path = bin_dir / _MANIFEST_NAME
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing {_MANIFEST_NAME} in {bin_dir}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for layer in manifest.get("layers", []):
        for entry in layer.get("chunks", []):
            cpath = bin_dir / str(entry["file"])
            if not cpath.is_file():
                raise FileNotFoundError(f"Missing chunk: {cpath}")
            if verify_hashes and _sha256_file(cpath) != entry["sha256"]:
                raise RuntimeError(f"Chunk SHA-256 mismatch: {cpath.name}")

    extracted_dir = ensure_extracted(bin_dir, package_name, plat)
    verified_files = 0
    for layer in manifest.get("layers", []):
        for fentry in layer.get("files", []):
            fpath = extracted_dir / str(fentry["name"])
            if fentry.get("symlink_to"):
                if not (fpath.is_symlink() or fpath.exists()):
                    raise FileNotFoundError(f"Missing extracted symlink: {fpath}")
                verified_files += 1
                continue
            if not fpath.is_file():
                raise FileNotFoundError(f"Missing extracted file: {fpath}")
            if fpath.stat().st_size != int(fentry["size"]):
                raise RuntimeError(
                    f"Size mismatch for {fpath.name}: {fpath.stat().st_size} != {fentry['size']}"
                )
            if verify_hashes and fentry.get("sha256"):
                actual_sha = _sha256_file(fpath)
                if actual_sha != fentry["sha256"]:
                    raise RuntimeError(f"SHA-256 mismatch for {fpath.name}")
            verified_files += 1

    return {
        "status": "ok",
        "package_name": package_name,
        "platform": manifest.get("platform"),
        "flavor": manifest.get("flavor"),
        "llama_cpp_build": manifest.get("llama_cpp_build"),
        "bundle_sha256": manifest.get("bundle_sha256"),
        "extracted_dir": str(extracted_dir),
        "verified_files": verified_files,
        "layers": [
            {
                "name": layer["name"],
                "chunks": [c["file"] for c in layer.get("chunks", [])],
                "raw_bytes": layer.get("raw_bytes", 0),
                "compressed_bytes": layer.get("compressed_bytes", 0),
            }
            for layer in manifest.get("layers", [])
        ],
    }


def get_backend_bin_dir(package_file: str | Path, package_name: str = PACKAGE_NAME) -> Path:
    plat = detect_platform()
    pkg_dir = Path(package_file).resolve().parent
    candidate = pkg_dir / "bin" / plat
    if plat == "macos-arm64" and not candidate.exists():
        legacy = pkg_dir / "bin" / "macos-x64"
        if legacy.exists():
            candidate = legacy
            plat = "macos-x64"
    return ensure_extracted(candidate, package_name, plat)


def setup_backend_runtime_environment(bin_dir: Path) -> None:
    resolved = str(bin_dir)
    if sys.platform == "win32" and hasattr(os, "add_dll_directory") and bin_dir.exists():
        if resolved not in _DLL_DIR_HANDLES:
            _DLL_DIR_HANDLES[resolved] = os.add_dll_directory(resolved)
    current_path = os.environ.get("PATH", "")
    path_parts = current_path.split(os.pathsep) if current_path else []
    if resolved not in path_parts:
        os.environ["PATH"] = f"{resolved}{os.pathsep}{current_path}" if current_path else resolved
    if sys.platform == "linux":
        current_ld = os.environ.get("LD_LIBRARY_PATH", "")
        ld_parts = current_ld.split(os.pathsep) if current_ld else []
        if resolved not in ld_parts:
            os.environ["LD_LIBRARY_PATH"] = (
                f"{resolved}{os.pathsep}{current_ld}" if current_ld else resolved
            )


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Manage XZ payloads for {PACKAGE_NAME}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pack = sub.add_parser("pack", help="Compress staged artifacts into .tar.xz chunks")
    p_pack.add_argument("--stage-dir", required=True, type=Path)
    p_pack.add_argument("--bin-dir", required=True, type=Path)
    p_pack.add_argument("--platform", default=None)
    p_pack.add_argument("--flavor", default="")
    p_pack.add_argument("--build-tag", default="")
    p_pack.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)

    p_unpack = sub.add_parser("unpack", help="Extract payload for a platform")
    p_unpack.add_argument("--platform", default=None)
    p_unpack.add_argument("--target-dir", default=None, type=Path)
    p_unpack.add_argument("--verify-hashes", action="store_true")

    p_verify = sub.add_parser("verify", help="Verify chunk and extracted file SHA-256 checksums")
    p_verify.add_argument("--platform", default=None)

    p_info = sub.add_parser("info", help="Print payload manifest summary as JSON")
    p_info.add_argument("--platform", default=None)

    args = parser.parse_args(argv)
    plat = args.platform or detect_platform()
    pkg_dir = Path(__file__).resolve().parent
    default_bin_dir = pkg_dir / "bin" / plat

    if args.cmd == "pack":
        manifest = pack_directory(
            args.stage_dir,
            args.bin_dir,
            platform_id=plat,
            flavor=args.flavor,
            llama_cpp_build=args.build_tag,
            chunk_size=args.chunk_size,
        )
        print(json.dumps(manifest, indent=2))
        return 0

    if args.cmd == "unpack":
        out = ensure_extracted(default_bin_dir, PACKAGE_NAME, plat, target_dir=args.target_dir)
        if args.verify_hashes:
            res = verify_payload(default_bin_dir, PACKAGE_NAME, plat, verify_hashes=True)
            print(json.dumps(res, indent=2))
        else:
            print(json.dumps({"extracted_dir": str(out), "platform": plat}, indent=2))
        return 0

    if args.cmd == "verify":
        res = verify_payload(default_bin_dir, PACKAGE_NAME, plat, verify_hashes=True)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "info":
        mpath = default_bin_dir / _MANIFEST_NAME
        if not mpath.is_file():
            print(json.dumps({"status": "no_manifest", "bin_dir": str(default_bin_dir)}, indent=2))
            return 1
        print(mpath.read_text(encoding="utf-8"))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(_cli())
