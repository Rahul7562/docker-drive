"""Shared utilities for Docker Drive Manager.

Standard library only.  All user-facing errors derive from AppError so the CLI
can map failures to meaningful exit codes without leaking tracebacks.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterable, Iterator, Optional, Sequence

APP_NAME = "docker-drive"
TOOL_VERSION = "2.0.0"
SCHEMA_VERSION = 1

suppress = contextlib.suppress

# Exit codes (documented in README).
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_CLEANUP = 4
EXIT_NOT_RUNNING = 5
EXIT_VERIFY = 6
EXIT_SPACE = 7
EXIT_LOCK = 8


class AppError(Exception):
    def __init__(self, message: str, exit_code: int = EXIT_ERROR, hint: str = ""):
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.hint = hint


class UsageError(AppError):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message, EXIT_USAGE, hint)


class ConflictError(AppError):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message, EXIT_CONFLICT, hint)


class VerifyError(AppError):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message, EXIT_VERIFY, hint)


class SpaceError(AppError):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message, EXIT_SPACE, hint)


class LockError(AppError):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message, EXIT_LOCK, hint)


class CleanupError(AppError):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message, EXIT_CLEANUP, hint)


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_utc(value: str) -> _dt.datetime:
    return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def format_bytes(num: int | float | None) -> str:
    if num is None:
        return "?"
    n = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.2f} {unit}"
        n /= 1024.0
    return f"{n:.2f} TiB"


def format_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f}s"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    return f"{m}m{s:02d}s"


def human_count(n: int) -> str:
    return f"{n:,}"


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_size(path: str) -> int:
    return os.path.getsize(path)


def ensure_dir(path: str, mode: int = 0o700) -> str:
    os.makedirs(path, mode=mode, exist_ok=True)
    return path


def atomic_write_bytes(path: str, data: bytes, mode: int = 0o600) -> None:
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ddm-", dir=parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def atomic_write_json(path: str, obj: Any, mode: int = 0o600) -> None:
    data = json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=False).encode() + b"\n"
    atomic_write_bytes(path, data, mode)


def read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=False).encode() + b"\n"


def which(cmd: str) -> Optional[str]:
    return shutil.which(cmd)


def host_port_free(host_ip: str, port: int, proto: str) -> bool:
    """True when the host can bind the given address/port."""
    if port <= 0:
        return True
    ip = host_ip or "0.0.0.0"
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    socktype = socket.SOCK_STREAM if proto == "tcp" else socket.SOCK_DGRAM
    s = socket.socket(family, socktype)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((ip, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def find_free_port(host_ip: str, proto: str = "tcp") -> int:
    ip = host_ip or "0.0.0.0"
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    socktype = socket.SOCK_STREAM if proto == "tcp" else socket.SOCK_DGRAM
    s = socket.socket(family, socktype)
    try:
        s.bind((ip, 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def command_version(cmd: Sequence[str]) -> str:
    try:
        p = subprocess.run(list(cmd), capture_output=True, text=True, timeout=10)
        return (p.stdout or p.stderr).splitlines()[0].strip()
    except Exception:
        return ""


def run(
    cmd: Sequence[str],
    *,
    input_data: Optional[bytes] = None,
    capture: bool = True,
    check: bool = True,
    timeout: Optional[float] = None,
    env: Optional[dict] = None,
    cwd: Optional[str] = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """Run a command; raise AppError with a useful message on failure."""
    try:
        p = subprocess.run(
            list(cmd),
            input=input_data,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            timeout=timeout,
            env=env,
            cwd=cwd,
            text=text,
        )
    except FileNotFoundError as exc:
        raise AppError(f"required executable not found: {cmd[0]}", hint="Install it or fix PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise AppError(f"command timed out after {timeout}s: {' '.join(cmd[:4])}") from exc
    if check and p.returncode != 0:
        err = (p.stderr or "") if text else (p.stderr or b"").decode(errors="replace")
        out = (p.stdout or "") if text else (p.stdout or b"").decode(errors="replace")
        detail = (err or out or "").strip()
        if len(detail) > 4000:
            detail = detail[-4000:]
        raise AppError(
            f"command failed (exit {p.returncode}): {' '.join(cmd[:6])}"
            + (f"\n{detail}" if detail else "")
        )
    return p


def run_json(cmd: Sequence[str], *, check: bool = True) -> Any:
    p = run(cmd, capture=True, check=check)
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError as exc:
        raise AppError(f"unexpected JSON from command: {' '.join(cmd[:4])}") from exc


def tail_text(data: bytes | str, limit: int = 2000) -> str:
    if isinstance(data, bytes):
        data = data.decode(errors="replace")
    data = data.strip()
    return data[-limit:]


def is_tty() -> bool:
    return sys.stderr.isatty() and sys.stdout.isatty()


def print_step(n: int, total: int, text: str) -> None:
    print(f"[{n}/{total}] {text}", flush=True)


def print_kv(label: str, value: str) -> None:
    print(f"{label:<12}: {value}")


class Progress:
    """Lightweight byte progress meter (no threads; call update())."""

    def __init__(self, label: str, total: Optional[int] = None, enabled: Optional[bool] = None):
        self.label = label
        self.total = total
        self.enabled = is_tty() if enabled is None else enabled
        self.bytes = 0
        self.started = time.monotonic()
        self._last = 0.0

    def update(self, n: int, force: bool = False) -> None:
        self.bytes += n
        if not self.enabled:
            return
        now = time.monotonic()
        if not force and now - self._last < 1.0:
            return
        self._last = now
        elapsed = max(0.001, now - self.started)
        speed = self.bytes / elapsed
        if self.total:
            pct = min(100.0, 100.0 * self.bytes / self.total)
            line = f"  {self.label}: {format_bytes(self.bytes)} / {format_bytes(self.total)} ({pct:5.1f}%)  {format_bytes(speed)}/s"
        else:
            line = f"  {self.label}: {format_bytes(self.bytes)}  {format_bytes(speed)}/s"
        print("\r" + line[:160], end="", file=sys.stderr, flush=True)

    def finish(self) -> None:
        if self.enabled and self.bytes:
            self.update(0, force=True)
            print(file=sys.stderr, flush=True)


class FileLock:
    """Advisory local lock; prevents concurrent operations on one environment."""

    def __init__(self, path: str, timeout: float = 60.0):
        self.path = path
        self.timeout = timeout
        self._fh = None

    def __enter__(self) -> "FileLock":
        ensure_dir(os.path.dirname(self.path), mode=0o700)
        self._fh = open(self.path, "a+", encoding="utf-8")
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    raise LockError(
                        f"another operation holds the lock: {self.path}",
                        hint="Wait for it to finish, or remove a stale lock only after checking no process is active.",
                    )
                time.sleep(0.5)
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(f"pid={os.getpid()} time={utc_now()}\n")
        self._fh.flush()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fh is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None


def sanitize_component(value: str, *, max_len: int = 120) -> str:
    """Filesystem-safe display component; never returns '.' or '..'."""
    value = value.strip()
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value)
    value = value.strip(".-")
    if not value:
        value = "item"
    return value[:max_len]


def safe_join(base: str, *parts: str) -> str:
    """Join a relative archive path under base, rejecting traversal."""
    base_abs = os.path.abspath(base)
    for part in parts:
        if not part or os.path.isabs(part):
            raise AppError(f"unsafe path component: {part!r}")
        norm = os.path.normpath(part)
        if norm == ".." or norm.startswith("../") or norm.startswith(".." + os.sep):
            raise AppError(f"unsafe path traversal in: {part!r}")
    target = os.path.abspath(os.path.join(base_abs, *parts))
    if target != base_abs and not target.startswith(base_abs + os.sep):
        raise AppError(f"path escapes intended directory: {target}")
    return target


def is_relative_safe(path: str) -> bool:
    if not path or os.path.isabs(path) or "\x00" in path or "\n" in path:
        return False
    norm = os.path.normpath(path)
    return norm != ".." and not norm.startswith("../") and not norm.startswith(".." + os.sep)


def path_is_within(child: str, parent: str) -> bool:
    child_abs = os.path.abspath(child)
    parent_abs = os.path.abspath(parent)
    if child_abs == parent_abs:
        return True
    return child_abs.startswith(parent_abs + os.sep)


def paths_overlap(a: str, b: str) -> bool:
    return path_is_within(a, b) or path_is_within(b, a)


DANGEROUS_DELETE_ROOTS = {
    "/",
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/home",
    "/lib",
    "/lib64",
    "/opt",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/srv",
    "/sys",
    "/tmp",
    "/usr",
    "/var",
    "/var/lib",
    "/var/lib/docker",
}


def validate_deletable_path(path: str, *, protected_roots: Iterable[str] = ()) -> str:
    """Refuse catastrophic bind-path deletions.  Returns the absolute realpath."""
    if not path or "\x00" in path or "\n" in path:
        raise AppError(f"invalid deletion path: {path!r}")
    if not os.path.isabs(path):
        raise AppError(f"refusing to delete non-absolute path: {path!r}")
    real = os.path.realpath(path)
    if real in DANGEROUS_DELETE_ROOTS:
        raise AppError(f"refusing to delete protected root directory: {real}")
    if len([p for p in real.split(os.sep) if p]) < 2:
        raise AppError(f"refusing to delete top-level path: {real}")
    for root in protected_roots:
        if not root:
            continue
        root_real = os.path.realpath(root)
        if path_is_within(root_real, real):
            # Deleting real would delete the protected root (e.g. $HOME or CWD).
            raise AppError(f"refusing to delete {real}: it contains protected path {root_real}")
    if os.path.ismount(real):
        raise AppError(f"refusing to delete mount point: {real}")
    return real


def open_tmp_file(config, prefix: str) -> tuple[str, Any]:
    ensure_dir(config.temp_dir, mode=0o700)
    fd, path = tempfile.mkstemp(prefix=prefix, dir=config.temp_dir)
    return path, os.fdopen(fd, "w+b")


def remove_file(path: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


def remove_empty_dir(path: str) -> None:
    with contextlib.suppress(OSError):
        os.rmdir(path)


def disk_usage(path: str) -> shutil._ntuple_diskusage:  # type: ignore[name-defined]
    return shutil.disk_usage(path)


def umask_mode() -> int:
    return os.umask(0)


def parse_bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


def quote_sh(value: str) -> str:
    # shlex.quote without importing it repeatedly
    import shlex

    return shlex.quote(value)


class StderrCapture:
    """Collect subprocess stderr in a temp file to avoid pipe deadlocks."""

    def __init__(self, directory: str, prefix: str):
        ensure_dir(directory, mode=0o700)
        fd, self.path = tempfile.mkstemp(prefix=prefix, dir=directory)
        self.fh = os.fdopen(fd, "w+b")

    def close(self) -> str:
        self.fh.flush()
        self.fh.seek(0)
        data = self.fh.read(16384).decode(errors="replace")
        self.fh.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        return data.strip()

    def abort(self) -> None:
        with contextlib.suppress(Exception):
            self.fh.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
