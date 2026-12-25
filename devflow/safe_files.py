"""Safe path boundary validation and bounded task log readers."""
from __future__ import annotations

from collections.abc import Collection
from pathlib import Path
import re
import stat
from typing import Any


class PathBoundaryError(PermissionError):
    """Raised when a path escapes its allowed root directory (HTTP 403)."""


class InvalidFileTargetError(ValueError):
    """Raised when a file name, suffix, or file type is invalid (HTTP 400)."""


SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_LOG_STAMP_RE = re.compile(r"^(?:(\d{8})-)?(\d{6})-(.+?)-(agy|codex|claude)(?:-(\d+))?\.live\.log$")


def _is_within(target: Path, root: Path) -> bool:
    return target == root or root in target.parents


def _validate_rel_name(
    rel_name: str,
    *,
    allowed_names: Collection[str] | None = None,
    allowed_suffixes: Collection[str] | None = None,
) -> str:
    if not isinstance(rel_name, str) or not rel_name:
        raise InvalidFileTargetError("invalid file name")
    if "/" in rel_name or "\\" in rel_name or rel_name in {".", ".."} or Path(rel_name).name != rel_name:
        raise InvalidFileTargetError("invalid file name")
    if not SAFE_NAME_RE.fullmatch(rel_name):
        raise InvalidFileTargetError("invalid file name")
    if allowed_names is not None and rel_name not in allowed_names:
        raise InvalidFileTargetError(f"disallowed file name: {rel_name}")
    if allowed_suffixes is not None and not any(rel_name.endswith(s) for s in allowed_suffixes):
        raise InvalidFileTargetError(f"disallowed file type: {rel_name}")
    return rel_name


def _validate_root_dir(root_dir: Path, *, outer_root: Path | None = None) -> Path:
    resolved_root = root_dir.resolve(strict=False)
    if outer_root is not None:
        resolved_outer = outer_root.resolve(strict=False)
        if not _is_within(resolved_root, resolved_outer):
            raise PathBoundaryError("directory escapes allowed root")
    return resolved_root


def resolve_safe_file(
    root_dir: Path,
    rel_name: str,
    *,
    outer_root: Path | None = None,
    allowed_names: Collection[str] | None = None,
    allowed_suffixes: Collection[str] | None = None,
) -> Path | None:
    """Resolve a regular file strictly inside `root_dir` (and optional `outer_root`).

    Returns `None` if the file (or `root_dir`) does not exist and does not escape root.
    Raises `InvalidFileTargetError` (400) for disallowed names/types or non-regular files.
    Raises `PathBoundaryError` (403) when a symlink or path escapes `root_dir` or `outer_root`.
    """
    name = _validate_rel_name(rel_name, allowed_names=allowed_names, allowed_suffixes=allowed_suffixes)
    resolved_root = _validate_root_dir(root_dir, outer_root=outer_root)

    if not root_dir.exists() and not root_dir.is_symlink():
        return None
    if root_dir.is_symlink() and not resolved_root.exists():
        return None
    if not resolved_root.is_dir():
        raise InvalidFileTargetError("parent path is not a directory")

    candidate = root_dir / name
    resolved_target = candidate.resolve(strict=False)
    if resolved_root not in resolved_target.parents:
        raise PathBoundaryError(f"path escapes allowed root: {name}")

    if not candidate.exists() and not candidate.is_symlink():
        return None
    if candidate.is_symlink() and not resolved_target.exists():
        return None

    try:
        st = resolved_target.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InvalidFileTargetError(f"unable to stat file: {name}") from exc

    if not stat.S_ISREG(st.st_mode):
        raise InvalidFileTargetError(f"target is not a regular file: {name}")
    return resolved_target


