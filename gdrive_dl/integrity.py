"""Failsafe integrity verification, storage health checks, and cross-architecture hardware tuning."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import tempfile
import threading
import time
from typing import Callable, Optional
import zlib

from .path_utils import format_bytes, strip_fs_prefix, to_fs_path

DEFAULT_BLOCK_SIZE = 4 * 1024 * 1024  # 4 MiB blocks for partial-file integrity & surgical repair
LARGE_FILE_BLOCK_SIZE = 16 * 1024 * 1024  # 16 MiB blocks for files > 16 GiB
LARGE_FILE_THRESHOLD = 16 * 1024 * 1024 * 1024
FAT32_MAX_FILE_BYTES = (4 * 1024 * 1024 * 1024) - 1  # 4,294,967,295 bytes
_DEFAULT_IO_CHUNK = 1024 * 1024  # 1 MiB
_STORAGE_PROBE_BYTES = 4096


@dataclass(frozen=True)
class HardwareProfile:
    """Detected CPU/OS/accelerator capabilities for cross-platform tuning."""

    arch: str
    os_name: str
    platform_label: str
    cpu_cores: int
    verify_workers: int
    io_buffer_bytes: int
    hash_backend: str
    optional_accelerators: tuple[str, ...]
    gpu_libraries: tuple[str, ...]
    note: str


@dataclass(frozen=True)
class StorageHealth:
    """Result of probing the destination storage volume before downloading."""

    ok: bool
    dest_dir: str
    free_bytes: int
    total_bytes: int
    fs_type: str
    writable: bool
    roundtrip_verified: bool
    warnings: tuple[str, ...]
    error: str = ""


def _normalize_arch() -> str:
    raw = (platform.machine() or "").strip().lower()
    if raw in ("amd64", "x86_64", "x64"):
        return "x86_64"
    if raw in ("arm64", "aarch64"):
        return "arm64"
    if raw in ("x86", "i386", "i686"):
        return "x86"
    return raw or "unknown"


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def detect_hardware_profile() -> HardwareProfile:
    """Inspect local architecture and hash accelerators without spawning subprocesses."""
    arch = _normalize_arch()
    cores = max(1, os.cpu_count() or 1)
    if sys.platform == "win32":
        os_name = "Windows"
    elif sys.platform == "darwin":
        os_name = "macOS Apple Silicon" if arch == "arm64" else "macOS Intel"
    else:
        os_name = "Linux"
    platform_label = f"{os_name} ({arch})"

    # OpenSSL-backed C hashing in Python automatically utilizes SHA-NI / AVX2 / ARMv8 Crypto / Apple Silicon SHA2.
    if sys.version_info >= (3, 11):
        hash_backend = "OpenSSL C + file_digest (native CPU SHA/SIMD)"
    else:
        hash_backend = "OpenSSL C streaming (native CPU SHA/SIMD)"

    # Cap parallel file-verify workers so SSDs fly without thrashing spinning HDDs.
    verify_workers = max(1, min(6, cores // 2 if cores >= 4 else cores))

    # Larger buffered reads/writes cut syscalls cleanly on modern NVMe/SSD/APU memory buses.
    io_buffer_bytes = 4 * 1024 * 1024 if cores >= 4 else 1 * 1024 * 1024

    opt_accels = tuple(name for name in ("xxhash", "blake3") if _module_available(name))
    gpu_libs = tuple(name for name in ("torch", "cupy", "pyopencl", "numba") if _module_available(name))

    # Honest, practical note about download vs compute hardware.
    note = (
        "Verbatim byte-copy downloads are network/disk-bound; hashing uses native OpenSSL C "
        "(auto-accelerated on x86_64 SHA-NI, ARMv8 Crypto, and Apple Silicon). "
        "GPU/quantum hardware cannot accelerate HTTPS file transfers or arbitrary file MD5/SHA-256."
    )
    return HardwareProfile(
        arch=arch,
        os_name=os_name,
        platform_label=platform_label,
        cpu_cores=cores,
        verify_workers=verify_workers,
        io_buffer_bytes=io_buffer_bytes,
        hash_backend=hash_backend,
        optional_accelerators=opt_accels,
        gpu_libraries=gpu_libs,
        note=note,
    )


def choose_block_size(expected_size: Optional[int]) -> int:
    if expected_size is not None and expected_size > LARGE_FILE_THRESHOLD:
        return LARGE_FILE_BLOCK_SIZE
    return DEFAULT_BLOCK_SIZE


def get_filesystem_type(path: str | os.PathLike[str]) -> str:
    """Return filesystem name (e.g., NTFS, FAT32, exFAT, APFS, ext4) without spawning consoles."""
    target = Path(strip_fs_prefix(os.path.abspath(os.fspath(path))))
    while not target.exists() and target.parent != target:
        target = target.parent

    if os.name == "nt":
        try:
            anchor = str(target.anchor or target)
            fs_buf = ctypes.create_unicode_buffer(64)
            vol_buf = ctypes.create_unicode_buffer(261)
            ok = ctypes.windll.kernel32.GetVolumeInformationW(  # type: ignore[attr-defined]
                ctypes.c_wchar_p(anchor),
                vol_buf,
                len(vol_buf),
                None,
                None,
                None,
                fs_buf,
                len(fs_buf),
            )
            if ok and fs_buf.value:
                return fs_buf.value
        except Exception:
            return "unknown"
        return "unknown"

    # Best-effort POSIX mount table lookup (Linux /proc/mounts).
    if sys.platform.startswith("linux") and os.path.isfile("/proc/mounts"):
        try:
            abs_target = os.path.realpath(str(target))
            best_mount = ""
            best_fs = "unknown"
            with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) < 3:
                        continue
                    mnt = parts[1].replace("\\040", " ")
                    fstype = parts[2]
                    if abs_target == mnt or abs_target.startswith(mnt.rstrip("/") + "/") or mnt == "/":
                        if len(mnt) >= len(best_mount):
                            best_mount = mnt
                            best_fs = fstype
            return best_fs
        except OSError:
            return "unknown"

    return "unknown"


def check_storage_health(
    dest_dir: str,
    *,
    min_free_disk_mb: int = 100,
    expected_max_file_size: Optional[int] = None,
    do_write_probe: bool = True,
) -> StorageHealth:
    """Verify destination directory exists, is writable, passes a byte-exact roundtrip probe, and has free space."""
    abs_dest = os.path.abspath(dest_dir)
    warnings: list[str] = []

    try:
        os.makedirs(to_fs_path(abs_dest), exist_ok=True)
    except OSError as exc:
        return StorageHealth(
            ok=False,
            dest_dir=abs_dest,
            free_bytes=0,
            total_bytes=0,
            fs_type="unknown",
            writable=False,
            roundtrip_verified=False,
            warnings=(),
            error=f"Cannot access destination folder: {exc}",
        )

    try:
        usage = shutil.disk_usage(strip_fs_prefix(abs_dest))
        free_bytes = usage.free
        total_bytes = usage.total
    except OSError as exc:
        return StorageHealth(
            ok=False,
            dest_dir=abs_dest,
            free_bytes=0,
            total_bytes=0,
            fs_type="unknown",
            writable=False,
            roundtrip_verified=False,
            warnings=(),
            error=f"Cannot query disk space: {exc}",
        )

    fs_type = get_filesystem_type(abs_dest)
    fs_upper = fs_type.upper()
    if fs_upper == "FAT32":
        if expected_max_file_size is not None and expected_max_file_size > FAT32_MAX_FILE_BYTES:
            warnings.append(
                f"Destination uses FAT32, which cannot store files larger than 4 GB "
                f"(largest queued file is {format_bytes(expected_max_file_size)}). Use NTFS/exFAT/APFS/ext4."
            )
        else:
            warnings.append("Destination uses FAT32 (4 GB max single-file size limit).")

    reserve_bytes = max(0, min_free_disk_mb) * 1024 * 1024
    if free_bytes < reserve_bytes:
        return StorageHealth(
            ok=False,
            dest_dir=abs_dest,
            free_bytes=free_bytes,
            total_bytes=total_bytes,
            fs_type=fs_type,
            writable=False,
            roundtrip_verified=False,
            warnings=tuple(warnings),
            error=(
                f"Low disk space: {format_bytes(free_bytes)} free, "
                f"below {min_free_disk_mb} MB safety reserve."
            ),
        )

    writable = True
    roundtrip_ok = False
    if do_write_probe:
        probe_path: Optional[str] = None
        try:
            # Deterministic non-uniform pattern catches zero-fill / stuck-bit / read-only storage issues.
            payload = os.urandom(_STORAGE_PROBE_BYTES)
            expected_digest = hashlib.sha256(payload).digest()
            fd, probe_path = tempfile.mkstemp(prefix=".gdrive_dl_probe_", dir=strip_fs_prefix(abs_dest))
            try:
                os.write(fd, payload)
                os.fsync(fd)
            finally:
                os.close(fd)
            with open(probe_path, "rb") as fh:
                read_back = fh.read()
            if hashlib.sha256(read_back).digest() != expected_digest:
                return StorageHealth(
                    ok=False,
                    dest_dir=abs_dest,
                    free_bytes=free_bytes,
                    total_bytes=total_bytes,
                    fs_type=fs_type,
                    writable=True,
                    roundtrip_verified=False,
                    warnings=tuple(warnings),
                    error=(
                        "Storage integrity probe FAILED — written test bytes did not match read-back bytes! "
                        "Check your drive/SD card/USB cable before downloading."
                    ),
                )
            roundtrip_ok = True
        except OSError as exc:
            writable = False
            return StorageHealth(
                ok=False,
                dest_dir=abs_dest,
                free_bytes=free_bytes,
                total_bytes=total_bytes,
                fs_type=fs_type,
                writable=False,
                roundtrip_verified=False,
                warnings=tuple(warnings),
                error=f"Destination folder is not writable or disconnected: {exc}",
            )
        finally:
            if probe_path and os.path.exists(probe_path):
                try:
                    os.remove(probe_path)
                except OSError:
                    pass

    return StorageHealth(
        ok=True,
        dest_dir=abs_dest,
        free_bytes=free_bytes,
        total_bytes=total_bytes,
        fs_type=fs_type,
        writable=writable,
        roundtrip_verified=roundtrip_ok,
        warnings=tuple(warnings),
    )


def compute_file_hashes(
    path: str,
    *,
    need_md5: bool = True,
    need_sha256: bool = True,
    chunk_size: int = _DEFAULT_IO_CHUNK,
    stop_event: Optional[threading.Event] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Compute MD5 and/or SHA-256 in a SINGLE disk read pass using native OpenSSL C hashing."""
    fs_path = to_fs_path(path)
    if not need_md5 and not need_sha256:
        return None, None

    # Use C-level hashlib.file_digest (Python 3.11+) when computing a single algorithm for peak speed.
    if hasattr(hashlib, "file_digest") and stop_event is None and (need_md5 ^ need_sha256):
        alg = "md5" if need_md5 else "sha256"
        with open(fs_path, "rb", buffering=0) as fh:
            digest = hashlib.file_digest(fh, alg).hexdigest()
        return (digest, None) if need_md5 else (None, digest)

    md5_h = hashlib.md5() if need_md5 else None
    sha_h = hashlib.sha256() if need_sha256 else None
    buf = bytearray(max(65536, chunk_size))
    mv = memoryview(buf)
    with open(fs_path, "rb", buffering=0) as fh:
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Hash cancelled")
            n = fh.readinto(mv)
            if not n:
                break
            view = mv[:n]
            if md5_h is not None:
                md5_h.update(view)
            if sha_h is not None:
                sha_h.update(view)
    return (
        md5_h.hexdigest() if md5_h is not None else None,
        sha_h.hexdigest() if sha_h is not None else None,
    )


