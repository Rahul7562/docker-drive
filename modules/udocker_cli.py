"""Thin wrapper around the udocker command line interface.

uDocker is a rootless container tool (https://github.com/indigo-dc/udocker).
Only documented commands and output are used where possible; the local
repository layout is consulted for name/config lookups because udocker has no
machine-readable ``inspect`` beyond echoing the stored JSON.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
from typing import Any, Optional, Sequence

from . import util


class UdockerCLI:
    def __init__(self, config):
        self.config = config
        self._base: Optional[list[str]] = None

    # ------------------------------------------------------------------ basics
    def _resolve_bin(self) -> str:
        raw = (self.config.runtime.get("udocker_bin") or "").strip()
        raw = raw or os.environ.get("DOCKER_DRIVE_UDOCKER") or "udocker"
        return os.path.expanduser(raw)

    def base(self) -> list[str]:
        if self._base is None:
            raw = self._resolve_bin()
            which = util.which(raw) if os.sep not in raw else (raw if os.path.exists(raw) else None)
            if not which:
                raise util.AppError(
                    f"udocker executable not found: {raw}",
                    hint="Install udocker, or set runtime.udocker_bin / DOCKER_DRIVE_UDOCKER.",
                )
            if which.endswith(".py") or (os.path.isfile(which) and _looks_like_python_script(which)):
                python = (os.environ.get("DOCKER_DRIVE_UDOCKER_PYTHON")
                          or str(self.config.runtime.get("udocker_python") or "")
                          or "python3")
                self._base = [python, which]
            else:
                self._base = [which]
        return list(self._base)

    def run(self, args: Sequence[str], *, check: bool = True, timeout: Optional[float] = None,
            input_data: Optional[bytes] = None, capture: bool = True,
            extra_env: Optional[dict] = None) -> subprocess.CompletedProcess:
        cmd = self.base() + [str(a) for a in args]
        env = None
        if extra_env:
            env = dict(os.environ)
            env.update({str(k): str(v) for k, v in extra_env.items()})
        # uDocker refuses to run as root by default; make sure the child sees a
        # consistent HOME so its repository location matches our expectations.
        try:
            p = subprocess.run(
                cmd,
                input=input_data,
                stdout=subprocess.PIPE if capture else None,
                stderr=subprocess.PIPE,
                timeout=timeout,
                env=env,
            )
        except FileNotFoundError as exc:
            raise util.AppError(f"udocker executable not found: {cmd[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise util.AppError(f"udocker command timed out after {timeout}s: {' '.join(args[:3])}") from exc
        if check and p.returncode != 0:
            detail = (p.stderr or b"").decode(errors="replace").strip()
            raise util.AppError(
                f"udocker command failed (exit {p.returncode}): udocker {' '.join(args[:4])}"
                + (f"\n{detail[-3000:]}" if detail else "")
            )
        return p

    def text(self, args: Sequence[str], **kw) -> str:
        return self.run(args, **kw).stdout.decode(errors="replace")

    def version(self) -> str:
        out = self.text(["version"], timeout=60)
        for line in out.splitlines():
            if line.strip().startswith("version:"):
                return line.split(":", 1)[1].strip()
        return out.strip().splitlines()[0] if out.strip() else ""

    # ------------------------------------------------------------------- paths
    def topdir(self) -> str:
        """Repository root (``~/.udocker`` by default)."""
        try:
            out = self.text(["showconf"], timeout=60)
        except util.AppError:
            out = ""
        for line in out.splitlines():
            if line.strip().startswith("topdir"):
                value = line.split("=", 1)[-1].strip()
                if value:
                    return os.path.expanduser(value)
        return os.path.expanduser("~/.udocker")

    def containers_dir(self) -> str:
        return os.path.join(self.topdir(), "containers")

    def layers_dir(self) -> str:
        return os.path.join(self.topdir(), "layers")

    def repos_dir(self) -> str:
        return os.path.join(self.topdir(), "repos")

    # ----------------------------------------------------------------- listing
    def ps(self) -> list[dict[str, Any]]:
        """Parse ``udocker ps -m`` into container records."""
        p = self.run(["ps", "-m"], check=False, timeout=120)
        out = p.stdout.decode(errors="replace")
        records: list[dict[str, Any]] = []
        for line in out.splitlines()[1:]:
            line = line.rstrip()
            if not line.strip():
                continue
            record = _parse_ps_line(line)
            if record:
                records.append(record)
        if records:
            return records
        return self._scan_containers_dir()

    def _scan_containers_dir(self) -> list[dict[str, Any]]:
        """Fallback listing that reads the local repository layout."""
        cdir = self.containers_dir()
        records = []
        if not os.path.isdir(cdir):
            return records
        names_by_id: dict[str, list[str]] = {}
        for entry in os.listdir(cdir):
            full = os.path.join(cdir, entry)
            if os.path.islink(full):
                names_by_id.setdefault(os.path.basename(os.readlink(full)), []).append(entry)
        for entry in os.listdir(cdir):
            full = os.path.join(cdir, entry)
            if not os.path.isdir(full) or os.path.islink(full):
                continue
            image = ""
            imagerepo_file = os.path.join(full, "imagerepo.name")
            if os.path.isfile(imagerepo_file):
                try:
                    image = open(imagerepo_file, "r", encoding="utf-8", errors="replace").read().strip()
                except OSError:
                    image = ""
            records.append({
                "id": entry,
                "names": sorted(names_by_id.get(entry, [])),
                "image": image,
                "mode": "",
            })
        return sorted(records, key=lambda r: (r["names"] or [r["id"]])[0])

    def images(self) -> list[str]:
        p = self.run(["images"], check=False, timeout=120)
        out = p.stdout.decode(errors="replace")
        images = []
        for line in out.splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            # "<repo:tag>    ." or "    P"
            parts = line.split()
            if parts:
                images.append(parts[0])
        return sorted(set(images))

    # --------------------------------------------------------------- inspect
    def container_root(self, name_or_id: str) -> Optional[str]:
        """Return the container ROOT directory, or None if not found."""
        p = self.run(["inspect", "-p", name_or_id], check=False, timeout=120)
        if p.returncode != 0:
            return None
        path = p.stdout.decode(errors="replace").strip().splitlines()
        if not path:
            return None
        root = path[-1].strip()
        if not root or not os.path.isdir(root):
            return None
        return root

    def container_dir(self, name_or_id: str) -> Optional[str]:
        root = self.container_root(name_or_id)
        if not root:
            return None
        return os.path.dirname(root)

    def inspect_json(self, name_or_id: str) -> Optional[dict[str, Any]]:
        p = self.run(["inspect", name_or_id], check=False, timeout=120)
        if p.returncode != 0:
            return None
        out = p.stdout.decode(errors="replace").strip()
        if not out:
            return None
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def image_inspect_json(self, repo_tag: str) -> Optional[dict[str, Any]]:
        return self.inspect_json(repo_tag)

    def container_names(self, record: dict[str, Any]) -> list[str]:
        return list(record.get("names") or [])

    def container_meta(self, container_dir: str) -> dict[str, Any]:
        path = os.path.join(container_dir, "container.json")
        if not os.path.isfile(path):
            return {}
        try:
            return util.read_json(path)
        except Exception:
            return {}


def _looks_like_python_script(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            first = fh.readline(256)
        return first.startswith(b"#!") and b"python" in first
    except OSError:
        return False


_PS_RE = re.compile(
    r"^(?P<id>[0-9A-Za-z][0-9A-Za-z._-]{5,})\s+"
    r"(?P<protected>\S)\s+"
    r"(?P<writable>\S)\s+"
    r"(?P<mode>\S+)\s+"
    r"(?P<names>\[[^\]]*\]|[0-9A-Za-z._-]+)\s+"
    r"(?P<image>\S+)\s*$"
)


def _parse_ps_line(line: str) -> Optional[dict[str, Any]]:
    match = _PS_RE.match(line)
    if not match:
        return None
    names_raw = match.group("names")
    names: list[str] = []
    if names_raw.startswith("["):
        try:
            value = ast.literal_eval(names_raw)
            if isinstance(value, (list, tuple)):
                names = [str(x) for x in value]
            elif isinstance(value, str):
                names = [value]
        except (ValueError, SyntaxError):
            names = []
    else:
        names = [names_raw]
    image = match.group("image")
    if image == "-" or image == "":
        image = ""
    return {
        "id": match.group("id"),
        "protected": match.group("protected") == "P",
        "writable": match.group("writable"),
        "mode": match.group("mode"),
        "names": names,
        "image": image,
    }
