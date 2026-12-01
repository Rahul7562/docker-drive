"""Docker inspection, streaming helpers and safe resource operations."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Iterable, Optional

from . import util
from .image_archive import _config_fingerprint as image_config_fingerprint


class DockerManager:
    name = "docker"

    def __init__(self, config):
        self.config = config
        self._helper: Optional[str] = None
        self._server_version: Optional[str] = None

    def runtime_label(self) -> str:
        if self._server_version is None:
            try:
                p = self.run(["version", "--format", "{{.Server.Version}}"], check=False)
                self._server_version = p.stdout.decode().strip() if p.returncode == 0 else ""
            except util.AppError:
                self._server_version = ""
        return f"Docker {self._server_version}".strip()

    def storage_root(self) -> str:
        return self.docker_root()

    # ------------------------------------------------- runtime-independent API
    def load_image_pipeline(self, image_ref: str, *, archive_format: str = "",
                            platform: str = "") -> list[list[str]]:
        return [self.load_cmd()]

    def image_producer_command(self, config, image_ref: str, run_tmp: str, *,
                               source: Optional[dict[str, Any]] = None
                               ) -> tuple[list[str], dict[str, Any]]:
        return self.save_cmd(image_ref), {"meta_out": "", "kind": "docker-save"}

    def image_archive_meta(self, path: str) -> dict[str, Any]:
        return {}

    def verify_loaded_image(self, image_ref: str, expected: dict[str, Any],
                            container_cfg: Optional[dict[str, Any]] = None) -> None:
        info = self.inspect_image(image_ref)
        id_kind = str(expected.get("id_kind") or "strict")
        expected_id = str(expected.get("id") or "")
        if id_kind == "strict" and expected_id:
            if info.get("Id") != expected_id:
                raise util.VerifyError(
                    f"loaded image ID mismatch: expected {expected_id}, got {info.get('Id')} for {image_ref}"
                )
        layer_sha = str(expected.get("layer_sha256") or "")
        if layer_sha:
            layers = [str(x) for x in ((info.get("RootFS") or {}).get("Layers") or [])]
            if f"sha256:{layer_sha}" not in layers:
                raise util.VerifyError(
                    f"loaded image content mismatch for {image_ref}: expected layer {layer_sha} "
                    f"not present in {', '.join(layers) or 'no layers'}"
                )
        fingerprint = str(expected.get("config_fingerprint") or "")
        if fingerprint:
            actual = image_config_fingerprint({"config": info.get("Config") or {}})
            if actual != fingerprint:
                raise util.VerifyError(
                    f"loaded image configuration mismatch for {image_ref} "
                    f"(fingerprint {actual[:16]} != expected {fingerprint[:16]})"
                )

    # ------------------------------------------------------------------ basics
    def _cmd(self, args: Iterable[str]) -> list[str]:
        return [self.config.docker_bin] + [str(a) for a in args]

    def run(self, args: Iterable[str], *, check: bool = True, timeout: Optional[float] = None,
            input_data: Optional[bytes] = None) -> subprocess.CompletedProcess:
        try:
            p = subprocess.run(
                self._cmd(args),
                input=input_data,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise util.AppError("docker executable not found", hint="Install Docker or fix PATH.") from exc
        except subprocess.TimeoutExpired as exc:
            raise util.AppError(f"docker command timed out: {' '.join(args)[:200]}") from exc
        if check and p.returncode != 0:
            raise util.AppError(
                f"docker command failed (exit {p.returncode}): docker {' '.join(args)[:200]}\n"
                + p.stderr.decode(errors="replace")[-3000:]
            )
        return p

    def run_json(self, args: Iterable[str], *, check: bool = True) -> Any:
        p = self.run(args, check=check)
        if not p.stdout.strip():
            return None
        try:
            return json.loads(p.stdout)
        except json.JSONDecodeError as exc:
            raise util.AppError(f"unexpected JSON from docker {' '.join(args)[:80]}") from exc

    def daemon_ok(self) -> None:
        p = self.run(["info"], check=False, timeout=60)
        if p.returncode != 0:
            raise util.AppError(
                "Docker daemon is not reachable:\n" + p.stderr.decode(errors="replace")[-2000:],
                hint="Ensure the daemon is running and your user can access /var/run/docker.sock.",
            )

    def docker_root(self) -> str:
        p = self.run(["info", "--format", "{{.DockerRootDir}}"])
        return p.stdout.decode().strip()

    def inspect_container(self, name_or_id: str) -> dict[str, Any]:
        p = self.run(["inspect", "--type", "container", name_or_id], check=False)
        if p.returncode != 0:
            detail = p.stderr.decode(errors="replace")
            if "no such" in detail.lower() or "not found" in detail.lower():
                raise util.AppError(f"container not found: {name_or_id}", util.EXIT_CONFLICT)
            raise util.AppError(f"cannot inspect container {name_or_id}:\n{detail[-2000:]}")
        data = json.loads(p.stdout)
        if not data:
            raise util.AppError(f"container not found: {name_or_id}", util.EXIT_CONFLICT)
        return data[0]

    def inspect_container_with_size(self, name_or_id: str) -> dict[str, Any]:
        p = self.run(["inspect", "--size", "--type", "container", name_or_id], check=False)
        if p.returncode != 0:
            raise util.AppError(f"cannot inspect container {name_or_id}:\n{p.stderr.decode(errors='replace')[-2000:]}")
        data = json.loads(p.stdout)
        if not data:
            raise util.AppError(f"container not found: {name_or_id}", util.EXIT_CONFLICT)
        return data[0]

    def inspect_image(self, ref: str) -> dict[str, Any]:
        p = self.run(["image", "inspect", ref], check=False)
        if p.returncode != 0:
            raise util.AppError(f"image not found: {ref}", util.EXIT_CONFLICT)
        data = json.loads(p.stdout)
        if not data:
            raise util.AppError(f"image not found: {ref}", util.EXIT_CONFLICT)
        return data[0]

    def image_exists(self, ref: str) -> bool:
        return self.run(["image", "inspect", ref], check=False).returncode == 0

    def container_exists(self, name: str) -> bool:
        return self.run(["inspect", "--type", "container", name], check=False).returncode == 0

    def list_containers(self) -> list[dict[str, Any]]:
        p = self.run(["ps", "-a", "--format", "{{json .}}"])
        out = []
        for line in p.stdout.decode().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def inspect_all_containers(self) -> list[dict[str, Any]]:
        p = self.run(["ps", "-aq", "--no-trunc"])
        ids = [x for x in p.stdout.decode().split() if x]
        if not ids:
            return []
        batch = self.run(["inspect"] + ids, check=False)
        if batch.returncode == 0:
            try:
                return json.loads(batch.stdout) or []
            except json.JSONDecodeError:
                pass
        # Another docker-drive process (different environment) may remove a
        # container between `ps` and `inspect`; that is not an error.  Retry
        # one by one and tolerate vanished IDs, but surface real daemon errors.
        out: list[dict[str, Any]] = []
        for cid in ids:
            q = self.run(["inspect", "--type", "container", cid], check=False)
            if q.returncode != 0:
                detail = q.stderr.decode(errors="replace").lower()
                if "no such" in detail or "not found" in detail:
                    continue
                raise util.AppError(f"cannot inspect container {cid}:\n{detail[-2000:]}")
            try:
                data = json.loads(q.stdout)
            except json.JSONDecodeError:
                continue
            if isinstance(data, list):
                out.extend(x for x in data if isinstance(x, dict))
        return out

    def list_images(self) -> list[dict[str, Any]]:
        p = self.run(["images", "--format", "{{json .}}"])
        out = []
        for line in p.stdout.decode().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def inspect_volume(self, name: str) -> dict[str, Any]:
        p = self.run(["volume", "inspect", name], check=False)
        if p.returncode != 0:
            raise util.AppError(f"volume not found: {name}")
        data = json.loads(p.stdout)
        if not data:
            raise util.AppError(f"volume not found: {name}")
        return data[0]

    def volume_exists(self, name: str) -> bool:
        return self.run(["volume", "inspect", name], check=False).returncode == 0

    def list_volumes(self) -> list[dict[str, Any]]:
        p = self.run(["volume", "ls", "--format", "{{json .}}"])
        out = []
        for line in p.stdout.decode().splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return out

    def network_exists(self, name: str) -> bool:
        return self.run(["network", "inspect", name], check=False).returncode == 0

    def network_users(self, name: str) -> list[str]:
        users = []
        for c in self.inspect_all_containers():
            networks = (c.get("NetworkSettings") or {}).get("Networks") or {}
            if name in networks:
                users.append(c.get("Name", "").lstrip("/"))
        return users

    def volume_users(self, name: str) -> list[str]:
        users = []
        for c in self.inspect_all_containers():
            for m in c.get("Mounts") or []:
                if m.get("Type") == "volume" and m.get("Name") == name:
                    users.append(c.get("Name", "").lstrip("/"))
        return users

    def image_users(self, image_id: str) -> list[str]:
        users = []
        for c in self.inspect_all_containers():
            if c.get("Image") == image_id:
                users.append(c.get("Name", "").lstrip("/"))
        return users

    def image_tags(self, image_id: str) -> list[str]:
        try:
            img = self.inspect_image(image_id)
        except util.AppError:
            return []
        return list(img.get("RepoTags") or [])

    def container_name(self, c: dict[str, Any]) -> str:
        return (c.get("Name") or "").lstrip("/")

    # --------------------------------------------------------------- lifecycle
    def stop(self, name: str, timeout: int = 30) -> None:
        p = self.run(["stop", "--time", str(timeout), name], check=False)
        if p.returncode != 0:
            detail = p.stderr.decode(errors="replace")
            if "is not running" in detail.lower():
                return
            raise util.AppError(f"failed to stop container {name}:\n{detail[-2000:]}")

    def start(self, name: str) -> None:
        p = self.run(["start", name], check=False)
        if p.returncode != 0:
            raise util.AppError(f"failed to start container {name}:\n{p.stderr.decode(errors='replace')[-2000:]}")

    def container_state(self, name: str) -> dict[str, Any]:
        c = self.inspect_container(name)
        return c.get("State") or {}

    def commit(self, container: str, image_ref: str) -> str:
        args = ["commit"]
        if self.config.docker.get("commit_no_pause", True):
            args.append("--no-pause")
        args.extend([container, image_ref])
        p = self.run(args, timeout=1800)
        image_id = p.stdout.decode().strip().splitlines()[-1].strip()
        if not image_id:
            raise util.AppError("docker commit returned no image id")
        return image_id

    def save_cmd(self, image_ref: str) -> list[str]:
        return self._cmd(["save", image_ref])

    def load_cmd(self) -> list[str]:
        return self._cmd(["load"])

    def extract_cmd(self, target_dir: str) -> list[str]:
        helper = self.ensure_helper_image()
        return self._cmd([
            "run", "--rm", "-i", "--network", "none", "--user", "0:0",
            "--security-opt", "no-new-privileges",
            "-v", f"{os.path.abspath(target_dir)}:/target",
            "--entrypoint", "tar", helper,
            "-xf", "-", "-C", "/target",
            "--numeric-owner", "--acls", "--xattrs", "--xattrs-include=*",
            "--sparse", "--warning=no-unknown-keyword",
        ])

    def tar_create_cmd(self, *, volume: Optional[str] = None, bind_path: Optional[str] = None) -> list[str]:
        helper = self.ensure_helper_image()
        if volume:
            mount = f"{volume}:/src:ro"
            target = "."
        elif bind_path:
            real = os.path.realpath(bind_path)
            if os.path.isdir(real):
                mount = f"{real}:/src:ro"
                target = "."
            elif os.path.isfile(real) or os.path.islink(real):
                parent = os.path.dirname(real)
                name = os.path.basename(real)
                mount = f"{parent}:/src:ro"
                target = "./" + name
            else:
                raise util.AppError(f"unsupported bind source type (not file/dir): {bind_path}")
        else:
            raise util.AppError("internal error: tar source not specified")
        return self._cmd([
            "run", "--rm", "--network", "none", "--user", "0:0",
            "--security-opt", "no-new-privileges",
            "-v", mount,
            "--entrypoint", "tar", helper,
            "-C", "/src",
            "--numeric-owner", "--acls", "--xattrs", "--xattrs-include=*",
            "--sparse", "--totals",
            "-cf", "-", target,
        ])

    def ensure_helper_image(self) -> str:
        if self._helper:
            return self._helper
        candidates = [self.config.docker.get("helper_image"), "debian:trixie", "debian:bookworm-slim"]
        seen = set()
        for image in candidates:
            if not image or image in seen:
                continue
            seen.add(image)
            if not self.image_exists(image):
                continue
            p = self.run(
                ["run", "--rm", "--network", "none", "--entrypoint", "tar", image, "--version"],
                check=False, timeout=120,
            )
            if p.returncode == 0 and b"GNU tar" in p.stdout:
                self._helper = image
                return image
        raise util.AppError(
            "no suitable backup helper image found (needs GNU tar with ACL/xattr/sparse support)",
            hint="docker pull debian:trixie, or set docker.helper_image in config.json to a local image containing GNU tar.",
        )

    def create_container(self, spec: dict[str, Any]) -> str:
        # Do not include the full create command in errors: --env values can
        # contain credentials.  Only Docker's own diagnostic is shown.
        p = self.run(["create"] + list(spec["args"]), check=False, timeout=300)
        if p.returncode != 0:
            raise util.AppError(
                "docker create failed (configuration may contain secrets; command omitted):\n"
                + p.stderr.decode(errors="replace")[-3000:]
            )
        cid = p.stdout.decode().strip().splitlines()[-1].strip()
        if not cid:
            raise util.AppError("docker create returned no container id")
        return cid

    def remove_container(self, name: str) -> None:
        p = self.run(["rm", name], check=False)
        if p.returncode != 0:
            detail = p.stderr.decode(errors="replace")
            if "no such" in detail.lower():
                return
            raise util.AppError(f"failed to remove container {name}:\n{detail[-2000:]}")

    def remove_image(self, ref: str) -> None:
        p = self.run(["rmi", ref], check=False)
        if p.returncode != 0:
            detail = p.stderr.decode(errors="replace")
            if "no such" in detail.lower():
                return
            if "image is being used" in detail.lower() or "container" in detail.lower():
                raise util.AppError(f"image is still in use, not removed: {ref}")
            raise util.AppError(f"failed to remove image {ref}:\n{detail[-2000:]}")

    def remove_volume(self, name: str) -> None:
        p = self.run(["volume", "rm", name], check=False)
        if p.returncode != 0:
            detail = p.stderr.decode(errors="replace")
            if "no such" in detail.lower():
                return
            raise util.AppError(f"failed to remove volume {name}:\n{detail[-2000:]}")

    def create_volume_bind(self, name: str, host_path: str, labels: dict[str, str]) -> None:
        args = [
            "volume", "create",
            "--driver", "local",
            "--opt", "type=none",
            "--opt", "o=bind",
            "--opt", "device=" + os.path.abspath(host_path),
        ]
        for k, v in labels.items():
            args.extend(["--label", f"{k}={v}"])
        args.append(name)
        self.run(args)

    def create_network(self, name: str, labels: dict[str, str]) -> None:
        args = ["network", "create", "--driver", "bridge"]
        for k, v in labels.items():
            args.extend(["--label", f"{k}={v}"])
        args.append(name)
        self.run(args)

    def network_info(self, name: str) -> Optional[dict[str, Any]]:
        p = self.run(["network", "inspect", name], check=False)
        if p.returncode != 0:
            return None
        try:
            data = json.loads(p.stdout)
            return data[0] if data else None
        except Exception:
            return None

    def path_size(self, path: str) -> int:
        """du -sb of a host path via the root helper (works for root-owned data)."""
        real = os.path.realpath(path)
        if not os.path.exists(real):
            return 0
        parent = os.path.dirname(real)
        name = os.path.basename(real)
        helper = self.ensure_helper_image()
        p = self.run([
            "run", "--rm", "--network", "none", "--user", "0:0",
            "--security-opt", "no-new-privileges",
            "-v", f"{parent}:/cleanup:ro",
            "--entrypoint", "du", helper,
            "-sb", "--", "/cleanup/" + name,
        ], check=False, timeout=600)
        if p.returncode != 0:
            return 0
        try:
            return int(p.stdout.decode().split()[0])
        except Exception:
            return 0

    def remove_network(self, name: str) -> None:
        p = self.run(["network", "rm", name], check=False)
        if p.returncode != 0:
            detail = p.stderr.decode(errors="replace")
            if "no such" in detail.lower():
                return
            raise util.AppError(f"failed to remove network {name}:\n{detail[-2000:]}")

    # ------------------------------------------------------------------ cleanup
    def remove_tree_as_root(self, path: str, *, protected_roots: Iterable[str] = ()) -> None:
        """Delete a host path via a root helper container.

        The helper only sees the path's parent directory bind-mounted at
        /cleanup, and deletes a single basename inside it.  Symlinks are not
        followed.  Catastrophic paths are rejected before Docker is invoked.
        """
        real = util.validate_deletable_path(path, protected_roots=protected_roots)
        if not os.path.lexists(real):
            return
        parent = os.path.dirname(real)
        name = os.path.basename(real)
        if parent == "/" or not name:
            raise util.AppError(f"refusing to delete unsafe path: {real}")
        helper = self.ensure_helper_image()
        p = self.run([
            "run", "--rm", "--network", "none", "--user", "0:0",
            "--security-opt", "no-new-privileges",
            "-v", f"{parent}:/cleanup",
            "--entrypoint", "rm", helper,
            "-rf", "--", "/cleanup/" + name,
        ], check=False, timeout=600)
        if p.returncode != 0:
            raise util.AppError(f"failed to delete {real} via helper:\n{p.stderr.decode(errors='replace')[-2000:]}")
        if os.path.lexists(real):
            raise util.AppError(f"path still exists after helper deletion: {real}")

    # ------------------------------------------------------------------ ports
    def published_ports(self) -> list[dict[str, Any]]:
        """Return host port bindings held by running containers."""
        result = []
        for c in self.inspect_all_containers():
            state = c.get("State") or {}
            if not state.get("Running"):
                continue
            host = c.get("HostConfig") or {}
            for container_port, bindings in (host.get("PortBindings") or {}).items():
                if not bindings:
                    continue
                port, _, proto = container_port.partition("/")
                proto = proto or "tcp"
                for b in bindings:
                    result.append({
                        "container": self.container_name(c),
                        "container_port": int(port),
                        "host_ip": b.get("HostIp", ""),
                        "host_port": int(b["HostPort"]) if b.get("HostPort") else 0,
                        "proto": proto,
                    })
        return result

    def host_port_free(self, host_ip: str, port: int, proto: str) -> bool:
        return util.host_port_free(host_ip, port, proto)

    def find_free_port(self, host_ip: str, proto: str = "tcp") -> int:
        return util.find_free_port(host_ip, proto)

    # ------------------------------------------------------------------ stats
    def container_sizes(self) -> dict[str, int]:
        out = {}
        for c in self.inspect_all_containers():
            name = self.container_name(c)
            out[name] = int(c.get("SizeRw") or 0)
        return out

    def image_size(self, image_id: str) -> int:
        try:
            return int(self.inspect_image(image_id).get("Size") or 0)
        except util.AppError:
            return 0

    def system_df(self) -> dict[str, dict[str, Any]]:
        p = self.run(["system", "df", "--format", "{{json .}}"], check=False)
        out = {}
        if p.returncode != 0:
            return out
        for line in p.stdout.decode().splitlines():
            try:
                item = json.loads(line)
                out[str(item.get("Type", "")).lower()] = item
            except json.JSONDecodeError:
                pass
        return out

    def filesystem_free(self) -> int:
        try:
            return int(util.disk_usage(self.docker_root()).free)
        except Exception:
            return 0
