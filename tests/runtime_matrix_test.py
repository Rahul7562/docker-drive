#!/usr/bin/env python3
"""Real end-to-end runtime matrix tests for Docker-Drive.

Not auto-discovered (name does not start with ``test_``) because it creates
real containers, volumes and cloud objects.  Run explicitly:

    export DOCKER_DRIVE_REMOTE_ROOT=':local:/tmp/ddm-matrix'   # or a Drive dir
    export DDM_TEST_CONFIRM=1
    python3 tests/runtime_matrix_test.py [--large] [--keep-cloud]

Requires Docker and/or uDocker.  Tests are executed for every combination
whose runtimes are operational on this host; missing runtimes are reported as
SKIPPED, never silently passed.

The report is written to tests/results/runtime-matrix-<timestamp>.json and a
summary is printed.  Exits non-zero if any executed check fails.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import uuid

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP)

from modules.config import load_config  # noqa: E402
from modules import runtime as runtime_mod  # noqa: E402
from modules.rclone_manager import RcloneManager  # noqa: E402

CLI = [sys.executable, os.path.join(APP, "docker_drive.py")]
RESULTS: list[dict] = []
RUN_ID = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
ENV_PREFIX = "ddm-mtx-" + RUN_ID
CREATED_CONTAINERS: set[str] = set()
CREATED_VOLUMES: set[str] = set()
INSTANCE_DIRS: list[str] = []
EXTRA_ENV: dict[str, str] = {}
WORK_ROOT = tempfile.mkdtemp(prefix="ddm-matrix-", dir=os.path.expanduser("~"))
FAILED = 0


# --------------------------------------------------------------------- helpers


def record(name: str, status: str, detail: str = "", duration: float | None = None,
           data: dict | None = None) -> None:
    entry = {"name": name, "status": status, "detail": detail}
    if duration is not None:
        entry["duration_seconds"] = round(duration, 2)
    if data:
        entry.update(data)
    RESULTS.append(entry)
    icon = {"PASS": "PASS", "FAIL": "FAIL", "SKIP": "SKIP", "INFO": "INFO"}[status]
    suffix = f" ({duration:.1f}s)" if duration is not None else ""
    print(f"[{icon}] {name}{suffix}" + (f" — {detail}" if detail else ""), flush=True)


def check(name: str, condition: bool, detail: str = "") -> bool:
    global FAILED
    status = "PASS" if condition else "FAIL"
    if not condition:
        FAILED += 1
    record(name, status, detail)
    return condition


def step(title: str) -> None:
    print(f"\n=== {title} ===", flush=True)


class Result:
    """CompletedProcess plus duration; unpackable as (result, duration)."""

    def __init__(self, proc, duration):
        self._proc = proc
        self.duration = duration

    def __getattr__(self, name):
        return getattr(self._proc, name)

    def __iter__(self):
        yield self
        yield self.duration


def run(args, *, cwd=None, env=None, check_rc=True, timeout=3600, label=""):
    full_env = dict(os.environ)
    full_env.update(EXTRA_ENV)
    if env:
        full_env.update(env)
    started = time.monotonic()
    p = subprocess.run([str(a) for a in args], cwd=cwd, env=full_env, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    duration = time.monotonic() - started
    if check_rc and p.returncode != 0:
        print(p.stdout[-8000:], file=sys.stderr)
        raise AssertionError(f"command failed ({p.returncode}) {label or ' '.join(map(str, args))}")
    return Result(p, duration)


def ddm(args, *, cwd=None, env=None, check_rc=True, timeout=3600, label=""):
    return run(CLI + args, cwd=cwd, env=env, check_rc=check_rc, timeout=timeout, label=label)


def sh(args, *, cwd=None, check_rc=True, timeout=600):
    return run(args, cwd=cwd, check_rc=check_rc, timeout=timeout)


def free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def udocker_name(session, logical: str) -> str:
    from modules.restore_manager import _udocker_safe_name
    return _udocker_safe_name(logical)


def file_hash(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_file(path: str, data: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(data)


def cloud_get(path: str) -> bytes:
    cfg = load_config()
    rc = RcloneManager(cfg)
    return rc.read_bytes(path, limit=16 * 1024 * 1024)


def cloud_put(path: str, data: bytes) -> None:
    cfg = load_config()
    rc = RcloneManager(cfg)
    rc.write_bytes(path, data)


def cloud_exists(path: str) -> bool:
    cfg = load_config()
    rc = RcloneManager(cfg)
    return rc.stat(path) is not None


# --------------------------------------------------------------- environment


def create_docker_env(env_name: str, bind_dir: str, file_bind: str, extra_args: list[str]) -> None:
    """Create a Docker container with every mount type and file type we test."""
    named = f"{env_name}-named"
    CREATED_VOLUMES.add(named)
    args = [
        "docker", "run", "-d", "--name", env_name,
        "-e", "FOO=docker-value",
        "-e", "SECRET_TOKEN=docker-secret",
        "-w", "/workspace",
        "--hostname", "ddm-host",
        "-v", f"{named}:/data/named",
        "-v", "/data/anon1",
        "-v", "/data/anon2",
        "-v", f"{bind_dir}:/workspace",
        "-v", f"{file_bind}:/config.yaml:ro",
    ] + extra_args + [
        "busybox:latest", "sleep", "100000",
    ]
    sh(args)
    CREATED_CONTAINERS.add(env_name)
    time.sleep(1)
    sh(["docker", "exec", env_name, "sh", "-c",
        "echo named > /data/named/named.txt; echo anon1 > /data/anon1/anon1.txt; "
        "echo anon2 > /data/anon2/anon2.txt; "
        "echo ws > /workspace/from-container.txt; "
        "echo perm > /data/named/perm.txt; chmod 640 /data/named/perm.txt; "
        "ln -sf /data/named/named.txt /data/named/symlink; "
        "ln /data/named/named.txt /data/named/hardlink; "
        "mkdir -p /opt/app && echo installed > /opt/app/installed.txt; "
        "touch -t 202001020304.05 /data/named/perm.txt"])


def ensure_udocker_base() -> str:
    """Load a portable base image into the uDocker repo if missing."""
    ud = EXTRA_ENV["DOCKER_DRIVE_UDOCKER"]
    images = sh([ud, "images"], check_rc=False).stdout
    if "ddm/base:latest" in images:
        # Make sure the tag is usable; a stale/partial tag is removed and
        # re-created below (uDocker skips existing tags on load).
        p = sh([ud, "create", "--name=ddm-base-probe", "ddm/base:latest"], check_rc=False)
        sh([ud, "rm", "-f", "ddm-base-probe"], check_rc=False)
        if p.returncode == 0:
            return "ddm/base:latest"
        sh([ud, "rmi", "ddm/base:latest"], check_rc=False)
    img_tar = os.path.join(WORK_ROOT, "base-image.tar")
    sh(["docker", "save", "busybox:latest", "-o", img_tar])
    transcode = [sys.executable, os.path.join(APP, "modules", "image_archive.py"),
                 "transcode", "--name", "ddm/base:latest", "--platform", "linux/amd64"]
    with open(img_tar, "rb") as fh:
        tc = subprocess.run(transcode, stdin=fh, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    if tc.returncode != 0:
        raise AssertionError("cannot transcode base image: " + tc.stderr.decode()[-500:])
    load = subprocess.run([ud, "load", "-", "ddm/base"], input=tc.stdout,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if load.returncode != 0 or "ddm/base:latest" not in sh([ud, "images"], check_rc=False).stdout:
        raise AssertionError("cannot load base image into udocker: " + load.stdout.decode()[-500:])
    return "ddm/base:latest"


def create_udocker_env(env_name: str, base_image: str = "busybox:latest") -> None:
    sh([EXTRA_ENV["DOCKER_DRIVE_UDOCKER"], "create", f"--name={env_name}", base_image])
    CREATED_CONTAINERS.add(env_name)


def udocker_root(container: str) -> str:
    p = sh([EXTRA_ENV["DOCKER_DRIVE_UDOCKER"], "inspect", "-p", container])
    return p.stdout.strip()


def remove_udocker(container: str) -> None:
    sh([EXTRA_ENV["DOCKER_DRIVE_UDOCKER"], "rm", "-f", container], check_rc=False)


# ------------------------------------------------------------------- cleanup


def cleanup() -> None:
    step("cleanup")
    for c in sorted(CREATED_CONTAINERS):
        sh(["docker", "rm", "-f", c], check_rc=False)
        sh([EXTRA_ENV.get("DOCKER_DRIVE_UDOCKER", "udocker"), "rm", "-f", c], check_rc=False)
        logical = c
        from modules.restore_manager import _udocker_safe_name
        sh([EXTRA_ENV.get("DOCKER_DRIVE_UDOCKER", "udocker"), "rm", "-f", _udocker_safe_name(logical)],
           check_rc=False)
    for v in sorted(CREATED_VOLUMES):
        sh(["docker", "volume", "rm", "-f", v], check_rc=False)
    vols = sh(["docker", "volume", "ls", "--format", "{{.Name}}"], check_rc=False).stdout.split()
    for v in vols:
        if ENV_PREFIX in v or "ddm-mtx-" in v:
            sh(["docker", "volume", "rm", "-f", v], check_rc=False)
    nets = sh(["docker", "network", "ls", "--format", "{{.Name}}"], check_rc=False).stdout.split()
    for n in nets:
        if "ddm-mtx-" in n:
            sh(["docker", "network", "rm", n], check_rc=False)
    try:
        from modules.docker_manager import DockerManager
        dman = DockerManager(load_config())
        helper_ok = True
    except Exception:
        dman = None
        helper_ok = False
    for d in INSTANCE_DIRS:
        if not d or not os.path.exists(d):
            continue
        if helper_ok:
            try:
                dman.remove_tree_as_root(d, protected_roots=[os.getcwd(), os.path.expanduser("~"),
                                                              load_config().data_home])
                continue
            except Exception:
                pass
        shutil.rmtree(d, ignore_errors=True)
    shutil.rmtree(WORK_ROOT, ignore_errors=True)
    # Remove images created by this run only.
    imgs = sh(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"], check_rc=False).stdout.split()
    for img in imgs:
        if img.startswith(f"docker-drive/{ENV_PREFIX}") or img.startswith("docker-drive/ddm-mtx-"):
            sh(["docker", "rmi", img], check_rc=False)
    ud = EXTRA_ENV.get("DOCKER_DRIVE_UDOCKER", "udocker")
    try:
        for img in sh([ud, "images"], check_rc=False).stdout.splitlines():
            img = img.strip().split()[0] if img.strip() else ""
            if img.startswith("docker-drive/ddm-mtx-") or img.startswith("ddm/base:"):
                sh([ud, "rmi", img], check_rc=False)
    except Exception:
        pass
    if not ARGS.keep_cloud:
        cfg = load_config()
        remote_root = cfg.remote_root
        if remote_root.rstrip("/").endswith(RUN_ID) or "/matrix-" in remote_root:
            try:
                RcloneManager(cfg).purge(remote_root)
            except Exception:
                pass


# -------------------------------------------------------------------- checks


def test_matrix() -> None:
    if ARGS.keep_cloud:
        pass
    cfg = load_config()
    remote = cfg.remote_root
    record("environment/remote", "INFO", remote)

    docker_ok = runtime_mod.probe_docker(cfg).available
    udocker_ok = runtime_mod.probe_udocker(cfg).available
    record("runtime/docker", "INFO" if docker_ok else "SKIP", "available" if docker_ok else "not available")
    record("runtime/udocker", "INFO" if udocker_ok else "SKIP", "available" if udocker_ok else "not available")

    bind_dir = os.path.join(WORK_ROOT, "bind")
    os.makedirs(bind_dir)
    write_file(os.path.join(bind_dir, "host.txt"), "host-bind-v1\n")
    sparse_path = os.path.join(bind_dir, "sparse.bin")
    with open(sparse_path, "wb") as fh:
        fh.write(b"START")
        fh.seek(8 * 1024 * 1024 - 3)
        fh.write(b"END")
    os.setxattr(os.path.join(bind_dir, "host.txt"), b"user.ddm-test", b"xattr-value")
    file_bind = os.path.join(WORK_ROOT, "config.yaml")
    write_file(file_bind, "key: value\nversion: 1\n")

    # ---------------------------------------------------------------- D -> D
    if docker_ok:
        step("Docker -> Docker")
        env_name = f"{ENV_PREFIX}-dd"
        create_docker_env(env_name, bind_dir, file_bind, ["-p", f"127.0.0.1:{free_port()}:8080"])
        p, dur = ddm(["dpush", f"{env_name}:1.0.0"], label="docker push")
        record("D->D push", "PASS", duration=dur)
        check("D->D local container removed", not sh(["docker", "inspect", env_name], check_rc=False).returncode == 0)
        check("D->D local volume removed",
              not sh(["docker", "volume", "inspect", f"{env_name}-named"], check_rc=False).returncode == 0)
        check("D->D external bind retained", os.path.isdir(bind_dir))
        p, dur = ddm(["dverify", f"{env_name}:1.0.0"], label="dverify")
        record("D->D dverify", "PASS", duration=dur)

        restore1 = os.path.join(WORK_ROOT, "restore-dd")
        os.makedirs(restore1)
        port = free_port()
        p, dur = ddm(["dpull", f"{env_name}:1.0.0", "--port", f"127.0.0.1:{port}:8080"],
                     cwd=restore1, label="docker pull")
        record("D->D pull", "PASS", duration=dur)
        instance = f"{env_name}--1.0.0"
        CREATED_CONTAINERS.add(instance)
        INSTANCE_DIRS.append(os.path.join(restore1, instance))
        check("D->D container running",
              "running" in sh(["docker", "inspect", instance, "--format", "{{.State.Status}}"]).stdout)
        content = sh(["docker", "exec", instance, "sh", "-c",
                      "cat /data/named/named.txt; cat /data/anon1/anon1.txt; cat /data/anon2/anon2.txt; "
                      "cat /workspace/from-container.txt; cat /config.yaml; echo $FOO; pwd"]).stdout
        check("D->D data roundtrip",
              all(x in content for x in ("named", "anon1", "anon2", "ws", "key: value", "docker-value", "/workspace")),
              content.replace("\n", "|")[:200])
        perms = sh(["docker", "exec", instance, "stat", "-c", "%a %u %g", "/data/named/perm.txt"]).stdout.strip()
        check("D->D permissions", perms == "640 0 0", perms)
        links = sh(["docker", "exec", instance, "sh", "-c",
                    "readlink /data/named/symlink; stat -c %h /data/named/hardlink"]).stdout.split()
        check("D->D symlink+hardlink", links == ["/data/named/named.txt", "2"], str(links))
        sparse_check = sh(["docker", "exec", instance, "sh", "-c",
                           "test $(stat -c %s /workspace/sparse.bin) = 8388608 && echo size-ok"]).stdout.strip()
        check("D->D sparse logical size", sparse_check == "size-ok", sparse_check)
        port_check = sh(["docker", "port", instance]).stdout
        check("D->D port mapping", f":{port}" in port_check, port_check.strip())
        ro = sh(["docker", "inspect", instance, "--format",
                 '{{range .Mounts}}{{if eq .Destination "/config.yaml"}}{{.RW}}{{end}}{{end}}']).stdout.strip()
        check("D->D read-only bind preserved", ro == "false", ro)
        xattr = sh(["docker", "exec", instance, "sh", "-c",
                    "command -v getfattr >/dev/null && getfattr -n user.ddm-test /workspace/host.txt || echo tool-missing"]).stdout
        if "tool-missing" in xattr:
            record("D->D xattr", "SKIP", "getfattr not available inside busybox")
        else:
            check("D->D xattr", 'user.ddm-test="xattr-value"' in xattr, xattr.strip())

        # ------------------------------------------------------ D -> uDocker
        if udocker_ok:
            step("Docker -> uDocker")
            restore2 = os.path.join(WORK_ROOT, "restore-du")
            os.makedirs(restore2)
            p, dur = ddm(["dpull", f"{env_name}:1.0.0", "--runtime", "udocker"],
                         cwd=restore2, label="udocker pull")
            record("D->u pull", "PASS", duration=dur)
            logical = f"{env_name}--1.0.0"
            container = udocker_name(None, logical)
            CREATED_CONTAINERS.add(container)
            INSTANCE_DIRS.append(os.path.join(restore2, logical))
            # Verify data through a one-off run with the same mounts.
            base = os.path.join(restore2, logical)
            meta = json.load(open(os.path.join(base, ".docker-drive-instance.json")))
            args = [EXTRA_ENV["DOCKER_DRIVE_UDOCKER"], "run", "--nobanner",
                    "--workdir=/workspace"]
            for m in meta["mounts_meta"]:
                args += [f"--volume={m['source']}:{m['destination']}"]
            args += ["--entrypoint=", container, "sh", "-c",
                     "cat /data/named/named.txt; cat /data/anon1/anon1.txt; cat /data/anon2/anon2.txt; "
                     "cat /workspace/from-container.txt; cat /config.yaml; echo $FOO; pwd; "
                     "stat -c %a /data/named/perm.txt; readlink /data/named/symlink; "
                     "stat -c %h /data/named/hardlink; stat -c %s /workspace/sparse.bin; "
                     "command -v getfattr >/dev/null && getfattr -n user.ddm-test /workspace/host.txt || echo no-getfattr"]
            content = sh(args).stdout
            check("D->u data roundtrip",
                  all(x in content for x in ("named", "anon1", "anon2", "ws", "key: value",
                                             "docker-value", "/workspace", "640",
                                             "/data/named/named.txt")),
                  content.replace("\n", "|")[:300])
            check("D->u sparse logical size", "8388608" in content, content[-50:])
            if 'user.ddm-test="xattr-value"' in content:
                check("D->u xattr", True)
            elif "no-getfattr" in content:
                record("D->u xattr", "SKIP", "getfattr not available")
            else:
                check("D->u xattr", False, content[-200:])
            alloc_kb = sh(["du", "-sk", os.path.join(base, "binds", "bind", "sparse.bin")]).stdout.split()[0]
            check("D->u sparse stays sparse on host", int(alloc_kb) < 64 * 1024, alloc_kb + " KiB")
            limited = p.stdout if p else ""
            check("D->u read-only limitation reported",
                  "read-only bind mounts" in limited or "read-only" in limited)
            cdir = os.path.dirname(sh([EXTRA_ENV["DOCKER_DRIVE_UDOCKER"], "inspect", "-p",
                                       container]).stdout.strip())
            try:
                cmeta = json.load(open(os.path.join(cdir, ".docker-drive-instance.json")))
                check("D->u restore records pid and run argv",
                      bool(cmeta.get("pid")) and isinstance(cmeta.get("run_argv"), list)
                      and cmeta["run_argv"][:1] == ["run"])
            except Exception as exc:
                check("D->u restore records pid and run argv", False, str(exc))
            # read-only is a target limitation, data must still be there
            # -------------------------------------------------- u -> D and u -> u
            step("uDocker -> Docker and uDocker -> uDocker (restored instance)")
            # Modify the restored uDocker instance and push from it (u -> u metadata path)
            with open(os.path.join(base, "binds", "bind", "host.txt"), "w") as fh:
                fh.write("host-bind-v2\n")
            p, dur = ddm(["dpush", f"{env_name}:2.0.0", "--from", logical, "--runtime", "udocker"],
                         label="udocker push v2")
            record("u-> push v2 (metadata mounts)", "PASS", duration=dur)
            check("u-> push v2 removed instance", not os.path.exists(base))
            # pull 2.0.0 with Docker
            restore3 = os.path.join(WORK_ROOT, "restore-ud")
            os.makedirs(restore3)
            p, dur = ddm(["dpull", f"{env_name}:2.0.0", "--runtime", "docker"],
                         cwd=restore3, label="docker pull v2")
            record("u->D pull v2", "PASS", duration=dur)
            inst2 = f"{env_name}--2.0.0"
            CREATED_CONTAINERS.add(inst2)
            INSTANCE_DIRS.append(os.path.join(restore3, inst2))
            content = sh(["docker", "exec", inst2, "sh", "-c",
                          "cat /workspace/host.txt; cat /data/named/named.txt; cat /config.yaml"]).stdout
            check("u->D v2 data (bind update)", "host-bind-v2" in content and "named" in content,
                  content.replace("\n", "|"))
            check("u->D v2 file bind", "key: value" in content, content.replace("\n", "|"))
            ro = sh(["docker", "inspect", inst2, "--format",
                     '{{range .Mounts}}{{if eq .Destination "/config.yaml"}}{{.RW}}{{end}}{{end}}']).stdout.strip()
            check("u->D v2 read-only intent preserved", ro == "false", ro)
            # pull 2.0.0 with uDocker again
            restore4 = os.path.join(WORK_ROOT, "restore-uu")
            os.makedirs(restore4)
            p, dur = ddm(["dpull", f"{env_name}:2.0.0", "--runtime", "udocker"],
                         cwd=restore4, label="udocker pull v2")
            record("u->u pull v2", "PASS", duration=dur)
            container2 = udocker_name(None, f"{env_name}--2.0.0")
            CREATED_CONTAINERS.add(container2)
            INSTANCE_DIRS.append(os.path.join(restore4, f"{env_name}--2.0.0"))
            content = sh([EXTRA_ENV["DOCKER_DRIVE_UDOCKER"], "run", "--nobanner",
                          f"--volume={os.path.join(restore4, env_name + '--2.0.0', 'binds', 'bind')}:/workspace",
                          "--entrypoint=", container2, "cat", "/workspace/host.txt"]).stdout
            check("u->u v2 bind data", "host-bind-v2" in content, content.strip())

    # ------------------------------------------------------------ u -> matrix
    if udocker_ok:
        step("uDocker native -> Docker/uDocker")
        uenv = f"{ENV_PREFIX}-un"
        create_udocker_env(uenv, ensure_udocker_base())
        root = udocker_root(uenv)
        os.makedirs(os.path.join(root, "opt", "app"), exist_ok=True)
        write_file(os.path.join(root, "opt", "app", "native.txt"), "native-udocker\n")
        ubind = os.path.join(WORK_ROOT, "ubind")
        os.makedirs(ubind, exist_ok=True)
        write_file(os.path.join(ubind, "data.txt"), "ubind-v1\n")
        with open(os.path.join(ubind, "usparse.bin"), "wb") as fh:
            fh.write(b"A")
            fh.seek(4 * 1024 * 1024 - 1)
            fh.write(b"Z")
        # config: long-running command + env
        cdir = os.path.dirname(root)
        cfgjson = json.load(open(os.path.join(cdir, "container.json")))
        cfgjson.setdefault("config", {})["Cmd"] = ["sleep", "100000"]
        cfgjson["config"]["Env"] = [f"PATH={os.environ.get('PATH', '/usr/bin:/bin')}", "UFoo=u-value"]
        json.dump(cfgjson, open(os.path.join(cdir, "container.json"), "w"))
        p, dur = ddm(["dpush", f"{uenv}:1.0.0", "--runtime", "udocker",
                      "--mount", f"{ubind}:/data"], label="native udocker push")
        record("u(native) push", "PASS", duration=dur)
        check("u(native) container removed",
              not sh([EXTRA_ENV["DOCKER_DRIVE_UDOCKER"], "inspect", uenv], check_rc=False).returncode == 0)
        if docker_ok:
            rd = os.path.join(WORK_ROOT, "restore-und")
            os.makedirs(rd)
            p, dur = ddm(["dpull", f"{uenv}:1.0.0", "--runtime", "docker"],
                         cwd=rd, label="docker pull native udocker")
            record("u(native)->D pull", "PASS", duration=dur)
            inst = f"{uenv}--1.0.0"
            CREATED_CONTAINERS.add(inst)
            INSTANCE_DIRS.append(os.path.join(rd, inst))
            content = sh(["docker", "exec", inst, "sh", "-c",
                          "cat /opt/app/native.txt; cat /data/data.txt; echo $UFoo; stat -c %s /data/usparse.bin"]).stdout
            check("u(native)->D data", all(x in content for x in ("native-udocker", "ubind-v1", "u-value", "4194304")),
                  content.replace("\n", "|"))
        ru = os.path.join(WORK_ROOT, "restore-unu")
        os.makedirs(ru)
        p, dur = ddm(["dpull", f"{uenv}:1.0.0", "--runtime", "udocker"],
                     cwd=ru, label="udocker pull native udocker")
        record("u(native)->u pull", "PASS", duration=dur)
        container = udocker_name(None, f"{uenv}--1.0.0")
        CREATED_CONTAINERS.add(container)
        INSTANCE_DIRS.append(os.path.join(ru, f"{uenv}--1.0.0"))
        content = sh([EXTRA_ENV["DOCKER_DRIVE_UDOCKER"], "run", "--nobanner",
                      f"--volume={os.path.join(ru, uenv + '--1.0.0', 'binds', 'ubind')}:/data",
                      "--entrypoint=", container, "sh", "-c",
                      "cat /opt/app/native.txt; cat /data/data.txt; echo $UFoo"]).stdout
        check("u(native)->u data", all(x in content for x in ("native-udocker", "ubind-v1", "u-value")),
              content.replace("\n", "|"))

    # ------------------------------------------------------- legacy manifests
    if docker_ok:
        step("legacy backup compatibility")
        legacy_env = f"{ENV_PREFIX}-lg"
        create_docker_env(legacy_env, bind_dir, file_bind, [])
        sh(["docker", "stop", legacy_env])
        ddm(["dpush", f"{legacy_env}:0.0.1", "--from", legacy_env], label="legacy base push")
        # Rewrite manifest into the v1 schema (drop optional new fields).
        legacy_remote = f"{remote}/{legacy_env}/0.0.1"
        mbytes = cloud_get(legacy_remote + "/manifest.json")
        manifest = json.loads(mbytes)
        manifest.pop("runtime", None)
        manifest["image"].pop("id_kind", None)
        manifest["image"].pop("layer_sha256", None)
        manifest["image"].pop("config_sha256", None)
        manifest["image"].pop("config_fingerprint", None)
        manifest["image"].pop("archive_format", None)
        manifest["image"].pop("runtime", None)
        new_mbytes = (json.dumps(manifest, indent=2) + "\n").encode()
        cloud_put(legacy_remote + "/manifest.json", new_mbytes)
        import hashlib
        complete = json.loads(cloud_get(legacy_remote + "/complete.json"))
        complete["manifest_sha256"] = hashlib.sha256(new_mbytes).hexdigest()
        complete["manifest_size"] = len(new_mbytes)
        cloud_put(legacy_remote + "/complete.json", (json.dumps(complete, indent=2) + "\n").encode())
        latest = json.loads(cloud_get(f"{remote}/{legacy_env}/latest.json"))
        latest["manifest_sha256"] = complete["manifest_sha256"]
        cloud_put(f"{remote}/{legacy_env}/latest.json", (json.dumps(latest, indent=2) + "\n").encode())
        rd = os.path.join(WORK_ROOT, "restore-legacy-d")
        os.makedirs(rd)
        p, dur = ddm(["dpull", f"{legacy_env}:0.0.1", "--runtime", "docker"], cwd=rd)
        record("legacy -> Docker", "PASS", duration=dur)
        inst = f"{legacy_env}--0.0.1"
        CREATED_CONTAINERS.add(inst)
        INSTANCE_DIRS.append(os.path.join(rd, inst))
        check("legacy -> Docker data", "named" in sh(["docker", "exec", inst, "cat", "/data/named/named.txt"]).stdout)
        if udocker_ok:
            ru = os.path.join(WORK_ROOT, "restore-legacy-u")
            os.makedirs(ru)
            p, dur = ddm(["dpull", f"{legacy_env}:0.0.1", "--runtime", "udocker"], cwd=ru)
            record("legacy -> uDocker", "PASS", duration=dur)
            c = udocker_name(None, inst)
            CREATED_CONTAINERS.add(c)
            INSTANCE_DIRS.append(os.path.join(ru, inst))
            check("legacy -> uDocker created image",
                  c in sh([EXTRA_ENV["DOCKER_DRIVE_UDOCKER"], "ps"]).stdout)

    # -------------------------------------------------------------- failures
    step("failure scenarios")
    cfg = load_config()
    # neither runtime
    fake_docker = os.path.join(WORK_ROOT, "fake-docker")
    write_file(fake_docker, "#!/bin/sh\nexit 127\n")
    os.chmod(fake_docker, 0o755)
    fake_udocker = os.path.join(WORK_ROOT, "fake-udocker")
    write_file(fake_udocker, "#!/bin/sh\nexit 127\n")
    os.chmod(fake_udocker, 0o755)
    p, _ = ddm(["dpush", "nope:1", "--runtime", "auto"], check_rc=False,
               env={"DOCKER_DRIVE_DOCKER": fake_docker, "DOCKER_DRIVE_UDOCKER": fake_udocker})
    check("no runtime is a clear error",
          p.returncode != 0 and "no usable container runtime" in p.stdout)
    # forced docker down does not fall back
    down = os.path.join(WORK_ROOT, "down-docker")
    write_file(down, '#!/bin/sh\necho "Cannot connect to the Docker daemon" >&2\nexit 1\n')
    os.chmod(down, 0o755)
    p, _ = ddm(["dpush", "nope:1", "--runtime", "docker"], check_rc=False,
               env={"DOCKER_DRIVE_DOCKER": down})
    check("forced Docker failure is explicit",
          p.returncode != 0 and "explicitly requested" in p.stdout)

    # duplicate tag + upload failure + interruption use Docker
    if docker_ok:
        env_name = f"{ENV_PREFIX}-fail"
        create_docker_env(env_name, bind_dir, file_bind, [])
        p, _ = ddm(["dpush", f"{env_name}:1.0.0", "--keep-local"], label="fail base push")
        p, _ = ddm(["dpush", f"{env_name}:1.0.0", "--keep-local"], check_rc=False)
        check("duplicate tag rejected", p.returncode == 3, f"exit {p.returncode}")
        check("duplicate tag kept local data",
              sh(["docker", "inspect", env_name], check_rc=False).returncode == 0)
        latest_before = cloud_get(f"{remote}/{env_name}/latest.json")
        # Rejecting rclone rcat requests simulates an upload failure.
        fake_rclone = os.path.join(WORK_ROOT, "fail-rclone")
        write_file(fake_rclone,
                   "#!/usr/bin/env bash\n"
                   "# fail only the streaming upload\n"
                   "joined=\" $* \"\n"
                   "if [[ \"$joined\" == *\" rcat \"* ]]; then echo \'simulated network failure\' >&2; exit 1; fi\n"
                   f"exec {shlex.quote(shutil.which('rclone'))} \"$@\"\n")
        os.chmod(fake_rclone, 0o755)
        p, _ = ddm(["dpush", f"{env_name}:1.1.0", "--keep-local"], check_rc=False,
                   env={"DOCKER_DRIVE_RCLONE": fake_rclone})
        check("upload failure leaves source running",
              sh(["docker", "inspect", env_name, "--format", "{{.State.Running}}"]).stdout.strip() == "true")
        check("upload failure keeps latest unchanged",
              cloud_get(f"{remote}/{env_name}/latest.json") == latest_before)
        check("upload failure publishes nothing",
              not cloud_exists(f"{remote}/{env_name}/1.1.0/complete.json"))
        # transient rate limit: fail the first rcat, then delegate
        counter = os.path.join(WORK_ROOT, "rcat-count")
        transient = os.path.join(WORK_ROOT, "transient-rclone")
        write_file(transient,
                   "#!/usr/bin/env bash\n"
                   "joined=\" $* \"\n"
                   f"if [[ \"$joined\" == *\" rcat \"* ]]; then\n"
                   f"  n=$(cat {shlex.quote(counter)} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {shlex.quote(counter)}\n"
                   "  if [ \"$n\" -le 1 ]; then echo 'rateLimitExceeded: transient' >&2; exit 1; fi\n"
                   "fi\n"
                   f"exec {shlex.quote(shutil.which('rclone'))} \"$@\"\n")
        os.chmod(transient, 0o755)
        p, dur = ddm(["dpush", f"{env_name}:1.1.0", "--keep-local"], check_rc=False,
                     env={"DOCKER_DRIVE_RCLONE": transient, "DOCKER_DRIVE_CONFIG": EXTRA_ENV["DOCKER_DRIVE_CONFIG"]})
        check("transient rate-limit retried to success", p.returncode == 0,
              (p.stdout[-300:] if p.returncode else "ok"))
        # lock conflict
        home = EXTRA_ENV["DOCKER_DRIVE_HOME"]
        lock_dir = os.path.join(home, "locks")
        os.makedirs(lock_dir, exist_ok=True)
        lock_path = os.path.join(lock_dir, f"env-{env_name}.lock")
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import fcntl,time,sys; f=open(sys.argv[1],'a+'); "
                                   "fcntl.flock(f, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(30)",
                                   lock_path], stdout=subprocess.PIPE, text=True)
        holder.stdout.readline()
        try:
            p, _ = ddm(["dpush", f"{env_name}:1.2.0", "--lock-timeout", "1"], check_rc=False)
            check("lock conflict exit code", p.returncode == 8, f"exit {p.returncode}")
        finally:
            holder.kill()
            holder.wait()
            try:
                os.unlink(lock_path)
            except OSError:
                pass
        # architecture mismatch
        if udocker_ok:
            # corrupt image archive -> restore must fail and clean up
            bad_dir = os.path.join(WORK_ROOT, "restore-corrupt")
            os.makedirs(bad_dir)
            p, _ = ddm(["dpush", f"{env_name}:3.0.0", "--keep-local"], check_rc=False,
                       label="corrupt base")
            # overwrite the remote image with garbage
            image_path = f"{remote}/{env_name}/3.0.0/image.tar.gz"
            cloud_put(image_path, b"not-a-gzip-archive\n")
            p, _ = ddm(["dverify", f"{env_name}:3.0.0"], check_rc=False)
            check("dverify detects corruption", p.returncode == 6, f"exit {p.returncode}")
            p, _ = ddm(["dpull", f"{env_name}:3.0.0", "--runtime", "docker"], cwd=bad_dir, check_rc=False)
            check("corrupt restore fails", p.returncode != 0, f"exit {p.returncode}")
            check("corrupt restore leaves no instance dir",
                  not os.path.exists(os.path.join(bad_dir, f"{env_name}--3.0.0")))
            check("corrupt restore leaves no container",
                  sh(["docker", "inspect", f"{env_name}--3.0.0"], check_rc=False).returncode != 0)
            # architecture mismatch is checked before any download
            mpath = f"{remote}/{env_name}/3.0.0/manifest.json"
            mbytes = cloud_get(mpath)
            m = json.loads(mbytes)
            m["platform"] = "linux/s390x"
            newb = (json.dumps(m, indent=2) + "\n").encode()
            cloud_put(mpath, newb)
            import hashlib
            comp = json.loads(cloud_get(f"{remote}/{env_name}/3.0.0/complete.json"))
            comp["manifest_sha256"] = hashlib.sha256(newb).hexdigest()
            comp["manifest_size"] = len(newb)
            cloud_put(f"{remote}/{env_name}/3.0.0/complete.json", (json.dumps(comp, indent=2) + "\n").encode())
            latest = json.loads(cloud_get(f"{remote}/{env_name}/latest.json"))
            if latest.get("version") == "3.0.0":
                latest["manifest_sha256"] = comp["manifest_sha256"]
                cloud_put(f"{remote}/{env_name}/latest.json", (json.dumps(latest, indent=2) + "\n").encode())
            p, _ = ddm(["dpull", f"{env_name}:3.0.0", "--runtime", "docker"], cwd=bad_dir, check_rc=False)
            check("architecture mismatch rejected", p.returncode == 3, f"exit {p.returncode}")
        # expired authentication: fail before stopping the container
        auth_fail = os.path.join(WORK_ROOT, "auth-fail-rclone")
        write_file(auth_fail,
                   "#!/usr/bin/env bash\necho '401 Unauthorized: token expired' >&2\nexit 1\n")
        os.chmod(auth_fail, 0o755)
        before_latest = cloud_get(f"{remote}/{env_name}/latest.json")
        p, _ = ddm(["dpush", f"{env_name}:5.0.0", "--keep-local"], check_rc=False,
                   env={"DOCKER_DRIVE_RCLONE": auth_fail})
        check("expired auth is a clear failure",
              p.returncode != 0 and ("cannot access rclone remote" in p.stdout
                                     or "rclone" in p.stdout.lower()))
        check("expired auth keeps container running",
              sh(["docker", "inspect", env_name, "--format", "{{.State.Running}}"]).stdout.strip() == "true")
        check("expired auth keeps latest", cloud_get(f"{remote}/{env_name}/latest.json") == before_latest)

        # concurrent pushes of different environments
        env_a = f"{ENV_PREFIX}-pa"
        env_b = f"{ENV_PREFIX}-pb"
        for name in (env_a, env_b):
            create_docker_env(name, bind_dir, file_bind, [])
        full_env = dict(os.environ); full_env.update(EXTRA_ENV)
        pa = subprocess.Popen(CLI + ["dpush", f"{env_a}:1.0.0", "--stop-timeout", "2"],
                              env=full_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        pb = subprocess.Popen(CLI + ["dpush", f"{env_b}:1.0.0", "--stop-timeout", "2"],
                              env=full_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        outa = pa.communicate(timeout=1800)[0]
        outb = pb.communicate(timeout=1800)[0]
        check("concurrent pushes both succeed", pa.returncode == 0 and pb.returncode == 0,
              (outa[-300:] + " | " + outb[-300:]) if (pa.returncode or pb.returncode) else "ok")
        check("concurrent pushes published both versions",
              cloud_exists(f"{remote}/{env_a}/1.0.0/complete.json")
              and cloud_exists(f"{remote}/{env_b}/1.0.0/complete.json"))

        # interrupted push (SIGKILL during the upload)
        slow = os.path.join(WORK_ROOT, "slow-rclone")
        rc = shutil.which("rclone")
        write_file(slow,
                   "#!/usr/bin/env bash\n"
                   "joined=\" $* \"\n"
                   "if [[ \"$joined\" == *\" rcat \"* ]]; then sleep 120; fi\n"
                   f"exec {shlex.quote(rc)} \"$@\"\n")
        os.chmod(slow, 0o755)
        kill_env = f"{ENV_PREFIX}-kill"
        create_docker_env(kill_env, bind_dir, file_bind, [])
        before_latest = cloud_get(f"{remote}/{env_name}/latest.json")
        kil = subprocess.Popen(CLI + ["dpush", f"{kill_env}:1.0.0", "--stop-timeout", "2"],
                               env={**full_env, "DOCKER_DRIVE_RCLONE": slow},
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               start_new_session=True)
        staging_seen = False
        for _ in range(120):
            time.sleep(1)
            try:
                listing = sh([rc, "lsf", f"{remote}/_staging", "--dirs-only",
                              "--max-depth", "1", "--log-level", "ERROR"], check_rc=False)
                if listing.stdout.strip():
                    staging_seen = True
                    break
            except Exception:
                pass
            if kil.poll() is not None:
                break
        check("interrupted push reached staging", staging_seen)
        try:
            os.killpg(os.getpgid(kil.pid), signal.SIGKILL)
        except OSError:
            pass
        kil.wait()
        time.sleep(1)
        check("interrupted push did not publish",
              not cloud_exists(f"{remote}/{kill_env}/1.0.0/complete.json"))
        check("interrupted push kept latest",
              cloud_get(f"{remote}/{env_name}/latest.json") == before_latest)
        check("interrupted push kept local container",
              sh(["docker", "inspect", kill_env], check_rc=False).returncode == 0)
        p, dur = ddm(["dpush", f"{kill_env}:1.0.0", "--stop-timeout", "2"], label="retry after kill")
        record("retry after interrupted push", "PASS", duration=dur)
        check("retry after interrupted push published",
              cloud_exists(f"{remote}/{kill_env}/1.0.0/complete.json"))

        # stale incomplete restore directory recovery
        stale_dir = os.path.join(bad_dir, f"{kill_env}--1.0.0")
        os.makedirs(stale_dir, exist_ok=True)
        write_file(os.path.join(stale_dir, ".docker-drive-instance.json"),
                   json.dumps({"app_owned": True, "install_status": "incomplete"}))
        p, _ = ddm(["dpull", f"{kill_env}:1.0.0", "--runtime", "docker"],
                   cwd=bad_dir, check_rc=False)
        check("stale restore dir refused", p.returncode == 3)
        p, dur = ddm(["dpull", f"{kill_env}:1.0.0", "--runtime", "docker", "--replace-incomplete"],
                     cwd=bad_dir)
        record("stale restore dir replaced", "PASS", duration=dur)
        inst = f"{kill_env}--1.0.0"
        CREATED_CONTAINERS.add(inst)
        INSTANCE_DIRS.append(os.path.join(bad_dir, inst))
        meta = json.load(open(os.path.join(bad_dir, inst, ".docker-drive-instance.json")))
        check("restore marker marked complete", meta.get("install_status") == "complete")
        if udocker_ok:
            rd = os.path.join(WORK_ROOT, "reuse-u")
            os.makedirs(rd)
            p1, _ = ddm(["dpull", f"{env_name}:1.0.0", "--runtime", "udocker"], cwd=rd)
            first_container = udocker_name(None, f"{env_name}--1.0.0")
            first_dir = os.path.join(rd, f"{env_name}--1.0.0")
            start_sh = os.path.join(first_dir, "start.sh")
            check("uDocker launcher is owner-only",
                  (os.stat(start_sh).st_mode & 0o077) == 0, oct(os.stat(start_sh).st_mode))
            # Tear the instance down but keep the loaded image, then pull the
            # same version again: the verified image must be reused, not
            # re-loaded (uDocker refuses duplicate tags).
            try:
                from modules.runtime import detect_runtime as _detect
                _sess = _detect(load_config(), preference="udocker")
                _sess.manager.stop(first_container, timeout=5)
                _sess.manager.remove_container(first_container)
                _sess.manager.remove_tree_as_root(
                    first_dir, protected_roots=[os.getcwd(), os.path.expanduser("~"),
                                                load_config().data_home])
            except Exception as exc:
                record("reuse setup cleanup", "FAIL", str(exc))
            rd2 = os.path.join(WORK_ROOT, "reuse-u2")
            os.makedirs(rd2)
            p2, _ = ddm(["dpull", f"{env_name}:1.0.0", "--runtime", "udocker"], cwd=rd2)
            check("second uDocker pull reuses verified image", "Reused" in p2.stdout,
                  p2.stdout[-300:])
            CREATED_CONTAINERS.add(udocker_name(None, f"{env_name}--1.0.0"))
            INSTANCE_DIRS.append(os.path.join(rd2, f"{env_name}--1.0.0"))

        # dry run does not change anything
        before = cloud_get(f"{remote}/{env_name}/latest.json")
        p, _ = ddm(["dpush", f"{env_name}:9.9.9", "--dry-run"], check_rc=False)
        check("dry-run succeeds", p.returncode == 0)
        check("dry-run publishes nothing", not cloud_exists(f"{remote}/{env_name}/9.9.9"))
        check("dry-run keeps latest", cloud_get(f"{remote}/{env_name}/latest.json") == before)

    # --------------------------------------------------------- large / sparse
    if ARGS.large and docker_ok:
        step("large-file and resource test")
        env_name = f"{ENV_PREFIX}-large"
        named = f"{env_name}-named"
        CREATED_VOLUMES.add(named)
        sh(["docker", "run", "-d", "--name", env_name, "-v", f"{named}:/data",
            "busybox", "sleep", "100000"])
        CREATED_CONTAINERS.add(env_name)
        # 512 MiB of incompressible data + 8 GiB sparse file.
        sh(["docker", "exec", env_name, "sh", "-c",
            "dd if=/dev/urandom of=/data/random.bin bs=1M count=512 status=none; "
            "dd if=/dev/zero of=/data/sparse.bin bs=1 count=0 seek=8589934592 status=none; "
            "printf A | dd of=/data/sparse.bin bs=1 seek=0 conv=notrunc status=none; "
            "printf Z | dd of=/data/sparse.bin bs=1 seek=8589934591 conv=notrunc status=none"], timeout=1800)
        peak = {"rss_kb": 0}
        stop = {"flag": False}
        proc_holder = {}

        def sampler():
            import threading
            while not stop["flag"]:
                try:
                    root_pid = proc_holder.get("pid")
                    if root_pid:
                        pids = [root_pid]
                        for _ in range(2):
                            out = subprocess.run(["ps", "-o", "pid=", "--ppid", ",".join(map(str, pids))],
                                                 stdout=subprocess.PIPE, text=True).stdout.split()
                            pids += [int(x) for x in out if x.isdigit()]
                        for pid in pids:
                            try:
                                with open(f"/proc/{pid}/status") as fh:
                                    for line in fh:
                                        if line.startswith("VmHWM:"):
                                            peak["rss_kb"] = max(peak["rss_kb"], int(line.split()[1]))
                            except OSError:
                                pass
                except Exception:
                    pass
                time.sleep(0.2)

        import threading
        t = threading.Thread(target=sampler, daemon=True)
        t.start()
        full_env = dict(os.environ)
        full_env.update(EXTRA_ENV)
        started = time.monotonic()
        proc = subprocess.Popen(CLI + ["dpush", f"{env_name}:1.0.0", "--keep-local"],
                                env=full_env, cwd=WORK_ROOT,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        proc_holder["pid"] = proc.pid
        out = proc.communicate(timeout=7200)[0]
        stop["flag"] = True
        elapsed = time.monotonic() - started
        check("large push succeeds", proc.returncode == 0, out[-300:])
        record("large push resources", "INFO",
               f"{elapsed:.1f}s, peak RSS ~{peak['rss_kb'] / 1024:.1f} MiB (process tree)",
               data={"elapsed_seconds": round(elapsed, 1), "peak_rss_mib": round(peak["rss_kb"] / 1024, 1)})
        rd = os.path.join(WORK_ROOT, "restore-large")
        os.makedirs(rd)
        p, dur = ddm(["dpull", f"{env_name}:1.0.0", "--runtime", "docker"],
                     cwd=rd, timeout=7200)
        inst = f"{env_name}--1.0.0"
        CREATED_CONTAINERS.add(inst)
        INSTANCE_DIRS.append(os.path.join(rd, inst))
        data = sh(["docker", "exec", inst, "sh", "-c",
                   "sha256sum /data/random.bin | cut -d' ' -f1; stat -c %s /data/sparse.bin"]).stdout.split()
        orig = sh(["docker", "exec", env_name, "sha256sum", "/data/random.bin"]).stdout.split()[0]
        check("large random file hash matches", data[0] == orig, f"{data[0]} vs {orig}")
        check("large sparse logical size", data[1] == "8589934592", data[1])
        alloc = sh(["docker", "exec", inst, "du", "-sk", "/data/sparse.bin"]).stdout.split()[0]
        check("large sparse stays sparse", int(alloc) < 64 * 1024, alloc + " KiB")


# ----------------------------------------------------------------------- main


def main() -> int:
    global ARGS, FAILED
    ap = argparse.ArgumentParser()
    ap.add_argument("--large", action="store_true", help="include the 512MiB+8GiB sparse test")
    ap.add_argument("--keep-cloud", action="store_true")
    ARGS = ap.parse_args()

    root = os.environ.get("DOCKER_DRIVE_REMOTE_ROOT")
    if not root:
        print("set DOCKER_DRIVE_REMOTE_ROOT to an isolated test directory", file=sys.stderr)
        return 2
    if "Docker-Images-Test" not in root and "ddm-matrix" not in root and os.environ.get("DDM_TEST_CONFIRM") != "1":
        print("refusing: use an isolated test directory or set DDM_TEST_CONFIRM=1", file=sys.stderr)
        return 2

    if "DOCKER_DRIVE_UDOCKER" not in os.environ:
        found = shutil.which("udocker")
        if found:
            os.environ["DOCKER_DRIVE_UDOCKER"] = found
    test_config = os.path.join(WORK_ROOT, "config.json")
    test_home = os.path.join(WORK_ROOT, "home")
    tps = str(os.environ.get("DDM_TEST_TPSLIMIT", "100"))
    retries = int(os.environ.get("DDM_TEST_RETRIES", "3"))
    max_delay = int(os.environ.get("DDM_TEST_MAX_DELAY", "30"))
    with open(test_config, "w") as fh:
        json.dump({
            "rclone": {"retries": retries, "retry_delay_seconds": 2,
                       "retry_max_delay_seconds": max_delay,
                       "low_level_retries": 20, "extra_flags": [f"--tpslimit={tps}"]},
            "compression": {"program": "auto", "level": 1, "threads": 0},
            "runtime": {"preference": "auto"},
        }, fh)
    EXTRA_ENV.update({
        "DOCKER_DRIVE_CONFIG": test_config,
        "DOCKER_DRIVE_HOME": test_home,
        "DOCKER_DRIVE_REMOTE_ROOT": root,
    })
    if "DOCKER_DRIVE_UDOCKER" in os.environ:
        EXTRA_ENV["DOCKER_DRIVE_UDOCKER"] = os.environ["DOCKER_DRIVE_UDOCKER"]

    print(f"runtime matrix test {RUN_ID}")
    print(f"remote      : {root}")
    print(f"work dir    : {WORK_ROOT}")
    print(f"docker      : {shutil.which('docker') or '-'}")
    print(f"udocker     : {EXTRA_ENV.get('DOCKER_DRIVE_UDOCKER', '-')}")
    try:
        test_matrix()
    except Exception as exc:
        FAILED += 1
        record("unexpected failure", "FAIL", f"{exc}")
        traceback.print_exc()
    finally:
        try:
            cleanup()
        except Exception:
            traceback.print_exc()

    out_dir = os.path.join(APP, "tests", "results")
    os.makedirs(out_dir, exist_ok=True)
    report_path = os.path.join(out_dir, f"runtime-matrix-{RUN_ID}.json")
    with open(report_path, "w") as fh:
        json.dump({"run_id": RUN_ID, "remote": root, "results": RESULTS,
                   "failed": FAILED, "large": ARGS.large}, fh, indent=2)
    counts = {s: sum(1 for r in RESULTS if r["status"] == s) for s in ("PASS", "FAIL", "SKIP", "INFO")}
    print("\n" + "=" * 70)
    print(f"RESULT: {counts['PASS']} passed, {counts['FAIL']} failed, "
          f"{counts['SKIP']} skipped, {counts['INFO']} info")
    print(f"report: {report_path}")
    print("=" * 70)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    ARGS = None  # set in main
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        sys.exit(130)