def compute_bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class BlockHashTracker:
    """Tracks per-block SHA-256 hashes incrementally during streaming download (zero extra disk reads)."""

    def __init__(
        self,
        block_size: int = DEFAULT_BLOCK_SIZE,
        completed_hashes: Optional[list[str]] = None,
    ):
        self.block_size = max(65536, int(block_size))
        self.completed_hashes: list[str] = list(completed_hashes or [])
        self._cur_hasher = hashlib.sha256()
        self._cur_bytes = 0

    def update(self, data: bytes | memoryview) -> None:
        mv = data if isinstance(data, memoryview) else memoryview(data)
        pos = 0
        total = len(mv)
        while pos < total:
            space = self.block_size - self._cur_bytes
            take = min(space, total - pos)
            self._cur_hasher.update(mv[pos : pos + take])
            self._cur_bytes += take
            pos += take
            if self._cur_bytes == self.block_size:
                self.completed_hashes.append(self._cur_hasher.hexdigest())
                self._cur_hasher = hashlib.sha256()
                self._cur_bytes = 0

    @property
    def completed_bytes(self) -> int:
        return len(self.completed_hashes) * self.block_size

    def to_json(self) -> str:
        return json.dumps({"bs": self.block_size, "h": self.completed_hashes}, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: Optional[str], default_block_size: int = DEFAULT_BLOCK_SIZE) -> "BlockHashTracker":
        if not raw:
            return cls(block_size=default_block_size)
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                bs = int(data.get("bs", default_block_size))
                hashes = data.get("h", [])
                if bs >= 65536 and isinstance(hashes, list) and all(isinstance(x, str) for x in hashes):
                    return cls(block_size=bs, completed_hashes=hashes)
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
        return cls(block_size=default_block_size)

    def truncate_to_blocks(self, num_blocks: int) -> None:
        self.completed_hashes = self.completed_hashes[: max(0, num_blocks)]
        self._cur_hasher = hashlib.sha256()
        self._cur_bytes = 0


