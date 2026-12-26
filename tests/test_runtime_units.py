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
        with open(meta_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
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
        with open(meta_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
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
        with open(path, "rb") as fh:
            p = subprocess.run([sys.executable, SCRIPT_DIR, "transcode", "--name", "x:y"],
                               stdin=fh, stdout=subprocess.DEVNULL,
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
        with open(out, "rb") as fh:
            p = subprocess.run([sys.executable, SCRIPT_DIR, "verify"],
                               stdin=fh, stdout=subprocess.PIPE,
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
        with open(remote, "rb") as fh:
            expected_sha = hashlib.sha256(fh.read()).hexdigest()
        result = stream.download_stream(
            config, "remote:file", [["cat"], ["dd", "of=" + out, "bs=4096", "status=none"]],
            "chain", expected_sha256=expected_sha,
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
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"rclone": {"remote": "gdrive:", "root": "Docker-Images"}}, fh)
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


class TestUdockerExecmodeAndZeroLeftover(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ddm-zl-")
        self.config = _make_config(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_config_defaults_include_new_keys(self):
        self.assertEqual(DEFAULTS["udocker"]["execmode"], "auto")
        self.assertFalse(DEFAULTS["udocker"]["drop_image_after_create"])
        self.assertFalse(DEFAULTS["cleanup"]["remove_source_image"])
        self.assertFalse(DEFAULTS["cleanup"]["prune_udocker_layers"])

    def test_resolve_execmode_auto_and_explicit(self):
        from modules.udocker_manager import UdockerManager
        mgr = UdockerManager(self.config)
        mgr._ptrace_ok = False
        self.assertEqual(mgr.resolve_execmode("auto"), "F1")
        mgr._ptrace_ok = True
        self.assertEqual(mgr.resolve_execmode("auto"), "P1")
        self.assertEqual(mgr.resolve_execmode("f3"), "F3")
        with self.assertRaises(util.UsageError):
            mgr.resolve_execmode("badmode")

    def test_setup_execmode_invokes_cli(self):
        from modules.udocker_manager import UdockerManager
        calls = []
        mgr = UdockerManager(self.config)
        mgr._ptrace_ok = False
        def fake_run(args, **kw):
            calls.append(list(args))
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        mgr._run = fake_run
        chosen = mgr.setup_execmode("myenv", "auto")
        self.assertEqual(chosen, "F1")
        self.assertEqual(calls, [["setup", "--execmode=F1", "myenv"]])

    def test_prune_unused_layers_keeps_referenced_and_cleans_orphans(self):
        from modules.udocker_manager import UdockerManager
        top = os.path.join(self.tmp, "udocker-top")
        layers = os.path.join(top, "layers")
        repo_tag = os.path.join(top, "repos", "debian", "bookworm")
        empty_repo = os.path.join(top, "repos", "old", "tag")
        os.makedirs(layers)
        os.makedirs(repo_tag)
        os.makedirs(empty_repo)
        kept = os.path.join(layers, "sha256:aaa")
        named = os.path.join(layers, "sha256:bbb")
        orphan = os.path.join(layers, "sha256:ccc")
        for p, data in ((kept, b"1111"), (named, b"2222"), (orphan, b"333333")):
            with open(p, "wb") as fh:
                fh.write(data)
        os.symlink(kept, os.path.join(repo_tag, "link-to-aaa"))
        with open(os.path.join(repo_tag, "sha256:bbb"), "wb") as fh:
            fh.write(b"ref")
        mgr = UdockerManager(self.config)
        mgr._topdir = top
        n_removed, b_removed = mgr.prune_unused_layers()
        self.assertEqual(n_removed, 1)
        self.assertEqual(b_removed, 6)
        self.assertTrue(os.path.exists(kept))
        self.assertTrue(os.path.exists(named))
        self.assertFalse(os.path.exists(orphan))
        self.assertFalse(os.path.exists(empty_repo))
        self.assertTrue(os.path.isdir(repo_tag))

    def test_cleanup_local_remove_source_image_toggle(self):
        from modules.cleanup import cleanup_local

        class FakeDocker:
            name = "udocker"
            def __init__(self, image_in_use=False):
                self.image_in_use = image_in_use
                self.removed_images = []
                self.pruned = 0
                self.containers = [{
                    "Name": "/myenv",
                    "Image": "debian:bookworm-slim",
                    "State": {"Running": False},
                    "Config": {"Labels": {}},
                    "Mounts": [],
                }]
            def inspect_all_containers(self): return list(self.containers)
            def container_name(self, c): return c["Name"].lstrip("/")
            def image_tags(self, img): return [img] if img else []
            def image_users(self, img): return ["other"] if self.image_in_use else []
            def image_exists(self, ref): return ref == "debian:bookworm-slim"
            def remove_container(self, name): self.containers = []
            def remove_image(self, ref): self.removed_images.append(ref)
            def prune_unused_layers(self):
                self.pruned += 1
                return (2, 1024)
            def repo_usage_bytes(self):
                return {"containers": 0, "layers": 0, "repos": 0, "data_total": 0, "tooling": 100, "total": 100}

        # Default retains non-docker-drive/* base image.
        d1 = FakeDocker()
        r1 = cleanup_local(
            self.config, d1, d1.containers[0], [],
            committed_image_ref="docker-drive/myenv:1", committed_image_id="id1",
            authorized_bind_paths=set(), remove_source_image=False, prune_udocker_layers=False,
        )
        self.assertEqual(d1.removed_images, [])
        self.assertEqual(d1.pruned, 0)
        self.assertEqual(r1.leftover_data_bytes, 0)

        # remove_source_image=True + prune removes unused base image and orphans.
        d2 = FakeDocker()
        r2 = cleanup_local(
            self.config, d2, d2.containers[0], [],
            committed_image_ref="docker-drive/myenv:1", committed_image_id="id2",
            authorized_bind_paths=set(), remove_source_image=True, prune_udocker_layers=True,
        )
        self.assertEqual(d2.removed_images, ["debian:bookworm-slim"])
        self.assertEqual(d2.pruned, 1)
        self.assertIn("image debian:bookworm-slim", r2.removed)

        # Shared image is still protected even with remove_source_image=True.
        d3 = FakeDocker(image_in_use=True)
        r3 = cleanup_local(
            self.config, d3, d3.containers[0], [],
            committed_image_ref="docker-drive/myenv:1", committed_image_id="id3",
            authorized_bind_paths=set(), remove_source_image=True, prune_udocker_layers=False,
        )
        self.assertEqual(d3.removed_images, [])
        self.assertTrue(any("used by: other" in x for x in r3.retained))

    def test_local_drive_backend_works_without_rclone(self):
        from modules.rclone_manager import RcloneManager
        mount_root = os.path.join(self.tmp, "cloud", "MyDrive")
        os.makedirs(mount_root)
        cfg_path = os.path.join(self.tmp, "local-drive.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"rclone": {"remote": mount_root, "root": "docker-drive"}}, fh)
        cfg = load_config(path_override=cfg_path)
        self.assertTrue(cfg.is_local_remote)
        self.assertEqual(cfg.remote_root, os.path.join(mount_root, "docker-drive"))
        cfg.rclone_bin = os.path.join(self.tmp, "nonexistent-rclone")
        mgr = RcloneManager(cfg)
        mgr.check(create_root=True)
        target = cfg.rclone_path("env1", "0.0.1", "image.tar.gz")
        res = stream.upload_stream(cfg, [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'hello'*200)"], target, "img")
        self.assertTrue(os.path.isfile(target))
        sz, sha = mgr.hash_remote(target, verify_gzip=True)
        self.assertEqual(sz, res.compressed_size)
        self.assertEqual(sha, res.sha256)
        out = os.path.join(self.tmp, "out.bin")
        stream.download_stream(cfg, target, [sys.executable, "-c", f"import sys; open({out!r},'wb').write(sys.stdin.buffer.read())"],
                               "img", expected_sha256=sha, expected_size=sz)
        with open(out, "rb") as fh:
            self.assertEqual(fh.read(), b"hello" * 200)
        mgr.write_bytes(cfg.rclone_path("env1", "latest.json"), b'{"ok":true}')
        self.assertEqual(mgr.read_json(cfg.rclone_path("env1", "latest.json")), {"ok": True})
        self.assertEqual(mgr.list_dirs(cfg.remote_root), ["env1"])
        mgr.purge(cfg.rclone_path("env1"))
        self.assertEqual(mgr.list_dirs(cfg.remote_root), [])


class TestConfigLocalRemoteEdgeCases(unittest.TestCase):
    def _cfg(self, tmp, remote, root="", override=None):
        cfg_path = os.path.join(tmp, "cfg.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"rclone": {"remote": remote, "root": root}}, fh)
        return load_config(path_override=cfg_path, remote_override=override)

    def test_file_uri_and_root_edge_cases(self):
        with tempfile.TemporaryDirectory(prefix="ddm-cfg-edge-") as tmp:
            cfg = self._cfg(tmp, "file://localhost/tmp/x", "dd")
            self.assertTrue(cfg.is_local_remote)
            self.assertEqual(cfg.remote_root, "/tmp/x/dd")

            cfg_root = self._cfg(tmp, "/", "")
            self.assertTrue(cfg_root.is_local_remote)
            self.assertEqual(cfg_root.remote_root, "/")
            self.assertEqual(cfg_root.rclone_path("env1"), "/env1")

            cfg_rclone = self._cfg(tmp, "gdrive:", "Docker-Images", override=":local:/tmp/x")
            self.assertFalse(cfg_rclone.is_local_remote)
            self.assertEqual(cfg_rclone.remote_root, ":local:/tmp/x")

            cfg_encoded = self._cfg(tmp, "file:///tmp/my%20drive", "dd")
            self.assertTrue(cfg_encoded.is_local_remote)
            self.assertEqual(cfg_encoded.remote_root, "/tmp/my drive/dd")

            with self.assertRaises(util.AppError):
                self._cfg(tmp, "file://", "dd")
            with self.assertRaises(util.AppError):
                self._cfg(tmp, "file://otherhost/tmp/x", "dd")
            with self.assertRaises(util.AppError):
                self._cfg(tmp, "file:///tmp/a", "../b")
            with self.assertRaises(util.AppError):
                self._cfg(tmp, "/tmp/a", "sub/../b")
            with self.assertRaises(util.AppError):
                self._cfg(tmp, "file:///tmp/a/%2e%2e/evil", "b")
            with self.assertRaises(util.AppError):
                self._cfg(tmp, "/tmp/a", "b", override="file:///tmp/a/%2e%2e/evil")
            with self.assertRaises(util.AppError):
                self._cfg(tmp, "file:///tmp/a?query=1", "b")
            with self.assertRaises(util.AppError):
                self._cfg(tmp, "file:///tmp/a#frag", "b")
            self.assertFalse(DEFAULTS["cleanup"]["allow_outside_home"])


class TestLocalBackendSafetyAndAtomicity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ddm-local-safe-")
        self.root = os.path.join(self.tmp, "drive-root")
        os.makedirs(self.root)
        cfg_path = os.path.join(self.tmp, "cfg.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"rclone": {"remote": self.root, "root": ""}}, fh)
        self.config = load_config(path_override=cfg_path)
        from modules.rclone_manager import RcloneManager
        self.mgr = RcloneManager(self.config)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_purge_blocks_root_dotdot_outside_and_symlink_slash(self):
        sentinel = os.path.join(self.root, "keep.txt")
        with open(sentinel, "wb") as fh:
            fh.write(b"important")
        os.makedirs(os.path.join(self.root, "env"))
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        link = os.path.join(self.root, "link-to-root")
        os.symlink(self.root, link)

        for bad in (
            self.root,
            self.root + "/",
            os.path.join(self.root, "env", ".."),
            os.path.join(self.root, "..", "outside"),
            outside,
            "/",
        ):
            with self.assertRaises(util.AppError, msg=bad):
                self.mgr.purge(bad)

        # Trailing slash on a symlink pointing to remote_root must unlink only the symlink.
        self.mgr.purge(link + "/")
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.isfile(sentinel))

        # Top-level remote_root "/docker-drive" must also be refused.
        top_cfg_path = os.path.join(self.tmp, "top.json")
        with open(top_cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"rclone": {"remote": "/docker-drive", "root": ""}}, fh)
        from modules.rclone_manager import RcloneManager
        top_mgr = RcloneManager(load_config(path_override=top_cfg_path))
        with self.assertRaises(util.AppError):
            top_mgr.purge("/docker-drive")

    def test_remove_empty_dir_semantics(self):
        empty_staging = self.config.rclone_path("_staging")
        os.makedirs(empty_staging)
        self.mgr.remove_empty_dir(empty_staging)
        self.assertFalse(os.path.exists(empty_staging))

        os.makedirs(os.path.join(empty_staging, "active-run"))
        self.mgr.remove_empty_dir(empty_staging)
        self.assertTrue(os.path.isdir(empty_staging))

        with self.assertRaises(util.AppError):
            self.mgr.remove_empty_dir(self.root)

    def test_list_versions_fast_ignores_stale_temp_files(self):
        from modules.version_manager import CloudStore
        env_dir = os.path.join(self.root, "env1", "0.0.1")
        os.makedirs(env_dir)
        with open(os.path.join(env_dir, "complete.json"), "wb") as fh:
            fh.write(b"{}")
        with open(os.path.join(env_dir, ".ddm-tmp-stale"), "wb") as fh:
            fh.write(b"x" * 1000)
        versions = CloudStore(self.mgr).list_versions_fast("env1")
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["size"], 2)

    def test_list_json_has_modtime_and_skips_broken_symlink(self):
        env_dir = os.path.join(self.root, "env1", "0.0.1")
        os.makedirs(env_dir)
        complete = os.path.join(env_dir, "complete.json")
        with open(complete, "wb") as fh:
            fh.write(b"{}")
        os.symlink("/nonexistent/target/xyz", os.path.join(env_dir, "broken-link"))
        entries = self.mgr.list_json(self.root, recursive=True)
        entry = next(e for e in entries if e["Path"] == "env1/0.0.1/complete.json")
        self.assertTrue(entry.get("ModTime", "").endswith("Z"))
        self.assertIn("T", entry["ModTime"])
        nonrec = self.mgr.list_json(env_dir, recursive=False)
        self.assertEqual([e["Name"] for e in nonrec], ["complete.json"])
        st = self.mgr.stat(complete)
        self.assertIsNotNone(st)
        self.assertTrue(st["ModTime"].endswith("Z"))

    def test_atomic_write_upload_copy_and_move_exdev_only(self):
        import errno as _errno
        src = os.path.join(self.tmp, "src.bin")
        with open(src, "wb") as fh:
            fh.write(b"payload-123")
        dst = os.path.join(self.root, "sub", "dst.bin")
        self.mgr.upload_file(src, dst)
        with open(dst, "rb") as fh:
            self.assertEqual(fh.read(), b"payload-123")
        self.mgr.write_bytes(os.path.join(self.root, "sub", "meta.json"), b'{"a":1}')
        dst_dir = os.path.join(self.root, "sub-copy")
        self.mgr.copy_tree(os.path.join(self.root, "sub"), dst_dir)
        self.assertEqual(sorted(os.listdir(dst_dir)), ["dst.bin", "meta.json"])
        self.assertFalse(any(n.startswith(".ddm-tmp-") for n in os.listdir(dst_dir)))

        # Non-EXDEV OSError must not silently copy+unlink.
        target = os.path.join(self.root, "moved.bin")
        with mock.patch("os.replace", side_effect=OSError(_errno.EACCES, "denied")):
            with self.assertRaises(util.AppError):
                self.mgr.move_file(src, target)
        self.assertTrue(os.path.exists(src))
        self.assertFalse(os.path.exists(target))


class TestStreamReliability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ddm-stream-rel-")
        cfg_path = os.path.join(self.tmp, "cfg.json")
        self.root = os.path.join(self.tmp, "drive")
        os.makedirs(self.root)
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"rclone": {"remote": self.root, "root": ""}, "rclone_retries": 1}, fh)
        self.config = load_config(path_override=cfg_path)
        self.config.rclone["retries"] = 1

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_upload_enospc_on_dev_full_reports_space_error(self):
        if not os.path.exists("/dev/full"):
            self.skipTest("/dev/full unavailable")
        with self.assertRaises(util.SpaceError) as ctx:
            stream.upload_stream(
                self.config,
                [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 65536)"],
                "/dev/full",
                "myimage",
                retries=1,
            )
        msg = str(ctx.exception)
        self.assertIn("myimage", msg)
        self.assertNotIn("rclone closed the upload stream early", msg)

    def test_upload_open_failure_includes_label_and_skips_spawn(self):
        target_is_dir = os.path.join(self.root, "already-a-dir")
        os.makedirs(target_is_dir)
        with mock.patch("subprocess.Popen") as popen_mock:
            with self.assertRaises(util.AppError) as ctx:
                stream.upload_stream(self.config, ["true"], target_is_dir, "myvol", retries=1)
        self.assertIn("myvol", str(ctx.exception))
        popen_mock.assert_not_called()

        # If Popen fails after opening the local file, no empty leftover file remains.
        leftover = os.path.join(self.root, "env1", "0.0.1", "img.tar.gz")
        with self.assertRaises(util.AppError):
            stream.upload_stream(self.config, ["/nonexistent/ddm-bin"], leftover, "img", retries=1)
        self.assertFalse(os.path.exists(leftover))

    def test_upload_handles_zero_write_and_fsync_and_no_rclone_stderr(self):
        dest = os.path.join(self.root, "out.gz")
        fsync_calls = []
        real_fsync = os.fsync
        def track_fsync(fd):
            fsync_calls.append(fd)
            return real_fsync(fd)
        with mock.patch("os.fsync", side_effect=track_fsync):
            res = stream.upload_stream(
                self.config,
                [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'hello' * 50)"],
                dest,
                "img",
                retries=1,
            )
        self.assertGreater(res.compressed_size, 0)
        self.assertTrue(fsync_calls)
        self.assertEqual([n for n in os.listdir(self.config.tmp_dir) if "rclone" in n], [])

        bad_dest = os.path.join(self.root, "zero-write.gz")
        with mock.patch("os.write", return_value=0):
            with self.assertRaises(stream.TransferError) as ctx:
                stream.upload_stream(
                    self.config,
                    [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'hello')"],
                    bad_dest,
                    "zeroimg",
                    retries=1,
                )
        self.assertIn("0 bytes", str(ctx.exception))

    def test_read_oserror_raises_app_error(self):
        dest = os.path.join(self.root, "in.gz")
        with open(dest, "wb") as fh:
            fh.write(b"not-real")
        with mock.patch("os.read", side_effect=OSError(5, "I/O error")):
            with self.assertRaises(util.AppError) as ctx:
                stream.hash_remote(self.config, dest, verify_gzip=False, label="chk")
        self.assertIn("I/O error", str(ctx.exception))

        import gzip
        gz_path = os.path.join(self.root, "ok.gz")
        with gzip.open(gz_path, "wb") as fh:
            fh.write(b"abc" * 50)
        with mock.patch("os.write", return_value=0):
            with self.assertRaises(util.AppError) as ctx:
                stream.download_stream(
                    self.config, gz_path, ["cat"], "dlzero",
                    expected_sha256="0" * 64, expected_size=os.path.getsize(gz_path),
                )
        self.assertIn("dlzero", str(ctx.exception))
        real_read = os.read
        buf_sz = stream.chunk_size(self.config)
        def fail_stream_read(fd, n):
            if n == buf_sz:
                raise OSError(5, "disk read failed")
            return real_read(fd, n)
        with mock.patch("os.read", side_effect=fail_stream_read):
            with self.assertRaises(util.AppError) as ctx:
                stream.download_stream(
                    self.config, gz_path, ["cat"], "dlread",
                    expected_sha256="0" * 64, expected_size=os.path.getsize(gz_path),
                )
        self.assertIn("disk read failed", str(ctx.exception))


class TestUdockerProcessAndPruneFixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ddm-ud-fix-")
        self.config = _make_config(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_prune_removes_nested_empty_repo_dirs_in_one_pass(self):
        from modules.udocker_manager import UdockerManager
        top = os.path.join(self.tmp, "udocker-top")
        deep = os.path.join(top, "repos", "a", "b", "c", "d")
        os.makedirs(deep)
        os.makedirs(os.path.join(top, "layers"))
        mgr = UdockerManager(self.config)
        mgr._topdir = top
        n, b = mgr.prune_unused_layers()
        self.assertEqual((n, b), (0, 0))
        self.assertFalse(os.path.exists(os.path.join(top, "repos", "a")))
        self.assertTrue(os.path.isdir(os.path.join(top, "repos")))

    def test_running_pids_matches_flagged_maincmd_root_exec_and_environ(self):
        from modules.udocker_manager import UdockerManager
        cdir = os.path.join(self.tmp, "containers", "cid1")
        os.makedirs(os.path.join(cdir, "ROOT"))
        real_cdir = os.path.realpath(cdir)
        fake_procs = {
            "101": (["/usr/bin/python3", "-u", "/opt/udocker/maincmd.py", "run", "myenv"], []),
            "102": ([real_cdir + "/ROOT/lib64/ld-linux-x86-64.so.2", real_cdir + "/ROOT/bin/sh"], []),
            "103": (["/bin/sleep", "60"], [f"FAKECHROOT_BASE={real_cdir}/ROOT".encode()]),
            "104": (["/bin/cat", real_cdir + "/container.json"], []),
            "105": (["/usr/bin/python3", "/opt/image_archive.py", "produce", "--rootfs", real_cdir + "/ROOT"], []),
            "106": ([real_cdir + "/ROOT2/bin/sh"], []),
            "107": (["/bin/ls", "myenv"], []),
            "108": (["/bin/sleep", "60"], [f"FAKECHROOT_BASE={real_cdir}/ROOT/".encode()]),
        }
        mgr = UdockerManager(self.config)
        with mock.patch("os.listdir", return_value=list(fake_procs.keys())), \
             mock.patch.object(mgr, "_read_cmdline", side_effect=lambda p: fake_procs[str(p)][0]), \
             mock.patch.object(mgr, "_read_environ", side_effect=lambda p: fake_procs[str(p)][1]):
            found = mgr.running_pids(cdir, names=["myenv"])
        self.assertEqual(found, [101, 102, 103, 108])
        self.assertFalse(mgr._is_udocker_cli_launcher(["proot", "-b", "/run:/run", "run", "myarg"]))
        self.assertTrue(mgr._is_udocker_cli_launcher(["/usr/bin/python3", "-u", "/opt/udocker/maincmd.py", "run", "myenv"]))

    def test_is_container_portable_checks_patch_and_ld(self):
        from modules.udocker_manager import UdockerManager
        cdir = os.path.join(self.tmp, "c-port")
        ld_rel = "lib64/ld-linux-x86-64.so.2"
        os.makedirs(os.path.join(cdir, "ROOT", "lib64"))
        mgr = UdockerManager(self.config)
        self.assertTrue(mgr.is_container_portable(cdir))
        patch_path = os.path.join(cdir, "patch.path")
        with open(patch_path, "w", encoding="utf-8") as fh:
            fh.write(cdir)
        self.assertFalse(mgr.is_container_portable(cdir))
        os.unlink(patch_path)
        with open(os.path.join(cdir, "ld.so.path"), "w", encoding="utf-8") as fh:
            fh.write("/" + ld_rel)
        with open(os.path.join(cdir, "ld.so.orig"), "wb") as fh:
            fh.write(b"orig-ld")
        with open(os.path.join(cdir, "ROOT", ld_rel), "wb") as fh:
            fh.write(b"patched-ld")
        self.assertFalse(mgr.is_container_portable(cdir))
        with open(os.path.join(cdir, "ROOT", ld_rel), "wb") as fh:
            fh.write(b"orig-ld")
        self.assertTrue(mgr.is_container_portable(cdir))

    def test_container_execmode_and_host_prefixed_symlinks(self):
        from modules.udocker_manager import UdockerManager
        cdir = os.path.join(self.tmp, "c1")
        os.makedirs(os.path.join(cdir, "ROOT", "bin"))
        with open(os.path.join(cdir, "execmode"), "w", encoding="utf-8") as fh:
            fh.write("f3\n")
        mgr = UdockerManager(self.config)
        self.assertEqual(mgr.container_execmode(cdir), "F3")
        self.assertFalse(mgr.has_host_prefixed_symlinks(cdir))
        os.symlink(os.path.realpath(cdir) + "/ROOT/bin/busybox", os.path.join(cdir, "ROOT", "bin", "sh"))
        self.assertTrue(mgr.has_host_prefixed_symlinks(cdir))

    def test_stop_kills_descendants_even_when_sharing_pgid(self):
        from modules.udocker_manager import UdockerManager
        cdir = os.path.join(self.tmp, "c-stop")
        os.makedirs(cdir)
        child_pid_file = os.path.join(self.tmp, "child.pid")
        parent_code = (
            f"import subprocess, sys, time; "
            f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"open({child_pid_file!r}, 'w').write(str(c.pid)); "
            f"time.sleep(30)"
        )
        parent = subprocess.Popen([sys.executable, "-c", parent_code])
        child_pid = None
        try:
            import time
            for _ in range(50):
                if os.path.isfile(child_pid_file):
                    with open(child_pid_file, "r", encoding="utf-8") as fh:
                        text = fh.read().strip()
                    if text.isdigit():
                        child_pid = int(text)
                        break
                time.sleep(0.05)
            self.assertIsNotNone(child_pid)
            mgr = UdockerManager(self.config)
            mgr._record_for = lambda name: {"id": "c-stop", "names": ["myenv"]}
            mgr.cli.containers_dir = lambda: self.tmp
            mgr.running_pids = lambda cd, names=(): [parent.pid]
            mgr.stop("myenv", timeout=2)
            parent.wait(timeout=5)
            # Wait briefly for child process death to be visible.
            for _ in range(25):
                if not mgr._pid_alive(child_pid):
                    break
                time.sleep(0.05)
            self.assertFalse(mgr._pid_alive(child_pid))
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)
            if child_pid is not None:
                with util.suppress(OSError):
                    os.kill(child_pid, 9)


class TestCleanupOutsideHomeAndProtections(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ddm-clean-ext-")
        self.drive = os.path.join(self.tmp, "drive")
        self.dd_home = os.path.join(self.tmp, "dd-home")
        os.makedirs(self.drive)
        os.makedirs(self.dd_home)
        cfg_path = os.path.join(self.tmp, "cfg.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"rclone": {"remote": self.drive, "root": ""}}, fh)
        with mock.patch.dict(os.environ, {"DOCKER_DRIVE_HOME": self.dd_home}):
            self.config = load_config(path_override=cfg_path)
        self.config.docker["stop_timeout_seconds"] = 99
        self.config.udocker["stop_timeout_seconds"] = 7

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_docker(self, container):
        tmp_dir = self.tmp
        class FakeDocker:
            name = "udocker"
            def __init__(self, c):
                self.c = c
                self.stop_timeout = None
                self.removed_trees = []
            def inspect_all_containers(self): return [self.c]
            def container_name(self, c): return c["Name"].lstrip("/")
            def docker_root(self): return os.path.join(tmp_dir, "udocker-top")
            def image_tags(self, img): return [img] if img else []
            def image_users(self, img): return []
            def image_exists(self, ref): return False
            def stop(self, name, timeout=30): self.stop_timeout = timeout
            def remove_container(self, name): pass
            def path_size(self, path): return 0
            def remove_tree_as_root(self, path, protected_roots=()):
                util.validate_deletable_path(path, protected_roots=protected_roots)
                self.removed_trees.append(path)
                shutil.rmtree(path)
        return FakeDocker(container)

    def test_outside_home_retained_by_default_and_deleted_with_opt_in(self):
        from modules.cleanup import cleanup_local
        from modules.volume_manager import MountPlan
        inst = os.path.join(self.tmp, "env--latest")
        vol = os.path.join(inst, "volumes", "volume-001")
        os.makedirs(vol)
        marker = {
            "app_owned": True,
            "container": "env--latest",
            "instance_dir": inst,
        }
        with open(os.path.join(inst, ".docker-drive-instance.json"), "w", encoding="utf-8") as fh:
            json.dump(marker, fh)
        container = {
            "Name": "/env--latest",
            "Image": "",
            "State": {"Running": True},
            "Config": {"Labels": {self.config.label_instance: "env--latest"}},
            "Mounts": [{"Type": "bind", "Source": vol, "Destination": "/data"}],
        }
        plans = [MountPlan(index=1, kind="bind", destination="/data", source=vol,
                           read_only=False, name="volume-001", archive_rel="binds/volume-001.tar.gz",
                           restore_rel="binds/volume-001")]

        d1 = self._fake_docker(container)
        r1 = cleanup_local(
            self.config, d1, container, plans,
            committed_image_ref="docker-drive/env:1", committed_image_id="",
            authorized_bind_paths=set(), allow_outside_home=False,
        )
        self.assertEqual(d1.stop_timeout, 7)
        self.assertTrue(os.path.isdir(inst))
        self.assertTrue(any("outside ~" in x for x in r1.retained))

        d2 = self._fake_docker(container)
        r2 = cleanup_local(
            self.config, d2, container, plans,
            committed_image_ref="docker-drive/env:1", committed_image_id="",
            authorized_bind_paths=set(), allow_outside_home=True,
        )
        self.assertFalse(os.path.exists(inst))
        self.assertIn(f"instance directory {os.path.realpath(inst)}", r2.removed)

    def test_remote_root_is_protected_from_bind_and_instance_delete(self):
        from modules.cleanup import cleanup_local
        from modules.volume_manager import MountPlan
        with open(os.path.join(self.drive, ".docker-drive-instance.json"), "w", encoding="utf-8") as fh:
            json.dump({"app_owned": True, "container": "env--latest", "instance_dir": self.drive}, fh)
        container = {
            "Name": "/env--latest",
            "Image": "",
            "State": {"Running": False},
            "Config": {"Labels": {self.config.label_instance: "env--latest"}},
            "Mounts": [{"Type": "bind", "Source": self.drive, "Destination": "/data"}],
        }
        plans = [MountPlan(index=1, kind="bind", destination="/data", source=self.drive,
                           read_only=False, name="drive", archive_rel="binds/drive.tar.gz",
                           restore_rel="binds/drive")]
        d = self._fake_docker(container)
        r = cleanup_local(
            self.config, d, container, plans,
            committed_image_ref="docker-drive/env:1", committed_image_id="",
            authorized_bind_paths={self.drive}, allow_outside_home=True,
        )
        self.assertTrue(os.path.isdir(self.drive))
        self.assertTrue(r.failures)

        # Descendants inside remote_root must also be blocked from deletion.
        nested_backup = os.path.join(self.drive, "env1", "0.0.1")
        os.makedirs(nested_backup)
        with open(os.path.join(nested_backup, ".docker-drive-instance.json"), "w", encoding="utf-8") as fh:
            json.dump({"app_owned": True, "container": "env--nested", "instance_dir": nested_backup}, fh)
        nested_c = {
            "Name": "/env--nested",
            "Image": "",
            "State": {"Running": False},
            "Config": {"Labels": {self.config.label_instance: "env--nested"}},
            "Mounts": [{"Type": "bind", "Source": nested_backup, "Destination": "/data"}],
        }
        nested_plans = [MountPlan(index=1, kind="bind", destination="/data", source=nested_backup,
                                  read_only=False, name="nested", archive_rel="binds/nested.tar.gz",
                                  restore_rel="binds/nested")]
        r_nested = cleanup_local(
            self.config, self._fake_docker(nested_c), nested_c, nested_plans,
            committed_image_ref="docker-drive/env:1", committed_image_id="",
            authorized_bind_paths={nested_backup}, allow_outside_home=True,
        )
        self.assertTrue(os.path.isdir(nested_backup))
        self.assertTrue(r_nested.failures)

        # Instance tracking metadata is kept when removing the container fails.
        meta_path = self.config.instance_meta_path("env--keepmeta")
        with open(meta_path, "w", encoding="utf-8") as fh:
            json.dump({"app_owned": True, "container": "env--keepmeta"}, fh)
        fail_d = self._fake_docker({
            "Name": "/env--keepmeta",
            "Image": "",
            "State": {"Running": False},
            "Config": {"Labels": {self.config.label_instance: "env--keepmeta"}},
            "Mounts": [],
        })
        def boom_rm(name):
            raise util.AppError("rm failed")
        fail_d.remove_container = boom_rm
        cleanup_local(
            self.config, fail_d, fail_d.c, [],
            committed_image_ref="docker-drive/env:1", committed_image_id="",
            authorized_bind_paths=set(),
        )
        self.assertTrue(os.path.isfile(meta_path))


class TestCLIFlagsAndEarlyValidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ddm-cli-")
        self.drive = os.path.join(self.tmp, "drive")
        self.dd_home = os.path.join(self.tmp, "dd-home")
        os.makedirs(self.drive)
        os.makedirs(self.dd_home)
        cfg_path = os.path.join(self.tmp, "cfg.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"rclone": {"remote": self.drive, "root": ""}}, fh)
        with mock.patch.dict(os.environ, {"DOCKER_DRIVE_HOME": self.dd_home}):
            self.config = load_config(path_override=cfg_path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cli_stop_timeout_zero_and_remote_flag(self):
        import docker_drive
        captured = {}
        def fake_list(args, cfg):
            captured["remote"] = cfg.remote_root
            return 0
        def fake_push(args, cfg):
            captured["stop_d"] = cfg.docker["stop_timeout_seconds"]
            captured["stop_u"] = cfg.udocker["stop_timeout_seconds"]
            captured["prune"] = args.prune_udocker_layers
            captured["allow_out"] = args.allow_outside_home
            captured["no_purge"] = args.no_purge_source_image
            return 0
        with mock.patch.object(docker_drive, "load_config", side_effect=lambda remote_override=None: load_config(path_override=os.path.join(self.tmp, "cfg.json"), remote_override=remote_override)):
            parser = docker_drive._parser()
            args_list = parser.parse_args(["dlist", "--remote", "/tmp/alt-drive"])
            self.assertEqual(args_list.remote, "/tmp/alt-drive")
            args_verify = parser.parse_args(["dverify", "e:1", "--remote", "/tmp/alt-drive"])
            self.assertEqual(args_verify.remote, "/tmp/alt-drive")
            args_status = parser.parse_args(["dstatus", "--remote", "/tmp/alt-drive"])
            self.assertEqual(args_status.remote, "/tmp/alt-drive")
            args_pull = parser.parse_args(["dpull", "e:1", "--no-drop-image", "--remote", "/tmp/alt-drive"])
            self.assertTrue(args_pull.no_drop_image)
            with mock.patch.object(parser.parse_args(["dlist"]).func.__globals__["RcloneManager"], "__init__", return_value=None):
                pass
            with mock.patch.dict(os.environ, {"DOCKER_DRIVE_CONFIG": os.path.join(self.tmp, "cfg.json")}):
                args_push = parser.parse_args([
                    "dpush", "e:1", "--stop-timeout", "0",
                    "--prune-udocker-layers", "--allow-outside-home", "--no-purge-source-image",
                ])
                with mock.patch.object(args_push, "func", fake_push):
                    with mock.patch.object(docker_drive, "_parser", return_value=mock.Mock(parse_args=lambda _: args_push)):
                        docker_drive.main(["dpush", "e:1", "--stop-timeout", "0"])
            self.assertEqual(captured["stop_d"], 0)
            self.assertEqual(captured["stop_u"], 0)
            self.assertTrue(captured["prune"])
            self.assertTrue(captured["allow_out"])
            self.assertTrue(captured["no_purge"])

    def test_dpull_rejects_udocker_flags_on_docker_and_validates_execmode_early(self):
        from modules import restore_manager
        fake_docker_session = SimpleNamespace(name="docker", manager=mock.Mock(), label=lambda: "Docker")
        args = SimpleNamespace(
            target="e:1", runtime="docker", execmode="F1", drop_image=False,
            no_drop_image=False, no_progress=True, lock_timeout=5,
        )
        with mock.patch.object(restore_manager.runtime_mod, "detect_runtime", return_value=fake_docker_session):
            with self.assertRaises(util.UsageError):
                restore_manager.run_pull(args, self.config)
        args.execmode = None
        args.drop_image = True
        with mock.patch.object(restore_manager.runtime_mod, "detect_runtime", return_value=fake_docker_session):
            with self.assertRaises(util.UsageError):
                restore_manager.run_pull(args, self.config)

        from modules.udocker_manager import UdockerManager
        ud_mgr = UdockerManager(self.config)
        fake_ud_session = SimpleNamespace(name="udocker", manager=ud_mgr, label=lambda: "uDocker")
        args_bad = SimpleNamespace(
            target="e:1", runtime="udocker", execmode="INVALID", drop_image=False,
            no_drop_image=False, no_progress=True, lock_timeout=5, dry_run=True,
        )
        with mock.patch.object(restore_manager.runtime_mod, "detect_runtime", return_value=fake_ud_session):
            with self.assertRaises(util.UsageError):
                restore_manager.run_pull(args_bad, self.config)
        args_conflict = SimpleNamespace(
            target="e:1", runtime="udocker", execmode="F1", drop_image=True,
            no_drop_image=True, no_progress=True, lock_timeout=5, dry_run=True,
        )
        with mock.patch.object(restore_manager.runtime_mod, "detect_runtime", return_value=fake_ud_session):
            with self.assertRaises(util.UsageError):
                restore_manager.run_pull(args_conflict, self.config)

    def test_dpush_dry_run_does_not_purge_staging_and_docker_rejects_prune(self):
        from modules import backup_manager
        fake_docker_session = SimpleNamespace(name="docker", manager=mock.Mock(), label=lambda: "Docker")
        args_prune = SimpleNamespace(
            target="e:1", runtime="docker", prune_udocker_layers=True,
            no_progress=True, lock_timeout=5,
        )
        with mock.patch.object(backup_manager.runtime_mod, "detect_runtime", return_value=fake_docker_session):
            with self.assertRaises(util.UsageError):
                backup_manager.run_push(args_prune, self.config)

        fake_ud_mgr = mock.Mock()
        fake_ud_mgr.name = "udocker"
        fake_ud_mgr.daemon_ok.return_value = None
        fake_ud_mgr.container_exists.return_value = True
        src = {
            "Id": "cid",
            "Name": "/env1",
            "Names": ["/env1"],
            "Image": "debian:bookworm-slim",
            "State": {"Running": False},
            "Config": {"Labels": {}, "Image": "debian:bookworm-slim"},
            "Mounts": [],
            "SizeRw": 100,
            "udocker": {"container_dir": self.tmp, "meta": {"architecture": "amd64", "os": "linux"}, "instance": {}},
        }
        fake_ud_mgr.inspect_container.return_value = src
        fake_ud_mgr.inspect_container_with_size.return_value = src
        fake_ud_mgr.inspect_all_containers.return_value = [src]
        fake_ud_mgr.container_name.return_value = "env1"
        fake_ud_mgr.ensure_helper_image.return_value = "/bin/tar"
        fake_ud_mgr.container_execmode.return_value = "F1"
        fake_ud_session = SimpleNamespace(name="udocker", manager=fake_ud_mgr, label=lambda: "uDocker")
        args_dry = SimpleNamespace(
            target="env1:0.0.1", runtime="udocker", from_container=None, mount=[],
            keep_local=False, purge_source_image=False, no_purge_source_image=False,
            prune_udocker_layers=True, zero_leftover=False, allow_outside_home=True,
            dry_run=True, replace_incomplete=False, delete_binds=False,
            authorize_bind_delete=[], yes=False, lock_timeout=5, no_progress=True,
        )
        out_buf = io.StringIO()
        with mock.patch.object(backup_manager.runtime_mod, "detect_runtime", return_value=fake_ud_session), \
             mock.patch("modules.rclone_manager.RcloneManager.purge") as purge_mock, \
             mock.patch("sys.stdout", out_buf):
            rc = backup_manager.run_push(args_dry, self.config)
        self.assertEqual(rc, 0)
        purge_mock.assert_not_called()
        out = out_buf.getvalue()
        self.assertIn("remove_source_image", out)
        self.assertIn("prune_udocker_layers   : True", out)
        self.assertIn("allow_outside_home     : True", out)
        self.assertIn("F1 -> P1", out)

    def test_dpush_from_mismatch_and_execmode_reset_restore(self):
        from modules import backup_manager
        other = {
            "Name": "/other",
            "Names": ["/other"],
            "Config": {"Labels": {}},
            "Mounts": [],
            "State": {"Running": False},
        }
        fake_d = mock.Mock()
        fake_d.container_exists.return_value = True
        fake_d.inspect_container.return_value = other
        fake_d.container_name.return_value = "other"
        with self.assertRaises(util.ConflictError):
            backup_manager.select_source(fake_d, self.config, "env1", "other")

        # Verify backup_manager restores execmode on failure after resetting F3 -> P1.
        src = {
            "Id": "cid",
            "Name": "/env1",
            "Names": ["/env1"],
            "Image": "img:1",
            "State": {"Running": True},
            "Config": {"Labels": {}, "Image": "img:1"},
            "Mounts": [],
            "SizeRw": 100,
            "udocker": {"container_dir": self.tmp, "meta": {"architecture": "amd64", "os": "linux"}, "instance": {"pid": 999999}},
        }
        exec_calls = []
        stop_calls = []
        start_calls = []
        pid_queries = []
        mgr = mock.Mock()
        mgr.name = "udocker"
        mgr.daemon_ok.return_value = None
        mgr.container_exists.return_value = True
        mgr.inspect_container.return_value = src
        mgr.inspect_container_with_size.return_value = src
        mgr.inspect_all_containers.return_value = [src]
        mgr.container_name.return_value = "env1"
        mgr.ensure_helper_image.return_value = "/bin/tar"
        mgr.container_execmode.return_value = "F3"
        mgr.setup_execmode.side_effect = lambda name, mode=None: exec_calls.append((name, mode)) or mode
        mgr.running_pids.side_effect = lambda cdir, names=(): pid_queries.append((cdir, list(names))) or []
        mgr._pid_alive.return_value = False
        mgr.stop.side_effect = lambda name, timeout=30: stop_calls.append((name, timeout))
        mgr.start.side_effect = lambda name: start_calls.append(name)
        mgr.image_producer_command.side_effect = util.AppError("boom")
        sess = SimpleNamespace(name="udocker", manager=mgr, label=lambda: "uDocker", manifest_block=lambda: {"runtime": "udocker"})
        args_push = SimpleNamespace(
            target="env1:0.0.1", runtime="udocker", from_container=None, mount=[],
            keep_local=False, purge_source_image=False, no_purge_source_image=False,
            prune_udocker_layers=False, zero_leftover=False, allow_outside_home=False,
            dry_run=False, replace_incomplete=False, delete_binds=False,
            authorize_bind_delete=[], yes=False, lock_timeout=5, no_progress=True,
        )
        with mock.patch.object(backup_manager.runtime_mod, "detect_runtime", return_value=sess), \
             mock.patch("modules.rclone_manager.RcloneManager.purge", wraps=backup_manager.RcloneManager(self.config).purge) as purge_spy:
            with self.assertRaises(util.AppError):
                backup_manager.run_push(args_push, self.config)
        self.assertEqual(pid_queries, [(self.tmp, ["env1"])])
        self.assertTrue(stop_calls)
        self.assertEqual(exec_calls, [("env1", "P1"), ("env1", "F3")])
        self.assertEqual(start_calls, ["env1"])
        self.assertEqual(purge_spy.call_count, 1)
        # Empty _staging dir should also be removed after failure purge.
        self.assertFalse(os.path.exists(self.config.rclone_path("_staging")))

        # Contradictory --purge-source-image / --no-purge-source-image rejected.
        args_both = SimpleNamespace(**dict(args_push.__dict__, purge_source_image=True, no_purge_source_image=True))
        with mock.patch.object(backup_manager.runtime_mod, "detect_runtime", return_value=sess):
            with self.assertRaises(util.UsageError):
                backup_manager.run_push(args_both, self.config)

        # F3 with zero symlinks/patches tolerates udocker empty-links exit 1 and still restores F3.
        exec_calls.clear()
        def fail_p1_only(name, mode=None):
            exec_calls.append((name, mode))
            if mode == "P1":
                raise util.AppError("container setup failed")
            return mode
        mgr.setup_execmode.side_effect = fail_p1_only
        mgr.is_container_portable.return_value = True
        with mock.patch.object(backup_manager.runtime_mod, "detect_runtime", return_value=sess):
            with self.assertRaises(util.AppError):
                backup_manager.run_push(args_push, self.config)
        self.assertEqual(exec_calls, [("env1", "P1"), ("env1", "F3")])

    def test_install_sh_local_remote_and_uninstall_vs_purge(self):
        install_sh = os.path.join(BASE, "install.sh")
        home = os.path.join(self.tmp, "fake-home")
        dd_home = os.path.join(home, ".local", "share", "docker-drive")
        bin_dir = os.path.join(home, ".local", "bin")
        drive_dir = os.path.join(self.tmp, "my-drive")
        os.makedirs(drive_dir)
        env = dict(os.environ, HOME=home, DOCKER_DRIVE_HOME=dd_home, DDM_BIN_DIR=bin_dir, DDM_SOURCE_DIR=BASE)
        p = subprocess.run(
            ["bash", install_sh, "--no-rclone", "--no-bashrc", "--remote", drive_dir, "--remote-root", "dd"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertNotIn("Set up rclone", p.stdout)
        with open(os.path.join(dd_home, "config.json"), "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.assertEqual(cfg["rclone"]["remote"], drive_dir)
        self.assertEqual(cfg["rclone"]["root"], "dd")

        # file:// URI must not get trailing ':'.
        dd_home2 = os.path.join(home, ".local", "share", "dd2")
        env2 = dict(env, DOCKER_DRIVE_HOME=dd_home2)
        p2 = subprocess.run(
            ["bash", install_sh, "--no-rclone", "--no-bashrc", "--remote", "file://" + drive_dir, "--remote-root", "dd"],
            env=env2, capture_output=True, text=True,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr + p2.stdout)
        with open(os.path.join(dd_home2, "config.json"), "r", encoding="utf-8") as fh:
            cfg2 = json.load(fh)
        self.assertEqual(cfg2["rclone"]["remote"], "file://" + drive_dir)

        # --uninstall keeps config.json; --uninstall --purge removes everything.
        p3 = subprocess.run(["bash", install_sh, "--uninstall", "--no-bashrc"], env=env, capture_output=True, text=True)
        self.assertEqual(p3.returncode, 0, p3.stderr + p3.stdout)
        self.assertTrue(os.path.isfile(os.path.join(dd_home, "config.json")))
        self.assertFalse(os.path.isfile(os.path.join(dd_home, "docker_drive.py")))
        p4 = subprocess.run(["bash", install_sh, "--uninstall", "--purge", "--no-bashrc"], env=env, capture_output=True, text=True)
        self.assertEqual(p4.returncode, 0, p4.stderr + p4.stdout)
        self.assertFalse(os.path.exists(dd_home))

        # Paths containing spaces must print intact in install.sh summary.
        space_drive = os.path.join(self.tmp, "My Drive")
        os.makedirs(os.path.join(space_drive, "docker drive"))
        dd_home3 = os.path.join(home, ".local", "share", "dd3")
        env3 = dict(env, DOCKER_DRIVE_HOME=dd_home3)
        p5 = subprocess.run(
            ["bash", install_sh, "--no-rclone", "--no-bashrc", "--remote", space_drive, "--remote-root", "docker drive"],
            env=env3, capture_output=True, text=True,
        )
        self.assertEqual(p5.returncode, 0, p5.stderr + p5.stdout)
        self.assertIn(f"remote      : {space_drive}", p5.stdout)
        self.assertIn("remote root : docker drive", p5.stdout)
        self.assertIn("is reachable.", p5.stdout)

        # Reinstalling with a different --remote while preserving existing rclone config.json
        # must not claim the old remote is reachable.
        dd_home4 = os.path.join(home, ".local", "share", "dd4")
        os.makedirs(dd_home4)
        with open(os.path.join(dd_home4, "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"rclone": {"remote": "gdrive:", "root": "Docker-Images"}}, fh)
        env4 = dict(env, DOCKER_DRIVE_HOME=dd_home4)
        p6 = subprocess.run(
            ["bash", install_sh, "--no-rclone", "--no-bashrc", "--remote", drive_dir, "--remote-root", ""],
            env=env4, capture_output=True, text=True,
        )
        self.assertEqual(p6.returncode, 0, p6.stderr + p6.stdout)
        self.assertNotIn("gdrive:Docker-Images is reachable", p6.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
