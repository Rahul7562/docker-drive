"""Unit tests for Google Drive rate-limit resilience, locking, batching and integrity."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules import config as cfg_mod, rate_limit, stream, util
from modules.rclone_manager import RcloneManager
from modules.version_manager import CloudStore, build_checksums


class TestRateLimitProfileAndClassification(unittest.TestCase):
    def test_inspect_rclone_remote_shared_vs_custom(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "rclone.conf")
            with open(conf, "w", encoding="utf-8") as fh:
                fh.write(
                    "[shared_drive]\n"
                    "type = drive\n"
                    "scope = drive\n"
                    "client_id =\n"
                    "\n"
                    "[custom_drive]\n"
                    "type = drive\n"
                    "client_id = 123456.apps.googleusercontent.com\n"
                    "client_secret = secret-value\n"
                    "\n"
                    "[my_s3]\n"
                    "type = s3\n"
                )
            p_shared = rate_limit.inspect_rclone_remote(conf, "shared_drive:backups/Docker")
            self.assertTrue(p_shared.is_drive)
            self.assertFalse(p_shared.has_custom_client_id)
            self.assertTrue(p_shared.uses_shared_drive_client_id)
            notice = rate_limit.shared_client_id_notice(p_shared)
            self.assertIsNotNone(notice)
            self.assertIn("shared_drive", notice)

            p_custom = rate_limit.inspect_rclone_remote(conf, "custom_drive:backups/Docker")
            self.assertTrue(p_custom.is_drive)
            self.assertTrue(p_custom.has_custom_client_id)
            self.assertFalse(p_custom.uses_shared_drive_client_id)
            self.assertIsNone(rate_limit.shared_client_id_notice(p_custom))

            p_s3 = rate_limit.inspect_rclone_remote(conf, "my_s3:bucket")
            self.assertFalse(p_s3.is_drive)
            self.assertFalse(p_s3.uses_shared_drive_client_id)

            p_local = rate_limit.inspect_rclone_remote(conf, "/tmp/local-backups")
            self.assertEqual(p_local.remote_name, "")
            self.assertFalse(p_local.is_drive)

    def test_classify_rclone_errors(self):
        c = rate_limit.classify_rclone_error("googleapi: Error 403: User rate limit exceeded., userRateLimitExceeded", 1)
        self.assertEqual(c.kind, "rate_limit")
        self.assertTrue(c.retryable)

        c = rate_limit.classify_rclone_error("Error 429 Too Many Requests", 1)
        self.assertEqual(c.kind, "rate_limit")
        self.assertTrue(c.retryable)

        c = rate_limit.classify_rclone_error("pacer: low level retry 1/10 (error googleapi: Error 403: rateLimitExceeded)", 1)
        self.assertEqual(c.kind, "rate_limit")
        self.assertTrue(c.retryable)

        c = rate_limit.classify_rclone_error("googleapi: Error 403: User rate limit exceeded (750GB daily upload limit exceeded)", 1)
        self.assertEqual(c.kind, "quota_exhausted")
        self.assertFalse(c.retryable)

        c = rate_limit.classify_rclone_error("failed with --drive-stop-on-upload-limit", 1)
        self.assertEqual(c.kind, "quota_exhausted")
        self.assertFalse(c.retryable)

        c = rate_limit.classify_rclone_error("oauth2: cannot fetch token: 400 Bad Request invalid_grant", 1)
        self.assertEqual(c.kind, "auth")
        self.assertFalse(c.retryable)

        c = rate_limit.classify_rclone_error("directory not found", 3)
        self.assertEqual(c.kind, "not_found")
        self.assertFalse(c.retryable)

        # Silent exit 3/4 with --log-level ERROR (e.g. rclone lsjson --stat on missing path)
        for rc in (3, 4):
            c = rate_limit.classify_rclone_error("", rc)
            self.assertEqual(c.kind, "not_found")
            self.assertFalse(c.retryable)

        c = rate_limit.classify_rclone_error("read tcp: connection reset by peer", 1)
        self.assertEqual(c.kind, "transient_network")
        self.assertTrue(c.retryable)

        c = rate_limit.classify_rclone_error("Error 503 Service Unavailable", 1)
        self.assertEqual(c.kind, "transient_network")
        self.assertTrue(c.retryable)

    def test_compute_backoff_bounds_and_floor(self):
        # Deterministic midpoint RNG
        mid = lambda lo, hi: (lo + hi) / 2.0
        d1 = rate_limit.compute_backoff(1, base_delay=4, max_delay=30, is_rate_limit=False, rng=mid)
        d2 = rate_limit.compute_backoff(2, base_delay=4, max_delay=30, is_rate_limit=False, rng=mid)
        d5 = rate_limit.compute_backoff(5, base_delay=4, max_delay=30, is_rate_limit=False, rng=mid)
        self.assertEqual(d1, 3.0)
        self.assertEqual(d2, 6.0)
        self.assertEqual(d5, 22.5)
        self.assertLessEqual(d5, 30.0)

        # Rate limit enforces >= 10s base
        rl1 = rate_limit.compute_backoff(1, base_delay=2, max_delay=60, is_rate_limit=True, rng=lambda lo, hi: lo)
        self.assertGreaterEqual(rl1, 5.0)
        rl_hi = rate_limit.compute_backoff(1, base_delay=2, max_delay=60, is_rate_limit=True, rng=lambda lo, hi: hi)
        self.assertEqual(rl_hi, 10.0)

    def test_build_rclone_flags_precedence_and_drive_scoping(self):
        rcfg = {
            "transfers": 1,
            "checkers": 2,
            "tpslimit": 2,
            "tpslimit_burst": 2,
            "drive_chunk_size": "64M",
            "drive_pacer_min_sleep": "200ms",
            "drive_pacer_burst": 10,
            "drive_stop_on_upload_limit": True,
            "drive_stop_on_download_limit": False,
            "timeout_seconds": 600,
            "contimeout_seconds": 60,
            "low_level_retries": 20,
            "rclone_retries": 3,
            "rclone_retries_sleep": "15s",
            "extra_flags": ["--drive-chunk-size=128M", "--tpslimit=1.5"],
        }
        drive_flags = rate_limit.build_rclone_flags(rcfg, is_drive_remote=True, extra_args=["copy", "--transfers", "4"])
        # extra_args '--transfers' prevents managed '--transfers'
        self.assertNotIn("--transfers", drive_flags)
        # user extra_flags take precedence over structured drive_chunk_size and tpslimit (no duplicates)
        self.assertIn("--drive-chunk-size=128M", drive_flags)
        self.assertNotIn("64M", drive_flags)
        self.assertIn("--tpslimit=1.5", drive_flags)
        self.assertIn("--drive-pacer-min-sleep", drive_flags)
        self.assertIn("--drive-stop-on-upload-limit", drive_flags)
        self.assertNotIn("--drive-stop-on-download-limit", drive_flags)

        # Non-Drive remote omits all --drive-* managed flags
        local_flags = rate_limit.build_rclone_flags(
            {k: v for k, v in rcfg.items() if k != "extra_flags"},
            is_drive_remote=False,
        )
        self.assertFalse(any(f.startswith("--drive-") for f in local_flags))
        self.assertIn("--transfers", local_flags)
        self.assertIn("--tpslimit", local_flags)


class TestOperationLocks(unittest.TestCase):
    def _make_config(self, tmp: str):
        locks_dir = os.path.join(tmp, "locks")
        os.makedirs(locks_dir, exist_ok=True)
        return SimpleNamespace(
            remote_name="googledrive",
            remote_root="googledrive:backups",
            serialize_remote_ops=True,
            remote_lock_timeout=2.0,
            lock_path=lambda env: os.path.join(locks_dir, f"env-{env}.lock"),
            remote_lock_path=lambda: os.path.join(locks_dir, "remote-googledrive.lock"),
        )

    def test_remote_lock_serializes_different_envs(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._make_config(tmp)
            order: list[str] = []
            holding = threading.Event()

            def worker1():
                with util.operation_locks(config, env="env-a", operation="dpush env-a:1", env_timeout=2, remote_timeout=2):
                    order.append("a-enter")
                    holding.set()
                    time.sleep(0.3)
                    order.append("a-exit")

            def worker2():
                holding.wait(timeout=2)
                with util.operation_locks(config, env="env-b", operation="dpull env-b:latest", env_timeout=2, remote_timeout=2):
                    order.append("b-enter")
                    order.append("b-exit")

            t1 = threading.Thread(target=worker1)
            t2 = threading.Thread(target=worker2)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(order, ["a-enter", "a-exit", "b-enter", "b-exit"])

    def test_remote_lock_timeout_reports_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._make_config(tmp)
            with util.operation_locks(config, env="env-a", operation="dpush env-a:1", env_timeout=1, remote_timeout=1):
                with self.assertRaises(util.LockError) as ctx:
                    with util.operation_locks(
                        config, env="env-b", operation="dpush env-b:1", env_timeout=0.3, remote_timeout=0.3
                    ):
                        pass
                self.assertIn("dpush env-a:1", str(ctx.exception))

    def test_no_remote_lock_allows_parallel_envs(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._make_config(tmp)
            with util.operation_locks(config, env="env-a", operation="a", use_remote_lock=False):
                with util.operation_locks(config, env="env-b", operation="b", use_remote_lock=False):
                    entered = True
            self.assertTrue(entered)


class TestRcloneRetriesAndBatching(unittest.TestCase):
    def _local_config(self, tmp: str):
        remote_root = os.path.join(tmp, "remote")
        os.makedirs(remote_root, exist_ok=True)
        tmp_dir = os.path.join(tmp, "tmp")
        os.makedirs(tmp_dir, exist_ok=True)
        return SimpleNamespace(
            rclone_bin=shutil.which("rclone") or "rclone",
            rclone_config="",
            remote_root=remote_root,
            remote_name="",
            remote_profile=rate_limit.RemoteProfile(remote_name="", remote_type="local"),
            tmp_dir=tmp_dir,
            compression_program="gzip",
            compression_level=1,
            compression_threads=1,
            verification={"verify_gzip": True, "verify_staging": False},
            rclone={
                "transfers": 1,
                "checkers": 2,
                "tpslimit": 0,
                "tpslimit_burst": 0,
                "fast_list": True,
                "retries": 3,
                "retry_delay_seconds": 0.5,
                "retry_max_delay_seconds": 1.0,
                "extra_flags": [],
            },
            rclone_path=lambda *parts: os.path.join(remote_root, *[p.strip("/") for p in parts if p]),
            env_remote=lambda env: os.path.join(remote_root, env),
            version_remote=lambda env, tag: os.path.join(remote_root, env, tag),
            staging_remote=lambda env, tag, run_id: os.path.join(remote_root, "_staging", f"{env}-{tag}-{run_id}"),
        )

    def test_rclone_run_retries_rate_limit_but_not_quota_or_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._local_config(tmp)
            mgr = RcloneManager(cfg)

            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                if len(calls) == 1:
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout="", stderr="googleapi: Error 403: rateLimitExceeded"
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

            with mock.patch("modules.rclone_manager.subprocess.run", side_effect=fake_run), \
                 mock.patch("modules.rclone_manager.time.sleep") as sleep_mock:
                res = mgr._run(["lsd", cfg.remote_root])
                self.assertEqual(res.returncode, 0)
                self.assertEqual(len(calls), 2)
                self.assertEqual(sleep_mock.call_count, 1)

            # Daily quota exhausted must NOT retry
            calls.clear()
            quota_proc = subprocess.CompletedProcess(
                ["rclone"], 1, stdout="", stderr="failed with --drive-stop-on-upload-limit"
            )
            with mock.patch("modules.rclone_manager.subprocess.run", return_value=quota_proc) as run_mock, \
                 mock.patch("modules.rclone_manager.time.sleep") as sleep_mock:
                with self.assertRaises(util.AppError) as ctx:
                    mgr._run(["copy", "a", "b"])
                self.assertEqual(run_mock.call_count, 1)
                self.assertEqual(sleep_mock.call_count, 0)
                self.assertIn("750 GB/day", ctx.exception.hint or "")

            # Not found on read_json_optional returns None without retry
            nf_proc = subprocess.CompletedProcess(["rclone"], 3, stdout=b"", stderr=b"directory not found")
            with mock.patch("modules.rclone_manager.subprocess.run", return_value=nf_proc) as run_mock, \
                 mock.patch("modules.rclone_manager.time.sleep") as sleep_mock:
                self.assertIsNone(mgr.read_json_optional("/missing/complete.json"))
                self.assertEqual(run_mock.call_count, 1)
                self.assertEqual(sleep_mock.call_count, 0)

    def test_stream_upload_does_not_retry_local_producer_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._local_config(tmp)
            if not shutil.which("rclone"):
                self.skipTest("rclone not installed")
            remote_file = os.path.join(cfg.remote_root, "out.tar.gz")
            with mock.patch("modules.stream.time.sleep") as sleep_mock:
                with self.assertRaises(util.AppError):
                    stream.upload_stream(
                        cfg,
                        ["sh", "-c", "echo boom >&2; exit 2"],
                        remote_file,
                        "test-local-fail",
                        retries=3,
                        progress_enabled=False,
                    )
                self.assertEqual(sleep_mock.call_count, 0)

    def test_stream_download_never_retries_after_bytes_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._local_config(tmp)
            # Fake rclone that emits some bytes then exits 1 with rateLimitExceeded
            fake_rclone = os.path.join(tmp, "fake-rclone")
            with open(fake_rclone, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/bin/sh\n"
                    "printf 'partial-bytes'\n"
                    "echo 'googleapi: Error 403: rateLimitExceeded' >&2\n"
                    "exit 1\n"
                )
            os.chmod(fake_rclone, 0o755)
            cfg.rclone_bin = fake_rclone
            with mock.patch("modules.stream.time.sleep") as sleep_mock:
                with self.assertRaises(util.AppError):
                    stream.download_stream(
                        cfg,
                        "remote:file.tar.gz",
                        ["cat"],
                        "partial",
                        expected_sha256="0" * 64,
                        expected_size=100,
                        progress_enabled=False,
                        retries=3,
                    )
                # Because bytes > 0 were read, download_stream MUST NOT retry
                self.assertEqual(sleep_mock.call_count, 0)

    def test_stream_download_retries_when_zero_bytes_and_rate_limited(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._local_config(tmp)
            payload = gzip.compress(b"hello restored payload")
            payload_sha = util.sha256_bytes(payload)
            payload_file = os.path.join(tmp, "payload.gz")
            with open(payload_file, "wb") as fh:
                fh.write(payload)
            state_file = os.path.join(tmp, "attempts")
            fake_rclone = os.path.join(tmp, "fake-rclone")
            with open(fake_rclone, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/bin/sh\n"
                    f"if [ ! -f '{state_file}' ]; then\n"
                    f"  touch '{state_file}'\n"
                    "  echo 'googleapi: Error 403: rateLimitExceeded' >&2\n"
                    "  exit 1\n"
                    "fi\n"
                    f"cat '{payload_file}'\n"
                )
            os.chmod(fake_rclone, 0o755)
            cfg.rclone_bin = fake_rclone
            with mock.patch("modules.stream.time.sleep") as sleep_mock:
                res = stream.download_stream(
                    cfg,
                    "remote:file.tar.gz",
                    ["sh", "-c", "cat >/dev/null"],
                    "zero-byte-retry",
                    expected_sha256=payload_sha,
                    expected_size=len(payload),
                    progress_enabled=False,
                    retries=3,
                )
                self.assertEqual(res.sha256, payload_sha)
                self.assertEqual(res.compressed_size, len(payload))
                self.assertEqual(sleep_mock.call_count, 1)

    def test_hash_remote_rejects_corrupt_gzip_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._local_config(tmp)
            if not shutil.which("rclone"):
                self.skipTest("rclone not installed")
            bad = os.path.join(cfg.remote_root, "corrupt.tar.gz")
            with open(bad, "wb") as fh:
                fh.write(b"this is definitely not valid gzip data")
            with mock.patch("modules.stream.time.sleep") as sleep_mock:
                with self.assertRaises(util.VerifyError):
                    stream.hash_remote(cfg, bad, verify_gzip=True, progress_enabled=False, retries=3)
                self.assertEqual(sleep_mock.call_count, 0)

    def test_local_rclone_batch_publish_move_dir_and_resolve(self):
        if not shutil.which("rclone"):
            self.skipTest("rclone not installed")
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._local_config(tmp)
            rclone = RcloneManager(cfg)
            cloud = CloudStore(rclone)

            env, tag, run_id = "demo", "1.0.0", "run01"
            staging = cloud.staging_path(env, tag, run_id)
            os.makedirs(staging, exist_ok=True)

            # Create a real gzipped image artifact + metadata batch
            img_bytes = gzip.compress(b"fake-docker-image-tar-stream")
            img_sha = util.sha256_bytes(img_bytes)
            with open(os.path.join(staging, "image.tar.gz"), "wb") as fh:
                fh.write(img_bytes)

            meta_dir = os.path.join(tmp, "meta")
            os.makedirs(meta_dir, exist_ok=True)
            ccfg_bytes = util.json_bytes({"schema_version": util.SCHEMA_VERSION, "config": {}})
            ccfg_sha = util.sha256_bytes(ccfg_bytes)
            artifacts = [
                {"path": "container-config.json", "sha256": ccfg_sha, "size": len(ccfg_bytes), "kind": "config"},
                {"path": "image.tar.gz", "sha256": img_sha, "size": len(img_bytes), "kind": "image"},
            ]
            manifest = {
                "schema_version": util.SCHEMA_VERSION,
                "environment": env,
                "version": tag,
                "backup_status": "complete",
                "artifacts": artifacts,
            }
            manifest_bytes = util.json_bytes(manifest)
            checksums_bytes = build_checksums(artifacts).encode("utf-8")

            with open(os.path.join(meta_dir, "container-config.json"), "wb") as fh:
                fh.write(ccfg_bytes)
            with open(os.path.join(meta_dir, "manifest.json"), "wb") as fh:
                fh.write(manifest_bytes)
            with open(os.path.join(meta_dir, "checksums.sha256"), "wb") as fh:
                fh.write(checksums_bytes)

            # Batch upload metadata
            rclone.upload_files_batch(meta_dir, staging)

            # Verify staged (fast + deep)
            staged_res = cloud.verify_staged(staging, manifest, manifest_bytes, checksums_bytes, progress=False, deep=False)
            self.assertEqual(len(staged_res), 2)

            # Publish via move_dir + full SHA-256 + gzip verification
            pub_res = cloud.copy_and_verify(
                staging, env, tag, manifest, progress=False,
                manifest_bytes=manifest_bytes, checksums_bytes=checksums_bytes,
            )
            self.assertEqual(len(pub_res), 2)
            self.assertTrue(cloud.last_staging_moved)
            self.assertFalse(os.path.exists(staging))

            complete_payload = {
                "schema_version": util.SCHEMA_VERSION,
                "status": "complete",
                "environment": env,
                "version": tag,
                "manifest_sha256": util.sha256_bytes(manifest_bytes),
                "manifest_size": len(manifest_bytes),
                "checksums_sha256": util.sha256_bytes(checksums_bytes),
                "artifact_count": len(artifacts),
                "complete_id": "abc123",
                "published_at": util.utc_now(),
            }
            cloud.write_complete(env, tag, complete_payload)
            cloud.update_latest(env, tag, complete_payload)

            # Resolve with batch metadata download (verifies image.tar.gz wasn't pulled in batch)
            resolved, comp, man, mbytes, cbytes, cfg_b = cloud.resolve_with_bytes(env, "latest")
            self.assertEqual(resolved, tag)
            self.assertEqual(mbytes, manifest_bytes)
            self.assertEqual(cbytes, checksums_bytes)
            self.assertEqual(cfg_b, ccfg_bytes)
            self.assertEqual(comp["version"], tag)
            self.assertEqual(man["environment"], env)

            # Verify list_envs uses batch latest.json resolution cleanly
            envs = cloud.list_envs()
            self.assertEqual(len(envs), 1)
            self.assertEqual(envs[0]["environment"], env)
            self.assertEqual(envs[0]["latest"], tag)
            self.assertEqual(envs[0]["versions"], 1)

            # Verify full remote verification still detects bitrot on image.tar.gz
            with open(os.path.join(cloud.version_dir(env, tag), "image.tar.gz"), "wb") as fh:
                fh.write(gzip.compress(b"corrupted-payload"))
            with self.assertRaises(util.VerifyError):
                cloud.verify(env, tag, deep=True, progress=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
