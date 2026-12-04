"""`dpull` orchestration: resolve, verify, stream-restore and start."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import time
from typing import Any, Optional

from . import util
from . import stream
from .docker_manager import DockerManager
from .rclone_manager import RcloneManager
from .version_manager import CloudStore, manifest_artifacts, parse_pull_target, validate_tag
from .volume_manager import find_instance_root


def _instance_name(config, env: str, ref: str) -> str:
    return f"{env}{config.restore.get('instance_separator', '--')}{ref}"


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
    if privileged and not getattr(args, "allow_privileged", False):
        raise util.UsageError(
            "backup container was privileged; refusing to restore automatically",
            "Re-run with --allow-privileged only after reviewing the configuration.",
        )
    if devices and not getattr(args, "allow_devices", False):
        raise util.UsageError(
            "backup container has device mappings; refusing to restore automatically",
            "Re-run with --allow-devices only after reviewing the configuration.",
        )
    if any(c in dangerous_caps for c in caps) and not getattr(args, "allow_privileged", False):
        raise util.UsageError(
            "backup container requests dangerous capabilities: " + ", ".join(caps),
            "Re-run with --allow-privileged only after reviewing the configuration.",
        )
    if dangerous_security and not getattr(args, "allow_privileged", False):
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


def _verify_loaded_image(docker, ref: str, expected_id: str) -> None:
    info = docker.inspect_image(ref)
    if info.get("Id") != expected_id:
        raise util.VerifyError(
            f"loaded image ID mismatch: expected {expected_id}, got {info.get('Id')} for {ref}"
        )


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
    if loaded_image_ref and image_id and not image_existed_before:
        try:
            if not docker.image_users(image_id):
                if docker.image_exists(loaded_image_ref):
                    docker.remove_image(loaded_image_ref)
        except Exception as exc:
            failures.append(f"image: {exc}")
    if instance_dir and os.path.exists(instance_dir):
        try:
            docker.remove_tree_as_root(instance_dir, protected_roots=[os.getcwd(), os.path.expanduser("~"), config.data_home])
        except Exception as exc:
            failures.append(f"instance directory: {exc}")
    return failures


def run_pull(args, config) -> int:
    started = time.monotonic()
    env, requested = parse_pull_target(args.target)
    docker = DockerManager(config)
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

    dry_run = bool(getattr(args, "dry_run", False))
    with util.operation_locks(
        config,
        env=env,
        operation=f"dpull {env}:{requested}",
        env_timeout=float(getattr(args, "lock_timeout", 60)),
        remote_timeout=getattr(args, "remote_lock_timeout", None),
        use_remote_lock=(not dry_run) and (not bool(getattr(args, "no_remote_lock", False))),
    ):
        try:
            util.print_step(1, 7, "Resolving and validating backup")
            docker.daemon_ok()
            if not util.which(config.rclone_bin):
                raise util.AppError(
                    f"rclone executable not found: {config.rclone_bin}",
                    hint="Install rclone or set DOCKER_DRIVE_RCLONE.",
                )
            rclone.warn_shared_client_id()
            resolved, complete, manifest, manifest_bytes, checksums_bytes, cfg_bytes = (
                cloud.resolve_with_bytes(env, requested, include_container_config=True)
            )
            version_dir = cloud.version_dir(env, resolved)
            artifacts = manifest_artifacts(manifest)
            instance = _instance_name(config, env, requested)
            image_ref = str((manifest.get("image") or {}).get("local_ref") or "")
            image_archive = str((manifest.get("image") or {}).get("archive") or "")
            if image_archive not in artifacts:
                raise util.VerifyError("image archive is not listed in the manifest artifacts")
            image_meta = artifacts[image_archive]
            expected_image_id = str((manifest.get("image") or {}).get("id") or "")
            container_cfg_rel = "container-config.json"
            if container_cfg_rel not in artifacts:
                raise util.VerifyError("container configuration artifact is missing from the manifest")
            print(f"  Requested   : {env}:{requested}")
            print(f"  Resolved    : {env}:{resolved}")
            print(f"  Container   : {instance}")
            print(f"  Image       : {image_ref}")

            # Verify container config (already fetched in metadata batch when supported).
            cfg_meta = artifacts[container_cfg_rel]
            if cfg_bytes is None:
                cfg_bytes = rclone.read_bytes(version_dir + "/" + container_cfg_rel, limit=4 * 1024 * 1024)
            if len(cfg_bytes) != cfg_meta["size"] or util.sha256_bytes(cfg_bytes) != cfg_meta["sha256"]:
                raise util.VerifyError("container-config.json failed SHA-256/size verification")
            try:
                ccfg = json.loads(cfg_bytes)
            except json.JSONDecodeError as exc:
                raise util.VerifyError("container-config.json is not valid JSON") from exc
            ccfg_cfg = ccfg.get("config") or {}
            host = ccfg.get("host_config") or {}
            warnings = _check_dangerous(config, host, ccfg_cfg, args)
            if warnings:
                for w in warnings:
                    print(f"  Warning     : {w}")

            # Check platform compatibility.
            def _norm_arch(a: str) -> str:
                a = (a or "").lower()
                return {"x86_64": "amd64", "x86-64": "amd64", "aarch64": "arm64",
                        "armv7l": "arm", "armv6l": "arm"}.get(a, a)

            host_platform_raw = docker.run(["info", "--format", "{{.OSType}}/{{.Architecture}}"]).stdout.decode().strip()
            try:
                host_os, host_arch = host_platform_raw.split("/", 1)
                host_platform = f"{host_os}/{_norm_arch(host_arch)}"
            except ValueError:
                host_platform = host_platform_raw
            backup_platform = str(manifest.get("platform") or "")
            if backup_platform:
                try:
                    b_os, b_arch = backup_platform.split("/", 1)
                    backup_platform = f"{b_os}/{_norm_arch(b_arch)}"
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
            docker_root = docker.docker_root()
            free_docker = util.disk_usage(docker_root).free
            data_needed = mounts_raw + 256 * 1024 * 1024
            docker_needed = image_size + 512 * 1024 * 1024
            if free_data < data_needed:
                raise util.SpaceError(
                    f"insufficient space in {cwd}: need ~{util.format_bytes(data_needed)}, have {util.format_bytes(free_data)}"
                )
            if free_docker < docker_needed:
                raise util.SpaceError(
                    f"insufficient Docker storage space in {docker_root}: need ~{util.format_bytes(docker_needed)}, have {util.format_bytes(free_docker)}"
                )
            instance_dir = os.path.abspath(os.path.join(cwd, instance))
            if os.path.exists(instance_dir):
                raise util.ConflictError(f"restore directory already exists: {instance_dir}")
            if docker.container_exists(instance):
                raise util.ConflictError(f"container already exists: {instance}", "Refusing to overwrite an existing container.")
            volumes = {}
            for m in manifest.get("mounts") or []:
                if m["type"] == "volume":
                    vname = f"{instance}-{m['name']}"
                    if docker.volume_exists(vname):
                        raise util.ConflictError(f"volume already exists: {vname}")
                    volumes[m["name"]] = vname
            network = f"{instance}-net"
            if docker.network_exists(network):
                raise util.ConflictError(f"network already exists: {network}")
            mappings = _resolve_port_conflicts(
                config, docker, mappings,
                auto_remap=bool(getattr(args, "auto_remap_ports", False)),
            )
            print(f"  Directory   : {instance_dir}")
            print(f"  Disk space  : OK ({util.format_bytes(free_data)} free here, {util.format_bytes(free_docker)} free for Docker)")
            if mappings:
                print("  Ports       : " + ", ".join(_port_arg(m) for m in mappings))

            if getattr(args, "dry_run", False):
                print("\nDRY RUN — no image, volume, network, container or directory will be created.\n")
                print("Restore plan:")
                for m in manifest.get("mounts") or []:
                    if m["type"] == "volume":
                        print(f"  volume {m['destination']:<28} -> {os.path.join(instance_dir, m['restore_path'])} "
                              f"(docker volume {volumes[m['name']]})")
                    else:
                        print(f"  bind   {m['destination']:<28} -> {os.path.join(instance_dir, m['restore_path'])}")
                print(f"  image  {image_ref} -> Docker storage")
                print(f"  network {network}")
                print("\nAll artifacts would be SHA-256 verified while streaming.")
                return util.EXIT_OK

            util.print_step(3, 7, "Creating isolated restore layout")
            os.makedirs(instance_dir, mode=0o755, exist_ok=False)
            marker = {
                "schema_version": util.SCHEMA_VERSION,
                "app_owned": True,
                "environment": env,
                "requested_ref": requested,
                "resolved_version": resolved,
                "container": instance,
                "instance_dir": instance_dir,
                "network": network,
                "manifest_sha256": complete.get("manifest_sha256"),
                "created_at": util.utc_now(),
                "volumes": volumes,
                "binds": {},
            }
            util.atomic_write_json(os.path.join(instance_dir, ".docker-drive-instance.json"), marker, mode=0o600)

            # [4/7] Image.
            util.print_step(4, 7, "Streaming image and loading into Docker")
            image_existed_before = docker.image_exists(image_ref)
            download = stream.download_stream(
                config, cloud.artifact_path(version_dir, image_archive), docker.load_cmd(), "image",
                expected_sha256=image_meta["sha256"], expected_size=image_meta["size"],
                progress_enabled=progress,
            )
            loaded_image = True
            _verify_loaded_image(docker, image_ref, expected_image_id)
            image_id = expected_image_id
            print(f"  Loaded      : {image_ref} ({util.format_bytes(image_size)} uncompressed, "
                  f"{util.format_bytes(download.compressed_size)} transferred)")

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
                stream.download_stream(
                    config, cloud.artifact_path(version_dir, rel), docker.extract_cmd(target),
                    f"restore {rel}", expected_sha256=meta["sha256"], expected_size=meta["size"],
                    progress_enabled=progress,
                )
                if m["type"] == "volume":
                    _restore_source_check(target, instance_dir, expect_dir=True)
                else:
                    source = util.safe_join(instance_dir, m["restore_source_path"])
                    _restore_source_check(source, instance_dir, expect_dir=(m["bind"]["kind"] == "dir"))
                    bind_map[m["restore_path"]] = source
                print(f"  Restored    : {rel} -> {m['restore_path']}")

            # [6/7] Create volumes, network and container.
            util.print_step(6, 7, "Reconstructing container configuration")
            labels = {
                config.label_managed: "true",
                config.label_env: env,
                config.label_version: resolved,
                config.label_instance: instance,
            }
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
            util.atomic_write_bytes(os.path.join(instance_dir, "checksums.sha256"), checksums_bytes, mode=0o600)
            volume_map_for_compose = volumes
            compose = _compose_file(instance, manifest, ccfg, host, mappings, volume_map_for_compose, bind_map,
                                    network, instance_dir)
            util.atomic_write_bytes(os.path.join(instance_dir, "docker-compose.yml"), compose.encode(), mode=0o600)
            hostname = str(ccfg_cfg.get("Hostname") or instance)
            create_args = _build_create_args(
                config, instance, image_ref, manifest, ccfg, mappings, volumes, bind_map,
                network, instance_dir, hostname, complete.get("manifest_sha256", ""),
            )
            container_id = docker.create_container({"args": create_args})
            created_container = instance
            docker.start(instance)
            print(f"  Created     : {instance} ({container_id[:12]})")

            # [7/7] Verify.
            util.print_step(7, 7, "Verifying container state")
            time.sleep(2)
            state = docker.container_state(instance)
            status = state.get("Status")
            exit_code = state.get("ExitCode")
            running = bool(state.get("Running"))
            elapsed = time.monotonic() - started
            if running:
                print("\nSUCCESS\n")
            else:
                print("\nRESTORED — CONTAINER IS NOT RUNNING\n")
            util.print_kv("Environment", env)
            util.print_kv("Requested", requested)
            util.print_kv("Resolved", resolved)
            util.print_kv("Container", f"{instance} ({status}, exit {exit_code})")
            util.print_kv("Image", image_ref)
            util.print_kv("Directory", instance_dir)
            util.print_kv("Volumes", ", ".join(volumes.values()) if volumes else "none")
            util.print_kv("Binds", ", ".join(bind_map.values()) if bind_map else "none")
            util.print_kv("Elapsed", util.format_duration(elapsed))
            if running:
                print("\nAccess:")
                print(f"  docker exec -it {instance} bash")
                print(f"  docker exec -it {instance} sh")
                print(f"  docker attach {instance}")
            else:
                print(f"\nContainer exited with code {exit_code}. Inspect with:")
                print(f"  docker logs {instance}")
            success = True
            return util.EXIT_OK if running else util.EXIT_NOT_RUNNING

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
