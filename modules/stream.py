"""Streaming upload/download pipelines with SHA-256 accounting.

No full-sized archive ever touches local disk.  Producer stdout is fed through
gzip/pigz into `rclone rcat`; the compressed byte stream is hashed on the fly.
All subprocesses are checked (the Python equivalent of `set -o pipefail`).
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Optional, Sequence

from . import util


@dataclass
class UploadResult:
    sha256: str
    compressed_size: int
    uncompressed_size: Optional[int]
    elapsed: float


@dataclass
class DownloadResult:
    sha256: str
    compressed_size: int
    elapsed: float


def compression_cmd(config, *, decompress: bool = False) -> list[str]:
    prog = config.compression_program
    level = config.compression_level
    threads = config.compression_threads
    if prog == "pigz":
        cmd = [prog]
        cmd.append("-dc" if decompress else f"-{level}")
        if threads:
            cmd.extend(["-p", str(threads)])
        return cmd
    return [prog, "-dc" if decompress else f"-{level}"]


def _tail_file(path: str, limit: int = 3000) -> str:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > limit:
                fh.seek(-limit, os.SEEK_END)
            return fh.read().decode(errors="replace").strip()
    except FileNotFoundError:
        return ""


def _terminate(*procs: subprocess.Popen) -> None:
    for p in procs:
        if p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + 5
    for p in procs:
        try:
            p.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                p.kill()
            except OSError:
                pass


def _parse_tar_total(stderr_text: str) -> Optional[int]:
    match = None
    for m in re.finditer(r"Total bytes written:\s*([0-9][0-9,]*)", stderr_text):
        match = m
    if not match:
        return None
    try:
        return int(match.group(1).replace(",", ""))
    except ValueError:
        return None


def upload_stream(
    config,
    producer_cmd: Sequence[str],
    remote_path: str,
    label: str,
    *,
    retries: int = 1,
    progress_enabled: Optional[bool] = None,
    run_id: str = "",
) -> UploadResult:
    """Run `producer | gzip | rclone rcat remote` with hashing and retries."""
    attempts = max(1, int(retries))
    last_error: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            delay = min(30, int(config.rclone.get("retry_delay_seconds", 3)) * attempt)
            print(f"  retrying {label} ({attempt}/{attempts}) in {delay}s ...", flush=True)
            time.sleep(delay)
            # Remove a partial object; rcat cannot resume stdin.
            try:
                subprocess.run(
                    _rclone_cmd(config, ["deletefile", remote_path]),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=120,
                )
            except Exception:
                pass

        stderr_files: list[str] = []
        procs: list[subprocess.Popen] = []
        try:
            for suffix in ("producer", "gzip", "rclone"):
                fd, path = __import__("tempfile").mkstemp(prefix=f"ddm-{suffix}-", dir=config.tmp_dir)
                os.close(fd)
                stderr_files.append(path)

            producer = subprocess.Popen(
                list(producer_cmd),
                stdout=subprocess.PIPE,
                stderr=open(stderr_files[0], "wb"),
                bufsize=0,
            )
            procs.append(producer)
            gz = subprocess.Popen(
                compression_cmd(config),
                stdin=producer.stdout,
                stdout=subprocess.PIPE,
                stderr=open(stderr_files[1], "wb"),
                bufsize=0,
            )
            procs.append(gz)
            if producer.stdout:
                producer.stdout.close()
            rclone = subprocess.Popen(
                _rclone_cmd(config, ["rcat", remote_path]),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=open(stderr_files[2], "wb"),
                bufsize=0,
            )
            procs.append(rclone)

            hasher = hashlib.sha256()
            size = 0
            started = time.monotonic()
            prog = util.Progress(label, enabled=progress_enabled)
            broken = False
            assert gz.stdout is not None and rclone.stdin is not None
            try:
                while True:
                    chunk = gz.stdout.read(1024 * 1024)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    size += len(chunk)
                    prog.update(len(chunk))
                    try:
                        rclone.stdin.write(chunk)
                    except (BrokenPipeError, OSError):
                        broken = True
                        break
                try:
                    rclone.stdin.close()
                except (BrokenPipeError, OSError):
                    broken = True
            finally:
                if gz.stdout:
                    gz.stdout.close()
            prog.finish()

            if broken:
                _terminate(*procs)
            rc_producer = producer.wait()
            rc_gz = gz.wait()
            rc_rclone = rclone.wait()
            rc_gz = gz.wait()
            rc_rclone = rclone.wait()
            # Reap the rest (usually immediate).
            for p in procs:
                if p.poll() is None:
                    p.wait()
            elapsed = time.monotonic() - started
            stderr_texts = [_tail_file(p) for p in stderr_files]
            if broken or rc_producer != 0 or rc_gz != 0 or rc_rclone != 0:
                details = []
                for name, rc, err in zip(("producer", "compression", "rclone"), (rc_producer, rc_gz, rc_rclone), stderr_texts):
                    if rc != 0:
                        details.append(f"{name} exit {rc}: {err[-1500:]}")
                if broken and not details:
                    details.append("rclone closed the upload stream early")
                raise util.AppError(f"{label} upload failed:\n" + "\n".join(details))
            if size == 0:
                raise util.AppError(f"{label} produced an empty archive; refusing to publish")
            uncompressed = _parse_tar_total(stderr_texts[0])
            return UploadResult(hasher.hexdigest(), size, uncompressed, elapsed)
        except Exception as exc:  # retry only retryable transfer errors
            last_error = exc
            _terminate(*procs)
            if attempt >= attempts:
                break
        finally:
            for path in stderr_files:
                util.remove_file(path)
    assert last_error is not None
    raise last_error


def download_stream(
    config,
    remote_path: str,
    consumer_cmd: Sequence[str],
    label: str,
    *,
    expected_sha256: str,
    expected_size: Optional[int] = None,
    progress_enabled: Optional[bool] = None,
) -> DownloadResult:
    """Run `rclone cat remote | gunzip | consumer` while hashing the upload."""
    stderr_files: list[str] = []
    procs: list[subprocess.Popen] = []
    try:
        for suffix in ("rclone", "gunzip", "consumer"):
            fd, path = __import__("tempfile").mkstemp(prefix=f"ddm-{suffix}-", dir=config.tmp_dir)
            os.close(fd)
            stderr_files.append(path)

        rclone = subprocess.Popen(
            _rclone_cmd(config, ["cat", remote_path]),
            stdout=subprocess.PIPE,
            stderr=open(stderr_files[0], "wb"),
            bufsize=0,
        )
        procs.append(rclone)
        gz = subprocess.Popen(
            compression_cmd(config, decompress=True),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=open(stderr_files[1], "wb"),
            bufsize=0,
        )
        procs.append(gz)
        consumer = subprocess.Popen(
            list(consumer_cmd),
            stdin=gz.stdout,
            stdout=subprocess.PIPE,
            stderr=open(stderr_files[2], "wb"),
            bufsize=0,
        )
        procs.append(consumer)
        if gz.stdout:
            gz.stdout.close()

        hasher = hashlib.sha256()
        size = 0
        started = time.monotonic()
        prog = util.Progress(label, enabled=progress_enabled)
        broken = False
        assert rclone.stdout is not None and gz.stdin is not None
        try:
            while True:
                chunk = rclone.stdout.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                size += len(chunk)
                prog.update(len(chunk))
                try:
                    gz.stdin.write(chunk)
                except (BrokenPipeError, OSError):
                    broken = True
                    break
            try:
                gz.stdin.close()
            except (BrokenPipeError, OSError):
                broken = True
        finally:
            if rclone.stdout:
                rclone.stdout.close()
        prog.finish()

        if broken:
            _terminate(*procs)
        rc_rclone = rclone.wait()
        rc_gz = gz.wait()
        consumer_out, _ = consumer.communicate()
        rc_consumer = consumer.returncode
        for p in procs:
            if p.poll() is None:
                p.wait()
        elapsed = time.monotonic() - started
        stderr_texts = [_tail_file(p) for p in stderr_files]
        details = []
        for name, rc, err in zip(("rclone", "decompression", "consumer"), (rc_rclone, rc_gz, rc_consumer), stderr_texts):
            if rc != 0:
                details.append(f"{name} exit {rc}: {err[-1500:]}")
        if broken and not details:
            details.append("consumer closed the stream early")
        if details:
            raise util.AppError(f"{label} restore failed:\n" + "\n".join(details))

        actual = hasher.hexdigest()
        if expected_size is not None and size != int(expected_size):
            raise util.VerifyError(
                f"{label} size mismatch: expected {expected_size} bytes, received {size} bytes"
            )
        if actual != expected_sha256:
            raise util.VerifyError(
                f"{label} SHA-256 mismatch: expected {expected_sha256}, got {actual}"
            )
        return DownloadResult(actual, size, elapsed)
    finally:
        _terminate(*procs)
        for path in stderr_files:
            util.remove_file(path)


def hash_remote(config, remote_path: str, *, verify_gzip: bool = False, progress_enabled: Optional[bool] = None,
                label: str = "verify") -> tuple[int, str]:
    """Stream a remote file, hash it, optionally validate gzip integrity."""
    stderr_files: list[str] = []
    procs: list[subprocess.Popen] = []
    gzip_proc: Optional[subprocess.Popen] = None
    try:
        for suffix in ("rclone", "gziptest"):
            fd, path = __import__("tempfile").mkstemp(prefix=f"ddm-{suffix}-", dir=config.tmp_dir)
            os.close(fd)
            stderr_files.append(path)
        rclone = subprocess.Popen(
            _rclone_cmd(config, ["cat", remote_path]),
            stdout=subprocess.PIPE,
            stderr=open(stderr_files[0], "wb"),
            bufsize=0,
        )
        procs.append(rclone)
        if verify_gzip:
            gzip_proc = subprocess.Popen(
                ["gzip", "-t"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=open(stderr_files[1], "wb"),
                bufsize=0,
            )
            procs.append(gzip_proc)
        hasher = hashlib.sha256()
        size = 0
        started = time.monotonic()
        prog = util.Progress(label, enabled=progress_enabled)
        gzip_broken = False
        assert rclone.stdout is not None
        try:
            while True:
                chunk = rclone.stdout.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                size += len(chunk)
                prog.update(len(chunk))
                if gzip_proc is not None and gzip_proc.stdin is not None and not gzip_broken:
                    try:
                        gzip_proc.stdin.write(chunk)
                    except (BrokenPipeError, OSError):
                        gzip_broken = True
            if gzip_proc is not None and gzip_proc.stdin is not None and not gzip_broken:
                try:
                    gzip_proc.stdin.close()
                except (BrokenPipeError, OSError):
                    gzip_broken = True
        finally:
            if rclone.stdout:
                rclone.stdout.close()
        prog.finish()
        rc_rclone = rclone.wait()
        rc_gzip = 0
        if gzip_proc is not None:
            rc_gzip = gzip_proc.wait()
        stderr_texts = [_tail_file(p) for p in stderr_files]
        if rc_rclone != 0:
            raise util.AppError(f"remote read failed for {remote_path}: {stderr_texts[0][-1000:]}")
        if verify_gzip and rc_gzip != 0:
            raise util.VerifyError(
                f"gzip integrity check failed for {remote_path}: {stderr_texts[1][-1000:]}"
            )
        return size, hasher.hexdigest()
    finally:
        _terminate(*procs)
        for path in stderr_files:
            util.remove_file(path)


def _rclone_cmd(config, args: Sequence[str]) -> list[str]:
    cmd = [config.rclone_bin]
    if config.rclone_config:
        cmd.extend(["--config", config.rclone_config])
    timeout = int(config.rclone.get("timeout_seconds", 0) or 0)
    if timeout:
        cmd.extend(["--timeout", f"{timeout}s"])
    for flag in config.rclone.get("extra_flags", []):
        if flag:
            cmd.append(str(flag))
    cmd.append("--log-level")
    cmd.append("ERROR")
    cmd.append("--stats")
    cmd.append("0")
    cmd.extend(args)
    return cmd
