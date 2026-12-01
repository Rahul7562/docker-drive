"""Container runtime detection and manager selection.

Rules implemented here (per the project requirements):

* Docker is preferred when Docker Engine is installed, accessible and
  operational (``docker info`` succeeds).
* uDocker is used when Docker is unavailable but uDocker is operational.
* If neither is operational a single clear error reports why each one failed.
* A forced preference (config or ``DOCKER_DRIVE_RUNTIME``) never falls back
  silently.
* The runtime is chosen once per command.  It is never switched after a
  partially completed operation; a runtime that disappears mid-command is a
  hard failure, not a fallback.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from typing import Any, Optional

from . import util
from .docker_manager import DockerManager
from .udocker_manager import UdockerManager

PREFERENCES = ("auto", "docker", "udocker")
ENV_PREFERENCE = "DOCKER_DRIVE_RUNTIME"


@dataclass
class RuntimeProbe:
    name: str
    available: bool
    version: str = ""
    detail: str = ""

    def describe(self) -> str:
        state = "available" if self.available else "unavailable"
        extra = f" ({self.version})" if self.version else ""
        reason = f": {self.detail}" if self.detail and not self.available else ""
        return f"{self.name}: {state}{extra}{reason}"


@dataclass
class RuntimeSession:
    name: str
    manager: Any
    probes: list[RuntimeProbe] = field(default_factory=list)
    forced: bool = False

    def label(self) -> str:
        try:
            return self.manager.runtime_label()
        except Exception:
            return self.name

    def probe_report(self) -> str:
        return "; ".join(p.describe() for p in self.probes)

    def manifest_block(self) -> dict[str, Any]:
        return {
            "runtime": self.name,
            "runtime_label": self.label(),
            "detected": [{"name": p.name, "available": p.available, "version": p.version}
                         for p in self.probes],
            "forced": self.forced,
        }


def _resolve_docker_bin(config) -> str:
    return (os.environ.get("DOCKER_DRIVE_DOCKER")
            or str(config.runtime.get("docker_bin") or "")
            or getattr(config, "docker_bin", "docker")
            or "docker")


def probe_docker(config) -> RuntimeProbe:
    binary = _resolve_docker_bin(config)
    which = util.which(binary) if os.sep not in binary else (binary if os.path.exists(binary) else None)
    if not which:
        return RuntimeProbe("docker", False, detail="executable not found "
                                                      f"({binary!r}); install Docker or fix PATH")
    timeout = float(config.runtime.get("detect_timeout_seconds") or 20)
    try:
        p = subprocess.run(
            [which, "info", "--format", "{{.ServerVersion}}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return RuntimeProbe("docker", False, detail=f"'docker info' timed out after {timeout:g}s")
    except OSError as exc:
        return RuntimeProbe("docker", False, detail=f"cannot execute {which!r}: {exc}")
    if p.returncode != 0:
        detail = p.stderr.decode(errors="replace").strip().splitlines()
        reason = detail[-1] if detail else f"exit {p.returncode}"
        return RuntimeProbe("docker", False, detail=f"daemon not reachable ({reason})")
    return RuntimeProbe("docker", True, version=p.stdout.decode().strip())


def probe_udocker(config) -> RuntimeProbe:
    from .udocker_cli import UdockerCLI
    cli = UdockerCLI(config)
    try:
        base = cli.base()
    except util.AppError as exc:
        return RuntimeProbe("udocker", False, detail=str(exc.message))
    timeout = float(config.runtime.get("detect_timeout_seconds") or 20)
    try:
        p = subprocess.run(base + ["version"], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        return RuntimeProbe("udocker", False, detail=f"'udocker version' timed out after {timeout:g}s")
    except OSError as exc:
        return RuntimeProbe("udocker", False, detail=f"cannot execute {base[0]!r}: {exc}")
    if p.returncode != 0:
        return RuntimeProbe("udocker", False,
                            detail=(p.stderr.decode(errors="replace").strip() or f"exit {p.returncode}"))
    version = ""
    for line in p.stdout.decode(errors="replace").splitlines():
        if line.strip().startswith("version:"):
            version = line.split(":", 1)[1].strip()
            break
    # A usable repository is part of being operational for our operations.
    try:
        ps = subprocess.run(base + ["ps"], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout)
        if ps.returncode != 0:
            detail = ps.stderr.decode(errors="replace").strip() or f"exit {ps.returncode}"
            return RuntimeProbe("udocker", False, version=version,
                                detail=f"repository not usable ({detail})")
    except Exception as exc:
        return RuntimeProbe("udocker", False, version=version, detail=f"repository check failed: {exc}")
    return RuntimeProbe("udocker", True, version=version)


def _preference(config, override: Optional[str] = None) -> tuple[str, bool]:
    value = (override or os.environ.get(ENV_PREFERENCE)
             or str(config.runtime.get("preference") or "auto")).strip().lower()
    if value not in PREFERENCES:
        raise util.UsageError(
            f"invalid runtime preference {value!r}",
            "Use one of: auto, docker, udocker (config runtime.preference or DOCKER_DRIVE_RUNTIME).",
        )
    forced = value != "auto"
    return value, forced


def detect_runtime(config, *, preference: Optional[str] = None,
                   require: bool = True) -> Optional[RuntimeSession]:
    """Detect and select the container runtime once for this command."""
    pref, forced = _preference(config, preference)

    docker_probe: Optional[RuntimeProbe] = None
    udocker_probe: Optional[RuntimeProbe] = None

    if pref in ("auto", "docker"):
        docker_probe = probe_docker(config)
    if pref in ("auto", "udocker"):
        # Only probe uDocker when it could actually be selected; probing is
        # cheap, but this keeps Docker-only hosts from touching ~/.udocker.
        if pref == "udocker" or docker_probe is None or not docker_probe.available:
            udocker_probe = probe_udocker(config)

    probes = [p for p in (docker_probe, udocker_probe) if p is not None]

    if pref == "docker":
        if docker_probe and docker_probe.available:
            return RuntimeSession("docker", DockerManager(config), [docker_probe], forced=True)
        detail = docker_probe.describe() if docker_probe else "docker: not probed"
        if require:
            raise util.AppError(
                f"Docker was explicitly requested but is not operational ({detail})",
                hint="Docker is prioritized automatically when configured with runtime.preference=auto; "
                     "fix Docker, or set runtime.preference=udocker explicitly.",
            )
        return None

    if pref == "udocker":
        if udocker_probe and udocker_probe.available:
            return RuntimeSession("udocker", UdockerManager(config), [udocker_probe], forced=True)
        detail = udocker_probe.describe() if udocker_probe else "udocker: not probed"
        if require:
            raise util.AppError(
                f"uDocker was explicitly requested but is not operational ({detail})",
                hint="Install udocker (https://github.com/indigo-dc/udocker) or set "
                     "runtime.udocker_bin, or use runtime.preference=auto.",
            )
        return None

    # auto
    if docker_probe and docker_probe.available:
        return RuntimeSession("docker", DockerManager(config), probes, forced=False)
    if udocker_probe and udocker_probe.available:
        return RuntimeSession("udocker", UdockerManager(config), probes, forced=False)
    if require:
        lines = "\n  ".join(p.describe() for p in probes) or "no runtime probed"
        raise util.AppError(
            "no usable container runtime found:\n  " + lines,
            hint="Install and start Docker Engine, or install uDocker for rootless operation "
                 "(restricted environments such as Kaggle).",
        )
    return None


def runtime_name(config, *, preference: Optional[str] = None) -> Optional[str]:
    session = detect_runtime(config, preference=preference, require=False)
    return session.name if session else None
