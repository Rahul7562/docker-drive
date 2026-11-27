"""Mount discovery, classification and ownership analysis."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from typing import Any, Optional

from . import util

_ANON_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass
class MountPlan:
    index: int
    kind: str                       # volume | bind
    destination: str
    source: str                     # volume name or host bind path
    read_only: bool
    propagation: str = ""
    mode: str = ""
    driver: str = ""
    options: dict[str, str] = field(default_factory=dict)
    anonymous: bool = False
    external_backing: bool = False
    external_device: str = ""
    bind_type: str = ""             # dir | file
    name: str = ""                  # volume-001 | safe bind name
    archive_rel: str = ""           # volumes/volume-001.tar.gz
    restore_rel: str = ""           # volumes/volume-001 | binds/workspace
    restore_source_rel: str = ""    # for bind file: binds/workspace/file.txt
    original_mount: dict[str, Any] = field(default_factory=dict)

    def to_manifest(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "type": self.kind,
            "destination": self.destination,
            "read_only": self.read_only,
            "propagation": self.propagation,
            "mode": self.mode,
            "original_source": self.source,
            "volume": {
                "name": self.source if self.kind == "volume" else None,
                "driver": self.driver,
                "options": self.options,
                "anonymous": self.anonymous,
                "external_backing": self.external_backing,
                "external_device": self.external_device,
            } if self.kind == "volume" else None,
            "bind": {
                "host_path": self.source,
                "kind": self.bind_type,
            } if self.kind == "bind" else None,
            "name": self.name,
            "archive": self.archive_rel,
            "restore_path": self.restore_rel,
            "restore_source_path": self.restore_source_rel,
            "original_mount": self.original_mount,
        }


def _safe_bind_name(source: str, used: set[str], index: int) -> str:
    base = os.path.basename(os.path.realpath(source).rstrip(os.sep)) or "bind"
    name = util.sanitize_component(base, max_len=80)
    if name in used:
        name = f"{name}-{index:03d}"
    used.add(name)
    return name


def analyze_mounts(container: dict[str, Any], docker, *, allow_tmpfs: bool = False) -> list[MountPlan]:
    """Turn Docker inspect mounts into a validated backup plan.

    Raises on any mount whose data cannot be fully captured.  Never silently
    omits a mount.
    """
    mounts = container.get("Mounts") or []
    plans: list[MountPlan] = []
    used_bind_names: set[str] = set()
    volumes = [m for m in mounts if m.get("Type") == "volume"]
    binds = [m for m in mounts if m.get("Type") == "bind"]
    others = [m for m in mounts if m.get("Type") not in ("volume", "bind")]
    if others:
        types = ", ".join(sorted({str(m.get("Type")) for m in others}))
        raise util.AppError(
            f"container has unsupported mount type(s): {types}",
            util.EXIT_VERIFY,
            "tmpfs/other ephemeral or external mounts cannot be backed up safely; remove them or migrate data to a volume/bind.",
        )

    for idx, m in enumerate(volumes, start=1):
        name = m.get("Name") or ""
        if not name:
            raise util.AppError("encountered a volume mount without a volume name")
        info = docker.inspect_volume(name)
        driver = info.get("Driver") or ""
        options = info.get("Options") or {}
        if driver != "local":
            raise util.AppError(
                f"volume {name!r} uses unsupported driver {driver!r}",
                util.EXIT_VERIFY,
                "Only the local volume driver can be backed up safely.",
            )
        opts = {str(k): str(v) for k, v in options.items()}
        external_device = opts.get("device", "")
        external_backing = bool(external_device)
        label = f"volume-{idx:03d}"
        p = MountPlan(
            index=idx, kind="volume", destination=m.get("Destination") or "", source=name,
            read_only=not bool(m.get("RW", True)), propagation=m.get("Propagation") or "",
            mode=m.get("Mode") or "", driver=driver, options=opts,
            anonymous=bool(_ANON_RE.match(name)),
            external_backing=external_backing, external_device=external_device,
            name=label, archive_rel=f"volumes/{label}.tar.gz",
            restore_rel=f"volumes/{label}",
            original_mount=dict(m),
        )
        plans.append(p)

    for j, m in enumerate(binds, start=1):
        source = m.get("Source") or ""
        dest = m.get("Destination") or ""
        if not source or not dest:
            raise util.AppError("encountered a bind mount with missing source/destination")
        real = os.path.realpath(source)
        if not os.path.exists(real):
            raise util.AppError(f"bind mount source does not exist: {source}")
        st = os.stat(real)
        if stat.S_ISSOCK(st.st_mode) or stat.S_ISFIFO(st.st_mode) or stat.S_ISCHR(st.st_mode) or stat.S_ISBLK(st.st_mode):
            raise util.AppError(
                f"bind mount source is not a regular file or directory: {source}",
                util.EXIT_VERIFY,
                "Sockets and device nodes cannot be archived safely.",
            )
        if stat.S_ISDIR(st.st_mode):
            bind_type = "dir"
            restore_rel = "binds/" + _safe_bind_name(source, used_bind_names, j)
            restore_source_rel = restore_rel
        elif stat.S_ISREG(st.st_mode):
            bind_type = "file"
            name = _safe_bind_name(source, used_bind_names, j)
            restore_rel = "binds/" + name
            restore_source_rel = restore_rel + "/" + os.path.basename(real)
        else:
            raise util.AppError(f"unsupported bind source type: {source}")
        name = restore_rel.split("/", 1)[1]
        p = MountPlan(
            index=1000 + j, kind="bind", destination=dest, source=source,
            read_only=not bool(m.get("RW", True)), propagation=m.get("Propagation") or "",
            mode=m.get("Mode") or "", bind_type=bind_type, name=name,
            archive_rel=f"binds/{name}.tar.gz", restore_rel=restore_rel,
            restore_source_rel=restore_source_rel, original_mount=dict(m),
        )
        plans.append(p)

    # Destinations must be unique and absolute inside the container.
    seen_dest: set[str] = set()
    for p in plans:
        if not p.destination.startswith("/"):
            raise util.AppError(f"mount destination is not absolute: {p.destination!r}")
        if p.destination in seen_dest:
            raise util.AppError(f"duplicate mount destination: {p.destination}")
        seen_dest.add(p.destination)
    if not allow_tmpfs and any(m.get("Type") == "tmpfs" for m in mounts):
        raise util.AppError("tmpfs mounts are not persistent and cannot be backed up")
    return sorted(plans, key=lambda p: p.destination)


def find_instance_root(path: str) -> Optional[str]:
    """Walk up from a bind source to an app-owned restore instance directory."""
    cur = os.path.realpath(path)
    if not os.path.isdir(cur):
        cur = os.path.dirname(cur)
    home = os.path.realpath(os.path.expanduser("~"))
    while cur and cur != "/" and cur != home:
        marker = os.path.join(cur, ".docker-drive-instance.json")
        if os.path.isfile(marker):
            try:
                data = util.read_json(marker)
            except Exception:
                return None
            if data.get("app_owned") is True:
                return cur
            return None
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


def load_instance_meta(instance_dir: str) -> Optional[dict[str, Any]]:
    marker = os.path.join(instance_dir, ".docker-drive-instance.json")
    if not os.path.isfile(marker):
        return None
    try:
        return util.read_json(marker)
    except Exception:
        return None


def mount_sharing_report(container: dict[str, Any], docker) -> dict[str, Any]:
    """Detect mount sources shared with other containers (excluding this one)."""
    this_name = docker.container_name(container)
    others = [c for c in docker.inspect_all_containers() if docker.container_name(c) != this_name]
    report: dict[str, list[str]] = {}
    for m in container.get("Mounts") or []:
        key = m.get("Name") if m.get("Type") == "volume" else m.get("Source")
        if not key:
            continue
        users: list[str] = []
        for c in others:
            for om in c.get("Mounts") or []:
                other_key = om.get("Name") if om.get("Type") == "volume" else om.get("Source")
                if not other_key:
                    continue
                if m.get("Type") == om.get("Type"):
                    if other_key == key:
                        users.append(docker.container_name(c))
                    elif m.get("Type") == "bind" and util.paths_overlap(str(other_key), str(key)):
                        users.append(docker.container_name(c))
        if users:
            report[str(key)] = sorted(set(users))
    return report
