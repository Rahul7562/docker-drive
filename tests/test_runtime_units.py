"""Unit tests for runtime detection, portable image archives and stream flags.

These tests are hermetic: fake ``docker``/``udocker`` executables and small
directories, no daemon and no cloud access.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from modules import image_archive, runtime, stream, util  # noqa: E402
from modules.config import DEFAULTS, load_config  # noqa: E402
from modules.restore_manager import _udocker_safe_name  # noqa: E402
from modules.backup_manager import parse_mount_spec  # noqa: E402

SCRIPT_DIR = os.path.join(BASE, "modules", "image_archive.py")


def _write_exe(path: str, body: str) -> str:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#!/usr/bin/env bash\nset -e\n" + body)
    os.chmod(path, 0o755)
    return path


def _make_config(tmp: str, **runtime_overrides):
    cfg_path = os.path.join(tmp, "config.json")
    data = {
        "rclone": {"remote": "local:", "root": "Docker-Images"},
        "runtime": dict(runtime_overrides),
    }
    with open(cfg_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return load_config(path_override=cfg_path,
                       remote_override=":local:" + os.path.join(tmp, "remote"))


class TestRuntimeDetection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ddm-rt-")
        self.config = _make_config(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_docker(self, operational: bool) -> str:
        body = 'echo "29.0.0"\n' if operational else 'echo "Cannot connect to the Docker daemon" >&2\nexit 1\n'
        return _write_exe(os.path.join(self.tmp, "docker"), body)

    def _fake_udocker(self) -> str:
        return _write_exe(
            os.path.join(self.tmp, "udocker"),
            'if [ "$1" = "version" ]; then echo "version: 1.3.17"; exit 0; fi\n'
            'if [ "$1" = "ps" ]; then echo "CONTAINER ID P M NAMES IMAGE"; exit 0; fi\n'
            'exit 0\n',
        )

    def test_auto_prefers_operational_docker(self):
        self.config.runtime["docker_bin"] = self._fake_docker(True)
        self.config.runtime["udocker_bin"] = self._fake_udocker()
        session = runtime.detect_runtime(self.config)
        self.assertEqual(session.name, "docker")
        self.assertFalse(session.forced)

    def test_docker_installed_but_daemon_down_uses_udocker(self):
        self.config.runtime["docker_bin"] = self._fake_docker(False)
        self.config.runtime["udocker_bin"] = self._fake_udocker()
        session = runtime.detect_runtime(self.config)
        self.assertEqual(session.name, "udocker")
        docker_probe = next(p for p in session.probes if p.name == "docker")
        self.assertFalse(docker_probe.available)
        self.assertIn("daemon", docker_probe.desc if hasattr(docker_probe, "desc") else docker_probe.detail)

    def test_neither_runtime_is_a_clear_error(self):
        self.config.runtime["docker_bin"] = os.path.join(self.tmp, "missing-docker")
        self.config.runtime["udocker_bin"] = os.path.join(self.tmp, "missing-udocker")
        with self.assertRaises(util.AppError) as ctx:
            runtime.detect_runtime(self.config)
        msg = str(ctx.exception)
        self.assertIn("no usable container runtime", msg)
        self.assertIn("docker", msg)
        self.assertIn("udocker", msg)

    def test_forced_docker_never_falls_back(self):
        self.config.runtime["docker_bin"] = self._fake_docker(False)
        self.config.runtime["udocker_bin"] = self._fake_udocker()
        with self.assertRaises(util.AppError) as ctx:
            runtime.detect_runtime(self.config, preference="docker")
        self.assertIn("explicitly requested", str(ctx.exception))

    def test_forced_udocker_ignores_docker(self):
        self.config.runtime["docker_bin"] = self._fake_docker(True)
        self.config.runtime["udocker_bin"] = self._fake_udocker()
        session = runtime.detect_runtime(self.config, preference="udocker")
        self.assertEqual(session.name, "udocker")
        self.assertTrue(session.forced)

    def test_invalid_preference(self):
        with self.assertRaises(util.UsageError):
            runtime.detect_runtime(self.config, preference="podman")

    def test_env_preference(self):
        self.config.runtime["docker_bin"] = self._fake_docker(True)
        self.config.runtime["udocker_bin"] = self._fake_udocker()
        with mock.patch.dict(os.environ, {"DOCKER_DRIVE_RUNTIME": "udocker"}):
            self.assertEqual(runtime.detect_runtime(self.config).name, "udocker")

    def test_manifest_block_records_detection(self):
        self.config.runtime["docker_bin"] = self._fake_docker(True)
        self.config.runtime["udocker_bin"] = self._fake_udocker()
        block = runtime.detect_runtime(self.config).manifest_block()
        self.assertEqual(block["runtime"], "docker")
        self.assertTrue(any(p["name"] == "docker" and p["available"] for p in block["detected"]))


class TestImageArchive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ddm-arch-")
        self.root = os.path.join(self.tmp, "rootfs")
        os.makedirs(os.path.join(self.root, "etc"))
        os.makedirs(os.path.join(self.root, "opt", "app"))
        with open(os.path.join(self.root, "etc", "marker.txt"), "w") as fh:
            fh.write("marker-v1\n")
        os.chmod(os.path.join(self.root, "etc", "marker.txt"), 0o640)
        with open(os.path.join(self.root, "opt", "app", "installed.txt"), "w") as fh:
            fh.write("software\n")
        os.symlink("/etc/marker.txt", os.path.join(self.root, "etc", "link"))
        self.config_template = {
            "architecture": "amd64", "os": "linux",
            "created": "2026-01-01T00:00:00Z",
            "config": {"Env": ["FOO=bar"], "Cmd": ["/bin/echo", "hi"],
                       "WorkingDir": "/opt", "Labels": {"x": "y"}},
        }
        self.cfg_path = os.path.join(self.tmp, "config.json")
        with open(self.cfg_path, "w") as fh:
            json.dump(self.config_template, fh)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _produce(self, tag="1.0.0"):
        out = os.path.join(self.tmp, f"canon-{tag}.tar")
        meta = os.path.join(self.tmp, f"meta-{tag}.json")
        with open(out, "wb") as fh:
            p = subprocess.run(
                [sys.executable, SCRIPT_DIR, "produce", "--rootfs", self.root,
                 "--config", self.cfg_path, "--repo", "docker-drive/test",
                 "--tag", tag, "--meta-out", meta],
                stdout=fh, stderr=subprocess.PIPE,
            )
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        return out, meta

    def test_produce_structure_and_verify(self):
        archive, meta_path = self._produce()
        meta = json.load(open(meta_path))
        with tarfile.open(archive) as tf:
            names = set(tf.getnames())
            manifest = json.load(tf.extractfile("manifest.json"))
            repositories = json.load(tf.extractfile("repositories"))
            config_name = manifest[0]["Config"]
            config = json.load(tf.extractfile(config_name))
            layer = manifest[0]["Layers"][0]
            self.assertIn(layer, names)
            self.assertIn(f"{meta['layer_id']}/VERSION", names)
            self.assertEqual(tf.extractfile(f"{meta['layer_id']}/VERSION").read(), b"1.0")
            self.assertEqual(config["rootfs"]["diff_ids"],
                             ["sha256:" + meta["layer_sha256"]])
            self.assertEqual(config["config"]["Env"], ["FOO=bar"])
            self.assertEqual(repositories["docker-drive/test"]["1.0.0"], meta["layer_id"])
            self.assertEqual(manifest[0]["RepoTags"], ["docker-drive/test:1.0.0"])
        # verify mode
        with open(archive, "rb") as fh:
            p = subprocess.run([sys.executable, SCRIPT_DIR, "verify"],
                               stdin=fh, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        result = json.loads(p.stdout)
        self.assertTrue(result["valid"])
        self.assertEqual(result["layer_sha256"], meta["layer_sha256"])
        self.assertEqual(result["config_sha256"], meta["config_sha256"])

    def test_fingerprint_matches_loaded_config_contract(self):
        archive, meta_path = self._produce()
        meta = json.load(open(meta_path))
        with tarfile.open(archive) as tf:
            manifest = json.load(tf.extractfile("manifest.json"))
            config = json.load(tf.extractfile(manifest[0]["Config"]))
        self.assertEqual(image_archive._config_fingerprint(config), meta["config_fingerprint"])

    def test_tar_writer_rejects_stream_truncation(self):
        out = io.BytesIO()
        writer = image_archive.TarWriter(out)
        with self.assertRaises(image_archive.ArchiveError):
            writer.add_stream("x/layer.tar", 1000, io.BytesIO(b"short"))

    def _legacy_archive(self, *, with_repositories: bool) -> str:
        path = os.path.join(self.tmp, "legacy.tar")
        layer_id = "ab" * 32
        with tarfile.open(path, "w") as tf:
            def add(name, data):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            add(f"{layer_id}/VERSION", b"1.0")
            add(f"{layer_id}/json", json.dumps({"id": layer_id}).encode())
            add(f"{layer_id}/layer.tar", b"raw-layer-bytes")
            add("cfg.json", json.dumps({"config": {"Cmd": ["sh"]}}).encode())
            add("manifest.json", json.dumps([{
                "Config": "cfg.json", "RepoTags": ["legacy/img:v1"],
                "Layers": [f"{layer_id}/layer.tar"],
            }]).encode())
            if with_repositories:
                add("repositories", json.dumps({"legacy/img": {"v1": layer_id}}).encode())
        return path

    def _transcode(self, src: str, name: str = "") -> str:
        out = src + ".tc"
        cmd = [sys.executable, SCRIPT_DIR, "transcode"]
        if name:
            cmd += ["--name", name]
        with open(src, "rb") as fin, open(out, "wb") as fout:
            p = subprocess.run(cmd, stdin=fin, stdout=fout, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        return out

    def test_transcode_legacy_adds_repositories(self):
        src = self._legacy_archive(with_repositories=False)
        out = self._transcode(src, "target/repo:v9")
        with tarfile.open(out) as tf:
            repos = json.load(tf.extractfile("repositories"))
            self.assertEqual(repos["target/repo"]["v9"], "ab" * 32)
            self.assertIn("manifest.json", tf.getnames())

    def test_transcode_legacy_keeps_existing_repositories(self):
        src = self._legacy_archive(with_repositories=True)
        out = self._transcode(src)
        with tarfile.open(out) as tf:
            repos = json.load(tf.extractfile("repositories"))
            self.assertEqual(repos["legacy/img"]["v1"], "ab" * 32)

    def test_transcode_oci_flat_index_without_platform(self):
        path = os.path.join(self.tmp, "oci.tar")
        layer = b"layer-bytes"
        config = json.dumps({"architecture": "amd64", "os": "linux",
                             "config": {"Cmd": ["sh"]},
                             "rootfs": {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer).hexdigest()]}}).encode()
        cfg_sha = hashlib.sha256(config).hexdigest()
        manifest = json.dumps({
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                       "digest": "sha256:" + cfg_sha, "size": len(config)},
            "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar",
                        "digest": "sha256:" + hashlib.sha256(layer).hexdigest(),
                        "size": len(layer)}],
        }).encode()
        man_sha = hashlib.sha256(manifest).hexdigest()
        index = json.dumps({"schemaVersion": 2,
                            "mediaType": "application/vnd.oci.image.index.v1+json",
                            "manifests": [{"mediaType": "application/vnd.oci.image.manifest.v1+json",
                                           "digest": "sha256:" + man_sha, "size": len(manifest),
                                           "annotations": {"org.opencontainers.image.ref.name": "t:t"}}]}).encode()
        with tarfile.open(path, "w") as tf:
            def add(name, data):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            add("oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
            add("index.json", index)
            add(f"blobs/sha256/{cfg_sha}", config)
            add(f"blobs/sha256/{man_sha}", manifest)
            add(f"blobs/sha256/{hashlib.sha256(layer).hexdigest()}", layer)
            add("manifest.json", b'[{"Config":"ignored","RepoTags":[],"Layers":[]}]')
        out = self._transcode(path, "docker-drive/x:1")
        with tarfile.open(out) as tf:
            names = tf.getnames()
            flat = json.load(tf.extractfile("index.json"))
            self.assertNotIn("manifest.json", names)
            self.assertEqual(len(flat["manifests"]), 1)
            self.assertEqual(flat["manifests"][0]["digest"], "sha256:" + man_sha)
            self.assertEqual(flat["manifests"][0]["annotations"]
                             ["org.opencontainers.image.ref.name"], "docker-drive/x:1")

    def test_transcode_rejects_missing_layer(self):
        path = os.path.join(self.tmp, "broken.tar")
        with tarfile.open(path, "w") as tf:
            data = json.dumps([{"Config": "cfg.json", "RepoTags": ["x:y"],
                                "Layers": ["missing/layer.tar"]}]).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        p = subprocess.run([sys.executable, SCRIPT_DIR, "transcode", "--name", "x:y"],
                           stdin=open(path, "rb"), stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("incomplete", p.stderr.decode())

    def test_verify_detects_diff_id_mismatch(self):
        archive, meta_path = self._produce()
        # Corrupt the layer content without changing the config.
        out = archive + ".bad"
        with tarfile.open(archive) as src, tarfile.open(out, "w") as dst:
            for member in src:
                data = src.extractfile(member).read() if member.isfile() else b""
                if member.name.endswith("/layer.tar"):
                    data = data[:-1] + (b"X" if data[-1:] != b"X" else b"Y")
                info = tarfile.TarInfo(member.name)
                info.size = len(data)
                info.mode = member.mode
                dst.addfile(info, io.BytesIO(data))
        p = subprocess.run([sys.executable, SCRIPT_DIR, "verify"],
                           stdin=open(out, "rb"), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("diff_ids", p.stderr.decode())


class TestMountSpec(unittest.TestCase):
    def test_dir_and_file_mounts(self):
        m = parse_mount_spec("/tmp/x:/data")
        self.assertEqual((m["Source"], m["Destination"], m["RW"]), ("/tmp/x", "/data", True))
        m = parse_mount_spec("/tmp/x:/data:ro")
        self.assertEqual((m["Destination"], m["RW"]), ("/data", False))
        with self.assertRaises(util.UsageError):
            parse_mount_spec("relative:/data")
        with self.assertRaises(util.UsageError):
            parse_mount_spec("/tmp/x:relative")
        with self.assertRaises(util.UsageError):
            parse_mount_spec("/tmp/x:/data:rw")
        with self.assertRaises(util.UsageError):
            parse_mount_spec("/tmp/x")


class TestUdockerName(unittest.TestCase):
    def test_safe_name(self):
        self.assertEqual(_udocker_safe_name("env-simple"), "env-simple")
        name = _udocker_safe_name("env-1--0.0.1")
        self.assertNotIn(".", name)
        self.assertNotEqual(name, "env-1--0_0_1")
        self.assertEqual(name, _udocker_safe_name("env-1--0.0.1"))

    def test_distinct_versions_do_not_collide(self):
        self.assertNotEqual(_udocker_safe_name("e--0.0.1"), _udocker_safe_name("e--0_0_1"))


class TestStreamFlags(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ddm-stream-")
        self.config = _make_config(self.tmp)
        self.config.rclone["extra_flags"] = ["--drive-chunk-size=128M",
                                             "--retries-sleep=60s",
                                             "--tpslimit=2"]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_extra_flags_on_every_command(self):
        config = self.config
        cases = [
            ["lsd", "remote:"],
            ["rcat", "remote:file"],
            ["cat", "remote:file"],
            ["copy", "a", "b"],
            ["copyto", "a", "b"],
            ["moveto", "a", "b"],
            ["deletefile", "a"],
            ["mkdir", "a"],
            ["lsjson", "--stat", "a"],
        ]
        for args in cases:
            cmd = stream._rclone_cmd(config, args)
            joined = " ".join(cmd)
            self.assertIn("--drive-chunk-size=128M", joined, args)
            self.assertIn("--retries-sleep=60s", joined, args)
            self.assertIn("--tpslimit=2", joined, args)

    def test_low_level_retries_and_chunk_config(self):
        self.config.rclone["low_level_retries"] = 17
        self.config.rclone["chunk_size"] = "64M"
        cmd = stream._rclone_cmd(self.config, ["lsd", "x:"])
        self.assertIn("--low-level-retries", cmd)
        self.assertEqual(cmd[cmd.index("--low-level-retries") + 1], "17")
        self.assertEqual(cmd[cmd.index("--drive-chunk-size") + 1], "64M")

    def test_normalize_commands(self):
        self.assertEqual(stream._normalize_commands(["a", "b"]), [["a", "b"]])
        self.assertEqual(stream._normalize_commands([["a"], ["b", "c"]]), [["a"], ["b", "c"]])
        with self.assertRaises(util.AppError):
            stream._normalize_commands([])

    def test_retry_schedule_is_bounded_and_exponential(self):
        self.config.rclone["retry_delay_seconds"] = 2
        self.config.rclone["retry_max_delay_seconds"] = 5
        d1 = stream._retry_schedule(self.config, 1)
        d2 = stream._retry_schedule(self.config, 2)
        d3 = stream._retry_schedule(self.config, 10)
        self.assertGreaterEqual(d1, 2)
        self.assertGreater(d2, d1)
        self.assertLessEqual(d3, 5 + 1.35)

    def test_tar_total_parse(self):
        self.assertEqual(stream._parse_tar_total("Total bytes written: 1,234\n"), 1234)
        self.assertIsNone(stream._parse_tar_total("no totals"))

    def test_download_pipeline_chains_consumers(self):
        """Regression: the second consumer must read the first one's stdout."""
        remote = os.path.join(self.tmp, "remote-file.gz")
        payload = b"hello-pipeline\n"
        import gzip
        with gzip.open(remote, "wb") as fh:
            fh.write(payload)
        out = os.path.join(self.tmp, "out.txt")
        config = self.config
        config.rclone_bin = _write_exe(
            os.path.join(self.tmp, "rclone"),
            f'case " $* " in *" cat "*) cat "{remote}" ;; esac\nexit 0\n')
        result = stream.download_stream(
            config, "remote:file", [["cat"], ["dd", "of=" + out, "bs=4096", "status=none"]],
            "chain", expected_sha256=hashlib.sha256(open(remote, "rb").read()).hexdigest(),
            expected_size=os.path.getsize(remote),
        )
        with open(out, "rb") as fh:
            self.assertEqual(fh.read(), payload)
        self.assertEqual(result.compressed_size, os.path.getsize(remote))


