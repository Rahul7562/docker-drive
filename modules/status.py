"""Read-only commands: dlist, dverify and dstatus."""

from __future__ import annotations

import os
from typing import Any

from . import rate_limit, util
from .docker_manager import DockerManager
from .rclone_manager import RcloneManager
from .version_manager import (
    CloudStore, parse_pull_target, validate_env,
)


def cmd_list(args, config) -> int:
    rclone = RcloneManager(config)
    if not util.which(config.rclone_bin):
        raise util.AppError(
            f"rclone executable not found: {config.rclone_bin}",
            hint="Install rclone or set DOCKER_DRIVE_RCLONE.",
        )
    rclone.warn_shared_client_id()
    cloud = CloudStore(rclone)
    if args.environment:
        env = validate_env(args.environment)
        versions = cloud.list_versions_fast(env)
        if not versions:
            print(f"No backup versions found for environment {env!r}.")
            return util.EXIT_OK
        print(f"{'TAG':<24} {'SIZE':>10}  STATUS")
        for v in versions:
            print(f"{v['tag']:<24} {util.format_bytes(v['size']):>10}  {v['status']}")
        latest = next((v["tag"] for v in versions if v["status"] == "LATEST"), None)
        print(f"\nLatest: {latest or '-'}    Location: {config.remote_root}/{env}")
        return util.EXIT_OK
    envs = cloud.list_envs()
    if not envs:
        print(f"No environments found under {config.remote_root}.")
        return util.EXIT_OK
    print(f"{'ENVIRONMENT':<24} {'LATEST':<20} {'VERSIONS':>8}")
    for e in envs:
        print(f"{e['environment']:<24} {str(e['latest']):<20} {e['versions']:>8}")
    return util.EXIT_OK


def cmd_verify(args, config) -> int:
    env, requested_tag = parse_pull_target(args.target)
    rclone = RcloneManager(config)
    rclone.warn_shared_client_id()
    cloud = CloudStore(rclone)
    progress = (
        bool(config.ui.get("progress", True))
        and not getattr(args, "no_progress", False)
        and util.is_tty()
    )
    with util.operation_locks(
        config,
        env=env,
        operation=f"dverify {env}:{requested_tag}",
        env_timeout=float(getattr(args, "lock_timeout", 60)),
        remote_timeout=getattr(args, "remote_lock_timeout", None),
        use_remote_lock=not bool(getattr(args, "no_remote_lock", False)),
    ):
        if not util.which(config.rclone_bin):
            raise util.AppError(
                f"rclone executable not found: {config.rclone_bin}",
                hint="Install rclone or set DOCKER_DRIVE_RCLONE.",
            )
        resolved, complete, manifest = cloud.resolve(env, requested_tag)
        if requested_tag == "latest":
            print(f"Resolved latest -> {env}:{resolved}")
        tag = resolved
        results = cloud.verify(
            env,
            tag,
            deep=True,
            progress=progress,
            check_latest=(requested_tag != "latest"),
            prevalidated=(complete, manifest),
        )
    print(f"\n{'COMPONENT':<40} {'SIZE':>10}  STATUS")
    total = 0
    for r in results:
        if r.get("status") == "SKIPPED":
            continue
        total += int(r.get("size") or 0)
        print(f"{r['path']:<40} {util.format_bytes(r.get('size')):>10}  {r.get('status','OK')}")
    print(
        f"\nVERIFIED: {env}:{tag} — "
        f"{len([r for r in results if r.get('status') == 'OK'])} component(s), "
        f"{util.format_bytes(total)}"
    )
    return util.EXIT_OK


def _label_map(labels: str | dict | None) -> dict[str, str]:
    if isinstance(labels, dict):
        return {str(k): str(v) for k, v in labels.items()}
    out = {}
    for item in (labels or "").split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            out[k] = v
    return out


def _parse_size(value: str | None) -> int:
    if not value:
        return 0
    value = value.strip().split("(")[0].strip()
    units = {
        "B": 1, "kB": 1000, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4,
        "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4,
    }
    for unit in sorted(units, key=len, reverse=True):
        if value.endswith(unit):
            try:
                return int(float(value[:-len(unit)].strip()) * units[unit])
            except ValueError:
                return 0
    try:
        return int(float(value))
    except ValueError:
        return 0