def verify_partial_blocks(
    part_path: str,
    tracker: BlockHashTracker,
    *,
    stop_event: Optional[threading.Event] = None,
) -> list[int]:
    """Check every completed block stored in `tracker` against `part_path`.

    Returns the sorted list of 0-based corrupted or truncated block indices.
    """
    fs_path = to_fs_path(part_path)
    if not os.path.isfile(fs_path) or not tracker.completed_hashes:
        return []
    file_size = os.path.getsize(fs_path)
    bs = tracker.block_size
    bad_indices: list[int] = []
    with open(fs_path, "rb", buffering=0) as fh:
        for idx, expected_hex in enumerate(tracker.completed_hashes):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Verification cancelled")
            offset = idx * bs
            if offset + bs > file_size:
                bad_indices.append(idx)
                continue
            fh.seek(offset)
            remaining = bs
            h = hashlib.sha256()
            while remaining > 0:
                chunk = fh.read(min(_DEFAULT_IO_CHUNK, remaining))
                if not chunk:
                    break
                h.update(chunk)
                remaining -= len(chunk)
            if remaining != 0 or h.hexdigest() != expected_hex.lower():
                bad_indices.append(idx)
    return bad_indices


def quick_crc32_file(path: str) -> int:
    """Fast hardware-assisted CRC32 helper (available on all platforms via zlib)."""
    crc = 0
    with open(to_fs_path(path), "rb", buffering=0) as fh:
        while True:
            chunk = fh.read(_DEFAULT_IO_CHUNK)
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
    return crc & 0xFFFFFFFF


def benchmark_local_hashing(sample_bytes: int = 16 * 1024 * 1024) -> float:
    """Measure local SHA-256 throughput in MB/s on a tiny in-memory buffer (never touches disk)."""
    buf = b"\xA5" * sample_bytes
    t0 = time.perf_counter()
    hashlib.sha256(buf).digest()
    dt = max(1e-6, time.perf_counter() - t0)
    return (sample_bytes / (1024 * 1024)) / dt
