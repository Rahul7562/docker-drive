"""Unit tests for Docker Drive Manager (no Docker/Drive required)."""

from __future__ import annotations

import json
import os
import sys
import unittest
from types import SimpleNamespace

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from modules import util  # noqa: E402
from modules.backup_manager import image_ref_for  # noqa: E402
from modules.version_manager import (  # noqa: E402
    CloudStore, build_checksums, manifest_artifacts, parse_checksums,
    parse_pull_target, parse_target, validate_env, validate_tag,
)
from modules.restore_manager import (  # noqa: E402
    _apply_port_overrides, _parse_port_override, _resolve_port_conflicts, _instance_name,
)
from modules.cleanup import plan_cleanup  # noqa: E402
from modules.volume_manager import MountPlan  # noqa: E402


class TestParsing(unittest.TestCase):
    def test_target(self):
        self.assertEqual(parse_target("env-1:0.0.1"), ("env-1", "0.0.1"))
        self.assertEqual(parse_target("My.Env_2:Release-1"), ("My.Env_2", "Release-1"))
        self.assertEqual(parse_pull_target("env-1:latest"), ("env-1", "latest"))

    def test_reject_bad(self):
        for bad in ("env-1", ":0.0.1", "env-1:", "env/1:0.0.1", "env-1:bad:tag", "-env:1"):
            with self.assertRaises(util.AppError):
                parse_target(bad)
        with self.assertRaises(util.AppError):
            validate_tag("latest")
        with self.assertRaises(util.AppError):
            validate_env("_staging")
        with self.assertRaises(util.AppError):
            validate_tag("-bad")

    def test_arbitrary_tags(self):
        for tag in ("0.0.1", "release_2026.11", "A.B_C-9", "x" * 128):
            self.assertEqual(validate_tag(tag, allow_latest=True), tag)

    def test_image_ref(self):
        self.assertEqual(image_ref_for(None, "env-1", "0.0.1"), "docker-drive/env-1:0.0.1")
        ref = image_ref_for(None, "Env.Upper", "v1")
        self.assertTrue(ref.startswith("docker-drive/env.upper-"))
        self.assertEqual(ref, image_ref_for(None, "Env.Upper", "v1"))

    def test_instance_name(self):
        cfg = SimpleNamespace(restore={"instance_separator": "--"})
        self.assertEqual(_instance_name(cfg, "env-1", "latest"), "env-1--latest")


class TestSafety(unittest.TestCase):
    def test_safe_join(self):
        base = "/tmp/base"
        self.assertEqual(util.safe_join(base, "a/b"), "/tmp/base/a/b")
        for bad in ("../x", "/etc/passwd", "a/../../x", ""):
            with self.assertRaises(util.AppError):
                util.safe_join(base, bad)

    def test_relative_safe(self):
        self.assertTrue(util.is_relative_safe("volumes/volume-001.tar.gz"))
        for bad in ("/etc/passwd", "../x", "a/../../x", "", "a\nb"):
            self.assertFalse(util.is_relative_safe(bad))

    def test_protected_delete(self):
        for bad in ("/", "/home", "/etc", "/var/lib/docker", "/tmp"):
            with self.assertRaises(util.AppError):
                util.validate_deletable_path(bad)
        with self.assertRaises(util.AppError):
            util.validate_deletable_path(os.path.expanduser("~"), protected_roots=[os.path.expanduser("~")])
        # A normal child path passes; function does not require it to exist.
        self.assertEqual(util.validate_deletable_path("/home/someuser/projects/env/workspace"),
                         "/home/someuser/projects/env/workspace")

    def test_path_overlap(self):
        self.assertTrue(util.paths_overlap("/a/b", "/a/b/c"))
        self.assertFalse(util.paths_overlap("/a/b", "/a/c"))