def cmd_status(args, config) -> int:
    docker = DockerManager(config)
    rclone = RcloneManager(config)
    docker_ok = True
    cloud_ok = True
    try:
        docker.daemon_ok()
    except Exception as exc:
        docker_ok = False
        print(f"Docker: unavailable ({exc})")
    try:
        rclone.check(create_root=False)
    except Exception as exc:
        cloud_ok = False
        print(f"Cloud:  unavailable ({exc})")

    containers = []
    if docker_ok:
        try:
            containers = docker.inspect_all_containers()
        except Exception as exc:
            print(f"Docker inspect failed: {exc}")

    print("\nLOCAL CONTAINERS")
    if not containers:
        print("  (none)")
    else:
        print(f"  {'NAME':<32} {'STATE':<12} {'ENV':<14} {'VERSION':<14} IMAGE")
        for c in sorted(containers, key=lambda x: docker.container_name(x)):
            name = docker.container_name(c)
            state = (c.get("State") or {}).get("Status", "?")
            labels = (c.get("Config") or {}).get("Labels") or {}
            env = labels.get(config.label_env, "-")
            version = labels.get(config.label_version, "-")
            image = (c.get("Config") or {}).get("Image", "")
            print(f"  {name:<32} {state:<12} {env:<14} {version:<14} {image}")
            if labels.get(config.label_instance):
                for m in c.get("Mounts") or []:
                    src = m.get("Name") if m.get("Type") == "volume" else m.get("Source")
                    print(f"      {m.get('Type'):<7} {m.get('Destination'):<24} {src}")

    print("\nCLOUD VERSIONS")
    if cloud_ok:
        try:
            cloud = CloudStore(rclone)
            envs = cloud.list_envs()
            if not envs:
                print("  (none)")
            else:
                print(f"  {'ENVIRONMENT':<24} {'LATEST':<18} {'VERSIONS':>8}  PUBLISHED")
                for e in envs:
                    print(
                        f"  {e['environment']:<24} {str(e['latest']):<18} "
                        f"{e['versions']:>8}  {e['latest_published'] or '-'}"
                    )
        except Exception as exc:
            print(f"  (error: {exc})")
    else:
        print("  (unavailable)")

    print("\nLOCAL STORAGE")
    if docker_ok:
        try:
            df = docker.system_df()
            for key in ("images", "containers", "local volumes", "build cache"):
                item = df.get(key)
                if item:
                    print(
                        f"  {key.title():<15} {item.get('TotalCount','?'):>4} item(s)  "
                        f"{item.get('Size','?'):>12}  reclaimable {item.get('Reclaimable','?')}"
                    )
            root = docker.docker_root()
            usage = util.disk_usage(root)
            print(
                f"  {root:<40} {util.format_bytes(usage.used):>10} used / "
                f"{util.format_bytes(usage.total):>10}  ({util.format_bytes(usage.free)} free)"
            )
        except Exception as exc:
            print(f"  (Docker usage unavailable: {exc})")
    try:
        usage = util.disk_usage(os.getcwd())
        print(
            f"  {os.getcwd():<40} {util.format_bytes(usage.used):>10} used / "
            f"{util.format_bytes(usage.total):>10}  ({util.format_bytes(usage.free)} free)"
        )
    except Exception:
        pass
    if os.path.isdir(config.instance_dir):
        metas = sorted(f for f in os.listdir(config.instance_dir) if f.endswith(".json"))
        print(f"  Restore metadata: {len(metas)} instance(s) in {config.instance_dir}")

    print("\nRCLONE / RATE-LIMIT")
    profile = config.remote_profile
    rc = config.rclone
    print(f"  Remote          : {config.remote_root} (type={profile.remote_type})")
    if profile.is_drive:
        if profile.uses_shared_drive_client_id:
            print("  OAuth client_id : SHARED DEFAULT (high 403 rateLimitExceeded risk)")
            print(
                f"                    Fix: rclone config update {profile.remote_name} "
                "client_id <YOUR_ID> client_secret <YOUR_SECRET>"
            )
        elif profile.has_custom_client_id:
            print("  OAuth client_id : custom (OK)")
        else:
            print("  OAuth client_id : unknown (rclone.conf not found)")
    print(
        f"  Pacing          : transfers={rc.get('transfers')}, checkers={rc.get('checkers')}, "
        f"tpslimit={rc.get('tpslimit')} (burst {rc.get('tpslimit_burst')}), "
        f"chunk={rc.get('drive_chunk_size')}, pacer_min={rc.get('drive_pacer_min_sleep')}, "
        f"fast_list={bool(rc.get('fast_list', True))}"
    )
    print(
        f"  Serialization   : remote_lock={'enabled' if config.serialize_remote_ops else 'disabled'} "
        f"(timeout={int(config.remote_lock_timeout)}s)"
    )
    concurrent = rate_limit.detect_concurrent_rclone_processes(config.remote_name)
    if concurrent:
        print(f"  Concurrent ops  : {len(concurrent)} background rclone process(es) sharing '{config.remote_name}:':")
        for proc_desc in concurrent[:5]:
            print(f"                    - {proc_desc}")
    else:
        print("  Concurrent ops  : none detected")

    print(f"\nREMOTE: {config.remote_root}")
    return util.EXIT_OK
