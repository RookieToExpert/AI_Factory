"""Transactional YAML configuration persistence with locking, permission preservation, and pre-commit validation."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import stat
import tempfile
import threading
from typing import Any, Callable, TypeVar

import yaml

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

from .config import load_config

log = logging.getLogger("devflow.config_io")

T = TypeVar("T")

_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.RLock] = {}
_THREAD_STATE = threading.local()


class SkipWrite(Exception):
    """Control-flow signal raised by a mutate callback to abort writing without error."""

    def __init__(self, value: Any = None) -> None:
        super().__init__("skip write")
        self.value = value


def _get_path_lock(resolved: Path) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[resolved] = lock
        return lock


def _thread_depths() -> dict[Path, int]:
    depths = getattr(_THREAD_STATE, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_STATE.depths = depths
    return depths


def _open_lock_file(lock_path: Path) -> int:
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lock_path, 0o600)
    except OSError:
        pass
    return fd


def _read_raw_yaml(cfg_path: Path) -> dict[str, Any]:
    if not cfg_path.exists():
        return {}
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("config must be a mapping")
    return data


def update_config_yaml(
    cfg_path: Path,
    mutate: Callable[[dict[str, Any]], T],
    *,
    section_validate: Callable[[dict[str, Any]], None] | None = None,
) -> T:
    """Atomically read, mutate, validate, and replace a YAML config file.

    Guarantees:
    - Process-level RLock per resolved path + POSIX flock on `.<name>.lock` at outermost entry.
    - Re-reads config inside the lock to avoid lost updates.
    - Writes to a unique sibling temp file, fsyncs, and preserves original file permissions (or 0o600).
    - Runs `section_validate(raw)` and, when the baseline config is valid, full `load_config(tmp)`
      before `os.replace`. Any validation error leaves the original file untouched and removes the tmp file.
    """
    resolved = Path(cfg_path).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    path_lock = _get_path_lock(resolved)
    depths = _thread_depths()

    with path_lock:
        depth = depths.get(resolved, 0)
        depths[resolved] = depth + 1
        lock_fd: int | None = None
        try:
            if depth == 0 and fcntl is not None:
                lock_path = resolved.with_name(f".{resolved.name}.lock")
                lock_fd = _open_lock_file(lock_path)
                fcntl.flock(lock_fd, fcntl.LOCK_EX)

            orig_exists = resolved.is_file()
            orig_mode = stat.S_IMODE(resolved.stat().st_mode) if orig_exists else 0o600
            baseline_valid = False
            if orig_exists:
                try:
                    load_config(resolved)
                    baseline_valid = True
                except Exception:
                    baseline_valid = False

            raw = _read_raw_yaml(resolved)
            try:
                result = mutate(raw)
            except SkipWrite as skip:
                return skip.value

            if section_validate is not None:
                try:
                    section_validate(raw)
                except ValueError:
                    raise
                except Exception as exc:
                    raise ValueError(f"config validation failed: {exc}") from exc

            serialized = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)
            fd, tmp_str = tempfile.mkstemp(
                dir=str(resolved.parent),
                prefix=f".{resolved.name}.",
                suffix=".tmp",
            )
            tmp_path = Path(tmp_str)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(serialized)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp_path, orig_mode)

                if baseline_valid:
                    try:
                        load_config(tmp_path)
                    except ValueError as exc:
                        raise ValueError(f"config validation failed: {exc}") from exc
                    except (KeyError, TypeError, yaml.YAMLError, OSError) as exc:
                        raise ValueError(f"config validation failed: {exc}") from exc
                    except Exception as exc:
                        raise ValueError(f"config validation failed: {exc}") from exc
                else:
                    log.warning(
                        "Baseline config %s is not full-loadable; skipping full load_config check and relying on section validation",
                        resolved,
                    )

                os.replace(tmp_path, resolved)
                return result
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
        finally:
            if lock_fd is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
            next_depth = depths.get(resolved, 1) - 1
            if next_depth <= 0:
                depths.pop(resolved, None)
            else:
                depths[resolved] = next_depth