class TestChecksums(unittest.TestCase):
    def test_roundtrip(self):
        arts = [
            {"path": "b.tar.gz", "sha256": "b" * 64, "size": 2},
            {"path": "a.tar.gz", "sha256": "a" * 64, "size": 1},
        ]
        text = build_checksums(arts)
        self.assertTrue(text.startswith("a" * 64 + "  a.tar.gz"))
        parsed = parse_checksums(text)
        self.assertEqual(parsed["a.tar.gz"], "a" * 64)
        self.assertEqual(parsed["b.tar.gz"], "b" * 64)

    def test_reject_traversal(self):
        with self.assertRaises(util.AppError):
            build_checksums([{"path": "../x", "sha256": "a" * 64, "size": 1}])
        with self.assertRaises(util.AppError):
            parse_checksums("a" * 64 + "  ../x\n")
        with self.assertRaises(util.AppError):
            parse_checksums("notahash  x\n")

    def test_manifest_artifacts(self):
        manifest = {"artifacts": [
            {"path": "image.tar.gz", "sha256": "a" * 64, "size": 10, "kind": "image"},
        ]}
        self.assertIn("image.tar.gz", manifest_artifacts(manifest))
        with self.assertRaises(util.AppError):
            manifest_artifacts({"artifacts": [{"path": "/x", "sha256": "a" * 64, "size": 1}]})


class FakeRclone:
    """Minimal in-memory rclone for latest/list tests."""
    def __init__(self, root="fake:root"):
        self.config = SimpleNamespace(remote_root=root, verification={"verify_gzip": True})
        self.config.rclone_path = lambda *parts: root + "".join("/" + p for p in parts)
        self.config.version_remote = lambda env, tag: root + f"/{env}/{tag}"
        self.config.env_remote = lambda env: root + f"/{env}"
        self.files = {}
        self.dirs = {root}

    def rclone_path(self, *parts):
        return self.config.remote_root + "".join("/" + p for p in parts)

    def _p(self, p):
        return p.rstrip("/")

    def list_dirs(self, path):
        p = self._p(path)
        out = set()
        for d in self.dirs:
            if d != p and d.startswith(p + "/"):
                rest = d[len(p) + 1:]
                if "/" not in rest:
                    out.add(rest)
        return sorted(out)

    def stat(self, path):
        p = self._p(path)
        if p in self.files:
            return {"Size": len(self.files[p]), "IsDir": False}
        if p in self.dirs:
            return {"Size": -1, "IsDir": True}
        return None

    def read_bytes(self, path, limit=99999999):
        return self.files[self._p(path)]

    def read_json(self, path, limit=99999999):
        return json.loads(self.read_bytes(path))

    def read_manifest(self, env, tag):
        return json.loads(self.files[self.config.remote_root + f"/{env}/{tag}/manifest.json"])

    def list_json(self, path):
        return []


class TestLatest(unittest.TestCase):
    def _store(self):
        r = FakeRclone()
        for tag, pub in (("0.0.1", "2026-01-01T00:00:00Z"), ("0.0.9", "2026-02-01T00:00:00Z"),
                         ("0.0.10", "2026-03-01T00:00:00Z")):
            d = f"fake:root/env/{tag}"
            r.dirs.add(d)
            manifest = {"total_compressed_bytes": 100}
            mbytes = json.dumps(manifest).encode()
            complete = {
                "schema_version": 1, "status": "complete", "environment": "env", "version": tag,
                "manifest_sha256": util.sha256_bytes(mbytes), "published_at": pub,
            }
            r.files[d + "/manifest.json"] = mbytes
            r.files[d + "/complete.json"] = json.dumps(complete).encode()
        r.dirs.add("fake:root/env")
        r.files["fake:root/env/latest.json"] = json.dumps({
            "version": "0.0.9", "manifest_sha256": util.sha256_bytes(
                r.files["fake:root/env/0.0.9/manifest.json"])
        }).encode()
        return CloudStore(r)

    def test_latest_is_reference_not_sort(self):
        store = self._store()
        self.assertEqual(store.latest_tag("env"), "0.0.9")
        versions = store.list_versions("env")
        statuses = {v["tag"]: v["status"] for v in versions}
        self.assertEqual(statuses["0.0.9"], "LATEST")
        self.assertEqual(statuses["0.0.10"], "VERIFIED")
        # 0.0.10 is newer by timestamp but latest.json still wins.
        self.assertNotEqual(statuses["0.0.10"], "LATEST")

    def test_broken_latest_is_not_silently_used(self):
        store = self._store()
        store.rclone.files["fake:root/env/latest.json"] = json.dumps(
            {"version": "9.9.9", "manifest_sha256": "x"}
        ).encode()
        self.assertIsNone(store.latest_tag("env"))


