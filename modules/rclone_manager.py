"""Thin, explicit wrapper around the native rclone CLI."""

from __future__ import annotations

import json
import subprocess
from typing import Any, Optional

from . import stream, util


class RcloneManager:
    def __init__(self, config):
        self.config = config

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
        self._run(["mkdir", path])

    def list_dirs(self, path: str) -> list[str]:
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
        p = self._run(["lsf", path, "--files-only", "--max-depth", "1"], check=False)
        if p.returncode != 0:
            detail = (p.stderr or "").lower()
            if "not found" in detail:
                return []
            raise util.AppError(f"cannot list remote directory {path}:\n{p.stderr[-2000:]}")
        return sorted(line.strip() for line in (p.stdout or "").splitlines() if line.strip())

    def list_json(self, path: str, *, recursive: bool = False) -> list[dict[str, Any]]:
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
        self._run(["copyto", local_path, remote_path])

    def write_bytes(self, remote_path: str, data: bytes) -> None:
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

    def purge(self, path: str) -> None:
        # Guard: never purge the configured root or an environment root.
        if path.rstrip("/") in (self.config.remote_root, self.config.remote_root.rsplit("/", 1)[0]):
            raise util.AppError(f"refusing to purge remote root: {path}")
        p = self._run(["purge", path], check=False)
        if p.returncode != 0:
            detail = (p.stderr or "").lower()
            if "not found" in detail:
                return
            raise util.AppError(f"cannot purge remote path {path}:\n{p.stderr[-2000:]}")

    def copy_tree(self, source: str, destination: str) -> None:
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
        self._run(["moveto", source, destination])

    def remote_size(self, path: str) -> int:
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
