"""Conservative local cleanup after a verified, published backup.

Rules:
  * Never touch resources used by another container.
  * Never delete an external bind path without explicit authorization.
  * Never delete a bind path that overlaps another container's mounts.
  * Never run docker system prune.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from . import util
from .volume_manager import MountPlan, find_instance_root, load_instance_meta


@dataclass
class CleanupResult:
    removed: list[str] = field(default_factory=list)
    retained: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    removed_bytes: int = 0
    free_before: int = 0
    free_after: int = 0
    instance_root: Optional[str] = None
    leftover_data_bytes: int = 0
    leftover_summary: str = ""

    @property
    def reclaimed(self) -> int:
        return max(0, self.free_after - self.free_before)


def _other_containers(docker, selected: str) -> list[dict[str, Any]]:
    return [c for c in docker.inspect_all_containers() if docker.container_name(c) != selected]


def _mount_keys(c: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for m in c.get("Mounts") or []:
        typ = m.get("Type")
        key = m.get("Name") if typ == "volume" else m.get("Source")
        if key:
            out.append((typ, str(key)))
    return out


def _overlaps(path: str, others: Iterable[dict[str, Any]]) -> list[str]:
    users = []
    for c in others:
        for typ, key in _mount_keys(c):
            if typ == "bind" and util.paths_overlap(key, path):
                users.append(c.get("Name", "").lstrip("/"))
    return sorted(set(users))


def _app_instance_for_container(
    config, docker, container: dict[str, Any], plans: list[MountPlan],
    *, allow_outside_home: bool = False,
) -> tuple[Optional[str], Optional[str]]:
    """Return ``(instance_root, retained_reason)`` for a verified app-owned restore dir."""
    labels = (container.get("Config") or {}).get("Labels") or {}
    instance = labels.get(config.label_instance)
    candidates: list[str] = []
    if instance:
        meta_path = config.instance_meta_path(instance)
        if os.path.isfile(meta_path):
            try:
                meta = util.read_json(meta_path)
                if meta.get("app_owned") is True and meta.get("container") == docker.container_name(container):
                    candidates.append(meta.get("instance_dir", ""))
            except Exception:
                pass
    for p in plans:
        if p.kind == "bind":
            root = find_instance_root(p.source)
            if root:
                candidates.append(root)
    candidates = [os.path.realpath(x) for x in candidates if x]
    if not candidates:
        return None, None
    root = candidates[0]
    if any(os.path.realpath(c) != root for c in candidates):
        return None, None
    meta = load_instance_meta(root)
    if not meta or meta.get("app_owned") is not True:
        return None, None
    if meta.get("container") and meta.get("container") != docker.container_name(container):
        return None, None
    home = os.path.realpath(os.path.expanduser("~"))
    if not util.path_is_within(root, home) and not allow_outside_home:
        return None, (
            f"instance directory {root} (outside ~; pass --allow-outside-home "
            "or set cleanup.allow_outside_home=true to delete it)"
        )
    return root, None


def plan_cleanup(
    config, docker, container: dict[str, Any], plans: list[MountPlan],
    *, allow_outside_home: Optional[bool] = None,
) -> dict[str, Any]:
    name = docker.container_name(container)
    others = _other_containers(docker, name)
    sharing = {}
    for p in plans:
        if p.kind == "volume":
            users = []
            for c in others:
                for typ, key in _mount_keys(c):
                    if typ == "volume" and key == p.source:
                        users.append(c.get("Name", "").lstrip("/"))
            sharing[p.source] = sorted(set(users))
        else:
            sharing[p.source] = _overlaps(p.source, others)
    cleanup_cfg = getattr(config, "cleanup", None) or {}
    allow_outside = (
        bool(allow_outside_home) if allow_outside_home is not None
        else bool(cleanup_cfg.get("allow_outside_home", False))
    )
    instance_root, retained_reason = _app_instance_for_container(
        config, docker, container, plans, allow_outside_home=allow_outside,
    )
    return {
        "container": name,
        "instance_root": instance_root,
        "instance_retained_reason": retained_reason,
        "sharing": sharing,
        "others": [c.get("Name", "").lstrip("/") for c in others],
    }


def cleanup_local(
    config,
    docker,
    container: dict[str, Any],
    plans: list[MountPlan],
    *,
    committed_image_ref: str,
    committed_image_id: str,
    authorized_bind_paths: set[str],
    remove_source_image: bool = False,
    prune_udocker_layers: bool = False,
    allow_outside_home: Optional[bool] = None,
    dry_run: bool = False,
) -> CleanupResult:
    result = CleanupResult(free_before=int(util.disk_usage(config.data_home).free))
    name = docker.container_name(container)
    labels = (container.get("Config") or {}).get("Labels") or {}
    original_image_id = container.get("Image", "")
    original_image_tags = docker.image_tags(original_image_id) if original_image_id else []
    plan = plan_cleanup(config, docker, container, plans, allow_outside_home=allow_outside_home)
    instance_root = plan["instance_root"]
    instance_retained_reason = plan.get("instance_retained_reason")
    result.instance_root = instance_root
    if instance_retained_reason:
        result.retained.append(instance_retained_reason)
    instance_meta = load_instance_meta(instance_root) if instance_root else None
    network_name = (instance_meta or {}).get("network")
    others = _other_containers(docker, name)

    # ---------------------------------------------------------------- resources
    volume_remove: list[MountPlan] = []
    for p in plans:
        if p.kind != "volume":
            continue
        users = plan["sharing"].get(p.source, [])
        if users:
            result.retained.append(f"volume {p.source} (used by: {', '.join(users)})")
            continue
        volume_remove.append(p)

    bind_delete: list[str] = []
    bind_retain: list[str] = []
    covered_by_instance: set[str] = set()
    for p in plans:
        if p.kind != "bind":
            continue
        users = plan["sharing"].get(p.source, [])
        if instance_root and util.path_is_within(os.path.realpath(p.source), instance_root):
            covered_by_instance.add(p.source)
            if users:
                result.retained.append(
                    f"instance directory {instance_root} (bind {p.source} overlaps container(s): {', '.join(users)})"
                )
                result.retained.append(f"bind {p.source}")
                # Do not delete the instance root at all if any of its paths are shared.
                instance_root = None
            continue
        if users:
            bind_retain.append(f"bind {p.source} (used by: {', '.join(users)})")
            continue
        if p.source in authorized_bind_paths:
            bind_delete.append(p.source)
        elif instance_retained_reason and find_instance_root(p.source):
            bind_retain.append(
                f"bind {p.source} (retained: app-owned instance directory is outside ~)"
            )
        else:
            bind_retain.append(
                f"bind {p.source} (retained: external path needs --authorize-bind-delete {p.source})"
            )
    if instance_root is None and covered_by_instance:
        # Instance root was disqualified above; re-add covered binds as retained explicitly.
        for src in covered_by_instance:
            if not any(f"bind {src}" in x for x in result.retained):
                bind_retain.append(f"bind {src} (retained: instance data is shared)")
    result.retained.extend(bind_retain)

    if dry_run:
        for p in volume_remove:
            result.removed.append(f"volume {p.source}")
        if instance_root:
            result.removed.append(f"instance directory {instance_root}")
        for src in bind_delete:
            result.removed.append(f"bind {src}")
        result.removed.append(f"container {name}")
        result.removed.append(f"image {committed_image_ref}")
        ours = (list(original_image_tags) if remove_source_image
                else [t for t in original_image_tags if t.startswith("docker-drive/")])
        for tag in ours:
            result.removed.append(f"image {tag}")
        if prune_udocker_layers and hasattr(docker, "prune_unused_layers"):
            result.removed.append("orphaned uDocker layers and empty repo dirs")
        return result

    # Measure before deleting.
    if instance_root:
        result.removed_bytes += docker.path_size(instance_root)
    for src in bind_delete:
        result.removed_bytes += docker.path_size(src)

    # Stop (if still running) and remove the selected container.
    try:
        state = container.get("State") or {}
        if state.get("Running"):
            timeout_cfg = (
                config.udocker if getattr(docker, "name", "docker") == "udocker"
                else config.docker
            )
            docker.stop(name, timeout=int(timeout_cfg.get("stop_timeout_seconds", 30)))
        docker.remove_container(name)
        result.removed.append(f"container {name}")
    except Exception as exc:
        result.failures.append(f"container {name}: {exc}")

    # Remove exclusively owned volumes.
    for p in volume_remove:
        try:
            if docker.volume_exists(p.source):
                docker.remove_volume(p.source)
                result.removed.append(f"volume {p.source}")
        except Exception as exc:
            result.failures.append(f"volume {p.source}: {exc}")
        if p.external_backing and p.external_device:
            if instance_root and util.path_is_within(os.path.realpath(p.external_device), instance_root):
                pass
            else:
                result.retained.append(
                    f"external volume backing data {p.external_device} (Docker volume object removed; host data retained)"
                )

    # Delete authorized external bind paths (never app-owned instance contents here).
    remote_root = getattr(config, "remote_root", "") or ""
    remote_root_real = os.path.realpath(remote_root) if os.path.isabs(remote_root) else ""
    cleanup_cfg = getattr(config, "cleanup", None) or {}
    hard_protected = [
        os.path.expanduser("~"),
        os.getcwd(),
        config.data_home,
        docker.docker_root() if hasattr(docker, "docker_root") else "",
        "/var/lib/docker",
        os.path.expanduser("~/cloud"),
        remote_root if os.path.isabs(remote_root) else "",
    ] + [str(x) for x in (cleanup_cfg.get("protected_paths") or [])]
    protected = list(hard_protected)
    if instance_root:
        protected.append(instance_root)
    all_bind_sources = [p.source for p in plans if p.kind == "bind"]
    for src in sorted(set(bind_delete), key=len, reverse=True):
        try:
            if os.path.islink(src):
                raise util.AppError("refusing to delete a symlink bind source; delete it manually after inspection")
            if remote_root_real and util.paths_overlap(os.path.realpath(src), remote_root_real):
                raise util.AppError(f"refusing to delete {src}: overlaps backup storage root {remote_root_real}")
            nested = [other for other in all_bind_sources
                      if other != src and util.path_is_within(os.path.realpath(other), os.path.realpath(src))]
            if any(other not in bind_delete for other in nested):
                result.retained.append(
                    f"bind {src} (retained: it contains another bind source that was not authorized)"
                )
                continue
            real = util.validate_deletable_path(src, protected_roots=protected)
            docker.remove_tree_as_root(real, protected_roots=protected)
            result.removed.append(f"bind {src}")
        except Exception as exc:
            result.failures.append(f"bind {src}: {exc}")

    # Delete an app-owned instance directory (contains binds, metadata, compose,
    # and bind-backed volume data).  Never delete it if shared.
    if instance_root:
        try:
            if _overlaps(instance_root, others):
                result.retained.append(f"instance directory {instance_root} (shared with another container)")
            elif remote_root_real and util.paths_overlap(os.path.realpath(instance_root), remote_root_real):
                raise util.AppError(
                    f"refusing to delete {instance_root}: overlaps backup storage root {remote_root_real}"
                )
            else:
                # Never strip hard-protected roots (e.g. ~, cwd, remote_root, data_home)
                # even if an app-owned marker was forged inside one of them.
                instance_protected = list(hard_protected)
                real = util.validate_deletable_path(instance_root, protected_roots=instance_protected)
                docker.remove_tree_as_root(real, protected_roots=instance_protected)
                result.removed.append(f"instance directory {instance_root}")
                # remove app instance metadata file
                inst = labels.get(config.label_instance)
                if inst:
                    util.remove_file(config.instance_meta_path(inst))
        except Exception as exc:
            result.failures.append(f"instance directory {instance_root}: {exc}")

    # Remove the committed image tag if no other container uses it.
    try:
        users = docker.image_users(committed_image_id)
        if users:
            result.retained.append(f"image {committed_image_ref} (used by: {', '.join(users)})")
        elif docker.image_exists(committed_image_ref):
            docker.remove_image(committed_image_ref)
            result.removed.append(f"image {committed_image_ref}")
    except Exception as exc:
        result.failures.append(f"image {committed_image_ref}: {exc}")

    # Remove exclusively-owned restored image references (docker-drive/* by
    # default, or any unused source image tag when remove_source_image=True).
    try:
        users = docker.image_users(original_image_id) if original_image_id else []
        ours = (list(original_image_tags) if remove_source_image
                else [t for t in original_image_tags if t.startswith("docker-drive/")])
        if users:
            if ours:
                result.retained.append(f"image {original_image_id[:19]} (used by: {', '.join(users)})")
        else:
            for tag in ours:
                try:
                    if docker.image_exists(tag):
                        docker.remove_image(tag)
                        result.removed.append(f"image {tag}")
                except Exception as exc:
                    result.failures.append(f"image {tag}: {exc}")
    except Exception as exc:
        result.failures.append(f"original image cleanup: {exc}")

    # Prune orphaned uDocker layer blobs and empty repo dirs when requested.
    if prune_udocker_layers and hasattr(docker, "prune_unused_layers"):
        try:
            n_layers, b_layers = docker.prune_unused_layers()
            if n_layers:
                result.removed.append(f"{n_layers} orphaned uDocker layer(s) ({util.format_bytes(b_layers)})")
                result.removed_bytes += b_layers
        except Exception as exc:
            result.failures.append(f"uDocker layer prune: {exc}")

    # Remove app-managed network for a restored instance, if unused and labelled.
    if network_name:
        try:
            info = docker.network_info(network_name)
            users = docker.network_users(network_name)
            if users:
                result.retained.append(f"network {network_name} (used by: {', '.join(users)})")
            elif info and (info.get("Labels") or {}).get(config.label_managed) == "true":
                docker.remove_network(network_name)
                result.removed.append(f"network {network_name}")
            else:
                result.retained.append(f"network {network_name} (not app-managed)")
        except Exception as exc:
            result.failures.append(f"network {network_name}: {exc}")

    # For non-instance containers, remove only app metadata, never user files
    # (keep it if removing the container itself failed).
    inst = labels.get(config.label_instance)
    container_failed = any(f.startswith(f"container {name}:") for f in result.failures)
    if inst and not container_failed:
        util.remove_file(config.instance_meta_path(inst))

    if hasattr(docker, "repo_usage_bytes"):
        with util.suppress(Exception):
            usage = docker.repo_usage_bytes()
            result.leftover_data_bytes = int(usage.get("data_total") or 0)
            result.leftover_summary = (
                f"{util.format_bytes(result.leftover_data_bytes)} data "
                f"(containers {util.format_bytes(usage['containers'])}, "
                f"layers {util.format_bytes(usage['layers'])}, "
                f"repos {util.format_bytes(usage['repos'])}; "
                f"tooling {util.format_bytes(usage['tooling'])})"
            )

    result.free_after = int(util.disk_usage(config.data_home).free)
    return result
