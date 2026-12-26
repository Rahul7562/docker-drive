"""Streaming upload/download pipelines with SHA-256 accounting.

No full-sized archive ever touches local disk.  Producer stdout is fed through
gzip/pigz into `rclone rcat`; the compressed byte stream is hashed on the fly.
Downloads run `rclone cat | gunzip | consumer [| consumer...]` and hash while
streaming.  All subprocesses are checked (the Python equivalent of
`set -o pipefail`) and a whole chain is torn down when any stage fails.

Reliability notes
-----------------
* A restartable stdin upload (`rclone rcat`) cannot be resumed from an
  interrupted process: retries always start the producer again and delete the
  partial remote object first.  Inside one rclone process, transient network
  errors are retried by rclone itself, and for Google Drive rclone resumes the
  upload session chunk-wise; this is the only resumability that actually
  exists for a stream and it is not overstated anywhere else.
* Producer failures (tar/docker save) are never retried: they are not
  transfer errors.  Only transport stage failures are retried, with
  exponential backoff and jitter.
* Progress is byte-exact; downloads use the expected compressed size for
  percentage and ETA.
"""

from __future__ import annotations

import errno
import hashlib
import os
import random
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Optional, Sequence

from . import util


def _fsync_fd(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ESPIPE, errno.EROFS):
            raise


def _is_non_transient_local_errno(err: Optional[OSError]) -> bool:
    return err is not None and err.errno in (
        errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES, errno.EPERM, errno.ENOENT,
        errno.EISDIR, errno.ENOTDIR, errno.EINVAL, errno.EFBIG, errno.ENAMETOOLONG,
    )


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


class TransferError(util.AppError):
    """A transport/rclone failure that is worth retrying."""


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


def chunk_size(config) -> int:
    mb = int(config.io.get("chunk_size_mb", 4) or 4) if hasattr(config, "io") else 4
    return max(64 * 1024, min(64 * 1024 * 1024, mb * 1024 * 1024))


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


def _normalize_commands(cmd) -> list[list[str]]:
    if not cmd:
        raise util.AppError("internal error: empty pipeline command")
    if isinstance(cmd, (str, bytes)):
        raise util.AppError("internal error: pipeline command must be a list")
    if all(isinstance(x, (str, bytes)) for x in cmd):
        return [[str(x) for x in cmd]]
    out = []
    for part in cmd:
        out.append([str(x) for x in part])
    if not all(out):
        raise util.AppError("internal error: empty stage in pipeline")
    return out


def _stderr_slot(tmp_dir: str, suffix: str) -> tuple[str, object]:
    fd, path = tempfile.mkstemp(prefix=f"ddm-{suffix}-", dir=tmp_dir)
    return path, os.fdopen(fd, "w+b")


def _retry_schedule(config, attempt: int) -> float:
    base = max(0.0, float(config.rclone.get("retry_delay_seconds", 3) or 0))
    max_delay = max(base, float(config.rclone.get("retry_max_delay_seconds", 60) or 60))
    delay = min(max_delay, base * (2 ** max(0, attempt - 1)))
    return delay + random.uniform(0, min(1.0, delay / 4 + 0.1))


def _is_transfer_failure(exc: BaseException) -> bool:
    return isinstance(exc, TransferError)


