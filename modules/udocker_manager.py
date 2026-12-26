"""uDocker runtime manager.

Implements the subset of the DockerManager interface that ``dpush``,
``dpull``, ``dstatus`` and the cleanup module use, on top of the udocker CLI,
and raises explicit ``UnsupportedFeature`` errors for Docker-only concepts
instead of pretending they worked.

uDocker facts this module relies on (verified against udocker 1.3.x):

* containers live in ``<topdir>/containers/<id>/`` with ``ROOT/`` (the
  filesystem), ``container.json`` (image config) and ``imagerepo.name``;
* names are symlinks in ``<topdir>/containers/`` pointing at the id;
* ``udocker load -i <file> [-i /dev/stdin]`` accepts docker-save/OCI archives;
* the filesystem is extracted into ``ROOT/`` at ``create`` time, so tarring
  ``ROOT`` captures every runtime change;
* there is no commit, no named volumes, no networks, no container state and
  no persistent mount registry: bind mounts are runtime ``-v`` arguments and
  are not tracked.  docker-drive restores therefore record their mount plan
  in ``.docker-drive-instance.json`` inside the container directory and
  re-apply it when pushing or starting.
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from . import util
from .image_archive import _config_fingerprint as image_config_fingerprint
from .udocker_cli import UdockerCLI

BASE = Path(__file__).resolve().parent.parent
IMAGE_ARCHIVE = BASE / "modules" / "image_archive.py"

_UNSUPPORTED = "unsupported by the uDocker runtime"


class UnsupportedFeature(util.AppError):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(f"not supported by uDocker: {message}",
                         util.EXIT_USAGE, hint or _UNSUPPORTED)


class UdockerManager:
    name = "udocker"

    # Paths uDocker bind-mounts from the host at run time.  Their contents are
    # runtime state (and are often mode 000 after a Docker commit); Docker
    # recreates them on start, so they must not be archived as image content.
    EXCLUDED_RUNTIME_PATHS = (
        "./proc", "./sys", "./dev", "./lib/modules",
        "./etc/resolv.conf", "./etc/host.conf",
    )

    def __init__(self, config):
        self.config = config
        self.cli = UdockerCLI(config)
        self._topdir: Optional[str] = None
        self._version: str = ""
        self._ptrace_ok: Optional[bool] = None

    # ------------------------------------------------------------ execmode
    VALID_EXECMODES = ("P1", "P2", "F1", "F2", "F3", "F4")

    def ptrace_allowed(self) -> bool:
        """Return True if a child process can invoke ptrace(PTRACE_TRACEME)."""
        if self._ptrace_ok is not None:
            return self._ptrace_ok
        probe = (
            "import ctypes, os, sys; "
            "libc = ctypes.CDLL('libc.so.6', use_errno=True); "
            "r = libc.ptrace(0, 0, 0, 0); "
            "sys.exit(0 if r == 0 else 1)"
        )
        try:
            p = subprocess.run([sys.executable, "-c", probe],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10)
            self._ptrace_ok = (p.returncode == 0)
        except Exception:
            self._ptrace_ok = False
        return self._ptrace_ok

    def resolve_execmode(self, configured: Optional[str] = None) -> str:
        raw = str(configured if configured is not None
                  else (self.config.udocker.get("execmode") or "auto")).strip()
        if not raw or raw.lower() == "auto":
            return "P1" if self.ptrace_allowed() else "F1"
        mode = raw.upper()
        if mode not in self.VALID_EXECMODES:
            raise util.UsageError(
                f"invalid uDocker execmode {raw!r}",
                "Use one of: auto, P1, P2, F1, F2, F3, F4.",
            )
        return mode

    def container_execmode(self, container_dir: str) -> str:
        """Read the explicitly configured execmode from ``<container_dir>/execmode``."""
        if not container_dir:
            return ""
        path = os.path.join(container_dir, "execmode")
        if not os.path.isfile(path):
            return ""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read().strip().upper()
        except OSError:
            return ""

    def has_host_prefixed_symlinks(self, container_dir: str) -> bool:
        """Return True if any symlink under ``ROOT/`` points at ``<container_dir>/ROOT``."""
        real_dir = os.path.realpath(container_dir)
        abs_dir = os.path.abspath(container_dir)
        root_prefixes = {
            os.path.join(real_dir, "ROOT"),
            os.path.join(abs_dir, "ROOT"),
        }
        real_root = os.path.join(real_dir, "ROOT")
        if not os.path.isdir(real_root):
            return False
        for dirpath, dirnames, filenames in os.walk(real_root):
            for entry in list(filenames) + list(dirnames):
                full = os.path.join(dirpath, entry)
                if not os.path.islink(full):
                    continue
                try:
                    target = os.readlink(full)
                except OSError:
                    continue
                if any(target == p or target.startswith(p + os.sep) for p in root_prefixes):
                    return True
        return False

    def is_container_portable(self, container_dir: str) -> bool:
        """Return True if ``ROOT/`` has no host-prefixed symlinks, patch.path, or patched ld.so."""
        if not container_dir or self.has_host_prefixed_symlinks(container_dir):
            return False
        if os.path.exists(os.path.join(container_dir, "patch.path")):
            return False
        ld_orig = os.path.join(container_dir, "ld.so.orig")
        ld_path_file = os.path.join(container_dir, "ld.so.path")
        if os.path.isfile(ld_orig) and os.path.isfile(ld_path_file):
            try:
                with open(ld_path_file, "r", encoding="utf-8", errors="replace") as fh:
                    rel_ld = fh.read().strip().lstrip("/")
                if rel_ld:
                    active_ld = os.path.join(os.path.realpath(container_dir), "ROOT", rel_ld)
                    if os.path.isfile(active_ld):
                        with open(ld_orig, "rb") as fo, open(active_ld, "rb") as fa:
                            if fo.read() != fa.read():
                                return False
            except OSError:
                return False
        return True

    def setup_execmode(self, name: str, mode: Optional[str] = None) -> str:
        """Apply an execution mode to a container via ``udocker setup``."""
        chosen = self.resolve_execmode(mode)
        p = self._run(["setup", f"--execmode={chosen}", name], check=False, timeout=120)
        if p.returncode != 0:
            detail = (p.stderr or b"").decode(errors="replace").strip()
            raise util.AppError(
                f"udocker setup --execmode={chosen} failed for {name}"
                + (f":\n{detail[-2000:]}" if detail else "")
            )
        return chosen

    # ------------------------------------------------------------- storage
    def repo_usage_bytes(self) -> dict[str, int]:
        """Return byte breakdown of uDocker data vs fixed engine tooling."""
        top = self.topdir()
        containers = self._dir_size(os.path.join(top, "containers"))
        layers = self._dir_size(os.path.join(top, "layers"))
        repos = self._dir_size(os.path.join(top, "repos"))
        tooling = (
            self._dir_size(os.path.join(top, "bin"))
            + self._dir_size(os.path.join(top, "lib"))
            + self._dir_size(os.path.join(top, "doc"))
        )
        return {
            "containers": containers,
            "layers": layers,
            "repos": repos,
            "data_total": containers + layers + repos,
            "tooling": tooling,
            "total": containers + layers + repos + tooling,
        }

    def prune_unused_layers(self) -> tuple[int, int]:
        """Delete unreferenced layer blobs in ``<topdir>/layers`` and empty repo dirs.

        A layer is treated as referenced if any symlink under ``<topdir>/repos``
        resolves to it OR its basename appears inside any entry name in ``repos``.
        Serializes concurrent docker-drive prunes with a lock file in ``<topdir>``
        (note: external ``udocker`` CLI commands do not take this lock).
        Returns ``(removed_count, removed_bytes)``.
        """
        top = self.topdir()
        if not os.path.isdir(top):
            return 0, 0
        lock_path = os.path.join(top, ".docker-drive-repo.lock")
        with util.FileLock(lock_path, timeout=60):
            layers_dir = os.path.join(top, "layers")
            repos_dir = os.path.join(top, "repos")
            referenced_paths: set[str] = set()
            referenced_names: set[str] = set()
            if os.path.isdir(repos_dir):
                for dirpath, dirnames, filenames in os.walk(repos_dir):
                    for entry in list(filenames) + list(dirnames):
                        full = os.path.join(dirpath, entry)
                        if os.path.islink(full):
                            with util.suppress(OSError):
                                referenced_paths.add(os.path.realpath(full))
                        if entry.startswith("sha256:"):
                            referenced_names.add(entry)
            removed_count = 0
            removed_bytes = 0
            if os.path.isdir(layers_dir):
                for entry in os.listdir(layers_dir):
                    full = os.path.join(layers_dir, entry)
                    real = os.path.realpath(full)
                    if real in referenced_paths or entry in referenced_names:
                        continue
                    if os.path.isdir(full) and not os.path.islink(full):
                        continue
                    try:
                        size = os.lstat(full).st_size
                        os.unlink(full)
                        removed_count += 1
                        removed_bytes += size
                    except OSError:
                        pass
            if os.path.isdir(repos_dir):
                for dirpath, _dirnames, _filenames in os.walk(repos_dir, topdown=False):
                    if dirpath == repos_dir:
                        continue
                    try:
                        # Check live directory contents because os.walk keeps stale dirnames.
                        if not os.listdir(dirpath):
                            os.rmdir(dirpath)
                    except OSError:
                        pass
            return removed_count, removed_bytes

    # ------------------------------------------------------------------ basics
    def runtime_label(self) -> str:
        try:
            version = self.cli.version()
        except util.AppError:
            version = ""
        self._version = version
        return f"uDocker {version}".strip()

    def daemon_ok(self) -> None:
        try:
            self.cli.ps()
        except util.AppError as exc:
            raise util.AppError(
                f"uDocker is installed but not operational: {exc.message}",
                hint="Run 'udocker version' and 'udocker ps' to diagnose the local repository.",
            ) from exc

    def topdir(self) -> str:
        if self._topdir is None:
            self._topdir = self.cli.topdir()
        return self._topdir

    def docker_root(self) -> str:
        return self.topdir()

    def storage_root(self) -> str:
        return self.topdir()

    def filesystem_free(self) -> int:
        try:
            return int(util.disk_usage(self.topdir()).free)
        except Exception:
            return 0

    def _run(self, args: Iterable[str], **kw):
        return self.cli.run(args, **kw)

    # ------------------------------------------------------------- containers
    def _container_dir(self, name_or_id: str) -> Optional[str]:
        return self.cli.container_dir(name_or_id)

    def _record_for(self, name_or_id: str) -> Optional[dict[str, Any]]:
        key = str(name_or_id).lstrip("/")
        records = self.cli.ps()
        for record in records:
            if key == record["id"] or key in (record.get("names") or []):
                return record
        # Accept the human-readable instance name recorded by dpull even when
        # the uDocker alias had to be sanitized (dots are not valid in names).
        for record in records:
            cdir = os.path.join(self.cli.containers_dir(), record["id"])
            inst = self._instance_meta(cdir)
            if key in (inst.get("instance"), inst.get("container")):
                return record
        return None

    def container_name(self, c: dict[str, Any]) -> str:
        return (c.get("Name") or "").lstrip("/")

    def list_containers(self) -> list[dict[str, Any]]:
        return [self._to_docker_like(record) for record in self.cli.ps()]

    def inspect_all_containers(self) -> list[dict[str, Any]]:
        return self.list_containers()

    def container_exists(self, name: str) -> bool:
        return self._record_for(name) is not None

    def inspect_container(self, name_or_id: str) -> dict[str, Any]:
        record = self._record_for(name_or_id)
        if record is None:
            raise util.AppError(f"container not found: {name_or_id}", util.EXIT_CONFLICT)
        return self._to_docker_like(record)

    def inspect_container_with_size(self, name_or_id: str) -> dict[str, Any]:
        data = self.inspect_container(name_or_id)
        root = data.get("udocker", {}).get("root")
        data["SizeRw"] = self._dir_size(root) if root else 0
        return data

    def _dir_size(self, path: str) -> int:
        if not path or not os.path.isdir(path):
            return 0
        try:
            p = subprocess.run(["du", "-sb", "--", path], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=600)
            if p.returncode == 0:
                return int(p.stdout.split()[0])
        except Exception:
            pass
        return 0

    def _instance_meta(self, container_dir: str) -> dict[str, Any]:
        path = os.path.join(container_dir, ".docker-drive-instance.json")
        if os.path.isfile(path):
            try:
                return util.read_json(path)
            except Exception:
                return {}
        return {}

    def _to_docker_like(self, record: dict[str, Any]) -> dict[str, Any]:
        cdir = os.path.join(self.cli.containers_dir(), record["id"])
        meta = self.cli.container_meta(cdir)
        inst = self._instance_meta(cdir)
        names = record.get("names") or []
        name = names[0] if names else str(record["id"])
        cfg_section = meta.get("config") or meta.get("container_config") or {}
        labels: dict[str, str] = {}
        raw_labels = cfg_section.get("Labels") or meta.get("Labels") or {}
        if isinstance(raw_labels, dict):
            labels.update({str(k): str(v) for k, v in raw_labels.items()})
        if inst.get("environment"):
            labels[self.config.label_env] = str(inst["environment"])
        if inst.get("resolved_version"):
            labels[self.config.label_version] = str(inst["resolved_version"])
        if inst.get("instance"):
            labels[self.config.label_instance] = str(inst["instance"])
        elif inst.get("container"):
            labels[self.config.label_instance] = str(inst["container"])
        if inst.get("app_owned") is True:
            labels[self.config.label_managed] = "true"
        mounts = []
        for entry in inst.get("mounts_meta") or []:
            mounts.append({
                "Type": "bind",
                "Source": entry.get("source", ""),
                "Destination": entry.get("destination", ""),
                "RW": not bool(entry.get("read_only")),
                "Name": "",
                "Mode": "ro" if entry.get("read_only") else "rw",
            })
        state = self._state_from_meta(inst, cdir, names)
        image = record.get("image") or ""
        return {
            "Id": record["id"],
            "Name": "/" + name,
            "Names": ["/" + n for n in names],
            "Config": {
                "Image": image,
                "Labels": labels,
                "Env": list(cfg_section.get("Env") or []),
                "Cmd": cfg_section.get("Cmd"),
                "Entrypoint": cfg_section.get("Entrypoint"),
                "WorkingDir": cfg_section.get("WorkingDir") or "",
                "User": cfg_section.get("User") or "",
                "Hostname": cfg_section.get("Hostname") or "",
            },
            "HostConfig": {},
            "State": state,
            "Mounts": mounts,
            "Image": image,
            "NetworkSettings": {"Networks": {}},
            "udocker": {
                "container_dir": cdir,
                "root": os.path.join(cdir, "ROOT"),
                "image": image,
                "meta": meta,
                "instance": inst,
            },
        }

    def _state_from_meta(self, inst: dict[str, Any], container_dir: str = "",
                         names: Optional[list[str]] = None) -> dict[str, Any]:
        pid = inst.get("pid")
        if pid:
            try:
                os.kill(int(pid), 0)
                return {"Status": "running", "Running": True, "ExitCode": 0, "Pid": int(pid)}
            except (OSError, ValueError):
                pass
        # A user-launched `udocker run` has no pid metadata: detect its
        # proot/udocker process tree so dstatus and dpush see the truth.
        external = self.running_pids(container_dir, names or ()) if container_dir else []
        if external:
            return {"Status": "running", "Running": True, "ExitCode": 0,
                    "Pid": external[0], "External": True}
        if pid:
            return {"Status": "exited", "Running": False, "ExitCode": None,
                    "Pid": int(pid) if pid else None}
        return {"Status": "created", "Running": False, "ExitCode": None, "Pid": None}

    def container_state(self, name: str) -> dict[str, Any]:
        record = self._record_for(name)
        if record is None:
            raise util.AppError(f"container not found: {name}", util.EXIT_CONFLICT)
        cdir = os.path.join(self.cli.containers_dir(), record["id"])
        return self._state_from_meta(self._instance_meta(cdir), cdir, record.get("names") or [])

    def remove_container(self, name: str) -> None:
        p = self._run(["rm", "-f", name], check=False, timeout=600)
        if p.returncode != 0:
            detail = (p.stderr or b"").decode(errors="replace")
            if "not found" in detail.lower() or "does not exist" in detail.lower() or "invalid container" in detail.lower():
                return
            raise util.AppError(f"failed to remove uDocker container {name}:\n{detail[-2000:]}")

    def stop(self, name: str, timeout: int = 30) -> None:
        """Stop processes currently executing this container.

        uDocker containers have no daemon state; a ``udocker run`` is a proot
        process tree on the host.  Both docker-drive-launched (pid recorded in
        the instance metadata) and user-launched (found by scanning /proc)
        processes are stopped, mirroring ``docker stop`` semantics.
        """
        record = self._record_for(name)
        if record is None:
            return
        cdir = os.path.join(self.cli.containers_dir(), record["id"])
        meta_path = os.path.join(cdir, ".docker-drive-instance.json")
        inst = self._instance_meta(cdir)
        pids = set(self.running_pids(cdir, record.get("names") or []))
        recorded = inst.get("pid")
        if recorded:
            try:
                if self._pid_alive(int(recorded)):
                    pids.add(int(recorded))
            except (TypeError, ValueError):
                pass
        if not pids:
            return
        # Preserve the exact command line of a user-launched `udocker run`
        # (its options are not stored by uDocker) so a failed dpush can restore
        # the same process instead of guessing.
        if not inst.get("run_argv"):
            for pid in sorted(pids):
                argv = self._read_cmdline(pid)
                if self._is_udocker_cli_launcher(argv) and "run" in argv:
                    inst["run_argv"] = argv[argv.index("run"):]
                    break
        target_pids = set(pids)
        for pid in list(pids):
            target_pids.update(self._descendant_pids(pid))
        protected_pids = self._ancestor_pids(os.getpid()) | {os.getpid()}
        target_pids -= protected_pids
        for pid in sorted(target_pids):
            self._signal_pid(pid, signal.SIGTERM)
        deadline = time.monotonic() + max(0, int(timeout))
        while time.monotonic() < deadline:
            alive = [pid for pid in target_pids if self._pid_alive(pid)]
            if not alive:
                break
            time.sleep(0.2)
        for pid in sorted(target_pids):
            if self._pid_alive(pid):
                self._signal_pid(pid, signal.SIGKILL)
        inst.pop("pid", None)
        # Always persist captured run arguments (the file may not exist yet
        # for a container that was not created by docker-drive).
        if inst:
            with util.suppress(Exception):
                util.atomic_write_json(meta_path, inst, mode=0o600)

    @staticmethod
    def _read_cmdline(pid: int) -> list[str]:
        try:
            with open(f"/proc/{int(pid)}/cmdline", "rb") as fh:
                data = fh.read()
        except OSError:
            return []
        return [part for part in data.decode(errors="replace").split("\x00") if part]

    @staticmethod
    def _read_environ(pid: int) -> list[bytes]:
        try:
            with open(f"/proc/{int(pid)}/environ", "rb") as fh:
                data = fh.read()
        except OSError:
            return []
        return [part for part in data.split(b"\x00") if part]

    @staticmethod
    def _read_ppid(pid: int) -> Optional[int]:
        try:
            with open(f"/proc/{int(pid)}/stat", "r", encoding="utf-8", errors="replace") as fh:
                stat_text = fh.read()
            end = stat_text.rfind(")")
            if end == -1:
                return None
            fields = stat_text[end + 2:].split()
            return int(fields[1]) if len(fields) >= 2 else None
        except (OSError, ValueError):
            return None

    @classmethod
    def _ancestor_pids(cls, pid: int) -> set[int]:
        out: set[int] = set()
        cur = cls._read_ppid(pid)
        seen: set[int] = {pid}
        while cur and cur > 1 and cur not in seen:
            seen.add(cur)
            out.add(cur)
            cur = cls._read_ppid(cur)
        return out

    @classmethod
    def _descendant_pids(cls, root_pid: int) -> set[int]:
        if not os.path.isdir("/proc"):
            return set()
        children: dict[int, list[int]] = {}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            ppid = cls._read_ppid(pid)
            if ppid is not None:
                children.setdefault(ppid, []).append(pid)
        found: set[int] = set()
        stack = list(children.get(root_pid, ()))
        while stack:
            cur = stack.pop()
            if cur in found or cur == root_pid:
                continue
            found.add(cur)
            stack.extend(children.get(cur, ()))
        return found

    @staticmethod
    def _is_udocker_cli_launcher(argv: list[str]) -> bool:
        if not argv:
            return False
        exe = os.path.basename(argv[0])
        if exe in ("udocker", "maincmd.py"):
            return True
        if exe.startswith("python"):
            for arg in argv[1:6]:
                base = os.path.basename(arg)
                if base in ("udocker", "maincmd.py"):
                    return True
        return False

    @classmethod
    def _is_udocker_launcher(cls, argv: list[str]) -> bool:
        if not argv:
            return False
        if os.path.basename(argv[0]).startswith("proot"):
            return True
        return cls._is_udocker_cli_launcher(argv)

    @staticmethod
    def _is_root_exec(argv: list[str], root_prefix: str) -> bool:
        if not argv:
            return False
        return argv[0] == root_prefix or argv[0].startswith(root_prefix + os.sep)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(int(pid), 0)
            return True
        except (OSError, ValueError):
            return False

    @staticmethod
    def _signal_pid(pid: int, sig: int) -> None:
        try:
            pgid = os.getpgid(pid)
        except (OSError, ValueError):
            pgid = None
        if pgid is not None and pgid == pid:
            with util.suppress(Exception):
                os.killpg(pgid, sig)
            return
        with util.suppress(Exception):
            os.kill(pid, sig)

    def start(self, name: str) -> None:
        record = self._record_for(name)
        if record is None:
            raise util.AppError(f"container not found: {name}", util.EXIT_CONFLICT)
        cdir = os.path.join(self.cli.containers_dir(), record["id"])
        meta_path = os.path.join(cdir, ".docker-drive-instance.json")
        inst = self._instance_meta(cdir)
        run_argv = inst.get("run_argv")
        if not run_argv:
            run_argv = self.build_run_argv(name, {})
        log_path = inst.get("log_path") or os.path.join(cdir, "docker-drive-run.log")
        self._spawn_detached(run_argv, log_path)
        inst["pid"] = self._last_pid
        inst["run_argv"] = list(run_argv)
        inst["log_path"] = log_path
        with util.suppress(Exception):
            util.atomic_write_json(meta_path, inst, mode=0o600)

    _last_pid: Optional[int] = None

    def _spawn_detached(self, argv: list[str], log_path: str) -> None:
        cmd = self.cli.base() + [str(a) for a in argv]
        fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        log = os.fdopen(fd, "ab")
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True, cwd=os.path.dirname(log_path) or None,
            )
        finally:
            log.close()
        self._last_pid = proc.pid

    def running_pids(self, container_dir: str, names: Iterable[str] = ()) -> list[int]:
        """Find proot/udocker/fakechroot processes bound to this container.

        Matches:
        - udocker/maincmd.py launchers (including flagged ``python3 -u maincmd.py``)
          by container directory or exact alias tokens;
        - proot processes referencing ``<container_dir>/ROOT``;
        - fakechroot loader/binary processes executing from ``<container_dir>/ROOT/``
          or carrying ``FAKECHROOT_BASE=<container_dir>/ROOT`` in ``/proc/<pid>/environ``.
        """
        if not container_dir:
            return []
        real = os.path.realpath(container_dir)
        root_prefix = real + "/ROOT"
        fakechroot_marker = f"FAKECHROOT_BASE={root_prefix}".encode()
        fakechroot_marker_slash = fakechroot_marker + b"/"
        wanted = {str(n) for n in names if n}
        pids: list[int] = []
        self_pid = os.getpid()
        if not os.path.isdir("/proc"):
            return pids
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == self_pid:
                continue
            argv = self._read_cmdline(pid)
            if not argv:
                continue
            if any("image_archive.py" in a for a in argv):
                continue
            is_launcher = self._is_udocker_launcher(argv)
            is_root_bin = self._is_root_exec(argv, root_prefix)
            matched = False
            if is_launcher:
                by_path = any(
                    a == real or a.startswith(real + os.sep)
                    for a in argv
                )
                by_name = bool(wanted and wanted.intersection(argv))
                matched = by_path or by_name
            elif is_root_bin:
                matched = True
            else:
                env_entries = self._read_environ(pid)
                if fakechroot_marker in env_entries or fakechroot_marker_slash in env_entries:
                    matched = True
            if matched:
                pids.append(pid)
        return sorted(set(pids))

    def ensure_helper_image(self) -> Optional[str]:
        """uDocker has no helper container; verify the host GNU tar instead."""
        tar_bin = str(self.config.udocker.get("tar_bin") or "tar")
        which = util.which(tar_bin)
        if not which:
            raise util.AppError(
                f"GNU tar not found for uDocker backups: {tar_bin}",
                hint="Install tar, or set udocker.tar_bin.",
            )
        try:
            p = subprocess.run([which, "--version"], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=60)
        except Exception as exc:
            raise util.AppError(f"cannot run {which}: {exc}") from exc
        if p.returncode != 0 or b"GNU tar" not in p.stdout:
            raise util.AppError(
                f"uDocker backups require GNU tar (found: {which})",
                hint="GNU tar is needed for --acls/--xattrs/--sparse fidelity.",
            )
        probe_dir = tempfile.mkdtemp(prefix="ddm-tar-probe-", dir=self.config.tmp_dir)
        try:
            probe = subprocess.run(
                [which, "-C", probe_dir, "--acls", "--xattrs", "--xattrs-include=*",
                 "--sparse", "-cf", os.devnull, "."],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            )
            if probe.returncode != 0:
                detail = probe.stderr.decode(errors="replace").strip()
                if "acls" in detail.lower() or "xattrs" in detail.lower():
                    raise util.AppError(
                        f"this GNU tar was built without ACL/xattr support: {which}",
                        hint="Install a GNU tar with --acls/--xattrs support for full fidelity.",
                    )
                raise util.AppError(f"GNU tar capability probe failed: {detail[-1000:]}")
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
        return which

    # ---------------------------------------------------------------- images
    def list_images(self) -> list[dict[str, Any]]:
        return [{"RepoTags": [ref]} for ref in self.cli.images()]

    def image_exists(self, ref: str) -> bool:
        if not ref:
            return False
        return ref in set(self.cli.images())

    def inspect_image(self, ref: str) -> dict[str, Any]:
        data = self.cli.image_inspect_json(ref)
        if not data:
            raise util.AppError(f"image not found: {ref}", util.EXIT_CONFLICT)
        return data

    def image_tags(self, image_id: str) -> list[str]:
        if not image_id:
            return []
        return [image_id] if self.image_exists(image_id) else []

    def image_users(self, image_id: str) -> list[str]:
        users = []
        for record in self.cli.ps():
            if record.get("image") and record["image"] == image_id:
                names = record.get("names") or []
                users.append(names[0] if names else record["id"])
        return users

    def remove_image(self, ref: str) -> None:
        p = self._run(["rmi", ref], check=False, timeout=600)
        if p.returncode != 0:
            detail = (p.stderr or b"").decode(errors="replace")
            if "not found" in detail.lower() or "invalid" in detail.lower():
                return
            raise util.AppError(f"failed to remove uDocker image {ref}:\n{detail[-2000:]}")

    def load_image_pipeline(self, image_ref: str, *, archive_format: str = "",
                            platform: str = "") -> list[list[str]]:
        """Consumer command chain for a downloaded image archive.

        ``udocker load -`` passes ``-f -`` to GNU tar.  uDocker's alternative
        ``-i /dev/stdin`` makes tar treat the pipe as a regular file and fail
        with "Unaligned block" when the producer is slower than tar and the
        pipe read is short.  ``-`` is the only safe stdin form.
        """
        repo = image_ref.split(":", 1)[0] if ":" in image_ref else image_ref
        load_cmd = self.cli.base() + ["load", "-", repo]
        if archive_format == "ddm-image-1":
            return [load_cmd]
        transcode = [sys.executable, str(IMAGE_ARCHIVE), "transcode", "--name", image_ref]
        if platform:
            transcode += ["--platform", platform]
        return [transcode, load_cmd]

    def verify_loaded_image(self, image_ref: str, expected: dict[str, Any],
                            container_cfg: Optional[dict[str, Any]] = None) -> None:
        config = self.cli.image_inspect_json(image_ref)
        if not config:
            raise util.VerifyError(f"image {image_ref} is not present in the uDocker repository after load")
        layer_sha = str(expected.get("layer_sha256") or "")
        diff_ids = [str(x).split(":", 1)[-1]
                    for x in ((config.get("rootfs") or {}).get("diff_ids") or [])]
        if layer_sha:
            if not diff_ids:
                raise util.VerifyError(
                    f"loaded image {image_ref} has no rootfs diff_ids to compare"
                )
            if layer_sha not in diff_ids:
                raise util.VerifyError(
                    f"loaded image content mismatch for {image_ref}: "
                    f"expected layer {layer_sha}, found {', '.join(diff_ids)}"
                )
        fingerprint = str(expected.get("config_fingerprint") or "")
        if fingerprint:
            actual = image_config_fingerprint(config)
            if actual != fingerprint:
                raise util.VerifyError(
                    f"loaded image configuration mismatch for {image_ref} "
                    f"(fingerprint {actual[:16]} != expected {fingerprint[:16]})"
                )

    # ------------------------------------------------------------------ push
    def image_producer_command(self, config, image_ref: str, run_tmp: str, *,
                               source: Optional[dict[str, Any]] = None
                               ) -> tuple[list[str], dict[str, Any]]:
        if source is None:
            raise util.AppError("internal error: uDocker image producer needs the source container")
        """Return the producer command that streams a portable image archive."""
        udocker_info = source.get("udocker") or {}
        root = udocker_info.get("root") or ""
        if not root or not os.path.isdir(root):
            raise util.AppError(f"uDocker container root filesystem not found: {root}")
        meta = udocker_info.get("meta") or {}
        cfg_section = meta.get("config") or meta.get("container_config") or {}
        template = {
            "architecture": meta.get("architecture") or "",
            "os": meta.get("os") or "linux",
            "created": meta.get("created") or util.utc_now(),
            "config": {
                key: cfg_section.get(key) for key in
                ("Hostname", "Domainname", "User", "AttachStdin", "AttachStdout",
                 "AttachStderr", "Tty", "OpenStdin", "StdinOnce", "Env", "Cmd",
                 "WorkingDir", "Entrypoint", "Labels", "ExposedPorts",
                 "Volumes", "Healthcheck")
                if cfg_section.get(key) is not None
            },
        }
        cfg_path = os.path.join(run_tmp, "udocker-image-config.json")
        util.atomic_write_json(cfg_path, template, mode=0o600)
        repo, _, image_tag = image_ref.partition(":")
        producer = [
            sys.executable, str(IMAGE_ARCHIVE), "produce",
            "--rootfs", root,
            "--config", cfg_path,
            "--repo", repo,
            "--tag", image_tag or "latest",
            "--architecture", str(meta.get("architecture") or ""),
            "--os", str(meta.get("os") or "linux"),
            "--meta-out", os.path.join(run_tmp, "image-archive-meta.json"),
        ]
        for excluded in self.EXCLUDED_RUNTIME_PATHS:
            producer += [f"--tar-flag=--exclude={excluded}"]
        for flag in (config.udocker.get("tar_flags") or []):
            if flag:
                producer += [f"--tar-flag={flag}"]
        meta_out = os.path.join(run_tmp, "image-archive-meta.json")
        return producer, {"meta_out": meta_out, "template": template}

    def image_archive_meta(self, path: str) -> dict[str, Any]:
        if not os.path.isfile(path):
            raise util.AppError(f"image archive metadata was not produced: {path}")
        return util.read_json(path)

    # ------------------------------------------------------------------ pull
    def create_instance(self, name: str, image_ref: str) -> str:
        p = self._run(["create", f"--name={name}", image_ref], check=False, timeout=3600)
        if p.returncode != 0:
            detail = (p.stderr or b"").decode(errors="replace")
            raise util.AppError(f"udocker create failed for {image_ref}:\n{detail[-3000:]}")
        return p.stdout.decode(errors="replace").strip().splitlines()[-1].strip() if p.stdout else name

    def build_run_argv(self, instance: str, spec: dict[str, Any]) -> list[str]:
        """Build ``udocker run`` argv.

        uDocker's option parser requires ``--opt=value`` form. Note that uDocker
        1.3.x has no read-only bind flag (``Uvolume.split`` splits on the first
        ``:`` only), so ``read_only`` mounts are passed as ``src:dst`` and
        callers must warn the user explicitly.
        """
        argv = ["run", "--nobanner"]
        user = str(spec.get("user") or "")
        workdir = str(spec.get("workdir") or "")
        entrypoint = spec.get("entrypoint") or []
        cmd = spec.get("cmd")
        env = list(spec.get("env") or [])
        mounts = list(spec.get("mounts") or [])
        ports = list(spec.get("ports") or [])
        for entry in env:
            argv.append(f"--env={entry}")
        if user:
            argv.append(f"--user={user}")
        if workdir:
            argv.append(f"--workdir={workdir}")
        for m in mounts:
            argv.append(f"--volume={m['source']}:{m['destination']}")
        for pm in ports:
            host = pm.get("host_port")
            if host:
                argv.append(f"--publish={host}:{pm.get('container_port')}")
        argv.append("--entrypoint=" + " ".join(str(x) for x in entrypoint))
        argv.append(instance)
        if cmd:
            argv += [str(x) for x in cmd]
        return argv

    # ------------------------------------------------------------- volume/bind
    def tar_create_cmd(self, *, volume: Optional[str] = None, bind_path: Optional[str] = None) -> list[str]:
        if volume:
            raise UnsupportedFeature(
                "named volumes do not exist in uDocker",
                "Restore and back up bind-mounted directories instead.",
            )
        if not bind_path:
            raise util.AppError("internal error: tar source not specified")
        tar_bin = str(self.config.udocker.get("tar_bin") or "tar")
        real = os.path.realpath(bind_path)
        if os.path.isdir(real):
            src, target = real, "."
        elif os.path.isfile(real) or os.path.islink(real):
            src, target = os.path.dirname(real), "./" + os.path.basename(real)
        else:
            raise util.AppError(f"unsupported bind source type (not file/dir): {bind_path}")
        cmd = [tar_bin, "-C", src,
               "--numeric-owner", "--acls", "--xattrs", "--xattrs-include=*",
               "--sparse", "--warning=no-unknown-keyword", "--totals",
               "-cf", "-", target]
        cmd += [str(f) for f in (self.config.udocker.get("tar_flags") or []) if f]
        return cmd

    def extract_cmd(self, target_dir: str) -> list[str]:
        tar_bin = str(self.config.udocker.get("tar_bin") or "tar")
        return [
            tar_bin, "-xf", "-", "-C", os.path.abspath(target_dir),
            "--delay-directory-restore", "--no-same-owner",
            "--acls", "--xattrs", "--xattrs-include=*", "--sparse",
            "--warning=no-unknown-keyword",
        ]

    def extract_preexec(self):
        return _umask_zero

    # ------------------------------------------------------------------ ports
    def published_ports(self) -> list[dict[str, Any]]:
        # uDocker publishes ports inside the proot process; there is no global
        # registry to query.
        return []

    def host_port_free(self, host_ip: str, port: int, proto: str) -> bool:
        return util.host_port_free(host_ip, port, proto)

    def find_free_port(self, host_ip: str, proto: str = "tcp") -> int:
        return util.find_free_port(host_ip, proto)

    # ---------------------------------------------------------------- volumes
    def volume_exists(self, name: str) -> bool:
        return False

    def volume_users(self, name: str) -> list[str]:
        return []

    def remove_volume(self, name: str) -> None:
        return

    def create_volume_bind(self, name: str, host_path: str, labels: dict[str, str]) -> None:
        raise UnsupportedFeature("named volume creation", "Bind-mounted directories are used instead.")

    # --------------------------------------------------------------- networks
    def network_exists(self, name: str) -> bool:
        return False

    def network_users(self, name: str) -> list[str]:
        return []

    def network_info(self, name: str) -> Optional[dict[str, Any]]:
        return None

    def create_network(self, name: str, labels: dict[str, str]) -> None:
        raise UnsupportedFeature("container networks", "uDocker has no container networking.")

    def remove_network(self, name: str) -> None:
        return

    # ---------------------------------------------------------------- cleanup
    def path_size(self, path: str) -> int:
        return self._dir_size(os.path.realpath(path))

    def remove_tree_as_root(self, path: str, *, protected_roots: Iterable[str] = ()) -> None:
        if not os.path.lexists(path):
            return
        if os.path.islink(path):
            real = util.validate_deletable_path(os.path.realpath(path), protected_roots=protected_roots)
            if os.path.lexists(real) and os.path.realpath(real) != os.path.realpath(path):
                # The symlink points somewhere else; only the link itself goes.
                os.unlink(path)
                return
            os.unlink(path)
            return
        real = util.validate_deletable_path(path, protected_roots=protected_roots)
        if not os.path.exists(real):
            return
        shutil.rmtree(real, onerror=_force_remove)
        if os.path.lexists(real):
            raise util.AppError(f"path still exists after deletion: {real}")

    def system_df(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        try:
            images = self.cli.images()
            containers = self.cli.ps()
            out["images"] = {"TotalCount": str(len(images)), "Size": "", "Reclaimable": ""}
            out["containers"] = {"TotalCount": str(len(containers)), "Size": "", "Reclaimable": ""}
        except Exception:
            pass
        return out


def _umask_zero() -> None:
    os.umask(0)


def _force_remove(func, path, exc_info) -> None:
    try:
        os.chmod(path, stat.S_IRWXU)
        func(path)
    except OSError:
        raise