class FakeDocker:
    def __init__(self, containers):
        self.containers = containers

    def inspect_all_containers(self):
        return self.containers

    def container_name(self, c):
        return c["Name"].lstrip("/")

    def image_tags(self, image_id):
        return []


class TestSharing(unittest.TestCase):
    def test_shared_volume_and_bind(self):
        selected = {
            "Name": "/env",
            "Config": {"Labels": {}},
            "Mounts": [
                {"Type": "volume", "Name": "sharedvol", "Destination": "/data"},
                {"Type": "bind", "Source": "/srv/project", "Destination": "/work"},
            ],
            "Image": "sha256:x",
        }
        other = {
            "Name": "/other",
            "Config": {"Labels": {}},
            "Mounts": [
                {"Type": "volume", "Name": "sharedvol", "Destination": "/v"},
                {"Type": "bind", "Source": "/srv/project/sub", "Destination": "/w"},
            ],
            "Image": "sha256:y",
        }
        config = SimpleNamespace(data_home="/tmp/none", instance_meta_path=lambda x: "/nonexistent",
                                 label_env="e", label_instance="i", label_managed="m")
        plans = [
            MountPlan(index=1, kind="volume", destination="/data", source="sharedvol",
                      read_only=False, name="volume-001", archive_rel="volumes/volume-001.tar.gz",
                      restore_rel="volumes/volume-001"),
            MountPlan(index=1001, kind="bind", destination="/work", source="/srv/project",
                      read_only=False, name="project", archive_rel="binds/project.tar.gz",
                      restore_rel="binds/project"),
        ]
        report = plan_cleanup(config, FakeDocker([selected, other]), selected, plans)
        self.assertEqual(report["sharing"]["sharedvol"], ["other"])
        self.assertEqual(report["sharing"]["/srv/project"], ["other"])
        self.assertIsNone(report["instance_root"])


class FakePortDocker:
    def __init__(self, busy):
        self.busy = set(busy)
        self.next = 40000

    def published_ports(self):
        return []

    def host_port_free(self, ip, port, proto):
        return (ip or "0.0.0.0", port, proto) not in self.busy

    def find_free_port(self, ip, proto):
        self.next += 1
        return self.next


class TestPorts(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(_parse_port_override("8080:80")["host_port"], 8080)
        o = _parse_port_override("127.0.0.1:8081:81/udp")
        self.assertEqual((o["host_ip"], o["host_port"], o["container_port"], o["proto"]),
                         ("127.0.0.1", 8081, 81, "udp"))
        with self.assertRaises(util.UsageError):
            _parse_port_override("80")

    def test_override_and_conflict(self):
        mappings = [
            {"container_port": 80, "host_ip": "", "host_port": 8080, "proto": "tcp"},
            {"container_port": 443, "host_ip": "", "host_port": 8443, "proto": "tcp"},
        ]
        out = _apply_port_overrides([dict(m) for m in mappings], ["18080:80"])
        self.assertEqual(out[0]["host_port"], 18080)
        with self.assertRaises(util.UsageError):
            _apply_port_overrides([dict(m) for m in mappings], ["18080:9999"])

        cfg = SimpleNamespace(restore={"port_conflict": "fail"})
        busy = FakePortDocker({("0.0.0.0", 8080, "tcp")})
        with self.assertRaises(util.ConflictError):
            _resolve_port_conflicts(cfg, busy, [dict(m) for m in mappings], auto_remap=False)
        auto = FakePortDocker({("0.0.0.0", 8080, "tcp")})
        remapped = _resolve_port_conflicts(cfg, auto, [dict(m) for m in mappings], auto_remap=True)
        self.assertNotEqual(remapped[0]["host_port"], 8080)


if __name__ == "__main__":
    unittest.main(verbosity=2)
