"""`dpush` orchestration: inspect, commit, stream, verify, publish, clean up."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import time
import uuid
from typing import Any, Optional

from . import util
from .docker_manager import DockerManager
from .rclone_manager import RcloneManager
from . import stream
from .version_manager import (
    CloudStore, build_checksums, manifest_artifacts, parse_target, validate_env,
)
from .volume_manager import MountPlan, analyze_mounts, find_instance_root, load_instance_meta
from .cleanup import cleanup_local


def image_ref_for(config, env: str, tag: str) -> str:
    base = re.sub(r"[^a-z0-9._-]+", "-", env.lower())
    base = re.sub(r"[-._]{2,}", "-", base).strip(".-")
    if not base:
        base = "env"
    if base != env:
        base += "-" + hashlib.sha1(env.encode()).hexdigest()[:8]
    ref = f"docker-drive/{base}:{tag}"
    # Validate by asking Docker at commit time; this catches pathological tags early.
    if len(ref) > 255:
        ref = f"docker-drive/{base[:80]}-{hashlib.sha1(env.encode()).hexdigest()[:8]}:{tag}"
    return ref


def eligible_containers(docker: DockerManager, config, env: str) -> list[dict[str, Any]]:
    out = []
    for c in docker.inspect_all_containers():
        name = docker.container_name(c)
        labels = (c.get("Config") or {}).get("Labels") or {}
        labelled = labels.get(config.label_env) == env
        named = name == env
        if labelled or named:
            out.append(c)
    return sorted(out, key=lambda c: docker.container_name(c))


def select_source(docker: DockerManager, config, env: str, from_name: Optional[str]) -> dict[str, Any]:
    if from_name:
        if not docker.container_exists(from_name):
            raise util.ConflictError(f"source container not found: {from_name}")
        c = docker.inspect_container(from_name)
        labels = (c.get("Config") or {}).get("Labels") or {}
        name = docker.container_name(c)
        if name != env and labels.get(config.label_env) != env:
            raise util.ConflictError(
                f"source container {from_name!r} does not belong to environment {env!r}"
            )
        return c
    eligible = eligible_containers(docker, config, env)
    if not eligible:
        raise util.ConflictError(
            f"no local container found for environment {env!r}",
            "Expected a container named exactly the environment, or a restored instance.",
        )
    if len(eligible) > 1:
        names = [docker.container_name(c) for c in eligible]
        raise util.ConflictError(
            f"multiple local instances of {env!r} exist; choose one explicitly:\n  "
            + "\n  ".join(f"dpush {env}:<tag> --from {n}" for n in names),
            "Automatic selection is refused when the source is ambiguous.",
        )
    return eligible[0]


def _is_app_owned_bind(config, docker, c, source: str) -> bool:
    root = find_instance_root(source)
    if not root:
        return False
    meta = load_instance_meta(root)
    if not meta or meta.get("app_owned") is not True:
        return False
    labels = (c.get("Config") or {}).get("Labels") or {}
    return not meta.get("container") or meta.get("container") == labels.get(config.label_instance) or meta.get("container") == docker.container_name(c)


def resolve_bind_authorizations(args, config, docker, c, plans: list[MountPlan],
                                *, non_interactive: bool) -> set[str]:
    """Authorize deletion of external bind paths before the source is stopped."""
    external = [p.source for p in plans if p.kind == "bind" and not _is_app_owned_bind(config, docker, c, p.source)]
    authorized: set[str] = set()
    for raw in getattr(args, "authorize_bind_delete", None) or []:
        if not os.path.isabs(raw):
            raise util.UsageError(f"--authorize-bind-delete requires an absolute path: {raw!r}")
        real = os.path.realpath(raw)
        match = None
        for src in external:
            if os.path.realpath(src) == real:
                match = src
                break
        if not match:
            raise util.UsageError(
                f"--authorize-bind-delete path is not an external bind source of this container: {raw}"
            )
        authorized.add(match)
    if getattr(args, "delete_binds", False):
        missing = [s for s in external if s not in authorized]
        if missing and getattr(args, "yes", False):
            authorized.update(missing)
        elif missing:
            if non_interactive or not sys.stdin.isatty() or not sys.stdout.isatty():
                raise util.UsageError(
                    "refusing to delete external bind data non-interactively without --yes:\n  "
                    + "\n  ".join(missing),
                    "Use --authorize-bind-delete PATH for each path, or --delete-binds --yes.",
                )
            print("The following bind-mounted host paths will be DELETED after a verified backup:")
            for s in missing:
                print("  " + s)
            ans = input("Type 'delete' to authorize all listed paths: ").strip()
            if ans != "delete":
                raise util.UsageError("bind deletion not authorized; aborting before any changes")
            authorized.update(missing)
    return authorized


def _container_config(c: dict[str, Any], docker: DockerManager, plans: list[MountPlan],
                      committed_id: str, image_ref: str, manifest_extra: dict[str, Any]) -> dict[str, Any]:
    cfg = c.get("Config") or {}
    host = c.get("HostConfig") or {}
    networks = (c.get("NetworkSettings") or {}).get("Networks") or {}
    return {
        "schema_version": util.SCHEMA_VERSION,
        "captured_at": util.utc_now(),
        "container": {
            "id": c.get("Id"),
            "name": docker.container_name(c),
            "created": c.get("Created"),
            "platform": c.get("Platform"),
            "state": {k: (c.get("State") or {}).get(k) for k in ("Status", "Running", "ExitCode", "StartedAt", "FinishedAt")},
        },
        "image": {
            "id": committed_id,
            "local_ref": image_ref,
            "source_image_id": c.get("Image"),
            "source_image_ref": cfg.get("Image"),
        },
        "config": {
            "Hostname": cfg.get("Hostname"),
            "Domainname": cfg.get("Domainname"),
            "User": cfg.get("User"),
            "AttachStdin": cfg.get("AttachStdin"),
            "AttachStdout": cfg.get("AttachStdout"),
            "AttachStderr": cfg.get("AttachStderr"),
            "Tty": cfg.get("Tty"),
            "OpenStdin": cfg.get("OpenStdin"),
            "StdinOnce": cfg.get("StdinOnce"),
            "Env": cfg.get("Env") or [],
            "Cmd": cfg.get("Cmd"),
            "Image": cfg.get("Image"),
            "Volumes": cfg.get("Volumes"),
            "WorkingDir": cfg.get("WorkingDir"),
            "Entrypoint": cfg.get("Entrypoint"),
            "Labels": cfg.get("Labels") or {},
            "ExposedPorts": cfg.get("ExposedPorts") or {},
            "Healthcheck": cfg.get("Healthcheck"),
        },
        "host_config": {
            key: host.get(key) for key in (
                "Binds", "PortBindings", "RestartPolicy", "NetworkMode", "Privileged",
                "CapAdd", "CapDrop", "SecurityOpt", "Devices", "DeviceRequests",
                "ShmSize", "Memory", "MemorySwap", "MemoryReservation", "NanoCpus",
                "CpuShares", "CpuQuota", "CpusetCpus", "CpusetMems", "PidsLimit",
                "Ulimits", "ReadonlyRootfs", "Dns", "DnsOptions", "DnsSearch",
                "ExtraHosts", "GroupAdd", "LogConfig", "Init", "IpcMode", "PidMode",
                "UTSMode", "UsernsMode", "CgroupnsMode", "OomScoreAdj", "AutoRemove",
            )
        },
        "mounts": [p.to_manifest() for p in plans],
        "networks": {name: {"aliases": (meta or {}).get("Aliases") or [], "ip": (meta or {}).get("IPAddress")}
                     for name, meta in networks.items()},
        "platform": manifest_extra.get("platform"),
        "architecture": manifest_extra.get("architecture"),
        "os": manifest_extra.get("os"),
    }


def _restore_notes(plans: list[MountPlan]) -> list[str]:
    notes = [
        "Named/anonymous volumes are restored as bind-backed local Docker volumes under volumes/.",
        "Bind mounts are rebased under binds/; original absolute host paths are never written during restore.",
        "The container is attached to a new per-instance bridge network; the original network name is not reused.",
    ]
    if any(p.kind == "volume" for p in plans):
        notes.append("Volume archives are extracted by a root helper container to preserve numeric UID/GID, ACLs and xattrs.")
    return notes


def _unsupported(c: dict[str, Any]) -> list[str]:
    host = c.get("HostConfig") or {}
    out = []
    if host.get("AutoRemove"):
        out.append("AutoRemove (--rm) is not reproduced")
    if host.get("VolumesFrom"):
        out.append("VolumesFrom is not reproduced")
    if host.get("Links"):
        out.append("Legacy links are not reproduced")
    if host.get("NetworkMode") in ("host", "none") or str(host.get("NetworkMode", "")).startswith("container:"):
        out.append(f"original NetworkMode {host.get('NetworkMode')!r} is replaced by an isolated bridge network")
    if host.get("PidMode") == "host":
        out.append("host PID namespace is not reproduced")
    if host.get("IpcMode") == "host":
        out.append("host IPC namespace is not reproduced")
    if host.get("UsernsMode"):
        out.append("user namespace mode is not reproduced")
    return out


def run_push(args, config) -> int:
    started = time.monotonic()
    env, tag = parse_target(args.target)
    docker = DockerManager(config)
    rclone = RcloneManager(config)
    cloud = CloudStore(rclone)
    image_ref = image_ref_for(config, env, tag)
    run_id = cloud.new_run_id()
    staging_remote = cloud.staging_path(env, tag, run_id)
    progress = (bool(config.ui.get("progress", True)) and not getattr(args, "no_progress", False)
                and util.is_tty())
    source: Optional[dict[str, Any]] = None
    was_running = False
    stopped = False
    committed_id: Optional[str] = None
    committed_info: Optional[dict[str, Any]] = None
    source_image_info: Optional[dict[str, Any]] = None
    published = False
    cleanup_done = False
    local_manifest_bytes = b""
    local_checksums_bytes = b""
    dry_run = bool(getattr(args, "dry_run", False))
    staging_created = False
    staging_purged = False

    with util.operation_locks(
        config,
        env=env,
        operation=f"dpush {env}:{tag}",
        env_timeout=float(getattr(args, "lock_timeout", 60)),
        remote_timeout=getattr(args, "remote_lock_timeout", None),
        use_remote_lock=(not dry_run) and (not bool(getattr(args, "no_remote_lock", False))),
    ):
        run_tmp = os.path.join(config.tmp_dir, run_id)
        os.makedirs(run_tmp, mode=0o700, exist_ok=True)
        try:
            # [1/8]
            util.print_step(1, 8, "Inspecting container and mounts")
            docker.daemon_ok()
            source = select_source(docker, config, env, getattr(args, "from_container", None))
            source_name = docker.container_name(source)
            source = docker.inspect_container_with_size(source_name)
            labels = (source.get("Config") or {}).get("Labels") or {}
            was_running = bool((source.get("State") or {}).get("Running"))
            plans = analyze_mounts(source, docker)
            bind_external = [p.source for p in plans if p.kind == "bind" and not _is_app_owned_bind(config, docker, source, p.source)]
            print(f"  Source      : {source_name} ({'running' if was_running else 'stopped'})")
            print(f"  Mounts      : {len([p for p in plans if p.kind == 'volume'])} volume(s), "
                  f"{len([p for p in plans if p.kind == 'bind'])} bind(s)")
            if bind_external:
                print(f"  External binds: {len(bind_external)} (retained unless explicitly authorized)")
            authorized = resolve_bind_authorizations(
                args, config, docker, source, plans,
                non_interactive=bool(getattr(args, "dry_run", False)),
            )

            # [2/8]
            util.print_step(2, 8, "Validating Docker, Google Drive and version")
            source_image_info = docker.inspect_image(source.get("Image") or (source.get("Config") or {}).get("Image") or "")
            platform = f"{source_image_info.get('Os')}/{source_image_info.get('Architecture')}"
            rclone.warn_shared_client_id()
            if dry_run:
                cloud_ok = rclone.stat(config.remote_root) is not None
                if not cloud_ok:
                    raise util.AppError(f"remote directory does not exist: {config.remote_root}")
            else:
                rclone.check(create_root=True)
                if getattr(args, "replace_incomplete", False):
                    complete = cloud.read_complete(env, tag)
                    if complete and complete.get("status") == "complete":
                        raise util.ConflictError(
                            f"version already exists and is immutable: {env}:{tag}",
                            "Use a new tag. Existing published versions are never overwritten.",
                        )
                    cloud.purge_incomplete(env, tag)
                else:
                    cloud.check_publish_conflict(env, tag)
            docker.ensure_helper_image()
            free_tmp = util.disk_usage(config.tmp_dir).free
            if free_tmp < 200 * 1024 * 1024:
                raise util.SpaceError(f"not enough free space for temporary metadata: {util.format_bytes(free_tmp)} available")
            print(f"  Target      : {config.remote_root}/{env}/{tag}")
            print(f"  Image ref   : {image_ref}")
            if getattr(args, "dry_run", False):
                print("\nDRY RUN — no container, image, volume or remote object will be modified.\n")
                print("Planned backup components:")
                print(f"  image.tar.gz            {util.format_bytes(int(source_image_info.get('Size') or 0))} (uncompressed)")
                for p in plans:
                    kind = p.kind
                    print(f"  {p.archive_rel:<24} {p.destination} ({kind}{', read-only' if p.read_only else ''})")
                print("\nExternal bind cleanup:")
                for p in plans:
                    if p.kind == "bind":
                        if _is_app_owned_bind(config, docker, source, p.source):
                            mode = "delete with app-owned instance"
                        elif p.source in authorized:
                            mode = "delete (authorized)"
                        else:
                            mode = "retain (default)"
                        print(f"  {p.source} [{mode}]")
                print("\nWould publish latest only after all components verify.")
                return util.EXIT_OK

            # [3/8]
            util.print_step(3, 8, "Stopping container and committing image")
            if was_running:
                docker.stop(source_name, timeout=int(config.docker.get("stop_timeout_seconds", 30)))
                stopped = True
                print(f"  Stopped {source_name}")
            try:
                committed_id = docker.commit(source_name, image_ref)
                committed_info = docker.inspect_image(committed_id)
                print(f"  Committed   : {committed_id[:19]} -> {image_ref}")
            except Exception:
                if stopped and was_running:
                    with __import__("contextlib").suppress(Exception):
                        docker.start(source_name)
                raise

            # [4/8]
            util.print_step(4, 8, "Streaming image to Google Drive")
            staging_created = True
            image_rel = "image.tar.gz"
            image_remote = staging_remote + "/" + image_rel
            image_result = stream.upload_stream(
                config, docker.save_cmd(image_ref), image_remote, "image",
                retries=int(config.rclone.get("retries", 3) or 1),
                progress_enabled=progress, run_id=run_id,
            )
            print(f"  Uploaded    : {util.format_bytes(image_result.compressed_size)} "
                  f"({util.format_bytes(image_result.compressed_size / max(0.001, image_result.elapsed))}/s, "
                  f"{util.format_duration(image_result.elapsed)})")
            artifacts = [{
                "path": image_rel,
                "sha256": image_result.sha256,
                "size": image_result.compressed_size,
                "kind": "image",
            }]

            # [5/8]
            util.print_step(5, 8, "Backing up persistent volumes and bind mounts")
            mount_entries = []
            total_mount_raw = 0
            for p in plans:
                producer = docker.tar_create_cmd(volume=p.source) if p.kind == "volume" else docker.tar_create_cmd(bind_path=p.source)
                label = p.archive_rel
                res = stream.upload_stream(
                    config, producer, staging_remote + "/" + p.archive_rel, label,
                    retries=int(config.rclone.get("retries", 3) or 1),
                    progress_enabled=progress, run_id=run_id,
                )
                artifacts.append({
                    "path": p.archive_rel,
                    "sha256": res.sha256,
                    "size": res.compressed_size,
                    "kind": p.kind,
                })
                entry = p.to_manifest()
                entry.update({
                    "archive_size": res.compressed_size,
                    "archive_sha256": res.sha256,
                    "uncompressed_size": int(res.uncompressed_size or 0),
                })
                mount_entries.append(entry)
                total_mount_raw += int(res.uncompressed_size or 0)
                print(f"  {p.kind:<6} {p.destination:<28} {util.format_bytes(res.compressed_size):>10} compressed")

            # Container configuration (contains secrets; local mode 0600).
            cfg_obj = _container_config(
                source, docker, plans, committed_id, image_ref,
                {
                    "platform": platform,
                    "architecture": committed_info.get("Architecture"),
                    "os": committed_info.get("Os"),
                },
            )
            meta_dir = os.path.join(run_tmp, "meta")
            os.makedirs(meta_dir, mode=0o700, exist_ok=True)
            cfg_path = os.path.join(meta_dir, "container-config.json")
            util.atomic_write_json(cfg_path, cfg_obj, mode=0o600)
            cfg_sha = util.sha256_file(cfg_path)
            cfg_size = util.file_size(cfg_path)
            artifacts.append({"path": "container-config.json", "sha256": cfg_sha, "size": cfg_size, "kind": "config"})

            # Manifest (small local metadata file only).
            image_size = int(committed_info.get("Size") or 0)
            required_disk = image_size + total_mount_raw + 512 * 1024 * 1024
            manifest = {
                "schema_version": util.SCHEMA_VERSION,
                "tool_version": util.TOOL_VERSION,
                "environment": env,
                "version": tag,
                "backup_status": "complete",
                "created_at": util.utc_now(),
                "source_container": {
                    "name": source_name,
                    "id": source.get("Id"),
                    "original_image_id": source.get("Image"),
                    "original_image_ref": (source.get("Config") or {}).get("Image"),
                    "was_running": was_running,
                    "writable_layer_bytes": int(source.get("SizeRw") or 0),
                },
                "image": {
                    "id": committed_id,
                    "local_ref": image_ref,
                    "archive": image_rel,
                    "compressed_size": image_result.compressed_size,
                    "sha256": image_result.sha256,
                    "uncompressed_size": image_size,
                    "architecture": committed_info.get("Architecture"),
                    "os": committed_info.get("Os"),
                    "platform": platform,
                },
                "platform": platform,
                "architecture": committed_info.get("Architecture"),
                "os": committed_info.get("Os"),
                "mounts": mount_entries,
                "artifacts": sorted(artifacts, key=lambda x: x["path"]),
                "container_config": {
                    "path": "container-config.json",
                    "sha256": cfg_sha,
                    "size": cfg_size,
                },
                "checksums": {"path": "checksums.sha256"},
                "compression": {
                    "program": config.compression_program,
                    "level": config.compression_level,
                },
                "restore": {
                    "required_disk_bytes": required_disk,
                    "image_size_bytes": image_size,
                    "mounts_uncompressed_bytes": total_mount_raw,
                    "network_mode": "isolated-per-instance",
                },
                "notes": _restore_notes(plans),
                "unsupported": _unsupported(source),
                "labels": {
                    "source": labels,
                },
                "total_compressed_bytes": 0,
            }
            local_manifest_bytes = util.json_bytes(manifest)
            checksums_text = build_checksums(artifacts)
            local_checksums_bytes = checksums_text.encode()
            manifest["total_compressed_bytes"] = (
                sum(int(a["size"]) for a in artifacts)
                + len(local_manifest_bytes) + len(local_checksums_bytes) + 2048
            )
            local_manifest_bytes = util.json_bytes(manifest)
            manifest_path = os.path.join(meta_dir, "manifest.json")
            checksums_path = os.path.join(meta_dir, "checksums.sha256")
            util.atomic_write_bytes(manifest_path, local_manifest_bytes, mode=0o600)
            util.atomic_write_bytes(checksums_path, local_checksums_bytes, mode=0o600)
            rclone.upload_files_batch(meta_dir, staging_remote)

            # [6/8]
            util.print_step(6, 8, "Verifying backup integrity")
            deep_staging = bool(config.verification.get("verify_staging", False))
            staged = cloud.verify_staged(
                staging_remote, manifest, local_manifest_bytes, local_checksums_bytes,
                progress=progress, deep=deep_staging,
            )
            if deep_staging:
                print(f"  Verified    : {len(staged)} staged artifact(s) (SHA-256 + gzip)")
            else:
                print(f"  Checked     : {len(staged)} staged artifact(s), manifest and checksums read-back")

            # [7/8]
            util.print_step(7, 8, "Publishing version and updating latest")
            cloud.copy_and_verify(
                staging_remote, env, tag, manifest, progress=progress,
                manifest_bytes=local_manifest_bytes, checksums_bytes=local_checksums_bytes,
            )
            print("  Verified    : all published artifacts (SHA-256 + gzip)")
            complete_payload = {
                "schema_version": util.SCHEMA_VERSION,
                "status": "complete",
                "environment": env,
                "version": tag,
                "manifest_sha256": util.sha256_bytes(local_manifest_bytes),
                "manifest_size": len(local_manifest_bytes),
                "checksums_sha256": util.sha256_bytes(local_checksums_bytes),
                "artifact_count": len(artifacts),
                "complete_id": uuid.uuid4().hex,
                "published_at": util.utc_now(),
                "tool_version": util.TOOL_VERSION,
            }
            cloud.write_complete(env, tag, complete_payload)
            published = True
            try:
                cloud.update_latest(env, tag, complete_payload)
            except Exception as exc:
                raise util.AppError(
                    f"version {env}:{tag} is published and verified, but latest.json was not updated: {exc}",
                    util.EXIT_VERIFY,
                    "Local data has been retained because latest was not confirmed. Use dlist/dverify to inspect the published version.",
                )
            print(f"  Published   : {env}:{tag}; latest updated")

            # [8/8]
            util.print_step(8, 8, "Cleaning up local resources")
            if getattr(args, "keep_local", False):
                if stopped and was_running:
                    docker.start(source_name)
                print("  Kept local container and data (--keep-local)")
                local_status = "Kept (--keep-local)"
                cleanup_result = None
            else:
                cleanup_result = cleanup_local(
                    config, docker, source, plans,
                    committed_image_ref=image_ref,
                    committed_image_id=committed_id,
                    authorized_bind_paths=authorized,
                )
                cleanup_done = True
                if cleanup_result.failures:
                    local_status = f"PARTIAL — {len(cleanup_result.failures)} cleanup failure(s)"
                elif cleanup_result.retained:
                    local_status = f"Removed, with {len(cleanup_result.retained)} resource(s) retained by safety policy"
                else:
                    local_status = "Removed"
                if cleanup_result.retained:
                    print("  Retained:")
                    for item in cleanup_result.retained:
                        print(f"    - {item}")
                if cleanup_result.failures:
                    print("  Cleanup failures:", file=sys.stderr)
                    for item in cleanup_result.failures:
                        print(f"    - {item}", file=sys.stderr)

            elapsed = time.monotonic() - started
            print("\nSUCCESS\n")
            util.print_kv("Environment", env)
            util.print_kv("Version", tag)
            util.print_kv("Cloud backup", "Verified (all artifacts SHA-256 checked remotely)")
            util.print_kv("Local data", local_status)
            util.print_kv("Uploaded", util.format_bytes(sum(int(a["size"]) for a in artifacts)))
            util.print_kv("Elapsed", util.format_duration(elapsed))
            if cleanup_result is not None:
                util.print_kv("Free space", f"{util.format_bytes(cleanup_result.free_before)} -> "
                              f"{util.format_bytes(cleanup_result.free_after)}")
                util.print_kv("Reclaimed", util.format_bytes(cleanup_result.reclaimed)
                              + " (filesystem free-space delta)")
            if cleanup_result and cleanup_result.failures:
                print("\nBackup is safe and published; local cleanup was incomplete. See failures above.", file=sys.stderr)
                return util.EXIT_CLEANUP
            return util.EXIT_OK
        except BaseException as exc:
            # Never delete source data on failure. Remove only staging/temp and the
            # derived committed image; restore the source to its prior running state.
            if not published and not dry_run:
                if staging_created and not cloud.last_staging_moved and not staging_purged:
                    staging_purged = True
                    with __import__("contextlib").suppress(Exception):
                        rclone.purge(staging_remote)
                if committed_id and not cleanup_done:
                    with __import__("contextlib").suppress(Exception):
                        if not docker.image_users(committed_id):
                            docker.remove_image(image_ref)
            if stopped and was_running and source is not None and not cleanup_done:
                with __import__("contextlib").suppress(Exception):
                    docker.start(docker.container_name(source))
            if isinstance(exc, util.AppError):
                raise
            if isinstance(exc, KeyboardInterrupt):
                raise util.AppError("interrupted; source data was preserved", 130) from exc
            raise
        finally:
            shutil.rmtree(run_tmp, ignore_errors=True)
            if staging_created and not dry_run and not cloud.last_staging_moved and not staging_purged:
                staging_purged = True
                with __import__("contextlib").suppress(Exception):
                    rclone.purge(staging_remote)
