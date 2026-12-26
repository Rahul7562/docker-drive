"""Read-only commands: dlist, dverify and dstatus."""

from __future__ import annotations

import os
from . import util
from . import runtime as runtime_mod
from .rclone_manager import RcloneManager
from .version_manager import CloudStore, parse_pull_target, validate_env


def cmd_list(args, config) -> int:
    rclone = RcloneManager(config)
    rclone.check(create_root=False)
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
    env, tag = parse_pull_target(args.target)
    rclone = RcloneManager(config)
    rclone.check(create_root=False)
    cloud = CloudStore(rclone)
    if tag == "latest":
        resolved, complete, manifest = cloud.resolve(env, "latest")
        print(f"Resolved latest -> {env}:{resolved}")
        tag = resolved
    results = cloud.verify(env, tag, deep=True, progress=(bool(config.ui.get("progress", True)) and util.is_tty()),
                           check_latest=True)
    print(f"\n{'COMPONENT':<40} {'SIZE':>10}  STATUS")
    total = 0
    for r in results:
        if r.get("status") == "SKIPPED":
            continue
        total += int(r.get("size") or 0)
        print(f"{r['path']:<40} {util.format_bytes(r.get('size')):>10}  {r.get('status','OK')}")
    print(f"\nVERIFIED: {env}:{tag} — {len([r for r in results if r.get('status') == 'OK'])} component(s), {util.format_bytes(total)}")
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
    units = {"B": 1, "kB": 1000, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4,
             "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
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


def _print_containers(docker, config) -> None:
    try:
        containers = docker.inspect_all_containers()
    except Exception as exc:
        print(f"  container listing failed: {exc}")
        return
    if not containers:
        print("  (none)")
        return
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


def cmd_status(args, config) -> int:
    primary = None
    primary_error = None
    try:
        primary = runtime_mod.detect_runtime(config, preference=getattr(args, "runtime", None))
    except util.AppError as exc:
        primary_error = exc
        primary = runtime_mod.detect_runtime(config, require=False)

    if primary is None:
        print(f"Runtime: unavailable ({primary_error.message if primary_error else 'none'})")
    else:
        forced = " (forced)" if primary.forced else ""
        print(f"Runtime: {primary.label()}{forced}")
        print(f"  detected: {primary.probe_report()}")

    other = None
    if primary is not None:
        for name in ("docker", "udocker"):
            if name == primary.name:
                continue
            alt = runtime_mod.detect_runtime(config, preference=name, require=False)
            if alt is not None:
                other = alt
                break

    rclone = RcloneManager(config)
    cloud_ok = True
    try:
        rclone.check(create_root=False)
    except Exception as exc:
        cloud_ok = False
        print(f"Cloud:  unavailable ({exc})")

    print("\nLOCAL CONTAINERS")
    if primary is not None:
        _print_containers(primary.manager, config)
    else:
        print("  (no usable runtime)")

    if other is not None:
        print(f"\nOTHER RUNTIME ({other.label()})")
        print(f"  detected: {other.probe_report()}")
        _print_containers(other.manager, config)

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
                    print(f"  {e['environment']:<24} {str(e['latest']):<18} {e['versions']:>8}  {e['latest_published'] or '-'}")
        except Exception as exc:
            print(f"  (error: {exc})")
    else:
        print("  (unavailable)")

    print("\nLOCAL STORAGE")
    if primary is not None:
        try:
            df = primary.manager.system_df()
            for key in ("images", "containers", "local volumes", "build cache"):
                item = df.get(key)
                if item:
                    size = item.get("Size", "?")
                    print(f"  {key.title():<15} {item.get('TotalCount','?'):>4} item(s)  {str(size):>12}")
            root = primary.manager.storage_root()
            usage = util.disk_usage(root)
            print(f"  {root:<40} {util.format_bytes(usage.used):>10} used / {util.format_bytes(usage.total):>10}  ({util.format_bytes(usage.free)} free)")
            if hasattr(primary.manager, "repo_usage_bytes"):
                ru = primary.manager.repo_usage_bytes()
                print(
                    f"  uDocker data   {util.format_bytes(ru['data_total']):>10}  "
                    f"(containers {util.format_bytes(ru['containers'])}, "
                    f"layers {util.format_bytes(ru['layers'])}, "
                    f"repos {util.format_bytes(ru['repos'])}; "
                    f"tooling {util.format_bytes(ru['tooling'])})"
                )
        except Exception as exc:
            print(f"  ({primary.name} usage unavailable: {exc})")
    try:
        usage = util.disk_usage(os.getcwd())
        print(f"  {os.getcwd():<40} {util.format_bytes(usage.used):>10} used / {util.format_bytes(usage.total):>10}  ({util.format_bytes(usage.free)} free)")
    except Exception:
        pass
    if os.path.isdir(config.instance_dir):
        metas = sorted(f for f in os.listdir(config.instance_dir) if f.endswith(".json"))
        print(f"  Restore metadata: {len(metas)} instance(s) in {config.instance_dir}")

    print(f"\nREMOTE: {config.remote_root}")
    return util.EXIT_OK