def resolve_safe_write_target(
    root_dir: Path,
    rel_name: str,
    *,
    outer_root: Path | None = None,
    allowed_names: Collection[str] | None = None,
    allowed_suffixes: Collection[str] | None = None,
) -> Path:
    """Validate a file write target inside `root_dir` (and optional `outer_root`).

    Rejects out-of-bounds directory/file symlinks with `PathBoundaryError` (403)
    and rejects non-regular existing targets (directories/FIFOs/devices) with `InvalidFileTargetError` (400).
    """
    name = _validate_rel_name(rel_name, allowed_names=allowed_names, allowed_suffixes=allowed_suffixes)
    resolved_root = _validate_root_dir(root_dir, outer_root=outer_root)

    if root_dir.exists() and not resolved_root.is_dir():
        raise InvalidFileTargetError("parent path is not a directory")

    candidate = root_dir / name
    resolved_target = candidate.resolve(strict=False)
    if resolved_root not in resolved_target.parents:
        raise PathBoundaryError(f"path escapes allowed root: {name}")

    if candidate.exists():
        try:
            st = resolved_target.stat()
        except OSError as exc:
            raise InvalidFileTargetError(f"unable to stat target: {name}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise InvalidFileTargetError(f"target is not a regular file: {name}")
    return candidate


def _log_sort_key(path: Path, st_mtime_ns: int) -> tuple[int, int, str, int, str]:
    name = path.name
    m = _LOG_STAMP_RE.fullmatch(name)
    if m:
        date_part, time_part, _stage, _cli, seq_str = m.groups()
        has_date = 1 if date_part else 0
        stamp = f"{date_part}-{time_part}" if date_part else time_part
        seq = int(seq_str) if seq_str else 1
        return (st_mtime_ns, has_date, stamp, seq, name)
    return (st_mtime_ns, 0, "", 0, name)


def list_task_log_files(
    task_log_dir: Path,
    *,
    logs_root: Path,
    live_only: bool = False,
) -> list[Path]:
    """Return safe regular `.log` (or `.live.log`) files sorted oldest -> newest.

    Raises `PathBoundaryError` if `task_log_dir` escapes `logs_root`.
    Individual unsafe or non-regular entries inside `task_log_dir` are omitted from listings.
    """
    resolved_dir = _validate_root_dir(task_log_dir, outer_root=logs_root)
    if not task_log_dir.exists() and not task_log_dir.is_symlink():
        return []
    if task_log_dir.is_symlink() and not resolved_dir.exists():
        return []
    if not resolved_dir.is_dir():
        raise InvalidFileTargetError("task log path is not a directory")

    suffix = ".live.log" if live_only else ".log"
    entries: list[tuple[tuple[int, int, str, int, str], Path]] = []
    try:
        children = list(task_log_dir.iterdir())
    except OSError:
        return []
    for child in children:
        name = child.name
        if not name.endswith(suffix) or not SAFE_NAME_RE.fullmatch(name):
            continue
        resolved = child.resolve(strict=False)
        if resolved_dir not in resolved.parents:
            continue
        try:
            st = resolved.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        entries.append((_log_sort_key(child, st.st_mtime_ns), resolved))

    entries.sort(key=lambda item: item[0])
    return [path for _, path in entries]


def is_useful_log_line(line: str, *, raw_mode: bool = False) -> bool:
    """Filter verbose Codex OTEL telemetry lines unless `raw_mode=True`."""
    if raw_mode:
        return True
    low = line.lower()
    if "selected model is at capacity" in low or "error.message=" in low:
        return True
    if "codex_otel.log_only" in line or "codex_otel.trace_safe" in line:
        return "tool_call_received" in line
    return True


def read_log_page(
    path: Path,
    *,
    before: int | None = None,
    limit: int = 200,
    raw_mode: bool = False,
    chunk_size: int = 65536,
    max_scan_bytes: int = 4 * 1024 * 1024,
) -> dict[str, Any]:
    """Read up to `limit` filtered lines ending at byte offset `before` (default EOF).

    Uses bounded reverse binary chunk scanning so large log files are never loaded in full.
    Returns `lines`, `line_end_offsets`, `next_before`, `has_more`, `eof_offset`.
    """
    max_lines = max(1, min(int(limit), 1000))
    c_size = max(1024, int(chunk_size))
    scan_cap = max(c_size, int(max_scan_bytes))

    with path.open("rb") as fh:
        fh.seek(0, 2)
        file_size = fh.tell()
        end_offset = file_size if before is None else max(0, min(int(before), file_size))
        if end_offset <= 0:
            return {
                "lines": [],
                "line_end_offsets": [],
                "next_before": 0,
                "has_more": False,
                "eof_offset": file_size,
            }

        collected: list[tuple[int, int, str]] = []
        cursor = end_offset
        carry = b""
        carry_end = end_offset
        scanned = 0
        earliest_complete_offset = end_offset
        hit_limit = False

        while cursor > 0 and len(collected) < max_lines and scanned < scan_cap:
            read_len = min(c_size, cursor, scan_cap - scanned)
            if read_len <= 0:
                break
            chunk_start = cursor - read_len
            fh.seek(chunk_start)
            chunk = fh.read(read_len)
            if not chunk:
                break
            cursor = chunk_start
            scanned += len(chunk)

            buf = chunk + carry
            parts = buf.splitlines(keepends=True)
            if cursor > 0 and parts:
                carry = parts[0]
                carry_end = chunk_start + len(carry)
                complete_parts = parts[1:]
                part_offset = carry_end
            else:
                carry = b""
                carry_end = chunk_start
                complete_parts = parts
                part_offset = chunk_start

            line_spans: list[tuple[int, int, bytes]] = []
            for raw_line in complete_parts:
                l_start = part_offset
                l_end = l_start + len(raw_line)
                part_offset = l_end
                line_spans.append((l_start, l_end, raw_line))

            for l_start, l_end, raw_line in reversed(line_spans):
                earliest_complete_offset = l_start
                text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if is_useful_log_line(text, raw_mode=raw_mode):
                    collected.append((l_start, l_end, text))
                    if len(collected) >= max_lines:
                        hit_limit = True
                        break

        if not collected and carry and earliest_complete_offset == end_offset:
            text = carry.decode("utf-8", errors="replace").rstrip("\r\n")
            earliest_complete_offset = cursor
            if is_useful_log_line(text, raw_mode=raw_mode):
                collected.append((cursor, carry_end, text))

    collected.reverse()
    lines = [text for _, _, text in collected]
    line_end_offsets = [l_end for _, l_end, _ in collected]

    if hit_limit and collected:
        next_before = collected[0][0]
    elif cursor == 0:
        next_before = 0
    else:
        next_before = earliest_complete_offset

    return {
        "lines": lines,
        "line_end_offsets": line_end_offsets,
        "next_before": next_before,
        "has_more": next_before > 0,
        "eof_offset": file_size,
    }
