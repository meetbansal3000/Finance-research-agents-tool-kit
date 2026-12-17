"""
tools/file_io.py - Unified Cross-Platform File Locking, Atomic JSON Writes & Rotating JSONL Appends.

Shared by `tools/paper_trading.py`, `tools/auto_portfolio_manager.py`, `tools/risk_budget.py`,
and `tools/sleeve_tracker.py` to prevent Windows PermissionError / truncation races and unbounded
runtime JSONL growth.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Union

try:
    from filelock import FileLock
except ImportError:  # pragma: no cover - stdlib fallback for minimal environments
    class FileLock:  # type: ignore[no-redef]
        """Minimal cross-platform advisory file lock fallback when `filelock` is absent."""

        def __init__(self, lock_file: Union[str, os.PathLike[str]], timeout: float = 10.0) -> None:
            self.lock_file = str(lock_file)
            self.timeout = float(timeout)
            self._fh: Any = None

        def __enter__(self) -> "FileLock":
            if "\x00" in self.lock_file:
                raise ValueError("Invalid null byte in lock_file path")
            abs_lock = os.path.normpath(os.path.abspath(self.lock_file))
            lock_dir = os.path.normpath(os.path.abspath(os.path.dirname(abs_lock)))
            if not abs_lock.startswith(lock_dir + os.sep):
                raise ValueError(f"Unsafe lock_file path: {abs_lock!r}")
            os.makedirs(lock_dir, exist_ok=True)
            self._fh = open(abs_lock, "a+", encoding="utf-8")
            deadline = time.monotonic() + max(0.1, self.timeout)
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring lock {self.lock_file}")
                    time.sleep(0.02)

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            if self._fh is not None:
                try:
                    if os.name == "nt":
                        import msvcrt
                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                finally:
                    self._fh.close()
                    self._fh = None


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_THREAD_LOCKS: Dict[str, threading.RLock] = {}

DEFAULT_JSONL_MAX_BYTES = 10 * 1024 * 1024


def get_path_thread_lock(target_path: Union[str, os.PathLike[str]]) -> threading.RLock:
    """Return a per-normalized-path reentrant thread lock guarding file mutations."""
    norm = os.path.normpath(os.path.abspath(str(target_path)))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_THREAD_LOCKS.get(norm)
        if lock is None:
            lock = threading.RLock()
            _PATH_THREAD_LOCKS[norm] = lock
        return lock


def _validated_target_path(path: Union[str, os.PathLike[str]]) -> tuple[str, str]:
    raw = str(path or "")
    if not raw or "\x00" in raw:
        raise ValueError("Invalid null byte or empty path")
    target_path = os.path.normpath(os.path.abspath(raw))
    parent = os.path.normpath(os.path.abspath(os.path.dirname(target_path)))
    if not target_path.startswith(parent + os.sep):
        raise ValueError(f"Unsafe file path: {target_path!r}")
    return target_path, parent


def atomic_write_json(
    path: Union[str, os.PathLike[str]],
    payload: Any,
    *,
    replace_fn: Callable[[str, str], None] = os.replace,
    sleep_fn: Callable[[float], None] = time.sleep,
    allow_inplace_fallback: bool = False,
) -> Path:
    """Atomically write JSON with per-path thread + file locking, fsync, and Windows retry backoff."""
    target_path, parent = _validated_target_path(path)
    os.makedirs(parent, exist_ok=True)
    name = os.path.basename(target_path)
    lock_path, _ = _validated_target_path(os.path.join(parent, f"{name}.lock"))
    tmp_path, _ = _validated_target_path(
        os.path.join(parent, f"{name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}")
    )
    serialized = json.dumps(payload, indent=2, default=str)

    with get_path_thread_lock(target_path):
        with FileLock(lock_path, timeout=10.0):
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    f.write(serialized)
                    f.flush()
                    os.fsync(f.fileno())
                last_err: Exception | None = None
                for attempt in range(20):
                    try:
                        replace_fn(tmp_path, target_path)
                        return Path(target_path)
                    except (PermissionError, OSError) as exc:
                        last_err = exc
                        if attempt < 19:
                            sleep_fn(min(0.15, 0.02 * (attempt + 1)))
                if allow_inplace_fallback and isinstance(last_err, PermissionError) and os.path.isfile(target_path):
                    # Windows readers using standard open() omit FILE_SHARE_DELETE, blocking os.replace
                    # while still permitting an in-place overwrite under the writer FileLock.
                    with open(target_path, "w", encoding="utf-8") as f:
                        f.write(serialized)
                        f.flush()
                        os.fsync(f.fileno())
                    return Path(target_path)
                if last_err is not None:
                    raise last_err
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
    return Path(target_path)


def _rotate_if_needed(target_path: str, max_bytes: int, backup_count: int) -> None:
    if max_bytes <= 0 or backup_count <= 0 or not os.path.isfile(target_path):
        return
    if os.path.getsize(target_path) < max_bytes:
        return
    for idx in range(backup_count, 1, -1):
        src = f"{target_path}.{idx - 1}"
        dst = f"{target_path}.{idx}"
        if os.path.isfile(src):
            os.replace(src, dst)
    os.replace(target_path, f"{target_path}.1")


def append_jsonl_rotating(
    path: Union[str, os.PathLike[str]],
    record: Dict[str, Any],
    *,
    max_bytes: int = DEFAULT_JSONL_MAX_BYTES,
    backup_count: int = 3,
) -> Path:
    """Thread-safe and process-locked JSONL append with automatic size-based rotation."""
    target_path, parent = _validated_target_path(path)
    lock_path, _ = _validated_target_path(f"{target_path}.lock")
    line = json.dumps(record, default=str) + "\n"
    with get_path_thread_lock(target_path):
        with FileLock(lock_path, timeout=10.0):
            os.makedirs(parent, exist_ok=True)
            _rotate_if_needed(target_path, int(max_bytes), int(backup_count))
            with open(target_path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
    return Path(target_path)
