"""Docker-backed helper tests: sparse files and malicious tar extraction.

Run explicitly (they need the Docker daemon and the helper image):

    DDM_RUN_DOCKER_TESTS=1 python3 -m unittest tests.test_helpers -v
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from modules.config import load_config  # noqa: E402
from modules.docker_manager import DockerManager  # noqa: E402


@unittest.skipUnless(os.environ.get("DDM_RUN_DOCKER_TESTS") == "1",
                     "set DDM_RUN_DOCKER_TESTS=1 to run Docker helper tests")
class TestTarHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_config()
        cls.docker = DockerManager(cls.config)
        cls.docker.daemon_ok()
        cls.docker.ensure_helper_image()
        cls.root = tempfile.mkdtemp(prefix="ddm-helpers-", dir="/tmp/opencode")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.docker.remove_tree_as_root(cls.root, protected_roots=[os.getcwd(), os.path.expanduser("~"), cls.config.data_home])
        except Exception:
            shutil.rmtree(cls.root, ignore_errors=True)

    def _extract(self, target: str, gz_bytes: bytes) -> subprocess.CompletedProcess:
        raw = subprocess.run(["pigz", "-dc"], input=gz_bytes, stdout=subprocess.PIPE, check=True)
        return subprocess.run(self.docker.extract_cmd(target), input=raw.stdout, capture_output=True)

    def test_sparse_file_roundtrip(self):
        src = os.path.join(self.root, "sparse-src")
        dst = os.path.join(self.root, "sparse-dst")
        os.makedirs(src)
        os.makedirs(dst)
        path = os.path.join(src, "sparse.bin")
        with open(path, "wb") as fh:
            fh.write(b"START")
            fh.seek(20 * 1024 * 1024 - 3)
            fh.write(b"END")
        tar = subprocess.Popen(self.docker.tar_create_cmd(bind_path=src), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        gz = subprocess.run(["pigz", "-1"], stdin=tar.stdout, stdout=subprocess.PIPE, check=True)
        tar.stderr.read()
        self.assertEqual(tar.wait(), 0)
        # Sparse input => tiny tar/gzip output, proving --sparse was effective.
        self.assertLess(len(gz.stdout), 256 * 1024)
        result = self._extract(dst, gz.stdout)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        out = os.path.join(dst, "sparse.bin")
        self.assertEqual(os.path.getsize(out), 20 * 1024 * 1024)
        with open(out, "rb") as fh:
            self.assertEqual(fh.read(5), b"START")
            fh.seek(-3, os.SEEK_END)
            self.assertEqual(fh.read(), b"END")
        allocated = int(subprocess.check_output(["du", "-s", "--block-size=1", dst]).split()[0])
        self.assertLess(allocated, 2 * 1024 * 1024)

    def test_malicious_tar_cannot_escape_target(self):
        archive = os.path.join(self.root, "malicious.tar.gz")
        with tarfile.open(archive, "w:gz") as tf:
            for name, payload in (("../escape.txt", b"escape"), ("/tmp/ddm-escape-test.txt", b"escape")):
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
        target = os.path.join(self.root, "malicious-target")
        os.makedirs(target)
        result = self._extract(target, open(archive, "rb").read())
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.root, "escape.txt")))
        self.assertFalse(os.path.exists("/tmp/ddm-escape-test.txt"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
