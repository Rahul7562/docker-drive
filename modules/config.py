"""Configuration loading and path resolution."""

from __future__ import annotations

import copy
import hashlib
import os
import shutil
from typing import Any

from . import rate_limit, util

DEFAULTS: dict[str, Any] = {
    "schema": util.SCHEMA_VERSION,
    "rclone": {
        "remote": "gdrive:",
        "root": "Docker-Images",
        "config_path": "~/.config/rclone/rclone.conf",
        "transfers": 1,
        "checkers": 2,
        "tpslimit": 2,
        "tpslimit_burst": 2,
        "drive_chunk_size": "64M",
        "drive_pacer_min_sleep": "200ms",
        "drive_pacer_burst": 10,
        "drive_stop_on_upload_limit": True,
        "drive_stop_on_download_limit": False,
        "fast_list": True,
        "buffer_size": "16M",
        "low_level_retries": 20,
        "rclone_retries": 3,
        "rclone_retries_sleep": "15s",
        "contimeout_seconds": 60,
        "timeout_seconds": 600,
        "retries": 3,
        "retry_delay_seconds": 5,
        "retry_max_delay_seconds": 60,
        "serialize_remote_ops": True,
        "remote_lock_timeout_seconds": 1800,
        "extra_flags": [],
    },
    "compression": {
        "program": "auto",  # auto -> pigz when available, else gzip
        "level": 1,
        "threads": 0,  # 0 = pigz automatic
    },
    "docker": {
        "helper_image": "debian:trixie",
        "stop_timeout_seconds": 30,
        "commit_no_pause": True,
        "container_label_prefix": "com.docker-drive",
    },
    "restore": {
        "port_conflict": "fail",  # fail | auto
        "instance_separator": "--",
    },
    "cleanup": {
        "delete_binds": False,
        "protected_paths": [],
    },
    "verification": {
        "verify_gzip": True,
        "verify_staging": False,
    },
    "ui": {
        "progress": True,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class Config:
    def __init__(self, data_home: str, config_file: str, raw: dict, *, remote_override: str | None = None,
                 rclone_override: str | None = None):
        self.data_home = os.path.abspath(os.path.expanduser(data_home))
        self.config_file = os.path.abspath(os.path.expanduser(config_file))
        self.raw = raw
        self._remote_override = remote_override
        self._rclone_override = rclone_override
        self.tmp_dir = os.path.join(self.data_home, "tmp")
        self.lock_dir = os.path.join(self.data_home, "locks")
        self.instance_dir = os.path.join(self.data_home, "instances")
        self.log_dir = os.path.join(self.data_home, "logs")
        for d in (self.data_home, self.tmp_dir, self.lock_dir, self.instance_dir, self.log_dir):
            os.makedirs(d, mode=0o700, exist_ok=True)

        self.rclone = raw["rclone"]
        self.compression = raw["compression"]
        self.docker = raw["docker"]
        self.restore = raw["restore"]
        self.cleanup = raw["cleanup"]
        self.verification = raw["verification"]
        self.ui = raw["ui"]

        self.rclone_bin = rclone_override or os.environ.get("DOCKER_DRIVE_RCLONE") or "rclone"
        self.docker_bin = os.environ.get("DOCKER_DRIVE_DOCKER") or "docker"

        remote = str(self.rclone.get("remote") or "").strip()
        root = str(self.rclone.get("root") or "").strip()
        if not remote.endswith(":"):
            remote += ":"
        if remote == ":":
            raise util.AppError("configuration error: rclone.remote must name a remote (e.g. googledrive:)")
        combined = remote + root.strip("/")
        self.remote_root = (remote_override or os.environ.get("DOCKER_DRIVE_REMOTE_ROOT") or combined).rstrip("/")
        self.remote_root_overridden = bool(remote_override or os.environ.get("DOCKER_DRIVE_REMOTE_ROOT"))

        cfg_path = os.path.expanduser(str(self.rclone.get("config_path") or "")).strip()
        self.rclone_config = cfg_path if cfg_path and os.path.exists(cfg_path) else None
        self.remote_profile = rate_limit.inspect_rclone_remote(self.rclone_config, self.remote_root)

        program = str(self.compression.get("program") or "auto").lower()
        if program == "auto":
            program = "pigz" if shutil.which("pigz") else "gzip"
        if program not in ("gzip", "pigz"):
            raise util.AppError(f"unsupported compression program: {program!r} (use gzip or pigz)")
        if not shutil.which(program):
            raise util.AppError(f"compression program not found: {program}")
        self.compression_program = program
        self.compression_level = int(self.compression.get("level", 1))
        if not 1 <= self.compression_level <= 9:
            raise util.AppError("compression level must be between 1 and 9")
        self.compression_threads = int(self.compression.get("threads", 0) or 0)

        prefix = str(self.docker.get("container_label_prefix") or "com.docker-drive")
        self.label_prefix = prefix
        self.label_env = f"{prefix}.environment"
        self.label_version = f"{prefix}.version"
        self.label_instance = f"{prefix}.instance"
        self.label_managed = f"{prefix}.managed"
        self.label_manifest = f"{prefix}.manifest-sha256"

    @property
    def remote(self) -> str:
        return self.remote_root

    @property
    def remote_name(self) -> str:
        return self.remote_profile.remote_name

    @property
    def serialize_remote_ops(self) -> bool:
        return bool(self.rclone.get("serialize_remote_ops", True))

    @property
    def remote_lock_timeout(self) -> float:
        return float(self.rclone.get("remote_lock_timeout_seconds", 1800) or 1800)

    def rclone_path(self, *parts: str) -> str:
        for p in parts:
            if not p or p in (".", "..") or "/" in p or "\x00" in p or "\n" in p:
                raise util.AppError(f"invalid remote path component: {p!r}")
        return self.remote_root + "".join("/" + p for p in parts)

    def env_remote(self, env: str) -> str:
        return self.rclone_path(env)

    def version_remote(self, env: str, tag: str) -> str:
        return self.rclone_path(env, tag)

    def staging_remote(self, env: str, tag: str, run_id: str) -> str:
        # _staging is never treated as an environment.
        return self.rclone_path("_staging", f"{env}--{tag}--{run_id}")

    def lock_path(self, env: str) -> str:
        return os.path.join(self.lock_dir, f"env-{util.sanitize_component(env)}.lock")

    def remote_lock_path(self) -> str:
        """Per-remote serialization lock so concurrent pushes/pulls do not collide on Drive quota."""
        key = self.remote_name or self.remote_root
        slug = util.sanitize_component(key, max_len=48)
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
        return os.path.join(self.lock_dir, f"remote-{slug}-{digest}.lock")

    def instance_meta_path(self, instance: str) -> str:
        return os.path.join(self.instance_dir, util.sanitize_component(instance) + ".json")


def load_config(path_override: str | None = None, remote_override: str | None = None) -> Config:
    data_home = os.environ.get("DOCKER_DRIVE_HOME") or os.path.expanduser("~/.local/share/docker-drive")
    config_file = path_override or os.environ.get("DOCKER_DRIVE_CONFIG") or os.path.join(data_home, "config.json")
    raw = _deep_merge(DEFAULTS, {})
    if os.path.exists(config_file):
        try:
            user = util.read_json(config_file)
        except Exception as exc:
            raise util.AppError(f"cannot read config {config_file}: {exc}") from exc
        if not isinstance(user, dict):
            raise util.AppError(f"config must be a JSON object: {config_file}")
        raw = _deep_merge(DEFAULTS, user)
    return Config(data_home, config_file, raw, remote_override=remote_override)
