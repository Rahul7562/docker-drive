"""`dpull` orchestration: resolve, verify, stream-restore and start.

Works with both container runtimes:

* Docker: stream the image into ``docker load`` and recreate the container
  with ``docker create`` + ``docker start`` (unchanged behaviour).
* uDocker: stream the archive through a transcoder into ``udocker load``,
  extract volumes/binds, create the container and (by default) start it
  detached, exactly like ``docker start`` would.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import time
from typing import Any, Optional

from . import util
from . import stream
from .rclone_manager import RcloneManager
from . import runtime as runtime_mod
from .version_manager import CloudStore, manifest_artifacts, parse_pull_target


def _instance_name(config, env: str, ref: str) -> str:
    return f"{env}{config.restore.get('instance_separator', '--')}{ref}"


def _udocker_safe_name(instance: str) -> str:
    """uDocker name aliases reject '/', '.', spaces and brackets.

    Keep the same name when possible; otherwise replace forbidden characters
    and append a short hash so two different versions can never collide
    (e.g. ``0.0.1`` and ``0_0_1``).
    """
    invalid = set("/ .[]")
    if not any(ch in instance for ch in invalid):
        return instance
    sanitized = "".join("_" if ch in invalid else ch for ch in instance)
    return f"{sanitized}-{hashlib.sha1(instance.encode()).hexdigest()[:6]}"


def _container_name(config, runtime_name: str, instance: str) -> str:
    if runtime_name == "docker":
        return instance
    return _udocker_safe_name(instance)


def _parse_port_override(spec: str) -> dict[str, Any]:
    proto = "tcp"
    if "/" in spec:
        spec, proto = spec.rsplit("/", 1)
        proto = proto.lower()
    if proto not in ("tcp", "udp", "sctp"):
        raise util.UsageError(f"invalid protocol in --port: {proto!r}")
    parts = spec.split(":")
    if len(parts) == 2:
        host_ip, host_port_s, container_port_s = "", parts[0], parts[1]
    elif len(parts) == 3:
        host_ip, host_port_s, container_port_s = parts
    else:
        raise util.UsageError(
            f"invalid --port value {spec!r}",
            "Use HOST_PORT:CONTAINER_PORT[/proto] or HOST_IP:HOST_PORT:CONTAINER_PORT[/proto].",
        )
    try:
        host_port = int(host_port_s)
        container_port = int(container_port_s)
    except ValueError as exc:
        raise util.UsageError(f"invalid --port value {spec!r}") from exc
    if not 1 <= host_port <= 65535 or not 1 <= container_port <= 65535:
        raise util.UsageError(f"port out of range in --port {spec!r}")
    return {
        "host_ip": host_ip, "host_port": host_port,
        "container_port": container_port, "proto": proto,
    }


def _port_mappings(config, host_config: dict[str, Any], container_config: dict[str, Any]) -> list[dict[str, Any]]:
    mappings: list[dict[str, Any]] = []
    bindings = (host_config or {}).get("PortBindings") or {}
    for cport, binds in bindings.items():
        port_s, _, proto = cport.partition("/")
        proto = proto or "tcp"
        if not binds:
            mappings.append({"container_port": int(port_s), "host_ip": "", "host_port": 0, "proto": proto})
            continue
        for b in binds:
            mappings.append({
                "container_port": int(port_s),
                "host_ip": b.get("HostIp") or "",
                "host_port": int(b["HostPort"]) if b.get("HostPort") else 0,
                "proto": proto,
            })
    return mappings


def _apply_port_overrides(mappings: list[dict[str, Any]], specs: list[str]) -> list[dict[str, Any]]:
    overrides = [_parse_port_override(s) for s in specs]
    for ov in overrides:
        matches = [m for m in mappings if m["container_port"] == ov["container_port"] and m["proto"] == ov["proto"]]
        if not matches:
            raise util.UsageError(
                f"no original mapping for container port {ov['container_port']}/{ov['proto']}; cannot apply --port"
            )
        for m in matches:
            m["host_ip"] = ov["host_ip"]
            m["host_port"] = ov["host_port"]
    return mappings


def _resolve_port_conflicts(config, docker, mappings: list[dict[str, Any]], *,
                            auto_remap: bool) -> list[dict[str, Any]]:
    used = set()
    conflicts: list[str] = []
    running = docker.published_ports()
    for m in mappings:
        key = (m["host_ip"] or "0.0.0.0", m["host_port"], m["proto"])
        if m["host_port"] == 0:
            continue
        for r in running:
            if r["host_port"] == m["host_port"] and r["proto"] == m["proto"]:
                if not r["host_ip"] or not m["host_ip"] or r["host_ip"] == m["host_ip"] or "0.0.0.0" in (r["host_ip"], m["host_ip"]):
                    conflicts.append(
                        f"host port {m['host_ip'] or '*'}:{m['host_port']}/{m['proto']} is published by container {r['container']}"
                    )
        if key in used:
            conflicts.append(f"host port {m['host_ip'] or '*'}:{m['host_port']}/{m['proto']} is requested twice")
        used.add(key)
        if not docker.host_port_free(m["host_ip"], m["host_port"], m["proto"]):
            conflicts.append(f"host port {m['host_ip'] or '*'}:{m['host_port']}/{m['proto']} is already in use on the host")
    unique = sorted(set(conflicts))
    if not unique:
        return mappings
    auto = auto_remap or str(config.restore.get("port_conflict", "fail")).lower() == "auto"
    if not auto:
        raise util.ConflictError(
            "port conflict(s) detected:\n  " + "\n  ".join(unique),
            "Publish different ports with --port HOST:CONTAINER, or use --auto-remap-ports explicitly.",
        )
    print("  Port conflict(s) detected; explicit automatic remapping is enabled:")
    for msg in unique:
        print(f"    - {msg}")
    for m in mappings:
        if m["host_port"] == 0:
            continue
        if not docker.host_port_free(m["host_ip"], m["host_port"], m["proto"]):
            new_port = docker.find_free_port(m["host_ip"], m["proto"])
            print(f"    remap {m['host_ip'] or '*'}:{m['host_port']}/{m['proto']} -> {new_port}")
            m["host_port"] = new_port
    return mappings


def _port_arg(m: dict[str, Any]) -> str:
    ip = (m["host_ip"] + ":") if m["host_ip"] else ""
    return f"{ip}{m['host_port']}:{m['container_port']}/{m['proto']}"


def _check_dangerous(config, host: dict[str, Any], container_config: dict[str, Any], args) -> list[str]:
    warnings = []
    privileged = bool(host.get("Privileged"))
    devices = host.get("Devices") or []
    caps = [str(c).upper() for c in (host.get("CapAdd") or [])]
    dangerous_caps = {"SYS_ADMIN", "SYS_PTRACE", "SYS_MODULE", "DAC_READ_SEARCH", "ALL"}
    security = [str(s).lower() for s in (host.get("SecurityOpt") or [])]
    dangerous_security = [s for s in security if "unconfined" in s or s in ("label=disable", "no-new-privileges=false")]
    allow_priv = getattr(args, "allow_privileged", False)
    allow_dev = getattr(args, "allow_devices", False)
    if privileged and not allow_priv:
        raise util.UsageError(
            "backup container was privileged; refusing to restore automatically",
            "Re-run with --allow-privileged only after reviewing the configuration.",
        )
    if devices and not allow_dev:
        raise util.UsageError(
            "backup container has device mappings; refusing to restore automatically",
            "Re-run with --allow-devices only after reviewing the configuration.",
        )
    if any(c in dangerous_caps for c in caps) and not allow_priv:
        raise util.UsageError(
            "backup container requests dangerous capabilities: " + ", ".join(caps),
            "Re-run with --allow-privileged only after reviewing the configuration.",
        )
    if dangerous_security and not allow_priv:
        raise util.UsageError(
            "backup container requests weak security options: " + ", ".join(dangerous_security),
            "Re-run with --allow-privileged only after reviewing the configuration.",
        )
    for key, label in (("PidMode", "PID"), ("IpcMode", "IPC"), ("UsernsMode", "user"), ("CgroupnsMode", "cgroup")):
        if str(host.get(key) or "") == "host":
            raise util.UsageError(
                f"backup container uses the host {label} namespace, which is not supported by dpull",
                "Start from a container without host namespace sharing.",
            )
    if str(host.get("NetworkMode") or "") in ("host", "none") or str(host.get("NetworkMode") or "").startswith("container:"):
        warnings.append(f"original network mode {host.get('NetworkMode')!r} replaced by an isolated per-instance bridge network")
    if host.get("AutoRemove"):
        warnings.append("AutoRemove (--rm) from the original container is not reproduced")
    if host.get("VolumesFrom"):
        warnings.append("VolumesFrom from the original container is not reproduced")
    return warnings


def _udocker_limitations(host: dict[str, Any], cfg: dict[str, Any],
                         mappings: list[dict[str, Any]]) -> list[str]:
    """Explicitly list configuration uDocker cannot reproduce."""
    out: list[str] = []
    if host.get("Privileged"):
        out.append("privileged mode")
    if host.get("Devices"):
        out.append(f"device mappings ({len(host['Devices'])})")
    if host.get("CapAdd"):
        out.append("added capabilities: " + ", ".join(str(c) for c in host["CapAdd"]))
    if host.get("SecurityOpt"):
        out.append("security options: " + ", ".join(str(s) for s in host["SecurityOpt"]))
    for key, label in (("PidMode", "host PID namespace"), ("IpcMode", "host IPC namespace"),
                       ("UsernsMode", "user namespace"), ("CgroupnsMode", "cgroup namespace")):
        if host.get(key):
            out.append(label)
    for key, label in (("Memory", "memory limit"), ("MemorySwap", "memory+swap limit"),
                       ("MemoryReservation", "memory reservation"), ("NanoCpus", "CPU limit"),
                       ("CpuShares", "CPU shares"), ("CpuQuota", "CPU quota"),
                       ("CpusetCpus", "CPU set"), ("CpusetMems", "memory node set"),
                       ("PidsLimit", "PID limit"), ("ShmSize", "shared memory size"),
                       ("Ulimits", "ulimits")):
        if host.get(key):
            out.append(label)
    restart = (host.get("RestartPolicy") or {}).get("Name")
    if restart and restart != "no":
        out.append(f"restart policy {restart!r}")
    if host.get("ReadonlyRootfs"):
        out.append("read-only root filesystem")
    if host.get("LogConfig"):
        out.append("logging configuration")
    if cfg.get("Healthcheck") and (cfg["Healthcheck"].get("Test") or []) != ["NONE"]:
        out.append("health check")
    if cfg.get("Hostname"):
        out.append("custom hostname")
    if cfg.get("Domainname"):
        out.append("domain name")
    if cfg.get("Tty") or cfg.get("OpenStdin"):
        out.append("TTY/interactive flags (uDocker attaches the terminal it is run from)")
    if mappings and any(m["host_port"] for m in mappings):
        out.append("port publication only works in uDocker Pn execution modes")
    ro = [m for m in (cfg.get("_mount_readonly") or [])]
    if ro:
        out.append("read-only bind mounts: " + ", ".join(ro))
    return out


def _compose_file(instance: str, manifest: dict[str, Any], ccfg: dict[str, Any], host: dict[str, Any],
                  mappings: list[dict[str, Any]], volume_map: dict[str, str], bind_map: dict[str, str],
                  network: str, instance_dir: str) -> str:
    cfg = ccfg.get("config") or {}
    labels = {k: v for k, v in (cfg.get("Labels") or {}).items() if not k.startswith("com.docker.compose.")}
    labels.update({
        "com.docker-drive.managed": "true",
        "com.docker-drive.environment": manifest["environment"],
        "com.docker-drive.version": manifest["version"],
        "com.docker-drive.instance": instance,
    })
    q = json.dumps
    lines = [
        "# Generated by docker-drive. The container is already created;",
        "# this file documents an equivalent Compose definition.",
        "services:",
        f"  {instance}:",
        f"    image: {q(manifest['image']['local_ref'])}",
        f"    container_name: {q(instance)}",
    ]
    if cfg.get("Hostname"):
        lines.append(f"    hostname: {q(cfg['Hostname'])}")
    if cfg.get("User"):
        lines.append(f"    user: {q(cfg['User'])}")
    if cfg.get("WorkingDir"):
        lines.append(f"    working_dir: {q(cfg['WorkingDir'])}")
    if cfg.get("Entrypoint"):
        lines.append(f"    entrypoint: {q(cfg['Entrypoint'])}")
    if cfg.get("Cmd") is not None:
        lines.append(f"    command: {q(cfg['Cmd'])}")
    if cfg.get("Tty"):
        lines.append("    tty: true")
    if cfg.get("OpenStdin"):
        lines.append("    stdin_open: true")
    env = cfg.get("Env") or []
    if env:
        lines.append("    environment:")
        for item in env:
            lines.append(f"      - {q(item)}")
    if mappings:
        lines.append("    ports:")
        for m in mappings:
            lines.append(f"      - {q(_port_arg(m))}")
    if cfg.get("ExposedPorts"):
        lines.append("    expose:")
        for p in cfg["ExposedPorts"]:
            lines.append(f"      - {q(p)}")
    mounts = []
    for m in manifest.get("mounts") or []:
        if m["type"] == "volume":
            src = volume_map[m["name"]]
            mounts.append(f"{src}:{m['destination']}" + (":ro" if m["read_only"] else ""))
        else:
            src = bind_map[m["restore_path"]]
            mounts.append(f"{src}:{m['destination']}" + (":ro" if m["read_only"] else ""))
    if mounts:
        lines.append("    volumes:")
        for item in mounts:
            lines.append(f"      - {q(item)}")
    if labels:
        lines.append("    labels:")
        for k, v in labels.items():
            lines.append(f"      {q(k)}: {q(v)}")
    restart = (host.get("RestartPolicy") or {}).get("Name")
    if restart and restart != "no":
        lines.append(f"    restart: {q(restart)}")
    shm = host.get("ShmSize")
    if shm:
        lines.append(f"    shm_size: {shm}")
    if host.get("Memory"):
        lines.append(f"    mem_limit: {host['Memory']}")
    if host.get("NanoCpus"):
        lines.append(f"    cpus: {host['NanoCpus'] / 1e9}")
    if host.get("CapAdd"):
        lines.append("    cap_add:")
        for c in host["CapAdd"]:
            lines.append(f"      - {q(c)}")
    if host.get("CapDrop"):
        lines.append("    cap_drop:")
        for c in host["CapDrop"]:
            lines.append(f"      - {q(c)}")
    if host.get("SecurityOpt"):
        lines.append("    security_opt:")
        for s in host["SecurityOpt"]:
            lines.append(f"      - {q(s)}")
    if host.get("Devices"):
        lines.append("    devices:")
        for d in host["Devices"]:
            lines.append(f"      - {q(d.get('PathOnHost','') + ':' + d.get('PathInContainer','') + ':' + d.get('CgroupPermissions',''))}")
    if host.get("ReadonlyRootfs"):
        lines.append("    read_only: true")
    if host.get("Privileged"):
        lines.append("    privileged: true")
    hc = cfg.get("Healthcheck") or {}
    if hc and hc.get("Test") and hc["Test"] != ["NONE"]:
        lines.append("    healthcheck:")
        lines.append(f"      test: {q(hc['Test'])}")
        for key, ck in (("interval", "Interval"), ("timeout", "Timeout"), ("start_period", "StartPeriod")):
            if hc.get(ck):
                lines.append(f"      {key}: {q(_ns_duration(hc[ck]))}")
        if hc.get("Retries"):
            lines.append(f"      retries: {int(hc['Retries'])}")
    lines.append("    networks:")
    lines.append(f"      - {q('docker-drive')}")
    lines.append("networks:")
    lines.append("  docker-drive:")
    lines.append("    external: true")
    lines.append(f"    name: {q(network)}")
    if volume_map:
        lines.append("volumes:")
        for v in volume_map.values():
            lines.append(f"  {q(v)}:")
            lines.append("    external: true")
    return "\n".join(lines) + "\n"


def _ns_duration(ns: int | str | None) -> str:
    try:
        sec = float(ns) / 1e9
    except Exception:
        return "0s"
    if sec <= 0:
        return "0s"
    if sec == int(sec):
        return f"{int(sec)}s"
    return f"{sec:g}s"


def _build_create_args(config, instance: str, image_ref: str, manifest: dict[str, Any], ccfg: dict[str, Any],
                       mappings: list[dict[str, Any]], volume_map: dict[str, str], bind_map: dict[str, str],
                       network: str, instance_dir: str, hostname: str, manifest_sha: str) -> list[str]:
    cfg = ccfg.get("config") or {}
    host = ccfg.get("host_config") or {}
    args: list[str] = ["--name", instance]
    args.extend(["--hostname", hostname])
    if cfg.get("User"):
        args.extend(["--user", str(cfg["User"])])
    if cfg.get("WorkingDir"):
        args.extend(["--workdir", str(cfg["WorkingDir"])])
    for item in cfg.get("Env") or []:
        args.extend(["--env", str(item)])
    labels = {k: v for k, v in (cfg.get("Labels") or {}).items() if not k.startswith("com.docker.compose.")}
    labels.update({
        "com.docker-drive.managed": "true",
        "com.docker-drive.environment": manifest["environment"],
        "com.docker-drive.version": manifest["version"],
        "com.docker-drive.instance": instance,
        "com.docker-drive.manifest-sha256": manifest_sha,
    })
    for k, v in labels.items():
        args.extend(["--label", f"{k}={v}"])
    if cfg.get("Tty"):
        args.append("--tty")
    if cfg.get("OpenStdin"):
        args.append("--interactive")
    for m in mappings:
        if m["host_port"]:
            args.extend(["--publish", _port_arg(m)])
        else:
            args.extend(["--publish", f"{m['container_port']}/{m['proto']}"])
    for p in (cfg.get("ExposedPorts") or {}):
        args.extend(["--expose", str(p)])
    restart = (host.get("RestartPolicy") or {}).get("Name") or "no"
    if restart != "no":
        retries = int((host.get("RestartPolicy") or {}).get("MaximumRetryCount") or 0)
        args.extend(["--restart", f"{restart}:{retries}" if retries and restart == "on-failure" else restart])
    hc = cfg.get("Healthcheck") or {}
    test = hc.get("Test") or []
    # Exec-form healthchecks (CMD) are preserved exactly by the committed image
    # config; Docker's CLI can only express CMD-SHELL.  Shell-form checks are
    # re-applied explicitly.
    if test == ["NONE"]:
        args.append("--no-healthcheck")
    elif isinstance(test, list) and test and test[0] == "CMD-SHELL" and len(test) > 1:
        args.extend(["--health-cmd", " ".join(str(x) for x in test[1:])])
        for flag, key in (("--health-interval", "Interval"), ("--health-timeout", "Timeout"), ("--health-start-period", "StartPeriod")):
            if hc.get(key):
                args.extend([flag, _ns_duration(hc[key])])
        if hc.get("Retries"):
            args.extend(["--health-retries", str(int(hc["Retries"]))])
    if host.get("ShmSize"):
        args.extend(["--shm-size", str(int(host["ShmSize"]))])
    if host.get("Memory"):
        args.extend(["--memory", str(int(host["Memory"]))])
    if host.get("MemorySwap") and int(host["MemorySwap"]) > 0:
        args.extend(["--memory-swap", str(int(host["MemorySwap"]))])
    if host.get("MemoryReservation"):
        args.extend(["--memory-reservation", str(int(host["MemoryReservation"]))])
    if host.get("NanoCpus"):
        args.extend(["--cpus", f"{int(host['NanoCpus']) / 1e9:g}"])
    if host.get("CpuShares"):
        args.extend(["--cpu-shares", str(int(host["CpuShares"]))])
    if host.get("CpuQuota"):
        args.extend(["--cpu-quota", str(int(host["CpuQuota"]))])
    if host.get("CpusetCpus"):
        args.extend(["--cpuset-cpus", str(host["CpusetCpus"])])
    if host.get("CpusetMems"):
        args.extend(["--cpuset-mems", str(host["CpusetMems"])])
    if host.get("PidsLimit"):
        args.extend(["--pids-limit", str(int(host["PidsLimit"]))])
    for u in host.get("Ulimits") or []:
        args.extend(["--ulimit", f"{u.get('Name')}={u.get('Soft')}:{u.get('Hard')}"])
    if host.get("ReadonlyRootfs"):
        args.append("--read-only")
    if host.get("Privileged"):
        args.append("--privileged")
    for c in host.get("CapAdd") or []:
        args.extend(["--cap-add", str(c)])
    for c in host.get("CapDrop") or []:
        args.extend(["--cap-drop", str(c)])
    for s in host.get("SecurityOpt") or []:
        args.extend(["--security-opt", str(s)])
    for d in host.get("Devices") or []:
        args.extend(["--device", f"{d.get('PathOnHost')}:{d.get('PathInContainer')}:{d.get('CgroupPermissions','rwm')}"])
    for dns in host.get("Dns") or []:
        args.extend(["--dns", str(dns)])
    for opt in host.get("DnsOptions") or []:
        args.extend(["--dns-option", str(opt)])
    for s in host.get("DnsSearch") or []:
        args.extend(["--dns-search", str(s)])
    for h in host.get("ExtraHosts") or []:
        args.extend(["--add-host", str(h)])
    for g in host.get("GroupAdd") or []:
        args.extend(["--group-add", str(g)])
    if host.get("Init"):
        args.append("--init")
    if host.get("OomScoreAdj") is not None and int(host.get("OomScoreAdj") or 0) != 0:
        args.extend(["--oom-score-adj", str(int(host["OomScoreAdj"]))])
    logcfg = host.get("LogConfig") or {}
    if logcfg.get("Type") and logcfg.get("Type") not in ("", "json-file"):
        args.extend(["--log-driver", str(logcfg["Type"])])
        for k, v in (logcfg.get("Config") or {}).items():
            args.extend(["--log-opt", f"{k}={v}"])
    args.extend(["--network", network, "--network-alias", instance])
    for m in manifest.get("mounts") or []:
        if m["type"] == "volume":
            src = volume_map[m["name"]]
        else:
            src = bind_map[m["restore_path"]]
        if ":" in src or ":" in m["destination"]:
            raise util.UsageError(f"paths containing ':' are not supported for bind/volume mapping: {src}")
        args.extend(["-v", f"{src}:{m['destination']}" + (":ro" if m["read_only"] else "")])
    args.append(image_ref)
    cmd = cfg.get("Cmd")
    if cmd:
        args.extend([str(x) for x in cmd])
    return args


def _udocker_run_spec(manifest: dict[str, Any], ccfg: dict[str, Any], mappings: list[dict[str, Any]],
                      volume_map: dict[str, str], bind_map: dict[str, str],
                      image_env: list[str], instance_dir: str) -> dict[str, Any]:
    cfg = ccfg.get("config") or {}
    mounts = []
    read_only = []
    for m in manifest.get("mounts") or []:
        if m["type"] == "volume":
            # uDocker has no named volumes: the restored volume directory is
            # bind-mounted at the original destination.
            src = util.safe_join(instance_dir, m["restore_path"])
        else:
            src = bind_map[m["restore_path"]]
        if ":" in src or ":" in m["destination"]:
            raise util.UsageError(f"paths containing ':' are not supported by uDocker mounts: {src}")
        mounts.append({
            "source": src,
            "destination": m["destination"],
            "read_only": bool(m["read_only"]),
        })
        if m["read_only"]:
            read_only.append(m["destination"])
    env = []
    known = {str(x) for x in image_env}
    for item in cfg.get("Env") or []:
        if str(item) not in known:
            env.append(str(item))
    return {
        "user": cfg.get("User") or "",
        "workdir": cfg.get("WorkingDir") or "",
        "entrypoint": [str(x) for x in (cfg.get("Entrypoint") or [])],
        "cmd": [str(x) for x in (cfg.get("Cmd") or [])],
        "env": env,
        "mounts": mounts,
        "read_only_mounts": read_only,
        "ports": [{"container_port": m["container_port"], "host_port": m["host_port"],
                   "host_ip": m["host_ip"], "proto": m["proto"]}
                  for m in mappings if m["host_port"]],
    }


def _host_platform(docker, runtime_name: str) -> str:
    def _norm_arch(a: str) -> str:
        a = (a or "").lower()
        return {"x86_64": "amd64", "x86-64": "amd64", "aarch64": "arm64",
                "armv7l": "arm", "armv6l": "arm"}.get(a, a)

    if runtime_name == "docker":
        raw = docker.run(["info", "--format", "{{.OSType}}/{{.Architecture}}"]).stdout.decode().strip()
        try:
            host_os, host_arch = raw.split("/", 1)
            return f"{host_os}/{_norm_arch(host_arch)}"
        except ValueError:
            return raw
    host_os = platform.system().lower() or "linux"
    return f"{host_os}/{_norm_arch(platform.machine())}"


def _verify_loaded_image(docker, ref: str, expected: dict[str, Any],
                         container_cfg: Optional[dict[str, Any]] = None) -> None:
    docker.verify_loaded_image(ref, expected, container_cfg=container_cfg)


def _restore_source_check(path: str, instance_dir: str, expect_dir: bool) -> None:
    if not os.path.exists(path):
        raise util.VerifyError(f"restored path missing: {path}")
    if os.path.islink(path):
        raise util.VerifyError(f"restored mount source is a symlink, refusing unsafe bind: {path}")
    real = os.path.realpath(path)
    if not util.path_is_within(real, instance_dir):
        raise util.VerifyError(f"restored path escapes instance directory: {path}")
    if expect_dir and not os.path.isdir(real):
        raise util.VerifyError(f"expected directory after restore: {path}")
    if not expect_dir and not os.path.isfile(real):
        raise util.VerifyError(f"expected file after restore: {path}")


def _cleanup_failed_restore(config, docker, *, instance_dir: str, container: Optional[str], network: Optional[str],
                            volumes: list[str], loaded_image_ref: Optional[str], image_existed_before: bool,
                            image_id: Optional[str]) -> list[str]:
    failures = []
    if container:
        try:
            if docker.container_exists(container):
                state = docker.container_state(container)
                if state.get("Running"):
                    docker.stop(container, timeout=10)
                docker.remove_container(container)
        except Exception as exc:
            failures.append(f"container: {exc}")
    if network:
        try:
            if docker.network_exists(network) and not docker.network_users(network):
                docker.remove_network(network)
        except Exception as exc:
            failures.append(f"network: {exc}")
    for vol in volumes:
        try:
            if docker.volume_exists(vol) and not docker.volume_users(vol):
                docker.remove_volume(vol)
        except Exception as exc:
            failures.append(f"volume {vol}: {exc}")
    if loaded_image_ref and not image_existed_before:
        try:
            users = docker.image_users(image_id) if image_id else []
            if not users and docker.image_exists(loaded_image_ref):
                docker.remove_image(loaded_image_ref)
        except Exception as exc:
            failures.append(f"image: {exc}")
    if instance_dir and os.path.exists(instance_dir):
        try:
            remote_root = getattr(config, "remote_root", "") or ""
            remote_root_real = os.path.realpath(remote_root) if os.path.isabs(remote_root) else ""
            if remote_root_real and util.paths_overlap(os.path.realpath(instance_dir), remote_root_real):
                raise util.AppError(f"refusing to delete {instance_dir}: overlaps backup storage root {remote_root_real}")
            protected = [
                os.getcwd(), os.path.expanduser("~"), config.data_home,
                remote_root if os.path.isabs(remote_root) else "",
            ]
            docker.remove_tree_as_root(instance_dir, protected_roots=protected)
        except Exception as exc:
            failures.append(f"instance directory: {exc}")
    return failures


def run_pull(args, config) -> int:
    started = time.monotonic()
    env, requested = parse_pull_target(args.target)
    session = runtime_mod.detect_runtime(config, preference=getattr(args, "runtime", None))
    docker = session.manager
    runtime_name = session.name
    execmode_arg = getattr(args, "execmode", None)
    drop_image_arg = bool(getattr(args, "drop_image", False))
    no_drop_image_arg = bool(getattr(args, "no_drop_image", False))
    if drop_image_arg and no_drop_image_arg:
        raise util.UsageError("--drop-image and --no-drop-image cannot be used together")
    if runtime_name == "docker":
        if execmode_arg is not None:
            raise util.UsageError(
                "--execmode is only supported with --runtime udocker",
                "Remove --execmode when restoring with Docker.",
            )
        if drop_image_arg:
            raise util.UsageError(
                "--drop-image is only supported with --runtime udocker",
                "Remove --drop-image when restoring with Docker.",
            )
        execmode_pref: Optional[str] = None
        chosen_execmode_preview: Optional[str] = None
        drop_image_effective = False
    else:
        execmode_pref = execmode_arg or str(config.udocker.get("execmode") or "auto")
        chosen_execmode_preview = docker.resolve_execmode(execmode_pref)
        drop_image_effective = (
            (drop_image_arg or bool(config.udocker.get("drop_image_after_create", False)))
            and not no_drop_image_arg
        )
    rclone = RcloneManager(config)
    cloud = CloudStore(rclone)
    progress = (bool(config.ui.get("progress", True)) and not getattr(args, "no_progress", False)
                and util.is_tty())
    image_ref: Optional[str] = None
    created_container: Optional[str] = None
    created_network: Optional[str] = None
    created_volumes: list[str] = []
    instance_dir: Optional[str] = None
    loaded_image = False
    image_existed_before = False
    image_id: Optional[str] = None
    success = False

    with util.FileLock(config.lock_path(env), timeout=float(getattr(args, "lock_timeout", 60))):
        try:
            util.print_step(1, 7, f"Resolving and validating backup ({session.label()})")
            docker.daemon_ok()
            rclone.check(create_root=False)
            resolved, complete, manifest = cloud.resolve(env, requested)
            version_dir = cloud.version_dir(env, resolved)
            artifacts = manifest_artifacts(manifest)
            manifest_bytes = rclone.read_bytes(version_dir + "/manifest.json", limit=4 * 1024 * 1024)
            manifest_sha = util.sha256_bytes(manifest_bytes)
            if manifest_sha != complete.get("manifest_sha256"):
                raise util.VerifyError("manifest changed between metadata validation and download")
            instance = _instance_name(config, env, requested)
            container = _container_name(config, runtime_name, instance)
            image_ref = str((manifest.get("image") or {}).get("local_ref") or "")
            image_archive = str((manifest.get("image") or {}).get("archive") or "")
            if image_archive not in artifacts:
                raise util.VerifyError("image archive is not listed in the manifest artifacts")
            image_meta = artifacts[image_archive]
            archive_format = str((manifest.get("image") or {}).get("archive_format") or "")
            expected_image = {
                "id": str((manifest.get("image") or {}).get("id") or ""),
                "id_kind": str((manifest.get("image") or {}).get("id_kind") or "strict"),
                "layer_sha256": str((manifest.get("image") or {}).get("layer_sha256") or ""),
                "config_fingerprint": str((manifest.get("image") or {}).get("config_fingerprint") or ""),
            }
            container_cfg_rel = "container-config.json"
            if container_cfg_rel not in artifacts:
                raise util.VerifyError("container configuration artifact is missing from the manifest")
            print(f"  Requested   : {env}:{requested}")
            print(f"  Resolved    : {env}:{resolved}")
            print(f"  Container   : {container}"
                  + (f" (directory {instance})" if container != instance else ""))
            print(f"  Image       : {image_ref}")
            if archive_format:
                print(f"  Image format: {archive_format}")
            source_runtime = str((manifest.get("runtime") or {}).get("runtime") or "")
            if source_runtime and source_runtime != runtime_name:
                print(f"  Source      : created with {source_runtime}; restoring into {runtime_name}")
            recorded_limits = [str(x) for x in (manifest.get("unsupported") or []) if x]
            if recorded_limits:
                print("  Recorded source limitations (not restored):")
                for item in recorded_limits:
                    print(f"    - {item}")

            # Download and verify container config (small metadata).
            cfg_meta = artifacts[container_cfg_rel]
            cfg_bytes = rclone.read_bytes(version_dir + "/" + container_cfg_rel, limit=4 * 1024 * 1024)
            if len(cfg_bytes) != cfg_meta["size"] or util.sha256_bytes(cfg_bytes) != cfg_meta["sha256"]:
                raise util.VerifyError("container-config.json failed SHA-256/size verification")
            try:
                ccfg = json.loads(cfg_bytes)
            except json.JSONDecodeError as exc:
                raise util.VerifyError("container-config.json is not valid JSON") from exc
            ccfg_cfg = ccfg.get("config") or {}
            host = ccfg.get("host_config") or {}
            if runtime_name == "docker":
                warnings = _check_dangerous(config, host, ccfg_cfg, args)
            else:
                warnings = []
                for m in manifest.get("mounts") or []:
                    if m.get("read_only"):
                        ccfg_cfg.setdefault("_mount_readonly", []).append(str(m.get("destination")))
                limitations = _udocker_limitations(host, ccfg_cfg, _port_mappings(config, host, ccfg_cfg))
                if limitations:
                    print("  uDocker limitations (will be reported as NOT restored):")
                    for item in limitations:
                        print(f"    - {item}")
                if ccfg_cfg.get("_mount_readonly"):
                    print("  Warning     : uDocker has no read-only bind flag; these mounts will be read-write: "
                          + ", ".join(ccfg_cfg["_mount_readonly"]))
            if warnings:
                for w in warnings:
                    print(f"  Warning     : {w}")

            # Platform compatibility.
            host_platform = _host_platform(docker, runtime_name)
            backup_platform = str(manifest.get("platform") or "")
            if backup_platform:
                try:
                    b_os, b_arch = backup_platform.split("/", 1)
                    def _norm(a: str) -> str:
                        a = a.lower()
                        return {"x86_64": "amd64", "x86-64": "amd64", "aarch64": "arm64",
                                "armv7l": "arm", "armv6l": "arm"}.get(a, a)
                    backup_platform = f"{b_os}/{_norm(b_arch)}"
                except ValueError:
                    pass
            if backup_platform and backup_platform != host_platform and not getattr(args, "allow_platform_mismatch", False):
                raise util.ConflictError(
                    f"backup platform {backup_platform} differs from host platform {host_platform}",
                    "Use --allow-platform-mismatch only if binfmt/QEMU support is configured.",
                )

            mappings = _port_mappings(config, host, ccfg_cfg)
            mappings = _apply_port_overrides(mappings, getattr(args, "port", None) or [])

            util.print_step(2, 7, "Checking disk space and name conflicts")
            restore = manifest.get("restore") or {}
            image_size = int(restore.get("image_size_bytes") or (manifest.get("image") or {}).get("uncompressed_size") or 0)
            mounts_raw = int(restore.get("mounts_uncompressed_bytes") or 0)
            cwd = os.getcwd()
            free_data = util.disk_usage(cwd).free
            storage_root = docker.storage_root()
            free_storage = util.disk_usage(storage_root).free
            data_needed = mounts_raw + 256 * 1024 * 1024
            if runtime_name == "docker":
                storage_needed = image_size + 512 * 1024 * 1024
            else:
                # uDocker stores the layer archive and extracts a full copy.
                storage_needed = 2 * image_size + 256 * 1024 * 1024
            if free_data < data_needed:
                raise util.SpaceError(
                    f"insufficient space in {cwd}: need ~{util.format_bytes(data_needed)}, have {util.format_bytes(free_data)}"
                )
            if free_storage < storage_needed:
                label = "Docker storage" if runtime_name == "docker" else "uDocker repository"
                raise util.SpaceError(
                    f"insufficient {label} space in {storage_root}: "
                    f"need ~{util.format_bytes(storage_needed)}, have {util.format_bytes(free_storage)}"
                )
            instance_dir = os.path.abspath(os.path.join(cwd, instance))
            if os.path.exists(instance_dir):
                marker_path = os.path.join(instance_dir, ".docker-drive-instance.json")
                stale = {}
                if os.path.isfile(marker_path):
                    with util.suppress(Exception):
                        stale = util.read_json(marker_path) or {}
                interrupted = (stale.get("app_owned") is True
                               and stale.get("install_status") == "incomplete")
                if interrupted and getattr(args, "replace_incomplete", False):
                    if docker.container_exists(container):
                        if runtime_name == "docker":
                            hint = (f"Remove the partial container, its volumes and network first:\n"
                                    f"  docker rm -f {container}\n"
                                    f"  docker volume rm $(docker volume ls -q --filter label={config.label_instance}={container})\n"
                                    f"  docker network rm {container}-net")
                        else:
                            hint = f"Remove the partial container first: udocker rm -f {container}"
                        raise util.ConflictError(
                            f"an interrupted restore left container {container!r}; remove it first",
                            hint,
                        )
                    print(f"  Replacing   : interrupted restore directory {instance_dir}")
                    remote_root = getattr(config, "remote_root", "") or ""
                    remote_root_real = os.path.realpath(remote_root) if os.path.isabs(remote_root) else ""
                    if remote_root_real and util.paths_overlap(os.path.realpath(instance_dir), remote_root_real):
                        raise util.AppError(
                            f"refusing to delete {instance_dir}: overlaps backup storage root {remote_root_real}"
                        )
                    docker.remove_tree_as_root(
                        instance_dir,
                        protected_roots=[
                            cwd, os.path.expanduser("~"), config.data_home,
                            remote_root if os.path.isabs(remote_root) else "",
                        ],
                    )
                else:
                    hint = ("A previous dpull was interrupted; re-run with --replace-incomplete "
                            "to remove the partial restore directory."
                            if interrupted else "Choose another working directory or remove it yourself.")
                    raise util.ConflictError(f"restore directory already exists: {instance_dir}", hint)
            if docker.container_exists(container):
                raise util.ConflictError(f"container already exists: {container}", "Refusing to overwrite an existing container.")
            volumes = {}
            for m in manifest.get("mounts") or []:
                if m["type"] == "volume":
                    vname = f"{instance}-{m['name']}"
                    if docker.volume_exists(vname):
                        raise util.ConflictError(f"volume already exists: {vname}")
                    volumes[m["name"]] = vname
            network = f"{instance}-net"
            if runtime_name == "docker" and docker.network_exists(network):
                raise util.ConflictError(f"network already exists: {network}")
            mappings = _resolve_port_conflicts(
                config, docker, mappings,
                auto_remap=bool(getattr(args, "auto_remap_ports", False)),
            )
            print(f"  Directory   : {instance_dir}")
            print(f"  Disk space  : OK ({util.format_bytes(free_data)} free here, "
                  f"{util.format_bytes(free_storage)} free for {runtime_name})")
            if mappings:
                print("  Ports       : " + ", ".join(_port_arg(m) for m in mappings))
            home_real = os.path.realpath(os.path.expanduser("~"))
            allow_outside = bool((getattr(config, "cleanup", None) or {}).get("allow_outside_home", False))
            if not util.path_is_within(os.path.realpath(instance_dir), home_real) and not allow_outside:
                print(f"  Note        : {instance_dir} is outside ~; future dpush will retain it "
                      "unless --allow-outside-home or cleanup.allow_outside_home=true is set.")

            if getattr(args, "dry_run", False):
                print("\nDRY RUN — no image, volume, network, container or directory will be created.\n")
                print("Restore plan:")
                for m in manifest.get("mounts") or []:
                    if m["type"] == "volume":
                        target = os.path.join(instance_dir, m["restore_path"])
                        if runtime_name == "docker":
                            target = f"{target} (docker volume {volumes[m['name']]})"
                        print(f"  volume {m['destination']:<28} -> {target}")
                    else:
                        print(f"  bind   {m['destination']:<28} -> {os.path.join(instance_dir, m['restore_path'])}")
                print(f"  image  {image_ref} -> {runtime_name} storage")
                if runtime_name == "udocker":
                    print(f"  execmode {chosen_execmode_preview} (requested: {execmode_pref})")
                    print(f"  drop_image {drop_image_effective}")
                if runtime_name == "docker":
                    print(f"  network {network}")
                print("\nAll artifacts would be SHA-256 verified while streaming.")
                return util.EXIT_OK

            util.print_step(3, 7, "Creating isolated restore layout")
            os.makedirs(instance_dir, mode=0o755, exist_ok=False)
            marker = {
                "schema_version": util.SCHEMA_VERSION,
                "app_owned": True,
                "install_status": "incomplete",
                "runtime": runtime_name,
                "environment": env,
                "requested_ref": requested,
                "resolved_version": resolved,
                "container": container,
                "instance": instance,
                "instance_dir": instance_dir,
                "network": network if runtime_name == "docker" else None,
                "manifest_sha256": complete.get("manifest_sha256"),
                "created_at": util.utc_now(),
                "volumes": volumes,
                "binds": {},
            }
            util.atomic_write_json(os.path.join(instance_dir, ".docker-drive-instance.json"), marker, mode=0o600)

            # [4/7] Image.
            util.print_step(4, 7, f"Streaming image and loading into {runtime_name}")
            image_existed_before = docker.image_exists(image_ref)
            verify_content = bool(config.verification.get("verify_image_content", True))
            remote_image_path = cloud.artifact_path(version_dir, image_archive)
            reuse_existing = runtime_name == "udocker" and image_existed_before
            if reuse_existing and verify_content:
                # uDocker refuses to re-load an existing tag.  Reuse it only
                # after independently proving it matches this backup, and
                # still verify the remote archive bytes before proceeding.
                try:
                    _verify_loaded_image(docker, image_ref, expected_image, container_cfg=ccfg_cfg)
                except util.AppError as exc:
                    # A previous interrupted load can leave an unusable tag
                    # behind; remove it (when unused) and load it again.
                    users = []
                    with util.suppress(Exception):
                        users = docker.image_users(image_ref)
                    if users:
                        raise util.VerifyError(
                            f"local image {image_ref} is in use by {', '.join(users)} but does not "
                            "match this backup; remove those containers or use a different version"
                        ) from exc
                    print(f"  Local image unusable ({str(exc.message).splitlines()[0]}); reloading")
                    with util.suppress(Exception):
                        docker.remove_image(image_ref)
                    reuse_existing = False
                    image_existed_before = False
            if reuse_existing:
                actual_size, actual_sha = rclone.hash_remote(
                    remote_image_path,
                    verify_gzip=bool(config.verification.get("verify_gzip", True)),
                    progress_enabled=progress,
                    label="verify image",
                    expected_size=image_meta["size"],
                )
                if actual_size != int(image_meta["size"]) or actual_sha != image_meta["sha256"]:
                    raise util.VerifyError(
                        "image archive verification failed (existing local image was not used)"
                    )
                print(f"  Reused      : {image_ref} (already present; content and remote archive verified)")
                downloaded_size = actual_size
            else:
                pipeline = docker.load_image_pipeline(
                    image_ref, archive_format=archive_format, platform=host_platform)
                download = stream.download_stream(
                    config, remote_image_path, pipeline, "image",
                    expected_sha256=image_meta["sha256"], expected_size=image_meta["size"],
                    progress_enabled=progress,
                )
                loaded_image = True
                if verify_content:
                    _verify_loaded_image(docker, image_ref, expected_image, container_cfg=ccfg_cfg)
                downloaded_size = download.compressed_size
                print(f"  Loaded      : {image_ref} ({util.format_bytes(image_size)} uncompressed, "
                      f"{util.format_bytes(downloaded_size)} transferred)")
            image_id = expected_image.get("id") or None

            # [5/7] Volumes and binds.
            util.print_step(5, 7, "Restoring volumes and bind mounts")
            bind_map: dict[str, str] = {}
            for m in manifest.get("mounts") or []:
                rel = m.get("archive") or ""
                if rel not in artifacts:
                    raise util.VerifyError(f"mount archive missing from manifest artifacts: {rel}")
                meta = artifacts[rel]
                target = util.safe_join(instance_dir, m["restore_path"])
                os.makedirs(target, mode=0o755, exist_ok=True)
                consumer = docker.extract_cmd(target)
                preexec = docker.extract_preexec() if hasattr(docker, "extract_preexec") else None
                stream.download_stream(
                    config, cloud.artifact_path(version_dir, rel), consumer,
                    f"restore {rel}", expected_sha256=meta["sha256"], expected_size=meta["size"],
                    progress_enabled=progress, consumer_preexec=preexec,
                )
                if m["type"] == "volume":
                    _restore_source_check(target, instance_dir, expect_dir=True)
                else:
                    source = util.safe_join(instance_dir, m["restore_source_path"])
                    _restore_source_check(source, instance_dir, expect_dir=(m["bind"]["kind"] == "dir"))
                    bind_map[m["restore_path"]] = source
                print(f"  Restored    : {rel} -> {m['restore_path']}")

            # [6/7] Create the container.
            util.print_step(6, 7, "Reconstructing container configuration")
            labels = {
                config.label_managed: "true",
                config.label_env: env,
                config.label_version: resolved,
                config.label_instance: instance,
            }
            started_state: dict[str, Any] = {}
            if runtime_name == "docker":
                for name, vname in volumes.items():
                    vol_path = util.safe_join(instance_dir, next(m["restore_path"] for m in manifest["mounts"] if m["name"] == name))
                    _restore_source_check(vol_path, instance_dir, expect_dir=True)
                    docker.create_volume_bind(vname, vol_path, labels)
                    created_volumes.append(vname)
                docker.create_network(network, labels)
                created_network = network
                instance_meta = {
                    "schema_version": util.SCHEMA_VERSION,
                    "app_owned": True,
                    "install_status": "incomplete",
                    "runtime": runtime_name,
                    "environment": env,
                    "requested_ref": requested,
                    "resolved_version": resolved,
                    "container": instance,
                    "instance_dir": instance_dir,
                    "network": network,
                    "manifest_sha256": complete.get("manifest_sha256"),
                    "created_at": marker["created_at"],
                    "volumes": volumes,
                    "binds": bind_map,
                    "ports": mappings,
                }
                util.atomic_write_json(os.path.join(instance_dir, ".docker-drive-instance.json"), instance_meta, mode=0o600)
                util.atomic_write_json(config.instance_meta_path(instance), instance_meta, mode=0o600)
                for fname, data, mode in (
                    ("manifest.json", manifest_bytes, 0o600),
                    ("container-config.json", cfg_bytes, 0o600),
                    ("complete.json", util.json_bytes(complete), 0o600),
                ):
                    util.atomic_write_bytes(os.path.join(instance_dir, fname), data, mode=mode)
                checksums_bytes = rclone.read_bytes(version_dir + "/checksums.sha256", limit=4 * 1024 * 1024)
                util.atomic_write_bytes(os.path.join(instance_dir, "checksums.sha256"), checksums_bytes, mode=0o600)
                compose = _compose_file(instance, manifest, ccfg, host, mappings, volumes, bind_map,
                                        network, instance_dir)
                util.atomic_write_bytes(os.path.join(instance_dir, "docker-compose.yml"), compose.encode(), mode=0o600)
                hostname = str(ccfg_cfg.get("Hostname") or instance)
                create_args = _build_create_args(
                    config, container, image_ref, manifest, ccfg, mappings, volumes, bind_map,
                    network, instance_dir, hostname, complete.get("manifest_sha256", ""),
                )
                container_id = docker.create_container({"args": create_args})
                created_container = container
                docker.start(container)
                print(f"  Created     : {container} ({container_id[:12] if container_id else ''})")
            else:
                image_env: list[str] = []
                try:
                    blob = docker.inspect_image(image_ref)
                    image_env = [str(x) for x in ((blob.get("config") or {}).get("Env") or [])]
                except util.AppError:
                    image_env = []
                run_spec = _udocker_run_spec(manifest, ccfg, mappings, volumes, bind_map,
                                             image_env, instance_dir)
                container_id = docker.create_instance(container, image_ref)
                created_container = container
                container_dir = docker.cli.container_dir(container)
                if not container_dir:
                    raise util.AppError(f"uDocker container was not created correctly: {container}")
                chosen_execmode = docker.setup_execmode(container, mode=execmode_pref)
                print(f"  Execmode    : {chosen_execmode}")
                drop_image = drop_image_effective
                run_argv = docker.build_run_argv(container, run_spec)
                instance_meta = {
                    "schema_version": util.SCHEMA_VERSION,
                    "app_owned": True,
                    "install_status": "incomplete",
                    "runtime": runtime_name,
                    "environment": env,
                    "requested_ref": requested,
                    "resolved_version": resolved,
                    "container": container,
                    "instance": instance,
                    "container_dir": container_dir,
                    "instance_dir": instance_dir,
                    "image": image_ref,
                    "execmode": chosen_execmode,
                    "manifest_sha256": complete.get("manifest_sha256"),
                    "created_at": marker["created_at"],
                    "volumes": volumes,
                    "binds": bind_map,
                    "ports": mappings,
                    "mounts_meta": run_spec["mounts"],
                    "run_argv": run_argv,
                    "log_path": os.path.join(instance_dir, "run.log"),
                }
                util.atomic_write_json(os.path.join(instance_dir, ".docker-drive-instance.json"), instance_meta, mode=0o600)
                util.atomic_write_json(config.instance_meta_path(instance), instance_meta, mode=0o600)
                util.atomic_write_json(os.path.join(container_dir, ".docker-drive-instance.json"),
                                       instance_meta, mode=0o600)
                for fname, data, mode in (
                    ("manifest.json", manifest_bytes, 0o600),
                    ("container-config.json", cfg_bytes, 0o600),
                    ("complete.json", util.json_bytes(complete), 0o600),
                ):
                    util.atomic_write_bytes(os.path.join(instance_dir, fname), data, mode=mode)
                checksums_bytes = rclone.read_bytes(version_dir + "/checksums.sha256", limit=4 * 1024 * 1024)
                util.atomic_write_bytes(os.path.join(instance_dir, "checksums.sha256"), checksums_bytes, mode=0o600)
                launcher = _udocker_launcher(container, docker.cli.base(), run_argv)
                util.atomic_write_bytes(os.path.join(instance_dir, "start.sh"), launcher.encode(), mode=0o700)
                print(f"  Created     : {container} (uDocker container {str(container_id)[:12]})")
                if drop_image:
                    other_users = [
                        u for u in docker.image_users(image_ref)
                        if u not in (container, container_id)
                    ]
                    if not other_users and docker.image_exists(image_ref):
                        docker.remove_image(image_ref)
                        loaded_image = False
                        prune_layers = bool((getattr(config, "cleanup", None) or {}).get("prune_udocker_layers", False))
                        if prune_layers and hasattr(docker, "prune_unused_layers"):
                            n_layers, b_layers = docker.prune_unused_layers()
                            print(
                                f"  Dropped     : {image_ref} "
                                f"(pruned {n_layers} orphaned layer(s), {util.format_bytes(b_layers)}; ROOT/ kept)"
                            )
                        else:
                            print(
                                f"  Dropped     : {image_ref} "
                                "(ROOT/ kept; set cleanup.prune_udocker_layers=true to also prune orphaned layers)"
                            )
                    elif other_users:
                        print(f"  Kept image  : {image_ref} (used by: {', '.join(other_users)})")
                if bool(config.runtime.get("udocker_start_on_restore", True)):
                    docker.start(container)
                    time.sleep(2)
                    started_state = docker.container_state(container)
                    if started_state.get("Running"):
                        print(f"  Started     : {container} (detached, pid {started_state.get('Pid')})")
                    else:
                        print(f"  Started     : {container} (process already exited; see {instance_dir}/run.log)")

            # [7/7] Verify.
            util.print_step(7, 7, "Verifying container state")
            if runtime_name == "docker":
                time.sleep(2)
                state = docker.container_state(container)
            else:
                if not started_state:
                    started_state = docker.container_state(container)
                state = started_state
            status = state.get("Status", "unknown")
            exit_code = state.get("ExitCode")
            running = bool(state.get("Running"))
            _mark_restore_complete(config, docker, runtime_name, instance_dir, instance, container)
            elapsed = time.monotonic() - started
            if running:
                print("\nSUCCESS\n")
            elif runtime_name == "docker":
                print("\nRESTORED — CONTAINER IS NOT RUNNING\n")
            else:
                print("\nRESTORED — container created; start it with the launcher or 'udocker run'\n")
            util.print_kv("Runtime", session.label())
            util.print_kv("Environment", env)
            util.print_kv("Requested", requested)
            util.print_kv("Resolved", resolved)
            util.print_kv("Container", f"{container} ({status})")
            util.print_kv("Image", image_ref)
            util.print_kv("Directory", instance_dir)
            if runtime_name == "docker":
                util.print_kv("Volumes", ", ".join(volumes.values()) if volumes else "none")
            else:
                vol_dirs = [util.safe_join(instance_dir, m["restore_path"])
                            for m in manifest.get("mounts") or [] if m.get("type") == "volume"]
                util.print_kv("Volumes", ", ".join(vol_dirs) if vol_dirs else "none")
            util.print_kv("Binds", ", ".join(bind_map.values()) if bind_map else "none")
            util.print_kv("Elapsed", util.format_duration(elapsed))
            if runtime_name == "docker":
                if running:
                    print("\nAccess:")
                    print(f"  docker exec -it {container} bash")
                    print(f"  docker exec -it {container} sh")
                    print(f"  docker attach {container}")
                else:
                    print(f"\nContainer exited with code {exit_code}. Inspect with:")
                    print(f"  docker logs {container}")
                success = True
                verify_ok = running
            else:
                print("\nStart / attach:")
                print(f"  {os.path.join(instance_dir, 'start.sh')}          # detached (as dpull does)")
                print(f"  udocker run --nobanner {container} bash           # interactive")
                print(f"  tail -f {os.path.join(instance_dir, 'run.log')}")
                success = True
                verify_ok = running if bool(config.runtime.get("udocker_start_on_restore", True)) else True
            return util.EXIT_OK if verify_ok else util.EXIT_NOT_RUNNING

        except BaseException as exc:
            if not success:
                failures = _cleanup_failed_restore(
                    config, docker,
                    instance_dir=instance_dir or "",
                    container=created_container,
                    network=created_network,
                    volumes=created_volumes,
                    loaded_image_ref=image_ref if loaded_image else None,
                    image_existed_before=image_existed_before,
                    image_id=image_id,
                )
                if failures:
                    print("Restore failed and cleanup was incomplete:", file=sys.stderr)
                    for f in failures:
                        print(f"  - {f}", file=sys.stderr)
                if isinstance(exc, util.AppError):
                    raise
                if isinstance(exc, KeyboardInterrupt):
                    raise util.AppError("interrupted; partial restore was cleaned up", 130) from exc
                raise
            raise


def _mark_restore_complete(config, docker, runtime_name: str, instance_dir: str,
                           instance: str, container: str) -> None:
    """Mark an app-owned restore as finished (safe interrupted-restore recovery)."""
    marker = os.path.join(instance_dir, ".docker-drive-instance.json")
    try:
        meta = util.read_json(marker)
    except Exception:
        return
    container_meta_path = None
    if runtime_name == "udocker":
        with util.suppress(Exception):
            cdir = docker.cli.container_dir(container)
            if cdir:
                container_meta_path = os.path.join(cdir, ".docker-drive-instance.json")
        if container_meta_path and os.path.isfile(container_meta_path):
            # Preserve pid/run_argv/log_path written by start().
            with util.suppress(Exception):
                meta.update(util.read_json(container_meta_path) or {})
    meta["install_status"] = "complete"
    with util.suppress(Exception):
        util.atomic_write_json(marker, meta, mode=0o600)
    with util.suppress(Exception):
        util.atomic_write_json(config.instance_meta_path(instance), meta, mode=0o600)
    if container_meta_path:
        with util.suppress(Exception):
            util.atomic_write_json(container_meta_path, meta, mode=0o600)


def _udocker_launcher(container: str, base: list[str], run_argv: list[str]) -> str:
    import shlex
    parts = " ".join(shlex.quote(str(x)) for x in base + run_argv)
    return (
        "#!/usr/bin/env bash\n"
        f"# docker-drive: start/attach the restored uDocker environment ({container}).\n"
        "# Usage: ./start.sh            (detached, log to run.log)\n"
        "#        ./start.sh --foreground\n"
        "set -euo pipefail\n"
        "umask 077\n"
        "DIR=\"$(cd \"$(dirname \"${BASH_SOURCE[0]}\")\" && pwd)\"\n"
        "LOG=\"$DIR/run.log\"\n"
        f"CMD=({parts})\n"
        "if [ \"${1:-}\" = \"--foreground\" ]; then\n"
        "  exec \"${CMD[@]}\"\n"
        "fi\n"
        "setsid nohup \"${CMD[@]}\" </dev/null >>\"$LOG\" 2>&1 &\n"
        "echo \"started pid $! (log: $LOG)\"\n"
    )