class TestConfigDefaults(unittest.TestCase):
    def test_new_defaults_present(self):
        self.assertEqual(DEFAULTS["runtime"]["preference"], "auto")
        self.assertIn("udocker", DEFAULTS)
        self.assertEqual(DEFAULTS["io"]["chunk_size_mb"], 4)
        self.assertGreaterEqual(DEFAULTS["rclone"]["low_level_retries"], 1)

    def test_old_config_without_new_sections_still_loads(self):
        tmp = tempfile.mkdtemp(prefix="ddm-cfg-")
        try:
            path = os.path.join(tmp, "old.json")
            json.dump({"rclone": {"remote": "gdrive:", "root": "Docker-Images"}}, open(path, "w"))
            cfg = load_config(path_override=path, remote_override="gdrive:Docker-Images")
            self.assertEqual(cfg.runtime["preference"], "auto")
            self.assertEqual(cfg.udocker["tar_bin"], "tar")
            self.assertEqual(cfg.io["chunk_size_mb"], 4)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestProtectedDeleteEquality(unittest.TestCase):
    def test_self_protected_path_can_be_deleted(self):
        tmp = tempfile.mkdtemp(prefix="ddm-prot-")
        try:
            target = os.path.join(tmp, "instance")
            os.makedirs(os.path.join(target, "nested"))
            # The low-level helper still refuses a self-protected path.
            with self.assertRaises(util.AppError):
                util.validate_deletable_path(target, protected_roots=[target])
            # A protected root inside the target blocks deletion too.
            with self.assertRaises(util.AppError):
                util.validate_deletable_path(target, protected_roots=[os.path.join(target, "nested")])
            # Without the self entry the target is deletable.
            self.assertEqual(util.validate_deletable_path(target, protected_roots=[tmp]), target)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
