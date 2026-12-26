"""Thin, explicit wrapper around the native rclone CLI."""

from __future__ import annotations

import datetime as _dt
import errno
import json
import os
import shutil
import subprocess
import tempfile
from typing import Any, Optional

from . import stream, util


def _format_modtime(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _fsync_ignore_unsupported(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ESPIPE, errno.EROFS):
            raise


def _atomic_copy_file(src: str, dst: str) -> None:
    parent = os.path.dirname(dst) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ddm-tmp-", dir=parent)
    try:
        with open(src, "rb") as fin, os.fdopen(fd, "wb") as fout:
            shutil.copyfileobj(fin, fout, length=1024 * 1024)
            fout.flush()
            _fsync_ignore_unsupported(fout.fileno())
        os.replace(tmp, dst)
    except BaseException:
        with util.suppress(OSError):
            os.unlink(tmp)
        raise


def _atomic_write_file(dst: str, data: bytes) -> None:
    parent = os.path.dirname(dst) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ddm-tmp-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fout:
            fout.write(data)
            fout.flush()
            _fsync_ignore_unsupported(fout.fileno())
        os.replace(tmp, dst)
    except BaseException:
        with util.suppress(OSError):
            os.unlink(tmp)
        raise


class RcloneManager:
    def __init__(self, config):
        self.config = config
        self.is_local = bool(getattr(config, "is_local_remote", False))

    def _cmd(self, args: list[str]) -> list[str]:
        return stream._rclone_cmd(self.config, args)

    def _run(self, args: list[str], *, check: bool = True, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
        try:
            p = subprocess.run(
                self._cmd(args),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise util.AppError(
                f"rclone executable not found: {self.config.rclone_bin}",
                hint="Install rclone or set DOCKER_DRIVE_RCLONE.",
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise util.AppError(f"rclone timed out: {' '.join(args[:2])}") from exc
        if check and p.returncode != 0:
            detail = (p.stderr or p.stdout or "").strip()
            raise util.AppError(
                f"rclone failed (exit {p.returncode}): {' '.join(args[:3])}\n{detail[-3000:]}",
                hint="Check rclone authentication with: rclone lsd <remote>:",
            )
        return p

    def check(self, create_root: bool = False) -> None:
        if self.is_local:
            root = self.config.remote_root
            if create_root:
                try:
                    os.makedirs(root, exist_ok=True)
                except OSError as exc:
                    raise util.AppError(f"cannot create Drive storage directory {root}: {exc}") from exc
            if not os.path.isdir(root):
                raise util.AppError(
                    f"storage directory does not exist: {root}",
                    hint="Create it or run dpush; verify the mounted Drive path in config.json.",
                )
            try:
                os.listdir(root)
            except OSError as exc:
                raise util.AppError(f"cannot access storage directory {root}: {exc}") from exc
            return
        if not util.which(self.config.rclone_bin):
            raise util.AppError(
                f"rclone executable not found: {self.config.rclone_bin}",
                hint="Install rclone or set DOCKER_DRIVE_RCLONE.",
            )
        if create_root:
            self._run(["mkdir", self.config.remote_root])
        p = self._run(["lsd", self.config.remote_root], check=False)
        if p.returncode != 0:
            # A non-existent root is distinguishable from auth failure; report both clearly.
            detail = (p.stderr or p.stdout or "").strip()
            if "directory not found" in detail.lower() or "not found" in detail.lower():
                raise util.AppError(
                    f"remote directory does not exist: {self.config.remote_root}",
                    hint="Run dpush (it creates the root) or check config.json rclone.root.",
                )
            raise util.AppError(
                f"cannot access rclone remote {self.config.remote_root}:\n{detail[-3000:]}",
                hint="Verify rclone config and authentication with: rclone lsd <remote>:",
            )

    def stat(self, path: str) -> Optional[dict[str, Any]]:
        if self.is_local:
            try:
                st = os.stat(path)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise util.AppError(f"cannot stat path {path}: {exc}") from exc
            return {
                "Path": os.path.basename(path.rstrip("/")),
                "Name": os.path.basename(path.rstrip("/")),
                "Size": int(st.st_size),
                "IsDir": os.path.isdir(path),
                "ModTime": _format_modtime(st.st_mtime),
            }
        p = self._run(["lsjson", "--stat", path], check=False)
        if p.returncode != 0:
            # rclone exit codes: 3 = directory not found, 4 = file not found.
            if p.returncode in (3, 4):
                return None
            detail = (p.stderr or p.stdout or "").strip()
            if "not found" in detail.lower():
                return None
            raise util.AppError(f"cannot stat remote path {path} (exit {p.returncode}):\n{detail[-2000:]}")
        try:
            return json.loads(p.stdout or "{}")
        except json.JSONDecodeError:
            return None

    def exists(self, path: str) -> bool:
        return self.stat(path) is not None

    def mkdir(self, path: str) -> None:
        if self.is_local:
            try:
                os.makedirs(path, exist_ok=True)
            except OSError as exc:
                raise util.AppError(f"cannot create directory {path}: {exc}") from exc
            return
        self._run(["mkdir", path])

    def list_dirs(self, path: str) -> list[str]:
        if self.is_local:
            if not os.path.isdir(path):
                return []
            try:
                return sorted(
                    name for name in os.listdir(path)
                    if os.path.isdir(os.path.join(path, name))
                )
            except OSError as exc:
                raise util.AppError(f"cannot list directory {path}: {exc}") from exc
        p = self._run(["lsf", path, "--dirs-only", "--max-depth", "1"], check=False)
        if p.returncode != 0:
            detail = (p.stderr or "").lower()
            if "not found" in detail:
                return []
            raise util.AppError(f"cannot list remote directory {path}:\n{p.stderr[-2000:]}")
        out = []
        for line in (p.stdout or "").splitlines():
            name = line.strip().rstrip("/")
            if name:
                out.append(name)
        return sorted(out)

    def list_files(self, path: str) -> list[str]:
        if self.is_local:
            if not os.path.isdir(path):
                return []
            try:
                return sorted(
                    name for name in os.listdir(path)
                    if os.path.isfile(os.path.join(path, name))
                )
            except OSError as exc:
                raise util.AppError(f"cannot list directory {path}: {exc}") from exc
        p = self._run(["lsf", path, "--files-only", "--max-depth", "1"], check=False)
        if p.returncode != 0:
            detail = (p.stderr or "").lower()
            if "not found" in detail:
                return []
            raise util.AppError(f"cannot list remote directory {path}:\n{p.stderr[-2000:]}")
        return sorted(line.strip() for line in (p.stdout or "").splitlines() if line.strip())

    def list_json(self, path: str, *, recursive: bool = False) -> list[dict[str, Any]]:
        if self.is_local:
            if not os.path.isdir(path):
                return []
            out: list[dict[str, Any]] = []
            try:
                if recursive:
                    for dirpath, dirnames, filenames in os.walk(path):
                        dirnames.sort()
                        filenames.sort()
                        for d in dirnames:
                            full = os.path.join(dirpath, d)
                            try:
                                st = os.stat(full)
                            except OSError:
                                continue
                            rel = os.path.relpath(full, path).replace(os.sep, "/")
                            out.append({
                                "Path": rel, "Name": d, "Size": 0, "IsDir": True,
                                "ModTime": _format_modtime(st.st_mtime),
                            })
                        for f in filenames:
                            full = os.path.join(dirpath, f)
                            try:
                                st = os.stat(full)
                            except OSError:
                                continue
                            rel = os.path.relpath(full, path).replace(os.sep, "/")
                            out.append({
                                "Path": rel, "Name": f, "Size": int(st.st_size), "IsDir": False,
                                "ModTime": _format_modtime(st.st_mtime),
                            })
                else:
                    for name in sorted(os.listdir(path)):
                        full = os.path.join(path, name)
                        try:
                            st = os.stat(full)
                        except OSError:
                            continue
                        is_dir = os.path.isdir(full)
                        sz = 0 if is_dir else int(st.st_size)
                        out.append({
                            "Path": name, "Name": name, "Size": sz, "IsDir": is_dir,
                            "ModTime": _format_modtime(st.st_mtime),
                        })
            except OSError as exc:
                raise util.AppError(f"cannot list directory {path}: {exc}") from exc
            return out
        args = ["lsjson", path, "--max-depth", "1"]
        if recursive:
            args = ["lsjson", path, "-R"]
        p = self._run(args, check=False)
        if p.returncode != 0:
            detail = (p.stderr or "").lower()
            if "not found" in detail:
                return []
            raise util.AppError(f"cannot list remote directory {path}:\n{p.stderr[-2000:]}")
        try:
            data = json.loads(p.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise util.AppError(f"invalid JSON listing from rclone for {path}") from exc
        return data if isinstance(data, list) else []

    def read_bytes(self, path: str, limit: int = 8 * 1024 * 1024) -> bytes:
        if self.is_local:
            try:
                with open(path, "rb") as fh:
                    data = fh.read(limit + 1)
            except OSError as exc:
                raise util.AppError(f"cannot read file {path}: {exc}") from exc
            if len(data) > limit:
                raise util.AppError(f"metadata file is unexpectedly large (> {limit} bytes): {path}")
            return data
        # rclone cat --count stops the stream after limit+1 bytes, bounding memory.
        p = subprocess.run(
            self._cmd(["cat", path, "--count", str(limit + 1)]),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=300,
        )
        if p.returncode != 0:
            raise util.AppError(f"cannot read remote file {path}:\n{p.stderr.decode(errors='replace')[-2000:]}")
        if len(p.stdout) > limit:
            raise util.AppError(f"remote metadata file is unexpectedly large (> {limit} bytes): {path}")
        return p.stdout

    def read_json(self, path: str, limit: int = 8 * 1024 * 1024) -> Any:
        data = self.read_bytes(path, limit=limit)
        try:
            return json.loads(data)
        except json.JSONDecodeError as exc:
            raise util.VerifyError(f"remote JSON is invalid: {path}") from exc

    def upload_file(self, local_path: str, remote_path: str) -> None:
        if self.is_local:
            try:
                _atomic_copy_file(local_path, remote_path)
            except OSError as exc:
                raise util.AppError(f"cannot copy {local_path} -> {remote_path}: {exc}") from exc
            return
        self._run(["copyto", local_path, remote_path])

    def write_bytes(self, remote_path: str, data: bytes) -> None:
        if self.is_local:
            try:
                _atomic_write_file(remote_path, data)
            except OSError as exc:
                raise util.AppError(f"cannot write file {remote_path}: {exc}") from exc
            return
        p = subprocess.run(
            self._cmd(["rcat", remote_path]),
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=300,
        )
        if p.returncode != 0:
            raise util.AppError(
                f"cannot write remote file {remote_path}:\n{p.stderr.decode(errors='replace')[-2000:]}"
            )

    def delete_file(self, path: str, *, missing_ok: bool = True,
                    skip_if_missing: bool = False) -> None:
        """Delete one remote file.

        ``skip_if_missing`` probes with a cheap ``lsjson --stat`` first: with
        retry-heavy rclone configurations (``--retries-sleep``) deleting an
        absent file can otherwise block for minutes while rclone retries a
        "not found" error.  Used for best-effort cleanup of temp objects.
        """
        if self.is_local:
            try:
                os.unlink(path)
            except FileNotFoundError:
                if not missing_ok:
                    raise util.AppError(f"cannot delete file {path}: not found")
            except OSError as exc:
                raise util.AppError(f"cannot delete file {path}: {exc}") from exc
            return
        if skip_if_missing and self.stat(path) is None:
            return
        p = self._run(["deletefile", path], check=False)
        if p.returncode not in (0, 3, 4):
            detail = (p.stderr or "").lower()
            if "not found" not in detail:
                raise util.AppError(f"cannot delete remote file {path}:\n{p.stderr[-2000:]}")
        elif p.returncode == 4:
            detail = (p.stderr or "").lower()
            if "not found" not in detail and not missing_ok:
                raise util.AppError(f"cannot delete remote file {path}:\n{p.stderr[-2000:]}")

    def _validate_descendant(self, path: str, *, action: str) -> str:
        if not path or "\x00" in path or "\n" in path:
            raise util.AppError(f"refusing to {action} invalid path: {path!r}")
        if self.is_local:
            stripped = path.rstrip("/") or "/"
            raw_parts = [p for p in stripped.split("/") if p]
            if any(p == ".." for p in raw_parts):
                raise util.AppError(f"refusing to {action} path containing '..': {path}")
            if not os.path.isabs(stripped):
                raise util.AppError(f"refusing to {action} non-absolute path: {path}")
            root_abs = os.path.abspath(self.config.remote_root)
            target_abs = os.path.abspath(stripped)
            if target_abs == root_abs or target_abs in util.DANGEROUS_DELETE_ROOTS:
                raise util.AppError(f"refusing to {action} remote root: {path}")
            if not util.path_is_within(target_abs, root_abs):
                raise util.AppError(f"refusing to {action} path outside remote root {root_abs}: {path}")
            return target_abs
        stripped = path.rstrip("/")
        root = self.config.remote_root.rstrip("/")
        rel_check = stripped.split(":", 1)[-1] if ":" in stripped else stripped
        if any(p == ".." for p in rel_check.split("/")):
            raise util.AppError(f"refusing to {action} path containing '..': {path}")
        if not stripped or stripped == root:
            raise util.AppError(f"refusing to {action} remote root: {path}")
        if root.endswith(":"):
            if not stripped.startswith(root) or stripped == root:
                raise util.AppError(f"refusing to {action} path outside remote root {root}: {path}")
        elif not stripped.startswith(root + "/"):
            raise util.AppError(f"refusing to {action} path outside remote root {root}: {path}")
        return stripped

    def purge(self, path: str) -> None:
        target = self._validate_descendant(path, action="purge")
        if self.is_local:
            if not os.path.lexists(target):
                return
            try:
                # Never follow a top-level symlink to rmtree its target (including remote_root).
                if os.path.islink(target):
                    os.unlink(target)
                    return
                root_real = os.path.realpath(self.config.remote_root)
                target_real = os.path.realpath(target)
                if target_real == root_real or not util.path_is_within(target_real, root_real):
                    raise util.AppError(f"refusing to purge resolved path outside remote root {root_real}: {target_real}")
                shutil.rmtree(target)
            except util.AppError:
                raise
            except OSError as exc:
                raise util.AppError(f"cannot purge directory {target}: {exc}") from exc
            return
        p = self._run(["purge", target], check=False)
        if p.returncode != 0:
            detail = (p.stderr or "").lower()
            if "not found" in detail:
                return
            raise util.AppError(f"cannot purge remote path {target}:\n{p.stderr[-2000:]}")

    def remove_empty_dir(self, path: str) -> None:
        """Remove a descendant directory only if it exists and is empty."""
        target = self._validate_descendant(path, action="remove")
        if self.is_local:
            if not os.path.lexists(target) or os.path.islink(target) or not os.path.isdir(target):
                return
            root_real = os.path.realpath(self.config.remote_root)
            target_real = os.path.realpath(target)
            if target_real == root_real or not util.path_is_within(target_real, root_real):
                return
            with util.suppress(OSError):
                os.rmdir(target)
            return
        self._run(["rmdir", target], check=False)

    def copy_tree(self, source: str, destination: str) -> None:
        if self.is_local:
            try:
                os.makedirs(destination, exist_ok=True)
                shutil.copytree(source, destination, dirs_exist_ok=True,
                                copy_function=_atomic_copy_file)
            except OSError as exc:
                raise util.AppError(f"cannot copy tree {source} -> {destination}: {exc}") from exc
            return
        transfers = int(self.config.rclone.get("transfers", 4) or 4)
        checkers = int(self.config.rclone.get("checkers", 8) or 8)
        self._run([
            "copy", source, destination,
            "--checksum",
            "--transfers", str(transfers),
            "--checkers", str(checkers),
            "--drive-server-side-across-configs",
        ])

    def move_file(self, source: str, destination: str) -> None:
        if self.is_local:
            try:
                parent = os.path.dirname(destination)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                try:
                    os.replace(source, destination)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    _atomic_copy_file(source, destination)
                    os.unlink(source)
            except OSError as exc:
                raise util.AppError(f"cannot move {source} -> {destination}: {exc}") from exc
            return
        self._run(["moveto", source, destination])

    def remote_size(self, path: str) -> int:
        if self.is_local:
            if not os.path.exists(path):
                return 0
            if os.path.isfile(path):
                return int(os.path.getsize(path))
            total = 0
            for dirpath, _dirnames, filenames in os.walk(path):
                for f in filenames:
                    with util.suppress(OSError):
                        total += int(os.path.getsize(os.path.join(dirpath, f)))
            return total
        p = self._run(["size", path, "--json"], check=False)
        if p.returncode != 0:
            return 0
        try:
            data = json.loads(p.stdout or "{}")
            return int(data.get("bytes", 0))
        except Exception:
            return 0

    def hash_remote(self, path: str, *, verify_gzip: bool = False, progress_enabled: Optional[bool] = None,
                    label: str = "verify", expected_size: Optional[int] = None) -> tuple[int, str]:
        return stream.hash_remote(
            self.config, path,
            verify_gzip=verify_gzip,
            progress_enabled=progress_enabled,
            label=label,
            expected_size=expected_size,
        )