def upload_stream(
    config,
    producer_cmd,
    remote_path: str,
    label: str,
    *,
    retries: Optional[int] = None,
    progress_enabled: Optional[bool] = None,
    run_id: str = "",
) -> UploadResult:
    """Run `producer [| producer...] | gzip | rclone rcat remote` with retries."""
    producers = _normalize_commands(producer_cmd)
    attempts = max(1, int(retries if retries is not None
                          else config.rclone.get("retries", 3) or 1))
    last_error: Optional[BaseException] = None
    for attempt in range(1, attempts + 1):
        is_local = bool(getattr(config, "is_local_remote", False))
        if attempt > 1:
            delay = _retry_schedule(config, attempt - 1)
            print(f"  retrying {label} ({attempt}/{attempts}) in {delay:.1f}s ...", flush=True)
            time.sleep(delay)
            if is_local:
                with util.suppress(OSError):
                    os.unlink(remote_path)
            else:
                # rcat cannot resume stdin: remove the partial object first.
                # A missing object is fine; avoid retry sleeps on "not found".
                try:
                    probe = subprocess.run(
                        _rclone_cmd(config, ["lsjson", "--stat", remote_path]),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=120,
                    )
                    if probe.returncode == 0:
                        subprocess.run(
                            _rclone_cmd(config, ["deletefile", remote_path]),
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=600,
                        )
                except Exception:
                    pass

        stderr_files: list[str] = []
        stderr_handles: list = []
        procs: list[subprocess.Popen] = []
        local_fh = None
        local_opened = False
        upload_ok = False
        prev_stdout = None
        try:
            if is_local:
                try:
                    parent = os.path.dirname(remote_path)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    local_fh = open(remote_path, "wb")
                    local_opened = True
                except OSError as exc:
                    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                        raise util.SpaceError(f"{label} upload failed: cannot open {remote_path}: {exc}") from exc
                    raise util.AppError(f"{label} upload failed: cannot open {remote_path}: {exc}") from exc

            suffixes = [f"producer{i}" for i in range(len(producers))] + ["gzip"]
            if not is_local:
                suffixes.append("rclone")
            for suffix in suffixes:
                path, handle = _stderr_slot(config.tmp_dir, suffix)
                stderr_files.append(path)
                stderr_handles.append(handle)

            for idx, cmd in enumerate(producers):
                proc = subprocess.Popen(
                    cmd,
                    stdin=prev_stdout,
                    stdout=subprocess.PIPE,
                    stderr=stderr_handles[idx],
                    bufsize=0,
                )
                if prev_stdout is not None:
                    prev_stdout.close()
                prev_stdout = proc.stdout
                procs.append(proc)

            gz = subprocess.Popen(
                compression_cmd(config),
                stdin=prev_stdout,
                stdout=subprocess.PIPE,
                stderr=stderr_handles[len(producers)],
                bufsize=0,
            )
            if prev_stdout is not None:
                prev_stdout.close()
                prev_stdout = None
            procs.append(gz)
            rclone = None
            if is_local:
                assert local_fh is not None
                wfd = local_fh.fileno()
            else:
                rclone = subprocess.Popen(
                    _rclone_cmd(config, ["rcat", remote_path]),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_handles[len(producers) + 1],
                    bufsize=0,
                )
                procs.append(rclone)
                assert rclone.stdin is not None
                wfd = rclone.stdin.fileno()

            hasher = hashlib.sha256()
            size = 0
            started = time.monotonic()
            prog = util.Progress(label, enabled=progress_enabled)
            broken = False
            write_err: Optional[OSError] = None
            read_err: Optional[OSError] = None
            assert gz.stdout is not None
            rfd = gz.stdout.fileno()
            buf_size = chunk_size(config)
            try:
                while True:
                    try:
                        chunk = os.read(rfd, buf_size)
                    except OSError as exc:
                        read_err = exc
                        broken = True
                        break
                    if not chunk:
                        break
                    hasher.update(chunk)
                    size += len(chunk)
                    prog.update(len(chunk))
                    view = memoryview(chunk)
                    while view:
                        try:
                            written = os.write(wfd, view)
                        except (BrokenPipeError, OSError) as exc:
                            write_err = exc
                            broken = True
                            break
                        if written == 0:
                            write_err = OSError(errno.EPIPE, "write returned 0 bytes")
                            broken = True
                            break
                        view = view[written:]
                    if broken:
                        break
            finally:
                try:
                    gz.stdout.close()
                except OSError:
                    pass
            prog.finish()
            if local_fh is not None:
                try:
                    if not broken:
                        local_fh.flush()
                        _fsync_fd(local_fh.fileno())
                    local_fh.close()
                except OSError as exc:
                    if write_err is None:
                        write_err = exc
                    broken = True
                finally:
                    local_fh = None
            elif rclone is not None and rclone.stdin is not None:
                try:
                    rclone.stdin.close()
                except (BrokenPipeError, OSError) as exc:
                    if write_err is None:
                        write_err = exc
                    broken = True

            if broken:
                _terminate(*procs)
            rc_producer = max([p.wait() for p in procs[:len(producers)]] or [0])
            rc_gz = gz.wait()
            rc_rclone = rclone.wait() if rclone is not None else 0
            for p in procs:
                if p.poll() is None:
                    p.wait()
            elapsed = time.monotonic() - started
            stderr_texts = [_tail_file(p) for p in stderr_files]
            producer_details = []
            for idx in range(len(producers)):
                rc = procs[idx].returncode
                if rc not in (0, None):
                    producer_details.append(f"producer{idx + 1} exit {rc}: {stderr_texts[idx][-1500:]}")
            downstream_failed = broken or rc_gz != 0 or rc_rclone != 0
            if downstream_failed:
                if is_local and os.path.isfile(remote_path):
                    with util.suppress(OSError):
                        os.unlink(remote_path)
                details = list(producer_details)
                if rc_gz != 0:
                    details.append(f"compression exit {rc_gz}: {stderr_texts[len(producers)][-1500:]}")
                if not is_local and rc_rclone != 0:
                    details.append(f"rclone exit {rc_rclone}: "
                                   f"{stderr_texts[len(producers) + 1][-1500:]}")
                if read_err is not None:
                    details.append(f"compression read failed: {read_err}")
                if write_err is not None:
                    dest = "local write" if is_local else "upload stream write"
                    details.append(f"{dest} failed ({remote_path}): {write_err}")
                if broken and not details:
                    details.append("local destination closed early" if is_local else "rclone closed the upload stream early")
                if is_local and write_err is not None and write_err.errno in (errno.ENOSPC, errno.EDQUOT):
                    raise util.SpaceError(f"{label} upload failed:\n" + "\n".join(details))
                if is_local and (_is_non_transient_local_errno(write_err) or read_err is not None):
                    raise util.AppError(f"{label} upload failed:\n" + "\n".join(details))
                # A dead rclone closes the pipe and often makes the producer
                # exit non-zero too (docker save, tar, ...).  That is a
                # transport failure and worth retrying.  A compression-stage
                # failure with a healthy rclone is not a network problem.
                if rc_rclone != 0 or broken:
                    raise TransferError(f"{label} upload failed:\n" + "\n".join(details))
                raise util.AppError(f"{label} upload failed:\n" + "\n".join(details))
            if producer_details:
                raise util.AppError(f"{label} producer failed:\n" + "\n".join(producer_details))
            if size == 0:
                raise util.AppError(f"{label} produced an empty archive; refusing to publish")
            uncompressed = _parse_tar_total(stderr_texts[len(producers) - 1])
            upload_ok = True
            return UploadResult(hasher.hexdigest(), size, uncompressed, elapsed)
        except BaseException as exc:
            last_error = exc
            _terminate(*procs)
            if not _is_transfer_failure(exc) or attempt >= attempts:
                break
        finally:
            if prev_stdout is not None:
                with util.suppress(OSError):
                    prev_stdout.close()
            if local_fh is not None:
                with util.suppress(OSError):
                    local_fh.close()
            if local_opened and not upload_ok and os.path.isfile(remote_path):
                with util.suppress(OSError):
                    os.unlink(remote_path)
            for handle in stderr_handles:
                try:
                    handle.close()
                except Exception:
                    pass
            for path in stderr_files:
                util.remove_file(path)
    assert last_error is not None
    if isinstance(last_error, util.AppError):
        raise last_error
    raise util.AppError(str(last_error))


