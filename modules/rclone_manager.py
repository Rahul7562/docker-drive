"""Thin, explicit wrapper around the native rclone CLI with rate-limit resilience."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Optional, Sequence

from . import rate_limit, stream, util

_WARNED_REMOTES: set[str] = set()


class RcloneManager:
    def __init__(self, config):
        self.config = config

    def _profile(self) -> rate_limit.RemoteProfile:
        profile = getattr(self.config, "remote_profile", None)
        if isinstance(profile, rate_limit.RemoteProfile):
            return profile
        remote = getattr(self.config, "remote_root", "") or ""
        return rate_limit.RemoteProfile(remote_name=rate_limit.extract_remote_name(remote))

    def _retry_params(self) -> tuple[int, float, float]:
        attempts = max(1, int(self.config.rclone.get("retries", 3) or 1))
        base_delay = float(self.config.rclone.get("retry_delay_seconds", 5) or 5)
        max_delay = float(self.config.rclone.get("retry_max_delay_seconds", 60) or 60)
        return attempts, base_delay, max_delay

    def warn_shared_client_id(self) -> None:
        """Emit a one-time notice if the Drive remote uses rclone's shared OAuth client_id."""
        profile = self._profile()
        if not profile.uses_shared_drive_client_id:
            return
        if profile.remote_name in _WARNED_REMOTES:
            return
        _WARNED_REMOTES.add(profile.remote_name)
        notice = rate_limit.shared_client_id_notice(profile)
        if notice:
            print(f"Note: {notice}", file=sys.stderr, flush=True)

    def _cmd(self, args: Sequence[str]) -> list[str]:
        return stream._rclone_cmd(self.config, args)

    def _run(
        self,
        args: Sequence[str],
        *,
        check: bool = True,
        timeout: Optional[float] = None,
        retry_on_transient: bool = True,
    ) -> subprocess.CompletedProcess:
        attempts, base_delay, max_delay = self._retry_params()
        if not retry_on_transient:
            attempts = 1
        profile = self._profile()
        cmd = self._cmd(args)
        verb = str(args[0]) if args else "rclone"

        for attempt in range(1, attempts + 1):
            try:
                p = subprocess.run(
                    cmd,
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
                if attempt < attempts:
                    delay = rate_limit.compute_backoff(attempt, base_delay, max_delay)
                    print(
                        f"  rclone {verb} timed out; retrying ({attempt + 1}/{attempts}) in {delay:.1f}s ...",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(delay)
                    continue
                raise util.AppError(
                    f"rclone timed out: {' '.join(str(a) for a in args[:2])}",
                    hint=rate_limit.error_hint_for(
                        rate_limit.ErrorClassification("transient_network", True, "timeout"),
                        profile,
                    ),
                ) from exc

            if p.returncode == 0:
                return p

            detail = (p.stderr or p.stdout or "").strip()
            classification = rate_limit.classify_rclone_error(detail, p.returncode)
            if classification.retryable and attempt < attempts:
                delay = rate_limit.compute_backoff(
                    attempt,
                    base_delay,
                    max_delay,
                    is_rate_limit=(classification.kind == "rate_limit"),
                )
                print(
                    f"  rclone {verb} hit {classification.summary}; "
                    f"retrying ({attempt + 1}/{attempts}) in {delay:.1f}s ...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(delay)
                continue

            if check:
                raise util.AppError(
                    f"rclone failed (exit {p.returncode}): {' '.join(str(a) for a in args[:3])}\n{detail[-3000:]}",
                    hint=rate_limit.error_hint_for(classification, profile),
                )
            return p

        raise util.AppError(f"rclone failed after {attempts} attempts: {' '.join(str(a) for a in args[:2])}")

    def check(self, create_root: bool = False) -> None:
        if not util.which(self.config.rclone_bin):
            raise util.AppError(
                f"rclone executable not found: {self.config.rclone_bin}",
                hint="Install rclone or set DOCKER_DRIVE_RCLONE.",
            )
        if create_root:
            # mkdir authenticates, ensures the root path exists, and fails cleanly on auth/network errors,
            # avoiding a redundant back-to-back lsd call.
            self._run(["mkdir", self.config.remote_root])
            return
        p = self._run(["lsd", self.config.remote_root], check=False)
        if p.returncode != 0:
            detail = (p.stderr or p.stdout or "").strip()
            classification = rate_limit.classify_rclone_error(detail, p.returncode)
            if classification.kind == "not_found":
                raise util.AppError(
                    f"remote directory does not exist: {self.config.remote_root}",
                    hint="Run dpush (it creates the root) or check config.json rclone.root.",
                )
            raise util.AppError(
                f"cannot access rclone remote {self.config.remote_root}:\n{detail[-3000:]}",
                hint=rate_limit.error_hint_for(classification, self._profile()),
            )

    def stat(self, path: str) -> Optional[dict[str, Any]]:
        p = self._run(["lsjson", "--stat", path], check=False)
        if p.returncode != 0:
            detail = (p.stderr or p.stdout or "").strip()
            classification = rate_limit.classify_rclone_error(detail, p.returncode)
            if classification.kind == "not_found":
                return None
            raise util.AppError(
                f"cannot stat remote path {path} (exit {p.returncode}):\n{detail[-2000:]}",
                hint=rate_limit.error_hint_for(classification, self._profile()),
            )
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
            detail = (p.stderr or "").strip()
            classification = rate_limit.classify_rclone_error(detail, p.returncode)
            if classification.kind == "not_found":
                return []
            raise util.AppError(
                f"cannot list remote directory {path}:\n{detail[-2000:]}",
                hint=rate_limit.error_hint_for(classification, self._profile()),
            )
        out = []
        for line in (p.stdout or "").splitlines():
            name = line.strip().rstrip("/")
            if name:
                out.append(name)
        return sorted(out)

    def list_files(self, path: str) -> list[str]:
        p = self._run(["lsf", path, "--files-only", "--max-depth", "1"], check=False)
        if p.returncode != 0:
            detail = (p.stderr or "").strip()
            classification = rate_limit.classify_rclone_error(detail, p.returncode)
            if classification.kind == "not_found":
                return []
            raise util.AppError(
                f"cannot list remote directory {path}:\n{detail[-2000:]}",
                hint=rate_limit.error_hint_for(classification, self._profile()),
            )
        return sorted(line.strip() for line in (p.stdout or "").splitlines() if line.strip())

    def list_json(self, path: str, *, recursive: bool = False) -> list[dict[str, Any]]:
        if recursive:
            args = ["lsjson", path, "-R"]
            if bool(self.config.rclone.get("fast_list", True)):
                args.append("--fast-list")
        else:
            args = ["lsjson", path, "--max-depth", "1"]
        p = self._run(args, check=False)
        if p.returncode != 0:
            detail = (p.stderr or "").strip()
            classification = rate_limit.classify_rclone_error(detail, p.returncode)
            if classification.kind == "not_found":
                return []
            raise util.AppError(
                f"cannot list remote directory {path}:\n{detail[-2000:]}",
                hint=rate_limit.error_hint_for(classification, self._profile()),
            )
        try:
            data = json.loads(p.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise util.AppError(f"invalid JSON listing from rclone for {path}") from exc
        return data if isinstance(data, list) else []

    def _read_bytes_impl(
        self,
        path: str,
        *,
        limit: int = 8 * 1024 * 1024,
        allow_missing: bool = False,
    ) -> Optional[bytes]:
        attempts, base_delay, max_delay = self._retry_params()
        profile = self._profile()
        cmd = self._cmd(["cat", path, "--count", str(limit + 1)])

        for attempt in range(1, attempts + 1):
            try:
                p = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=300,
                )
            except FileNotFoundError as exc:
                raise util.AppError(
                    f"rclone executable not found: {self.config.rclone_bin}",
                    hint="Install rclone or set DOCKER_DRIVE_RCLONE.",
                ) from exc
            except subprocess.TimeoutExpired as exc:
                if attempt < attempts:
                    delay = rate_limit.compute_backoff(attempt, base_delay, max_delay)
                    print(
                        f"  rclone cat timed out; retrying ({attempt + 1}/{attempts}) in {delay:.1f}s ...",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(delay)
                    continue
                raise util.AppError(f"timed out reading remote file {path}") from exc

            if p.returncode == 0:
                if len(p.stdout) > limit:
                    raise util.AppError(
                        f"remote metadata file is unexpectedly large (> {limit} bytes): {path}"
                    )
                return p.stdout

            stderr_text = p.stderr.decode(errors="replace").strip()
            classification = rate_limit.classify_rclone_error(stderr_text, p.returncode)
            if allow_missing and classification.kind == "not_found":
                return None
            if classification.retryable and attempt < attempts:
                delay = rate_limit.compute_backoff(
                    attempt,
                    base_delay,
                    max_delay,
                    is_rate_limit=(classification.kind == "rate_limit"),
                )
                print(
                    f"  rclone cat hit {classification.summary}; "
                    f"retrying ({attempt + 1}/{attempts}) in {delay:.1f}s ...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(delay)
                continue
            raise util.AppError(
                f"cannot read remote file {path}:\n{stderr_text[-2000:]}",
                hint=rate_limit.error_hint_for(classification, profile),
            )

        raise util.AppError(f"cannot read remote file {path} after {attempts} attempts")

    def read_bytes(self, path: str, limit: int = 8 * 1024 * 1024) -> bytes:
        data = self._read_bytes_impl(path, limit=limit, allow_missing=False)
        assert data is not None
        return data

    def read_bytes_optional(self, path: str, limit: int = 8 * 1024 * 1024) -> Optional[bytes]:
        return self._read_bytes_impl(path, limit=limit, allow_missing=True)

    def read_json(self, path: str, limit: int = 8 * 1024 * 1024) -> Any:
        data = self.read_bytes(path, limit=limit)
        try:
            return json.loads(data)
        except json.JSONDecodeError as exc:
            raise util.VerifyError(f"remote JSON is invalid: {path}") from exc

    def read_json_optional(self, path: str, limit: int = 8 * 1024 * 1024) -> Optional[Any]:
        data = self.read_bytes_optional(path, limit=limit)
        if data is None:
            return None
        try:
            return json.loads(data)
        except json.JSONDecodeError as exc:
            raise util.VerifyError(f"remote JSON is invalid: {path}") from exc

    def upload_file(self, local_path: str, remote_path: str) -> None:
        self._run(["copyto", local_path, remote_path])

    def upload_files_batch(self, local_dir: str, remote_dir: str) -> None:
        """Upload all small metadata files in local_dir to remote_dir in a single rclone process."""
        self._run(["copy", local_dir, remote_dir, "--no-traverse"])

    def download_metadata_batch(
        self,
        remote_dir: str,
        filenames: Sequence[str],
        *,
        max_file_bytes: int = 8 * 1024 * 1024,
    ) -> dict[str, bytes]:
        """Download a small set of top-level metadata files in a single rclone invocation.

        Returns a mapping {filename: raw_bytes} for whichever requested files exist.
        Never downloads large archives (restricted by --max-depth 1, --include, --max-size).
        """
        names = [n for n in filenames if n and "/" not in n]
        if not names:
            return {}
        tmp_dir = tempfile.mkdtemp(prefix="ddm-meta-", dir=self.config.tmp_dir)
        os.chmod(tmp_dir, 0o700)
        try:
            args = [
                "copy",
                remote_dir,
                tmp_dir,
                "--max-depth",
                "1",
                "--max-size",
                str(max_file_bytes + 1),
            ]
            for name in names:
                args.extend(["--include", f"/{name}"])
            p = self._run(args, check=False)
            if p.returncode != 0:
                detail = (p.stderr or p.stdout or "").strip()
                classification = rate_limit.classify_rclone_error(detail, p.returncode)
                if classification.kind == "not_found":
                    return {}
                raise util.AppError(
                    f"cannot read remote metadata from {remote_dir}:\n{detail[-2000:]}",
                    hint=rate_limit.error_hint_for(classification, self._profile()),
                )
            results: dict[str, bytes] = {}
            for name in names:
                local_path = os.path.join(tmp_dir, name)
                if os.path.isfile(local_path):
                    size = os.path.getsize(local_path)
                    if size > max_file_bytes:
                        raise util.AppError(
                            f"remote metadata file is unexpectedly large (> {max_file_bytes} bytes): "
                            f"{remote_dir}/{name}"
                        )
                    with open(local_path, "rb") as fh:
                        results[name] = fh.read()
            return results
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def download_latest_batch(
        self,
        remote_root: str,
        *,
        max_file_bytes: int = 1024 * 1024,
    ) -> dict[str, dict[str, Any]]:
        """Download all `<env>/latest.json` files under remote_root in one rclone call."""
        tmp_dir = tempfile.mkdtemp(prefix="ddm-latest-", dir=self.config.tmp_dir)
        os.chmod(tmp_dir, 0o700)
        try:
            args = [
                "copy",
                remote_root,
                tmp_dir,
                "--max-depth",
                "2",
                "--max-size",
                str(max_file_bytes + 1),
                "--include",
                "/*/latest.json",
            ]
            if bool(self.config.rclone.get("fast_list", True)):
                args.append("--fast-list")
            p = self._run(args, check=False)
            if p.returncode != 0:
                detail = (p.stderr or p.stdout or "").strip()
                classification = rate_limit.classify_rclone_error(detail, p.returncode)
                if classification.kind == "not_found":
                    return {}
                raise util.AppError(
                    f"cannot read latest references from {remote_root}:\n{detail[-2000:]}",
                    hint=rate_limit.error_hint_for(classification, self._profile()),
                )
            results: dict[str, dict[str, Any]] = {}
            for entry in os.listdir(tmp_dir):
                lp = os.path.join(tmp_dir, entry, "latest.json")
                if not os.path.isfile(lp):
                    continue
                if os.path.getsize(lp) > max_file_bytes:
                    continue
                try:
                    with open(lp, "rb") as fh:
                        parsed = json.load(fh)
                    if isinstance(parsed, dict):
                        results[entry] = parsed
                except Exception:
                    continue
            return results
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def write_bytes(self, remote_path: str, data: bytes) -> None:
        attempts, base_delay, max_delay = self._retry_params()
        profile = self._profile()
        cmd = self._cmd(["rcat", remote_path])

        for attempt in range(1, attempts + 1):
            try:
                p = subprocess.run(
                    cmd,
                    input=data,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=300,
                )
            except FileNotFoundError as exc:
                raise util.AppError(
                    f"rclone executable not found: {self.config.rclone_bin}",
                    hint="Install rclone or set DOCKER_DRIVE_RCLONE.",
                ) from exc
            except subprocess.TimeoutExpired as exc:
                if attempt < attempts:
                    delay = rate_limit.compute_backoff(attempt, base_delay, max_delay)
                    print(
                        f"  rclone rcat timed out; retrying ({attempt + 1}/{attempts}) in {delay:.1f}s ...",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(delay)
                    continue
                raise util.AppError(f"timed out writing remote file {remote_path}") from exc

            if p.returncode == 0:
                return

            stderr_text = p.stderr.decode(errors="replace").strip()
            classification = rate_limit.classify_rclone_error(stderr_text, p.returncode)
            if classification.retryable and attempt < attempts:
                delay = rate_limit.compute_backoff(
                    attempt,
                    base_delay,
                    max_delay,
                    is_rate_limit=(classification.kind == "rate_limit"),
                )
                print(
                    f"  rclone rcat hit {classification.summary}; "
                    f"retrying ({attempt + 1}/{attempts}) in {delay:.1f}s ...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(delay)
                continue
            raise util.AppError(
                f"cannot write remote file {remote_path}:\n{stderr_text[-2000:]}",
                hint=rate_limit.error_hint_for(classification, profile),
            )

        raise util.AppError(f"cannot write remote file {remote_path} after {attempts} attempts")

    def delete_file(self, path: str) -> None:
        p = self._run(["deletefile", path], check=False)
        if p.returncode == 0:
            return
        detail = (p.stderr or "").strip()
        classification = rate_limit.classify_rclone_error(detail, p.returncode)
        if classification.kind == "not_found":
            return
        raise util.AppError(
            f"cannot delete remote file {path}:\n{detail[-2000:]}",
            hint=rate_limit.error_hint_for(classification, self._profile()),
        )

    def purge(self, path: str) -> None:
        # Guard: never purge the configured root or an environment root.
        if path.rstrip("/") in (self.config.remote_root, self.config.remote_root.rsplit("/", 1)[0]):
            raise util.AppError(f"refusing to purge remote root: {path}")
        p = self._run(["purge", path], check=False)
        if p.returncode != 0:
            detail = (p.stderr or "").strip()
            classification = rate_limit.classify_rclone_error(detail, p.returncode)
            if classification.kind == "not_found":
                return
            raise util.AppError(
                f"cannot purge remote path {path}:\n{detail[-2000:]}",
                hint=rate_limit.error_hint_for(classification, self._profile()),
            )

    def copy_tree(self, source: str, destination: str) -> None:
        args = ["copy", source, destination, "--checksum"]
        if self._profile().is_drive:
            args.append("--drive-server-side-across-configs")
        self._run(args)

    def move_dir(self, source: str, destination: str) -> bool:
        """Promote a staging directory to its final immutable tag via server-side move.

        Returns True if the directory was moved (staging no longer exists), or
        False if the backend does not support directory moveto and copy_tree
        fallback was used instead (caller should purge staging afterward).
        """
        parent = destination.rsplit("/", 1)[0] if "/" in destination else ""
        if parent and not parent.endswith(":"):
            self.mkdir(parent)
        args = ["moveto", source, destination]
        if self._profile().is_drive:
            args.append("--drive-server-side-across-configs")
        p = self._run(args, check=False)
        if p.returncode == 0:
            return True
        detail = (p.stderr or p.stdout or "").strip()
        classification = rate_limit.classify_rclone_error(detail, p.returncode)
        if classification.kind in ("auth", "quota_exhausted"):
            raise util.AppError(
                f"cannot promote staging directory {source} -> {destination}:\n{detail[-2000:]}",
                hint=rate_limit.error_hint_for(classification, self._profile()),
            )
        # Fallback for remotes that don't support server-side directory moveto.
        self.copy_tree(source, destination)
        return False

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

    def hash_remote(
        self,
        path: str,
        *,
        verify_gzip: bool = False,
        progress_enabled: Optional[bool] = None,
        label: str = "verify",
    ) -> tuple[int, str]:
        return stream.hash_remote(
            self.config,
            path,
            verify_gzip=verify_gzip,
            progress_enabled=progress_enabled,
            label=label,
        )
