"""Immutable version store, manifest/checksum validation and `latest` resolution."""

from __future__ import annotations

import contextlib
import json
import re
import uuid
from typing import Any, Optional

from . import util

ENV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


def validate_env(env: str) -> str:
    if not env or not ENV_RE.match(env) or env in (".", "..") or env.startswith("_"):
        raise util.UsageError(
            f"invalid environment name: {env!r}",
            "Use a Docker-compatible container name (letters, digits, '.', '_', '-').",
        )
    return env


def validate_tag(tag: str, *, allow_latest: bool = False) -> str:
    if tag == "latest" and not allow_latest:
        raise util.UsageError("'latest' is reserved as a reference and cannot be pushed as a version tag")
    if not tag or not TAG_RE.match(tag):
        raise util.UsageError(
            f"invalid Docker tag: {tag!r}",
            "Tags must match [A-Za-z0-9_][A-Za-z0-9_.-]{0,127}.",
        )
    return tag


def parse_target(target: str) -> tuple[str, str]:
    if not target or ":" not in target:
        raise util.UsageError(
            f"invalid target {target!r}; expected <container>:<tag>",
            "Example: dpush env-1:0.0.1",
        )
    env, tag = target.rsplit(":", 1)
    return validate_env(env), validate_tag(tag)


def parse_pull_target(target: str) -> tuple[str, str]:
    if not target or ":" not in target:
        raise util.UsageError(
            f"invalid target {target!r}; expected <container>:<tag>",
            "Example: dpull env-1:latest",
        )
    env, tag = target.rsplit(":", 1)
    validate_env(env)
    if tag == "latest":
        return env, tag
    return env, validate_tag(tag, allow_latest=True)