def download_stream(
    config,
    remote_path: str,
    consumer_cmd,
    label: str,
    *,
    expected_sha256: str,
    expected_size: Optional[int] = None,
    progress_enabled: Optional[bool] = None,
    consumer_preexec=None,
) -> DownloadResult:
    """Run `rclone cat remote | gunzip | consumer [| consumer...]` while hashing."""
    consumers = _normalize_commands(consumer_cmd)
    is_local = bool(getattr(config, "is_local_remote", False))
    stderr_files: list[str] = []
    stderr_handles: list = []
    procs: list[subprocess.Popen] = []
    consumer_out_path = ""
    local_fh = None
    try:
        suffixes = (["gunzip"] if is_local else ["rclone", "gunzip"]) + [f"consumer{i}" for i in range(len(consumers))]
        for suffix in suffixes:
            path, handle = _stderr_slot(config.tmp_dir, suffix)
            stderr_files.append(path)
            stderr_handles.append(handle)
        gz_err_idx = 0 if is_local else 1
        consumer_err_base = 1 if is_local else 2

        rclone = None
        if is_local:
            try:
                local_fh = open(remote_path, "rb")
            except OSError as exc:
                raise util.AppError(f"{label} restore failed: cannot open {remote_path}: {exc}") from exc
            rfd = local_fh.fileno()
        else:
            rclone = subprocess.Popen(
                _rclone_cmd(config, ["cat", remote_path]),
                stdout=subprocess.PIPE,
                stderr=stderr_handles[0],
                bufsize=0,
            )
            procs.append(rclone)
            assert rclone.stdout is not None
            rfd = rclone.stdout.fileno()
        gz = subprocess.Popen(
            compression_cmd(config, decompress=True),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_handles[gz_err_idx],
            bufsize=0,
        )
        procs.append(gz)

        prev_stdout = gz.stdout
        consumer_procs: list[subprocess.Popen] = []
        for idx, cmd in enumerate(consumers):
            last = idx == len(consumers) - 1
            opened_fd: Optional[int] = None
            if last:
                opened_fd, consumer_out_path = tempfile.mkstemp(prefix="ddm-consumer-out-",
                                                                dir=config.tmp_dir)
                out = opened_fd  # subprocess accepts an fd
            else:
                # Chain the next consumer to this stage's stdout.
                out = subprocess.PIPE
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=prev_stdout,
                    stdout=out,
                    stderr=stderr_handles[consumer_err_base + idx],
                    bufsize=0,
                    preexec_fn=consumer_preexec if last else None,
                )
            finally:
                if opened_fd is not None:
                    os.close(opened_fd)
            if prev_stdout is not None:
                prev_stdout.close()
            prev_stdout = None if last else proc.stdout
            consumer_procs.append(proc)
            procs.append(proc)
        consumer = consumer_procs[-1]

        hasher = hashlib.sha256()
        size = 0
        started = time.monotonic()
        prog = util.Progress(label, total=int(expected_size) if expected_size else None,
                             enabled=progress_enabled)
        broken = False
        read_err: Optional[OSError] = None
        write_err: Optional[OSError] = None
        assert gz.stdin is not None
        wfd = gz.stdin.fileno()
        buf_size = chunk_size(config)
        try:
            while True:
                try:
                    chunk = os.read(rfd, buf_size)
                except OSError as exc:
                    read_err = exc
                    broken = True
                    break
                if not chunk:
                    break
                hasher.update(chunk)
                size += len(chunk)
                prog.update(len(chunk))
                view = memoryview(chunk)
                while view:
                    try:
                        written = os.write(wfd, view)
                    except (BrokenPipeError, OSError) as exc:
                        write_err = exc
                        broken = True
                        break
                    if written == 0:
                        write_err = OSError(errno.EPIPE, "write returned 0 bytes")
                        broken = True
                        break
                    view = view[written:]
                if broken:
                    break
        finally:
            if local_fh is not None:
                with util.suppress(OSError):
                    local_fh.close()
                local_fh = None
            elif rclone is not None and rclone.stdout is not None:
                try:
                    rclone.stdout.close()
                except OSError:
                    pass
        prog.finish()
        try:
            gz.stdin.close()
        except (BrokenPipeError, OSError) as exc:
            if write_err is None:
                write_err = exc
            broken = True

        if broken:
            _terminate(*procs)
        rc_rclone = rclone.wait() if rclone is not None else 0
        rc_gz = gz.wait()
        rc_consumer = consumer.wait()
        for p in procs:
            if p.poll() is None:
                p.wait()
        elapsed = time.monotonic() - started
        stderr_texts = [_tail_file(p) for p in stderr_files]
        consumer_out = _tail_file(consumer_out_path, 4000)
        details = []
        if read_err is not None:
            details.append(f"read failed ({remote_path}): {read_err}")
        if not is_local and rc_rclone != 0:
            details.append(f"rclone exit {rc_rclone}: {stderr_texts[0][-1500:]}")
        if rc_gz != 0:
            details.append(f"decompression exit {rc_gz}: {stderr_texts[gz_err_idx][-1500:]}")
        for idx, proc in enumerate(consumer_procs):
            if proc.returncode != 0:
                detail = stderr_texts[consumer_err_base + idx][-1500:]
                if idx == len(consumer_procs) - 1 and consumer_out:
                    detail = (detail + "\n" + consumer_out)[-1500:]
                details.append(f"consumer{idx + 1} exit {proc.returncode}: {detail}")
        if broken and not details:
            details.append(f"stream write failed: {write_err}" if write_err else "consumer closed the stream early")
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
        if local_fh is not None:
            with util.suppress(OSError):
                local_fh.close()
        if consumer_out_path:
            util.remove_file(consumer_out_path)
        for handle in stderr_handles:
            try:
                handle.close()
            except Exception:
                pass
        for path in stderr_files:
            util.remove_file(path)


