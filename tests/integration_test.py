#!/usr/bin/env python3
"""Real end-to-end integration test against an isolated Google Drive directory.

This test is intentionally not named `test_*.py` so unit-test discovery does not
run it.  It creates disposable Docker containers/volumes/binds and a disposable
remote root, publishes two versions, restores them simultaneously, injects an
upload failure, checks a corrupted backup, and cleans up only its own resources.

Usage:
  export DOCKER_DRIVE_REMOTE_ROOT='googledrive:gdrive/Docker-Images-Test/it-001'
  python3 tests/integration_test.py [--keep-cloud]

Safety: the remote override must contain "Docker-Images-Test" unless
DDM_TEST_CONFIRM=1 is set.  It never touches the configured production root.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP)
from modules.config import load_config  # noqa: E402
from modules.docker_manager import DockerManager  # noqa: E402

BIN = os.path.join(os.path.expanduser("~"), ".local", "bin")
DOCKER = os.environ.get("DOCKER_DRIVE_DOCKER", "docker")
RCLONE = os.environ.get("DOCKER_DRIVE_RCLONE", "rclone")


def sh(cmd, *, cwd=None, env=None, check=True, timeout=1800):
    p = subprocess.run(cmd, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=timeout)
    if check and p.returncode != 0:
        print(p.stdout)
        raise AssertionError(f"command failed ({p.returncode}): {' '.join(cmd)}")
    return p


def step(name):
    print(f"\n== {name} ==", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep-cloud", action="store_true")
    args = ap.parse_args()

    root = os.environ.get("DOCKER_DRIVE_REMOTE_ROOT")
    if not root:
        raise SystemExit("set DOCKER_DRIVE_REMOTE_ROOT to an isolated test directory")
    if "Docker-Images-Test" not in root and os.environ.get("DDM_TEST_CONFIRM") != "1":
        raise SystemExit("refusing: remote override does not look like an isolated test directory")
    is_local = root.startswith(("/", "~", "file://"))
    local_root = ""
    if is_local:
        from modules.config import _resolve_remote_root
        is_local, local_root = _resolve_remote_root("", "", root)
    config = load_config(remote_override=root)
    docker = DockerManager(config)
    docker.daemon_ok()
    docker.ensure_helper_image()
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + str(os.getpid())
    env = f"ddm-it-{run_id}".replace("_", "-")[:80]
    work = tempfile.mkdtemp(prefix="ddm-it-", dir=os.path.expanduser("~"))
    bind = os.path.join(work, "bind")
    os.makedirs(bind)
    with open(os.path.join(bind, "workspace.txt"), "w", encoding="utf-8") as fh:
        fh.write("workspace-data\n")
    named = f"{env}-named"
    anonymous = None
    created_containers = set()
    instance_dirs = []
    cli_env = dict(os.environ)
    cli_env["DOCKER_DRIVE_REMOTE_ROOT"] = root

    def read_remote_bytes(rel: str) -> bytes:
        if is_local:
            with open(os.path.join(local_root, rel), "rb") as fh:
                return fh.read()
        return sh([RCLONE, "cat", f"{root}/{rel}", "--log-level", "ERROR"]).stdout.encode()

    def write_remote_bytes(rel: str, data: bytes) -> None:
        if is_local:
            target = os.path.join(local_root, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(data)
            return
        subprocess.run(
            [RCLONE, "rcat", f"{root}/{rel}", "--log-level", "ERROR"],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        )

    def purge_remote() -> None:
        if is_local:
            shutil.rmtree(local_root, ignore_errors=True)
            return
        sh([RCLONE, "purge", root, "--log-level", "ERROR"], check=False)

    fake_rclone = os.path.join(work, "fake-rclone")
    with open(fake_rclone, "w", encoding="utf-8") as fh:
        fh.write(
            "#!/usr/bin/env bash\n"
            "joined=\" $* \"\n"
            "if [[ \"$joined\" == *\" rcat \"* && \"$joined\" == *\"image.tar.gz\"* ]]; then\n"
            "  head -c 4096 >/dev/null 2>&1 || true; echo 'simulated upload failure' >&2; exit 1\n"
            "fi\n"
            f"exec {RCLONE} \"$@\"\n"
        )
    os.chmod(fake_rclone, 0o755)
    fake_comp_dir = os.path.join(work, "fake-comp")
    os.makedirs(fake_comp_dir)
    for prog in ("gzip", "pigz"):
        real_prog = shutil.which(prog)
        if not real_prog:
            continue
        wrapper = os.path.join(fake_comp_dir, prog)
        with open(wrapper, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/usr/bin/env bash\n"
                f"if [ \"${{1:-}}\" = \"-t\" ] || [ \"${{1:-}}\" = \"-dc\" ]; then exec {real_prog} \"$@\"; fi\n"
                "head -c 4096 >/dev/null 2>&1 || true\n"
                "echo 'simulated compression failure' >&2\n"
                "exit 1\n"
            )
        os.chmod(wrapper, 0o755)

    def cleanup():
        for c in list(created_containers):
            sh([DOCKER, "rm", "-f", c], check=False)
        # Remove test volumes (never a global prune).
        vols = sh([DOCKER, "volume", "ls", "--format", "{{.Name}}"], check=False).stdout.split()
        for v in vols:
            if v == named or v.startswith(env + "--") or v == anonymous:
                sh([DOCKER, "volume", "rm", v], check=False)
        nets = sh([DOCKER, "network", "ls", "--format", "{{.Name}}"], check=False).stdout.split()
        for n in nets:
            if n == f"{env}--0.0.1-net" or n == f"{env}--latest-net":
                sh([DOCKER, "network", "rm", n], check=False)
        imgs = sh([DOCKER, "images", "--format", "{{.Repository}}:{{.Tag}}"], check=False).stdout.split()
        for img in imgs:
            if img.startswith(f"docker-drive/{env}:"):
                sh([DOCKER, "rmi", img], check=False)
        for d in instance_dirs + [work]:
            if d and os.path.exists(d):
                try:
                    docker.remove_tree_as_root(d, protected_roots=[os.path.expanduser("~"), os.getcwd(), config.data_home])
                except Exception:
                    shutil.rmtree(d, ignore_errors=True)
        for f in os.listdir(config.instance_dir):
            if f.startswith(env):
                os.unlink(os.path.join(config.instance_dir, f))
        if not args.keep_cloud:
            purge_remote()

    try:
        step("create disposable environment")
        sh([DOCKER, "run", "-d", "--name", env, "-v", f"{named}:/data/named", "-v", "/data/anon",
            "-v", f"{bind}:/workspace", "busybox:latest", "sleep", "infinity"])
        created_containers.add(env)
        time.sleep(1)
        inspect = json.loads(sh([DOCKER, "inspect", env]).stdout)[0]
        for m in inspect["Mounts"]:
            if m["Type"] == "volume" and m["Destination"] == "/data/anon":
                anonymous = m["Name"]
        sh([DOCKER, "exec", env, "sh", "-c",
            "echo named > /data/named/named.txt; echo anon > /data/anon/anon.txt; "
            "echo workspace > /workspace/from-container.txt; "
            "echo perm > /data/named/perm.txt; chmod 640 /data/named/perm.txt; "
            "touch -t 202001020304.05 /data/named/perm.txt"])
        before_hash = sh([DOCKER, "exec", env, "sha256sum", "/data/named/named.txt", "/data/named/perm.txt",
                          "/data/anon/anon.txt", "/workspace/workspace.txt", "/workspace/from-container.txt"]).stdout
        print("environment", env, "named", named, "anonymous", anonymous)

        step("push 0.0.1")
        sh([os.path.join(BIN, "dpush"), f"{env}:0.0.1"], env=cli_env)
        assert sh([DOCKER, "inspect", env], check=False).returncode != 0, "source container still exists"
        assert named not in sh([DOCKER, "volume", "ls", "--format", "{{.Name}}"]).stdout.split()
        assert anonymous not in sh([DOCKER, "volume", "ls", "--format", "{{.Name}}"]).stdout.split()
        assert os.path.isdir(bind), "external bind should be retained without authorization"

        step("dverify and dlist")
        sh([os.path.join(BIN, "dverify"), f"{env}:0.0.1"], env=cli_env)
        listing = sh([os.path.join(BIN, "dlist"), env], env=cli_env).stdout
        assert "0.0.1" in listing and "LATEST" in listing
        total = json.loads(read_remote_bytes(f"{env}/0.0.1/manifest.json"))
        assert total["backup_status"] == "complete"

        step("pull 0.0.1 and verify data")
        restore = os.path.join(work, "restore")
        os.makedirs(restore)
        sh([os.path.join(BIN, "dpull"), f"{env}:0.0.1"], cwd=restore, env=cli_env)
        instance1 = f"{env}--0.0.1"
        created_containers.add(instance1)
        instance_dirs.append(os.path.join(restore, instance1))
        assert "running" in sh([DOCKER, "inspect", instance1, "--format", "{{.State.Status}}"]).stdout
        after_hash = sh([DOCKER, "exec", instance1, "sha256sum", "/data/named/named.txt", "/data/named/perm.txt",
                         "/data/anon/anon.txt", "/workspace/workspace.txt", "/workspace/from-container.txt"]).stdout
        assert before_hash.replace("  ", " ") == after_hash.replace("  ", " "), "restored hashes differ"
        perms = sh([DOCKER, "exec", instance1, "stat", "-c", "%a %u %g", "/data/named/perm.txt"]).stdout.strip()
        assert perms == "640 0 0", perms

        step("modify and push 0.0.2 from restored instance")
        sh([DOCKER, "exec", instance1, "sh", "-c", "echo v2 > /data/named/v2.txt; echo v2 > /workspace/v2.txt"])
        sh([os.path.join(BIN, "dpush"), f"{env}:0.0.2", "--from", instance1], env=cli_env)
        assert not os.path.exists(instance_dirs[-1]), "app-owned instance directory was not removed"

        step("pull latest and 0.0.1 simultaneously")
        simul = os.path.join(work, "simul")
        os.makedirs(simul)
        sh([os.path.join(BIN, "dpull"), f"{env}:latest"], cwd=simul, env=cli_env)
        sh([os.path.join(BIN, "dpull"), f"{env}:0.0.1"], cwd=simul, env=cli_env)
        latest = f"{env}--latest"
        created_containers.update({latest, instance1})
        instance_dirs.extend([os.path.join(simul, latest), os.path.join(simul, instance1)])
        for c in (latest, instance1):
            assert "running" in sh([DOCKER, "inspect", c, "--format", "{{.State.Status}}"]).stdout
        assert "v2" in sh([DOCKER, "exec", latest, "cat", "/data/named/v2.txt"]).stdout
        assert sh([DOCKER, "exec", instance1, "sh", "-c", "test -e /data/named/v2.txt"], check=False).returncode != 0
        sh([DOCKER, "exec", latest, "sh", "-c", "echo isolated > /data/named/isolation.txt"])
        assert sh([DOCKER, "exec", instance1, "sh", "-c", "test -e /data/named/isolation.txt"], check=False).returncode != 0

        step("push one instance only")
        sh([os.path.join(BIN, "dpush"), f"{env}:0.0.3", "--from", latest], env=cli_env)
        assert "running" in sh([DOCKER, "inspect", instance1, "--format", "{{.State.Status}}"]).stdout
        created_containers.discard(latest)

        step("failed upload preserves local data and latest")
        before_latest = json.loads(read_remote_bytes(f"{env}/latest.json"))["version"]
        fail_env = dict(cli_env)
        if is_local:
            fail_env["PATH"] = fake_comp_dir + ":" + fail_env.get("PATH", "")
        else:
            fail_env["DOCKER_DRIVE_RCLONE"] = fake_rclone
        p = sh([os.path.join(BIN, "dpush"), f"{env}:0.0.9", "--from", instance1], env=fail_env, check=False)
        assert p.returncode != 0, f"expected failed push, got 0:\n{p.stdout}"
        assert "running" in sh([DOCKER, "inspect", instance1, "--format", "{{.State.Status}}"]).stdout
        after_latest = json.loads(read_remote_bytes(f"{env}/latest.json"))["version"]
        assert before_latest == after_latest == "0.0.3"
        assert sh([DOCKER, "image", "inspect", f"docker-drive/{env}:0.0.9"], check=False).returncode != 0

        step("duplicate tag rejected")
        p = sh([os.path.join(BIN, "dpush"), f"{env}:0.0.1", "--from", instance1], env=cli_env, check=False)
        assert p.returncode == 3
        assert "running" in sh([DOCKER, "inspect", instance1, "--format", "{{.State.Status}}"]).stdout

        step("corrupted backup fails safely")
        write_remote_bytes(f"{env}/0.0.2/image.tar.gz", b"corrupt backup\n")
        p = sh([os.path.join(BIN, "dverify"), f"{env}:0.0.2"], env=cli_env, check=False)
        assert p.returncode != 0
        bad = os.path.join(work, "bad")
        os.makedirs(bad)
        p = sh([os.path.join(BIN, "dpull"), f"{env}:0.0.2"], cwd=bad, env=cli_env, check=False)
        assert p.returncode != 0
        assert sh([DOCKER, "inspect", f"{env}--0.0.2"], check=False).returncode != 0
        assert not os.path.exists(os.path.join(bad, f"{env}--0.0.2"))

        print("\nINTEGRATION TEST PASSED")
        return 0
    finally:
        step("cleanup")
        cleanup()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\nINTEGRATION TEST FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