class CloudStore:
    def __init__(self, rclone):
        self.rclone = rclone
        self.config = rclone.config
        self.last_staging_moved: bool = False

    # ------------------------------------------------------------------ paths
    def env_dir(self, env: str) -> str:
        return self.config.env_remote(validate_env(env))

    def version_dir(self, env: str, tag: str) -> str:
        return self.config.version_remote(validate_env(env), validate_tag(tag, allow_latest=True))

    def latest_path(self, env: str) -> str:
        return self.config.rclone_path(validate_env(env), "latest.json")

    def staging_path(self, env: str, tag: str, run_id: str) -> str:
        return self.config.staging_remote(validate_env(env), validate_tag(tag), run_id)

    def new_run_id(self) -> str:
        return (
            util.utc_now().replace(":", "").replace("-", "").replace("T", "-").replace("Z", "")
            + "-"
            + uuid.uuid4().hex[:8]
        )

    def artifact_path(self, version_dir: str, rel: str) -> str:
        if not util.is_relative_safe(rel):
            raise util.VerifyError(f"unsafe artifact path: {rel!r}")
        return version_dir.rstrip("/") + "/" + rel

    # ------------------------------------------------------------------ helpers
    def _download_metadata_batch(
        self,
        remote_dir: str,
        filenames: list[str],
        *,
        limit: int = 4 * 1024 * 1024,
    ) -> Optional[dict[str, bytes]]:
        batch_fn = getattr(self.rclone, "download_metadata_batch", None)
        if callable(batch_fn):
            return batch_fn(remote_dir, filenames, max_file_bytes=limit)
        return None

    def _list_artifact_sizes(self, remote_dir: str) -> Optional[dict[str, int]]:
        """List all file sizes under remote_dir in one recursive rclone call.

        Returns None when the listing is empty (e.g., stubbed unit-test doubles)
        so callers fall back cleanly to per-file stat().
        """
        entries = self.rclone.list_json(remote_dir, recursive=True)
        if not entries:
            return None
        sizes: dict[str, int] = {}
        for item in entries:
            if item.get("IsDir"):
                continue
            rel = str(item.get("Path") or "").replace("\\", "/").lstrip("/")
            if rel:
                sizes[rel] = int(item.get("Size") or 0)
        return sizes or None

    # ------------------------------------------------------------------ read
    def read_complete(self, env: str, tag: str) -> Optional[dict[str, Any]]:
        path = self.artifact_path(self.version_dir(env, tag), "complete.json")
        opt = getattr(self.rclone, "read_json_optional", None)
        if callable(opt):
            return opt(path, limit=1024 * 1024)
        if self.rclone.stat(path) is None:
            return None
        return self.rclone.read_json(path, limit=1024 * 1024)

    def read_latest(self, env: str) -> Optional[dict[str, Any]]:
        path = self.latest_path(env)
        opt = getattr(self.rclone, "read_json_optional", None)
        if callable(opt):
            return opt(path, limit=1024 * 1024)
        if self.rclone.stat(path) is None:
            return None
        return self.rclone.read_json(path, limit=1024 * 1024)

    def read_manifest(self, env: str, tag: str) -> dict[str, Any]:
        path = self.artifact_path(self.version_dir(env, tag), "manifest.json")
        return self.rclone.read_json(path, limit=4 * 1024 * 1024)

    def read_checksums(self, env: str, tag: str) -> tuple[str, dict[str, str]]:
        path = self.artifact_path(self.version_dir(env, tag), "checksums.sha256")
        data = self.rclone.read_bytes(path, limit=4 * 1024 * 1024)
        text = data.decode("utf-8", errors="strict")
        return util.sha256_bytes(data), parse_checksums(text)

    def latest_tag(self, env: str) -> Optional[str]:
        latest = self.read_latest(env)
        if not latest:
            return None
        tag = str(latest.get("version") or "")
        if not TAG_RE.match(tag):
            return None
        complete = self.read_complete(env, tag)
        if not complete or complete.get("status") != "complete":
            return None
        if latest.get("manifest_sha256") and latest.get("manifest_sha256") != complete.get("manifest_sha256"):
            return None
        return tag

    def resolve_with_bytes(
        self,
        env: str,
        tag: str,
        *,
        include_container_config: bool = True,
    ) -> tuple[str, dict[str, Any], dict[str, Any], bytes, bytes, Optional[bytes]]:
        """Resolve `latest` and validate metadata in minimal remote round-trips.

        Returns:
            (resolved_tag, complete, manifest, manifest_bytes, checksums_bytes, container_config_bytes)
        """
        validate_env(env)
        latest: Optional[dict[str, Any]] = None
        if tag == "latest":
            latest = self.read_latest(env)
            if not latest:
                raise util.VerifyError(f"no latest reference exists for environment {env!r}")
            resolved = str(latest.get("version") or "")
            if not TAG_RE.match(resolved):
                raise util.VerifyError(f"latest reference for {env!r} is invalid")
            tag = resolved
        else:
            validate_tag(tag, allow_latest=True)

        version_dir = self.version_dir(env, tag)
        want = ["complete.json", "manifest.json", "checksums.sha256"]
        if include_container_config:
            want.append("container-config.json")
        batch = self._download_metadata_batch(version_dir, want, limit=4 * 1024 * 1024)

        if batch is not None:
            complete_raw = batch.get("complete.json")
            if complete_raw is None:
                if latest is not None:
                    raise util.VerifyError(
                        f"latest reference for {env!r} points to {tag}, but that version is incomplete"
                    )
                raise util.VerifyError(
                    f"backup version not found or incomplete: {env}:{tag}",
                    "Use dlist to see published versions.",
                )
            try:
                complete = json.loads(complete_raw)
            except json.JSONDecodeError as exc:
                raise util.VerifyError(f"remote JSON is invalid: {version_dir}/complete.json") from exc
            if latest is not None:
                if complete.get("status") != "complete":
                    raise util.VerifyError(f"latest version {env}:{tag} is not marked complete")
                if latest.get("manifest_sha256") != complete.get("manifest_sha256"):
                    raise util.VerifyError(f"latest reference for {env!r} does not match its completion marker")

            manifest_bytes = batch.get("manifest.json")
            if manifest_bytes is None:
                raise util.VerifyError(f"manifest.json missing for {env}:{tag}")
            checksums_bytes = batch.get("checksums.sha256")
            if checksums_bytes is None:
                raise util.VerifyError(f"checksums.sha256 missing for {env}:{tag}")
            cfg_bytes = batch.get("container-config.json")
        else:
            complete = self.read_complete(env, tag)
            if not complete:
                if latest is not None:
                    raise util.VerifyError(
                        f"latest reference for {env!r} points to {tag}, but that version is incomplete"
                    )
                raise util.VerifyError(
                    f"backup version not found or incomplete: {env}:{tag}",
                    "Use dlist to see published versions.",
                )
            if latest is not None:
                if complete.get("status") != "complete":
                    raise util.VerifyError(f"latest version {env}:{tag} is not marked complete")
                if latest.get("manifest_sha256") != complete.get("manifest_sha256"):
                    raise util.VerifyError(f"latest reference for {env!r} does not match its completion marker")
            manifest_bytes = self.rclone.read_bytes(
                self.artifact_path(version_dir, "manifest.json"),
                limit=4 * 1024 * 1024,
            )
            checksums_bytes = self.rclone.read_bytes(
                self.artifact_path(version_dir, "checksums.sha256"),
                limit=4 * 1024 * 1024,
            )
            cfg_bytes = None

        manifest, _checksums, _checksums_sha = self._validate_metadata_bytes(
            env, tag, complete, manifest_bytes, checksums_bytes
        )
        return tag, complete, manifest, manifest_bytes, checksums_bytes, cfg_bytes

    def resolve(self, env: str, tag: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Resolve `latest` and validate the metadata needed before restore."""
        resolved, complete, manifest, _mbytes, _cbytes, _cfg = self.resolve_with_bytes(
            env, tag, include_container_config=False
        )
        return resolved, complete, manifest

    def validate_metadata(self, env: str, tag: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, str], str]:
        version_dir = self.version_dir(env, tag)
        batch = self._download_metadata_batch(
            version_dir,
            ["complete.json", "manifest.json", "checksums.sha256"],
            limit=4 * 1024 * 1024,
        )
        if batch is not None:
            complete_raw = batch.get("complete.json")
            if complete_raw is None:
                raise util.VerifyError(f"completion marker missing: {env}:{tag}")
            try:
                complete = json.loads(complete_raw)
            except json.JSONDecodeError as exc:
                raise util.VerifyError(f"remote JSON is invalid: {version_dir}/complete.json") from exc
            manifest_bytes = batch.get("manifest.json")
            if manifest_bytes is None:
                raise util.VerifyError(f"manifest.json missing: {env}:{tag}")
            checksums_bytes = batch.get("checksums.sha256")
            if checksums_bytes is None:
                raise util.VerifyError(f"checksums.sha256 missing: {env}:{tag}")
            manifest, checksums, checksums_sha = self._validate_metadata_bytes(
                env, tag, complete, manifest_bytes, checksums_bytes
            )
            return complete, manifest, checksums, checksums_sha

        complete = self.read_complete(env, tag)
        if not complete:
            raise util.VerifyError(f"completion marker missing: {env}:{tag}")
        manifest, checksums, checksums_sha = self._validate_metadata(env, tag, complete)
        return complete, manifest, checksums, checksums_sha

    def _validate_metadata(self, env: str, tag: str, complete: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str], str]:
        manifest_path = self.artifact_path(self.version_dir(env, tag), "manifest.json")
        manifest_bytes = self.rclone.read_bytes(manifest_path, limit=4 * 1024 * 1024)
        checksums_path = self.artifact_path(self.version_dir(env, tag), "checksums.sha256")
        checksums_bytes = self.rclone.read_bytes(checksums_path, limit=4 * 1024 * 1024)
        return self._validate_metadata_bytes(env, tag, complete, manifest_bytes, checksums_bytes)

    def _validate_metadata_bytes(
        self,
        env: str,
        tag: str,
        complete: dict[str, Any],
        manifest_bytes: bytes,
        checksums_bytes: bytes,
    ) -> tuple[dict[str, Any], dict[str, str], str]:
        if complete.get("schema_version") != util.SCHEMA_VERSION:
            raise util.VerifyError(f"unsupported completion-marker schema in {env}:{tag}")
        if complete.get("status") != "complete":
            raise util.VerifyError(f"backup {env}:{tag} is not complete")
        if complete.get("environment") != env or complete.get("version") != tag:
            raise util.VerifyError(f"completion marker identity mismatch for {env}:{tag}")

        manifest_sha = util.sha256_bytes(manifest_bytes)
        if manifest_sha != complete.get("manifest_sha256"):
            raise util.VerifyError(f"manifest SHA-256 mismatch for {env}:{tag}")
        if len(manifest_bytes) != int(complete.get("manifest_size") or -1):
            raise util.VerifyError(f"manifest size mismatch for {env}:{tag}")
        try:
            manifest = json.loads(manifest_bytes)
        except json.JSONDecodeError as exc:
            raise util.VerifyError(f"manifest is not valid JSON for {env}:{tag}") from exc
        if manifest.get("schema_version") != util.SCHEMA_VERSION:
            raise util.VerifyError(f"unsupported manifest schema in {env}:{tag}")
        if manifest.get("environment") != env or manifest.get("version") != tag:
            raise util.VerifyError(f"manifest identity mismatch for {env}:{tag}")
        if manifest.get("backup_status") != "complete":
            raise util.VerifyError(f"manifest is not marked complete for {env}:{tag}")

        try:
            checksums_text = checksums_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise util.VerifyError(f"checksums file is not valid UTF-8 for {env}:{tag}") from exc
        checksums_sha = util.sha256_bytes(checksums_bytes)
        checksums = parse_checksums(checksums_text)
        if checksums_sha != complete.get("checksums_sha256"):
            raise util.VerifyError(f"checksums file SHA-256 mismatch for {env}:{tag}")

        artifacts = manifest_artifacts(manifest)
        if set(artifacts) != set(checksums):
            missing = sorted(set(artifacts) - set(checksums))
            extra = sorted(set(checksums) - set(artifacts))
            raise util.VerifyError(
                f"checksums/manifest artifact mismatch for {env}:{tag}"
                + (f"; missing={missing}" if missing else "")
                + (f"; extra={extra}" if extra else "")
            )
        for rel, meta in artifacts.items():
            if checksums[rel] != meta["sha256"]:
                raise util.VerifyError(f"manifest/checksums SHA disagreement for {rel} in {env}:{tag}")
        if int(complete.get("artifact_count") or -1) != len(artifacts):
            raise util.VerifyError(f"artifact count mismatch for {env}:{tag}")
        return manifest, checksums, checksums_sha

    # ------------------------------------------------------------------ verify
    def verify(
        self,
        env: str,
        tag: str,
        *,
        deep: bool = True,
        progress: bool = True,
        check_latest: bool = False,
        prevalidated: Optional[tuple[dict[str, Any], dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        if prevalidated is not None:
            complete, manifest = prevalidated
        else:
            complete, manifest, _checksums, _checksums_sha = self.validate_metadata(env, tag)
        results: list[dict[str, Any]] = []
        if check_latest:
            latest = self.read_latest(env)
            results.append({
                "path": "latest.json",
                "kind": "latest",
                "status": "OK" if latest and latest.get("version") == tag else "SKIPPED",
                "size": 0,
                "sha256": "",
                "detail": "" if latest and latest.get("version") == tag else "not the latest reference",
            })
        version_dir = self.version_dir(env, tag)
        size_index = self._list_artifact_sizes(version_dir)
        for rel, meta in sorted(manifest_artifacts(manifest).items()):
            remote = self.artifact_path(version_dir, rel)
            if size_index is not None:
                if rel not in size_index:
                    raise util.VerifyError(f"missing artifact: {rel} in {env}:{tag}")
                size = size_index[rel]
            else:
                stat = self.rclone.stat(remote)
                if stat is None:
                    raise util.VerifyError(f"missing artifact: {rel} in {env}:{tag}")
                size = int(stat.get("Size") or 0)
            if size != int(meta["size"]):
                raise util.VerifyError(
                    f"size mismatch for {rel} in {env}:{tag}: manifest={meta['size']} remote={size}"
                )
            result = {
                "path": rel,
                "kind": meta.get("kind", "artifact"),
                "expected_size": int(meta["size"]),
                "expected_sha256": meta["sha256"],
            }
            if deep:
                actual_size, actual_sha = self.rclone.hash_remote(
                    remote,
                    verify_gzip=bool(self.config.verification.get("verify_gzip", True)) and rel.endswith(".gz"),
                    progress_enabled=progress,
                    label=rel,
                )
                if actual_size != int(meta["size"]):
                    raise util.VerifyError(
                        f"downloaded size mismatch for {rel} in {env}:{tag}: expected {meta['size']}, got {actual_size}"
                    )
                if actual_sha != meta["sha256"]:
                    raise util.VerifyError(
                        f"SHA-256 mismatch for {rel} in {env}:{tag}: expected {meta['sha256']}, got {actual_sha}"
                    )
                result.update({"status": "OK", "size": actual_size, "sha256": actual_sha})
            else:
                result.update({"status": "OK", "size": size, "sha256": meta["sha256"]})
            results.append(result)
        results.append({
            "path": "manifest.json",
            "kind": "manifest",
            "status": "OK",
            "size": int(complete.get("manifest_size") or 0),
            "sha256": complete.get("manifest_sha256", ""),
        })
        results.append({
            "path": "complete.json",
            "kind": "complete",
            "status": "OK",
            "size": 0,
            "sha256": "",
            "published_at": complete.get("published_at"),
        })
        return results

    # ------------------------------------------------------------------ list
    def _tree(self, path: Optional[str] = None) -> dict[str, dict[str, Any]]:
        root = self.config.remote_root if path is None else path
        entries = self.rclone.list_json(root, recursive=True)
        out: dict[str, dict[str, Any]] = {}
        for item in entries:
            if item.get("IsDir"):
                continue
            rel = str(item.get("Path") or "").replace("\\", "/")
            if rel:
                out[rel] = item
        return out

    @staticmethod
    def _latest_from_tree(tree: dict[str, dict[str, Any]], env: str, latest: Optional[dict[str, Any]]) -> Optional[str]:
        if not latest:
            return None
        tag = str(latest.get("version") or "")
        if not TAG_RE.match(tag):
            return None
        if f"{env}/{tag}/complete.json" not in tree:
            return None
        if f"{env}/{tag}/manifest.json" not in tree:
            return None
        return tag

    def list_envs(self) -> list[dict[str, Any]]:
        tree = self._tree()
        envs: dict[str, set[str]] = {}
        for rel in tree:
            parts = rel.split("/")
            if len(parts) >= 3 and not parts[0].startswith("_") and ENV_RE.match(parts[0]):
                if TAG_RE.match(parts[1]):
                    envs.setdefault(parts[0], set()).add(parts[1])
        latest_map: Optional[dict[str, dict[str, Any]]] = None
        envs_with_latest = [
            env for env in envs if f"{env}/latest.json" in tree
        ]
        batch_latest_fn = getattr(self.rclone, "download_latest_batch", None)
        if envs_with_latest and callable(batch_latest_fn):
            try:
                latest_map = batch_latest_fn(self.config.remote_root)
            except Exception:
                latest_map = None

        result = []
        for env, tags in sorted(envs.items()):
            complete_tags = [t for t in tags if f"{env}/{t}/complete.json" in tree]
            if not complete_tags:
                continue
            latest = None
            if f"{env}/latest.json" in tree:
                if latest_map is not None:
                    latest = latest_map.get(env)
                else:
                    try:
                        latest = self.read_latest(env)
                    except Exception:
                        latest = None
            latest_tag = self._latest_from_tree(tree, env, latest)
            published = []
            for tag in complete_tags:
                item = tree.get(f"{env}/{tag}/complete.json") or {}
                published.append((str(item.get("ModTime") or ""), tag))
            published.sort()
            result.append({
                "environment": env,
                "latest": latest_tag or "-",
                "versions": len(complete_tags),
                "latest_published": next((p for p, t in published if t == latest_tag), ""),
            })
        return result

    def list_versions_fast(self, env: str) -> list[dict[str, Any]]:
        """Fast listing from one recursive metadata query (no deep verify)."""
        validate_env(env)
        tree = self._tree(self.env_dir(env))
        latest = None
        if "latest.json" in tree:
            try:
                latest = self.read_latest(env)
            except Exception:
                latest = None
        latest_tag = None
        if latest:
            candidate = str(latest.get("version") or "")
            if TAG_RE.match(candidate) and f"{candidate}/complete.json" in tree and f"{candidate}/manifest.json" in tree:
                latest_tag = candidate
        tags: dict[str, dict[str, Any]] = {}
        for rel, item in tree.items():
            parts = rel.split("/")
            if len(parts) < 2 or not TAG_RE.match(parts[0]):
                continue
            tag = parts[0]
            info = tags.setdefault(tag, {"tag": tag, "size": 0, "complete": False, "published_at": ""})
            info["size"] += int(item.get("Size") or 0)
            if rel == f"{tag}/complete.json":
                info["complete"] = True
                info["published_at"] = str(item.get("ModTime") or "")
        out = []
        for tag, info in tags.items():
            if info["complete"]:
                status = "LATEST" if tag == latest_tag else "VERIFIED"
            else:
                status = "INCOMPLETE"
            out.append({
                "tag": tag, "status": status, "size": info["size"],
                "published_at": info["published_at"], "manifest_sha256": "", "artifact_count": 0,
            })
        published = [v for v in out if v["status"] in ("VERIFIED", "LATEST")]
        published.sort(key=lambda x: (x["published_at"], x["tag"]))
        incomplete = [v for v in out if v["status"] == "INCOMPLETE"]
        incomplete.sort(key=lambda x: x["tag"])
        return published + incomplete

    def list_versions(self, env: str, *, include_incomplete: bool = True) -> list[dict[str, Any]]:
        validate_env(env)
        latest = self.latest_tag(env)
        out = []
        for tag in self.rclone.list_dirs(self.env_dir(env)):
            if tag.startswith("_") or tag == "latest.json" or not TAG_RE.match(tag):
                continue
            complete = None
            try:
                complete = self.read_complete(env, tag)
            except Exception:
                complete = None
            if complete and complete.get("status") == "complete":
                try:
                    manifest = self.read_manifest(env, tag)
                except Exception:
                    manifest = {}
                published_at = str(complete.get("published_at") or "")
                status = "LATEST" if tag == latest else "VERIFIED"
                size = int(manifest.get("total_compressed_bytes") or 0)
                out.append({
                    "tag": tag, "status": status, "size": size,
                    "published_at": published_at,
                    "manifest_sha256": complete.get("manifest_sha256", ""),
                    "artifact_count": int(complete.get("artifact_count") or 0),
                })
            elif include_incomplete:
                try:
                    items = self.rclone.list_json(self.version_dir(env, tag))
                    size = sum(int(i.get("Size") or 0) for i in items if not i.get("IsDir"))
                except Exception:
                    size = 0
                out.append({
                    "tag": tag, "status": "INCOMPLETE", "size": size,
                    "published_at": "", "manifest_sha256": "", "artifact_count": 0,
                })
        published = [v for v in out if v["status"] in ("VERIFIED", "LATEST")]
        published.sort(key=lambda x: (x["published_at"], x["tag"]))
        incomplete = [v for v in out if v["status"] == "INCOMPLETE"]
        return published + incomplete

    # ------------------------------------------------------------------ publish
    def check_publish_conflict(self, env: str, tag: str) -> None:
        existing = self.rclone.stat(self.version_dir(env, tag))
        if existing is not None:
            complete = self.read_complete(env, tag)
            if complete and complete.get("status") == "complete":
                raise util.ConflictError(
                    f"version already exists and is immutable: {env}:{tag}",
                    "Use a new tag. Existing published versions are never overwritten.",
                )
            raise util.ConflictError(
                f"an incomplete version directory already exists: {env}:{tag}",
                "If you are certain it is stale, re-run with --replace-incomplete.",
            )

    def purge_incomplete(self, env: str, tag: str) -> None:
        complete = self.read_complete(env, tag)
        if complete and complete.get("status") == "complete":
            raise util.ConflictError(f"refusing to purge a complete published version: {env}:{tag}")
        self.rclone.purge(self.version_dir(env, tag))

    def verify_staged(
        self,
        staging: str,
        manifest: dict[str, Any],
        manifest_bytes: bytes,
        checksums_bytes: bytes,
        *,
        progress: bool = True,
        deep: bool = True,
    ) -> list[dict[str, Any]]:
        """Verify every uploaded component in the staging directory."""
        batch = self._download_metadata_batch(
            staging,
            ["manifest.json", "checksums.sha256"],
            limit=4 * 1024 * 1024,
        )
        if batch is not None:
            remote_manifest = batch.get("manifest.json")
            remote_checksums = batch.get("checksums.sha256")
            if remote_manifest is None:
                raise util.VerifyError("staged manifest.json is missing")
            if remote_checksums is None:
                raise util.VerifyError("staged checksums.sha256 is missing")
        else:
            remote_manifest = self.rclone.read_bytes(staging.rstrip("/") + "/manifest.json", limit=4 * 1024 * 1024)
            remote_checksums = self.rclone.read_bytes(staging.rstrip("/") + "/checksums.sha256", limit=4 * 1024 * 1024)

        if remote_manifest != manifest_bytes:
            raise util.VerifyError("staged manifest bytes do not match the locally generated manifest")
        if remote_checksums != checksums_bytes:
            raise util.VerifyError("staged checksums file does not match the locally generated checksums")

        expected = parse_checksums(checksums_bytes.decode("utf-8"))
        artifacts = manifest_artifacts(manifest)
        if set(expected) != set(artifacts):
            raise util.VerifyError("staged checksums do not match manifest artifact list")

        size_index = self._list_artifact_sizes(staging)
        results = []
        for rel, meta in sorted(artifacts.items()):
            remote = staging.rstrip("/") + "/" + rel
            if size_index is not None:
                if rel not in size_index:
                    raise util.VerifyError(f"staged artifact missing: {rel}")
                remote_size = size_index[rel]
            else:
                stat = self.rclone.stat(remote)
                if stat is None:
                    raise util.VerifyError(f"staged artifact missing: {rel}")
                remote_size = int(stat.get("Size") or 0)
            if remote_size != int(meta["size"]):
                raise util.VerifyError(f"staged artifact size mismatch: {rel}")
            if not deep:
                results.append({"path": rel, "status": "OK", "size": int(meta["size"]), "sha256": meta["sha256"]})
                continue
            actual_size, actual_sha = self.rclone.hash_remote(
                remote,
                verify_gzip=bool(self.config.verification.get("verify_gzip", True)) and rel.endswith(".gz"),
                progress_enabled=progress,
                label="verify " + rel,
            )
            if actual_size != int(meta["size"]) or actual_sha != meta["sha256"]:
                raise util.VerifyError(f"staged artifact verification failed: {rel}")
            results.append({"path": rel, "status": "OK", "size": actual_size, "sha256": actual_sha})
        return results

    def copy_and_verify(
        self,
        staging: str,
        env: str,
        tag: str,
        manifest: dict[str, Any],
        progress: bool = True,
        *,
        manifest_bytes: bytes | None = None,
        checksums_bytes: bytes | None = None,
    ) -> list[dict[str, Any]]:
        self.last_staging_moved = False
        final = self.version_dir(env, tag)
        if self.rclone.stat(final) is not None:
            raise util.ConflictError(f"version directory appeared concurrently: {env}:{tag}")

        move_fn = getattr(self.rclone, "move_dir", None)
        if callable(move_fn):
            self.last_staging_moved = bool(move_fn(staging, final))
        else:
            self.rclone.copy_tree(staging, final)
            self.last_staging_moved = False

        # Verify the published metadata too; the completion marker references these exact bytes.
        want_meta = []
        if manifest_bytes is not None:
            want_meta.append("manifest.json")
        if checksums_bytes is not None:
            want_meta.append("checksums.sha256")
        if want_meta:
            batch = self._download_metadata_batch(final, want_meta, limit=4 * 1024 * 1024)
            if manifest_bytes is not None:
                actual_manifest = (
                    batch.get("manifest.json")
                    if batch is not None
                    else self.rclone.read_bytes(final + "/manifest.json", limit=4 * 1024 * 1024)
                )
                if actual_manifest != manifest_bytes:
                    raise util.VerifyError("manifest.json changed or corrupted during publish")
            if checksums_bytes is not None:
                actual_checksums = (
                    batch.get("checksums.sha256")
                    if batch is not None
                    else self.rclone.read_bytes(final + "/checksums.sha256", limit=4 * 1024 * 1024)
                )
                if actual_checksums != checksums_bytes:
                    raise util.VerifyError("checksums.sha256 changed or corrupted during publish")

        # Independently verify every published artifact (full SHA-256 + gzip) before writing complete.json.
        size_index = self._list_artifact_sizes(final)
        results = []
        for rel, meta in sorted(manifest_artifacts(manifest).items()):
            remote = self.artifact_path(final, rel)
            if size_index is not None:
                if rel not in size_index:
                    raise util.VerifyError(f"artifact missing after publish: {rel}")
                remote_size = size_index[rel]
            else:
                stat = self.rclone.stat(remote)
                if stat is None:
                    raise util.VerifyError(f"artifact missing after publish: {rel}")
                remote_size = int(stat.get("Size") or 0)
            if remote_size != int(meta["size"]):
                raise util.VerifyError(f"artifact size mismatch after publish: {rel}")
            actual_size, actual_sha = self.rclone.hash_remote(
                remote,
                verify_gzip=bool(self.config.verification.get("verify_gzip", True)) and rel.endswith(".gz"),
                progress_enabled=progress,
                label="verify " + rel,
            )
            if actual_size != int(meta["size"]) or actual_sha != meta["sha256"]:
                raise util.VerifyError(f"artifact verification failed after publish: {rel}")
            results.append({"path": rel, "status": "OK", "size": actual_size, "sha256": actual_sha})
        return results

    def write_complete(self, env: str, tag: str, payload: dict[str, Any]) -> str:
        data = util.json_bytes(payload)
        remote = self.artifact_path(self.version_dir(env, tag), "complete.json")
        self.rclone.write_bytes(remote, data)
        # Read back and verify its exact bytes before declaring success.
        readback = self.rclone.read_bytes(remote, limit=1024 * 1024)
        if util.sha256_bytes(readback) != util.sha256_bytes(data):
            raise util.VerifyError(f"completion marker read-back mismatch for {env}:{tag}")
        return util.sha256_bytes(data)

    def update_latest(self, env: str, tag: str, complete: dict[str, Any]) -> dict[str, Any]:
        previous = None
        try:
            old = self.read_latest(env)
            previous = old.get("version") if old else None
        except Exception:
            previous = None
        payload = {
            "schema_version": util.SCHEMA_VERSION,
            "environment": env,
            "version": tag,
            "manifest_sha256": complete.get("manifest_sha256"),
            "complete_id": complete.get("complete_id"),
            "published_at": complete.get("published_at"),
            "updated_at": util.utc_now(),
            "previous_version": previous,
        }
        data = util.json_bytes(payload)
        remote = self.latest_path(env)
        tmp_remote = self.config.rclone_path(env, f".latest.json.tmp-{uuid.uuid4().hex[:10]}")
        self.rclone.write_bytes(tmp_remote, data)
        moved = False
        try:
            self.rclone.move_file(tmp_remote, remote)
            moved = True
        finally:
            if not moved:
                with contextlib.suppress(Exception):
                    self.rclone.delete_file(tmp_remote)
        readback = self.rclone.read_json(remote, limit=1024 * 1024)
        if readback.get("version") != tag or readback.get("manifest_sha256") != complete.get("manifest_sha256"):
            raise util.VerifyError(f"latest reference read-back mismatch for {env}:{tag}")
        return payload


def parse_checksums(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise util.VerifyError(f"malformed checksum line: {line!r}")
        digest, rel = parts[0].lower(), parts[1].strip()
        if rel.startswith("*"):
            rel = rel[1:]
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise util.VerifyError(f"malformed SHA-256 in checksums file: {line!r}")
        if not util.is_relative_safe(rel):
            raise util.VerifyError(f"unsafe path in checksums file: {rel!r}")
        if rel in result:
            raise util.VerifyError(f"duplicate checksum entry: {rel}")
        result[rel] = digest
    return result


def build_checksums(artifacts: list[dict[str, Any]]) -> str:
    lines = []
    for item in sorted(artifacts, key=lambda x: x["path"]):
        rel = item["path"]
        if not util.is_relative_safe(rel):
            raise util.AppError(f"unsafe artifact path: {rel!r}")
        lines.append(f"{item['sha256']}  {rel}")
    return "\n".join(lines) + "\n"


def manifest_artifacts(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    arts = manifest.get("artifacts")
    if not isinstance(arts, list) or not arts:
        raise util.VerifyError("manifest has no artifact list")
    result: dict[str, dict[str, Any]] = {}
    for item in arts:
        if not isinstance(item, dict):
            raise util.VerifyError("manifest artifact entry is not an object")
        rel = item.get("path")
        sha = item.get("sha256")
        size = item.get("size")
        if not isinstance(rel, str) or not util.is_relative_safe(rel):
            raise util.VerifyError(f"invalid artifact path in manifest: {rel!r}")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise util.VerifyError(f"invalid artifact SHA-256 in manifest: {rel}")
        if not isinstance(size, int) or size < 0:
            raise util.VerifyError(f"invalid artifact size in manifest: {rel}")
        if rel in result:
            raise util.VerifyError(f"duplicate artifact in manifest: {rel}")
        result[rel] = {"path": rel, "sha256": sha, "size": size, "kind": item.get("kind", "artifact")}
    return result