def hash_remote(config, remote_path: str, *, verify_gzip: bool = False,
                progress_enabled: Optional[bool] = None, label: str = "verify",
                expected_size: Optional[int] = None) -> tuple[int, str]:
    """Stream a remote file, hash it, optionally validate gzip integrity."""
    is_local = bool(getattr(config, "is_local_remote", False))
    stderr_files: list[str] = []
    stderr_handles: list = []
    procs: list[subprocess.Popen] = []
    gzip_proc: Optional[subprocess.Popen] = None
    local_fh = None
    try:
        suffixes = (["gziptest"] if is_local else ["rclone", "gziptest"])
        for suffix in suffixes:
            path, handle = _stderr_slot(config.tmp_dir, suffix)
            stderr_files.append(path)
            stderr_handles.append(handle)
        gzip_err_idx = 0 if is_local else 1
        rclone = None
        if is_local:
            try:
                local_fh = open(remote_path, "rb")
            except OSError as exc:
                raise util.AppError(f"remote read failed for {remote_path}: {exc}") from exc
            rfd = local_fh.fileno()
        else:
            rclone = subprocess.Popen(
                _rclone_cmd(config, ["cat", remote_path]),
                stdout=subprocess.PIPE,
                stderr=stderr_handles[0],
                bufsize=0,
            )
            procs.append(rclone)
            assert rclone.stdout is not None
            rfd = rclone.stdout.fileno()
        if verify_gzip:
            tester = "pigz" if config.compression_program == "pigz" else "gzip"
            gzip_proc = subprocess.Popen(
                [tester, "-t"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=stderr_handles[gzip_err_idx],
                bufsize=0,
            )
            procs.append(gzip_proc)
        hasher = hashlib.sha256()
        size = 0
        started = time.monotonic()
        prog = util.Progress(label, total=int(expected_size) if expected_size else None,
                             enabled=progress_enabled)
        gzip_broken = False
        read_err: Optional[OSError] = None
        wfd = gzip_proc.stdin.fileno() if gzip_proc is not None and gzip_proc.stdin else None
        buf_size = chunk_size(config)
        try:
            while True:
                try:
                    chunk = os.read(rfd, buf_size)
                except OSError as exc:
                    read_err = exc
                    break
                if not chunk:
                    break
                hasher.update(chunk)
                size += len(chunk)
                prog.update(len(chunk))
                if wfd is not None and not gzip_broken:
                    view = memoryview(chunk)
                    while view:
                        try:
                            written = os.write(wfd, view)
                        except (BrokenPipeError, OSError):
                            gzip_broken = True
                            break
                        if written == 0:
                            gzip_broken = True
                            break
                        view = view[written:]
        finally:
            if local_fh is not None:
                with util.suppress(OSError):
                    local_fh.close()
                local_fh = None
            elif rclone is not None and rclone.stdout is not None:
                try:
                    rclone.stdout.close()
                except OSError:
                    pass
        prog.finish()
        if gzip_proc is not None and gzip_proc.stdin is not None and not gzip_broken:
            try:
                gzip_proc.stdin.close()
            except (BrokenPipeError, OSError):
                gzip_broken = True
        rc_rclone = rclone.wait() if rclone is not None else 0
        rc_gzip = 0
        if gzip_proc is not None:
            rc_gzip = gzip_proc.wait()
        stderr_texts = [_tail_file(p) for p in stderr_files]
        if read_err is not None:
            raise util.AppError(f"remote read failed for {remote_path}: {read_err}")
        if not is_local and rc_rclone != 0:
            raise util.AppError(f"remote read failed for {remote_path}: {stderr_texts[0][-1000:]}")
        if verify_gzip and rc_gzip != 0:
            raise util.VerifyError(
                f"gzip integrity check failed for {remote_path}: {stderr_texts[gzip_err_idx][-1000:]}"
            )
        return size, hasher.hexdigest()
    finally:
        _terminate(*procs)
        if local_fh is not None:
            with util.suppress(OSError):
                local_fh.close()
        for handle in stderr_handles:
            try:
                handle.close()
            except Exception:
                pass
        for path in stderr_files:
            util.remove_file(path)


def _rclone_cmd(config, args: Sequence[str]) -> list[str]:
    cmd = [config.rclone_bin]
    if config.rclone_config:
        cmd.extend(["--config", config.rclone_config])
    timeout = int(config.rclone.get("timeout_seconds", 0) or 0)
    if timeout:
        cmd.extend(["--timeout", f"{timeout}s"])
    low_level = int(config.rclone.get("low_level_retries", 10) or 0)
    if low_level:
        cmd.extend(["--low-level-retries", str(low_level)])
    retries = int(config.rclone.get("retries", 3) or 0)
    if retries:
        cmd.extend(["--retries", str(retries)])
    chunk = str(config.rclone.get("chunk_size") or "").strip()
    if chunk:
        cmd.extend(["--drive-chunk-size", chunk])
    for flag in config.rclone.get("extra_flags", []):
        if flag:
            cmd.append(str(flag))
    cmd.append("--log-level")
    cmd.append("ERROR")
    cmd.append("--stats")
    cmd.append("0")
    cmd.extend(str(a) for a in args)
    return cmd
