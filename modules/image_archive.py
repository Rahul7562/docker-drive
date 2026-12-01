#!/usr/bin/env python3
"""Portable container image archive utilities.

This module is intentionally self-contained (standard library only, no
imports from the rest of docker-drive) because it runs as a subprocess in
streaming pipelines:

    dpush (uDocker): tar rootfs -> produce -> pigz -> rclone rcat
    dpull (uDocker): rclone cat -> gunzip -> transcode -> udocker load -

Canonical portable format ("ddm-image-1")
-----------------------------------------
A Docker ``save`` compatible legacy archive:

    manifest.json                 [{Config, RepoTags, Layers}]
    <config-sha256>.json          image config (config/rootfs/architecture/os)
    <layer-id>/layer.tar          uncompressed single layer (the whole rootfs)
    <layer-id>/VERSION            "1.0"
    <layer-id>/json               {"id": "<layer-id>"}
    repositories                  {repo: {tag: top-layer-id}}

Both ``docker load`` and ``udocker load`` accept this shape.  Big
``docker save`` archives (OCI layout, modern Docker) are transcoded into a
flat OCI index that udocker can consume, or into the legacy shape with a
synthesized ``repositories`` file.

The producer never materializes a full-sized temporary archive: it runs the
layer tar twice (a counting pass and a streaming pass) and streams the outer
tar with a member size computed from the first pass.  If the two passes
disagree the pipeline aborts before anything is published.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import time

SCHEMA = "ddm-image-1"
CHUNK = 4 * 1024 * 1024
BLOCK = 512
SMALL_MEMBER_LIMIT = 32 * 1024 * 1024
TOTAL_BUFFER_LIMIT = 256 * 1024 * 1024
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class ArchiveError(Exception):
    """Any archive production/transcode failure (non-zero exit)."""


# --------------------------------------------------------------------------- tar


def _octal(value: int, length: int) -> bytes:
    text = ("%0*o" % (length - 1, int(value))).encode()
    if len(text) > length - 1:
        raise ArchiveError(f"tar field overflow: {value}")
    return text + b"\0"


def tar_header(name: str, size: int = 0, *, mode: int = 0o644, mtime: int = 0,
               typeflag: bytes = b"0", linkname: str = "", uid: int = 0,
               gid: int = 0, uname: str = "root", gname: str = "root") -> bytes:
    name_b = name.encode("utf-8", "surrogateescape")
    if len(name_b) > 100:
        raise ArchiveError(f"tar member name too long for ustar: {name!r}")
    link_b = linkname.encode("utf-8", "surrogateescape")
    if len(link_b) > 100:
        raise ArchiveError(f"tar link name too long: {linkname!r}")
    header = bytearray(BLOCK)
    header[0:len(name_b)] = name_b
    header[100:108] = _octal(mode, 8)
    header[108:116] = _octal(uid, 8)
    header[116:124] = _octal(gid, 8)
    header[124:136] = _octal(size, 12)
    header[136:148] = _octal(mtime, 12)
    header[148:156] = b" " * 8
    header[156:157] = typeflag
    header[157:157 + len(link_b)] = link_b
    header[257:263] = b"ustar\0"
    header[263:265] = b"00"
    header[265:265 + len(uname.encode())] = uname.encode()
    header[297:297 + len(gname.encode())] = gname.encode()
    chksum = sum(header)
    header[148:154] = ("%06o" % chksum).encode()
    header[154:155] = b"\0"
    header[155:156] = b" "
    return bytes(header)


def _padding(size: int) -> int:
    return (BLOCK - (size % BLOCK)) % BLOCK


class TarWriter:
    """Minimal POSIX ustar stream writer (files only, streamed or in memory)."""

    def __init__(self, out):
        self.out = out
        self.members: list[str] = []

    def add_bytes(self, name: str, data: bytes, *, mode: int = 0o644, mtime: int = 0) -> None:
        self.out.write(tar_header(name, len(data), mode=mode, mtime=mtime))
        self.out.write(data)
        pad = _padding(len(data))
        if pad:
            self.out.write(b"\0" * pad)
        self.members.append(name)

    def add_stream(self, name: str, size: int, fileobj, *, mode: int = 0o644,
                   mtime: int = 0, hasher=None) -> int:
        """Copy exactly ``size`` bytes from ``fileobj`` (already-open member)."""
        self.out.write(tar_header(name, size, mode=mode, mtime=mtime))
        remaining = int(size)
        written = 0
        while remaining > 0:
            chunk = fileobj.read(min(CHUNK, remaining))
            if not chunk:
                raise ArchiveError(
                    f"stream ended early for {name!r}: expected {size} bytes, got {written}"
                )
            self.out.write(chunk)
            if hasher is not None:
                hasher.update(chunk)
            remaining -= len(chunk)
            written += len(chunk)
        pad = _padding(size)
        if pad:
            self.out.write(b"\0" * pad)
        self.members.append(name)
        return written

    def close(self) -> None:
        self.out.write(b"\0" * BLOCK)
        self.out.write(b"\0" * BLOCK)
        self.out.flush()


# ----------------------------------------------------------------------- helpers


def _die(message: str, code: int = 1) -> "None":
    print(f"image-archive: {message}", file=sys.stderr)
    raise SystemExit(code)


def _read_member(tf: tarfile.TarFile, member: tarfile.TarInfo, limit: int) -> bytes:
    if member.size > limit:
        raise ArchiveError(f"metadata member too large: {member.name} ({member.size} bytes)")
    fh = tf.extractfile(member)
    if fh is None:
        return b""
    return fh.read()


def _is_metadata_name(name: str) -> bool:
    return (
        name in ("oci-layout", "manifest.json", "index.json", "repositories")
        or name.startswith("blobs/")
        or name.endswith(".json")
        or name.endswith("/json")
        or name.endswith("/VERSION")
    )


def _normalize_member(name: str) -> str:
    name = name.replace("\\", "/")
    while name.startswith("./"):
        name = name[2:]
    return name


# ----------------------------------------------------------------------- produce


def _count_pass(argv: list[str], label: str) -> int:
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as exc:
        raise ArchiveError(f"required executable not found: {argv[0]}") from exc
    total = 0
    assert proc.stdout is not None
    with proc.stdout:
        while True:
            chunk = proc.stdout.read(CHUNK)
            if not chunk:
                break
            total += len(chunk)
    stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
    rc = proc.wait()
    if rc != 0:
        raise ArchiveError(f"{label} failed (exit {rc}): {stderr.strip()[-2000:]}")
    if total <= 0:
        raise ArchiveError(f"{label} produced an empty archive")
    return total


def build_image_config(template: dict, *, diff_id: str, architecture: str,
                       platform_os: str, created: str | None = None) -> dict:
    cfg = json.loads(json.dumps(template or {}))
    created = created or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    cfg["created"] = cfg.get("created") or created
    cfg["architecture"] = cfg.get("architecture") or architecture or "amd64"
    cfg["os"] = cfg.get("os") or platform_os or "linux"
    cfg["rootfs"] = {"type": "layers", "diff_ids": [f"sha256:{diff_id}"]}
    history = cfg.get("history")
    if not isinstance(history, list) or not history:
        cfg["history"] = [{
            "created": cfg["created"],
            "created_by": "docker-drive runtime-independent backup",
        }]
    return cfg


def cmd_produce(args: argparse.Namespace) -> int:
    rootfs = os.path.abspath(args.rootfs)
    if not os.path.isdir(rootfs):
        raise ArchiveError(f"rootfs directory not found: {rootfs}")
    with open(args.config, "r", encoding="utf-8") as fh:
        template = json.load(fh)
    if not isinstance(template, dict):
        raise ArchiveError("image config template must be a JSON object")

    layer_id = args.layer_id or hashlib.sha256(
        (rootfs + "\0" + args.repo + ":" + args.tag).encode()
    ).hexdigest()
    if not HEX64.match(layer_id):
        raise ArchiveError("layer id must be 64 hex characters")

    tar_argv = [args.tar_bin, "-C", rootfs,
                "--numeric-owner", "--acls", "--xattrs", "--xattrs-include=*",
                "--sparse", "--warning=no-unknown-keyword"]
    tar_argv.extend(args.tar_flag or [])
    tar_argv.extend(["-cf", "-", "."])

    # Pass 1: count without writing anything anywhere.
    size = _count_pass(tar_argv, "rootfs tar (count pass)")
    # Pass 2: stream and hash.
    try:
        proc = subprocess.Popen(tar_argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as exc:
        raise ArchiveError(f"required executable not found: {tar_argv[0]}") from exc
    out = sys.stdout.buffer
    writer = TarWriter(out)
    hasher = hashlib.sha256()
    assert proc.stdout is not None
    try:
        writer.add_stream(f"{layer_id}/layer.tar", size, proc.stdout, hasher=hasher)
    except BaseException:
        proc.kill()
        raise
    stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
    rc = proc.wait()
    if rc != 0:
        raise ArchiveError(f"rootfs tar (stream pass) failed (exit {rc}): {stderr.strip()[-2000:]}")
    diff_id = hasher.hexdigest()

    config = build_image_config(
        template, diff_id=diff_id, architecture=args.architecture,
        platform_os=args.os, created=args.created,
    )
    config_bytes = (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()
    config_sha = hashlib.sha256(config_bytes).hexdigest()
    layer_json = (json.dumps({"id": layer_id}) + "\n").encode()
    manifest = [{
        "Config": f"{config_sha}.json",
        "RepoTags": [f"{args.repo}:{args.tag}"],
        "Layers": [f"{layer_id}/layer.tar"],
    }]
    repositories = {args.repo: {args.tag: layer_id}}

    writer.add_bytes(f"{layer_id}/VERSION", b"1.0")
    writer.add_bytes(f"{layer_id}/json", layer_json)
    writer.add_bytes(f"{config_sha}.json", config_bytes)
    writer.add_bytes("manifest.json", (json.dumps(manifest) + "\n").encode())
    writer.add_bytes("repositories", (json.dumps(repositories) + "\n").encode())
    writer.close()

    meta = {
        "layer_sha256": diff_id,
        "layer_size": size,
        "layer_id": layer_id,
        "config_sha256": config_sha,
        "config_fingerprint": _config_fingerprint(config),
        "format": SCHEMA,
    }
    if args.meta_out:
        try:
            tmp = args.meta_out + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(meta, fh, indent=2)
                fh.write("\n")
            os.replace(tmp, args.meta_out)
        except OSError as exc:
            raise ArchiveError(f"cannot write --meta-out file: {exc}") from exc
    # stdout is consumed by the pipeline; diagnostics only on stderr.
    print(json.dumps(meta), file=sys.stderr)
    return 0


def _config_fingerprint(config: dict) -> str:
    section = config.get("config") or config.get("container_config") or {}
    projection = {
        "Env": sorted(str(x) for x in (section.get("Env") or [])),
        "Cmd": section.get("Cmd"),
        "Entrypoint": section.get("Entrypoint"),
        "WorkingDir": section.get("WorkingDir") or "",
        "User": section.get("User") or "",
        "Labels": {str(k): str(v) for k, v in (section.get("Labels") or {}).items()},
    }
    return hashlib.sha256((json.dumps(projection, sort_keys=True) + "\n").encode()).hexdigest()


# --------------------------------------------------------------------- transcode


class _SmallBuffer:
    """Keeps small metadata members for analysis while preserving order."""

    def __init__(self) -> None:
        self.items: list[tuple[str, bytes, int]] = []
        self.by_name: dict[str, bytes] = {}
        self.total = 0

    def add(self, name: str, data: bytes, mode: int) -> None:
        self.items.append((name, data, mode))
        self.by_name[name] = data
        self.total += len(data)
        if self.total > TOTAL_BUFFER_LIMIT:
            raise ArchiveError(
                "image archive metadata exceeds the in-memory analysis limit; "
                "the archive is not a standard docker save file"
            )

    def emit_except(self, writer: TarWriter, skip: set[str]) -> None:
        for name, data, mode in self.items:
            if name in skip:
                continue
            writer.add_bytes(name, data, mode=mode)


def _resolve_oci_manifest(name: str, blob: bytes) -> dict:
    if not blob:
        raise ArchiveError(f"OCI manifest blob is missing or empty: {name}")
    try:
        return json.loads(blob)
    except json.JSONDecodeError as exc:
        raise ArchiveError(f"OCI manifest blob is invalid JSON: {name}") from exc


def _collect_oci_candidates(index: dict, blobs: dict[str, bytes],
                            seen: set[str] | None = None):
    """Yield (entry, platform) for every single-platform image manifest."""
    seen = seen or set()
    out = []
    for entry in index.get("manifests") or []:
        media = str(entry.get("mediaType") or "")
        digest = str(entry.get("digest") or "")
        platform = entry.get("platform") or {}
        if media.endswith("image.index.v1+json") or media.endswith("manifest.list.v2+json"):
            key = digest.split(":", 1)[-1] if ":" in digest else digest
            # Nested index blob may be named blobs/sha256/<digest> or <digest>.json.
            blob = None
            for candidate in (f"blobs/sha256/{key}", f"blobs/{digest}", f"{key}.json", digest):
                if candidate in blobs:
                    blob = blobs[candidate]
                    break
            if blob is None or key in seen:
                continue
            seen.add(key)
            nested = _resolve_oci_manifest(key, blob)
            out.extend(_collect_oci_candidates(nested, blobs, seen))
        elif media.endswith("image.manifest.v1+json") or media.endswith("v2+json"):
            if digest:
                out.append((entry, platform))
    return out


def _pick_oci_manifest(index: dict, blobs: dict[str, bytes], *, name: str | None,
                       platform: tuple[str, str] | None) -> tuple[dict, dict, str, dict]:
    candidates = _collect_oci_candidates(index, blobs)
    if not candidates:
        raise ArchiveError("the OCI index does not reference a single-platform image manifest")

    def ref_name(entry: dict) -> str:
        return str((entry.get("annotations") or {}).get("org.opencontainers.image.ref.name") or "")

    def platform_ok(plat: dict, *, strict: bool = False) -> bool:
        """Match a platform entry; unknown platform metadata is compatible.

        ``docker save`` on modern single-platform images omits ``platform`` in
        the index entry entirely, so treating "unknown" as a mismatch would
        reject perfectly valid archives.
        """
        if not platform:
            return True
        want_os, want_arch = platform
        have_os = str(plat.get("os") or "")
        have_arch = str(plat.get("architecture") or "")
        if strict:
            return (not want_os or have_os == want_os) and (not want_arch or have_arch == want_arch)
        return ((not want_os or not have_os or have_os == want_os)
                and (not want_arch or not have_arch or have_arch == want_arch))

    def real_platform(plat: dict) -> bool:
        return bool(plat.get("os")) and bool(plat.get("architecture")) \
            and str(plat.get("os")) != "unknown" and str(plat.get("architecture")) != "unknown"

    ordered = list(candidates)
    if name:
        wanted = {name, name.split(":", 1)[-1] if ":" in name else name}
        ordered.sort(key=lambda c: (ref_name(c[0]) not in wanted,))
    named = [c for c in ordered if ref_name(c[0]) in
             ({name} if name else set()) | ({name.split(":", 1)[-1]} if name and ":" in name else set())]
    if named:
        pool = [c for c in named if platform_ok(c[1], strict=True)]
        if not pool:
            pool = [c for c in named if platform_ok(c[1])]
    else:
        pool = [c for c in ordered if platform_ok(c[1], strict=True) and real_platform(c[1])]
        if not pool:
            pool = [c for c in ordered if platform_ok(c[1])]
    if not pool:
        detail = ", ".join(f"{c[1].get('os')}/{c[1].get('architecture')}" for c in ordered)
        raise ArchiveError(
            f"no image manifest matches platform "
            f"{(platform or ('any', 'any'))[0]}/{(platform or ('any', 'any'))[1]}; available: {detail}"
        )
    if len(pool) > 1 and not named:
        # Prefer the first real platform; keep deterministic by digest.
        real = [c for c in pool if real_platform(c[1])]
        if real:
            pool = real
        pool.sort(key=lambda c: str(c[0].get("digest") or ""))
    entry, plat = pool[0]
    digest = str(entry.get("digest") or "")
    key = digest.split(":", 1)[-1] if ":" in digest else digest
    blob = blobs.get(f"blobs/sha256/{key}") or blobs.get(digest) or blobs.get(f"{key}.json")
    if blob is None:
        raise ArchiveError(f"image manifest blob is missing from the archive: {digest}")
    manifest = _resolve_oci_manifest(digest, blob)
    resolved_plat = plat or {}
    config_digest = str(((manifest.get("config") or {}).get("digest")) or "")
    if not config_digest and manifest.get("config"):
        # docker save style manifest.json inside OCI: not used here.
        raise ArchiveError("selected OCI manifest has no config digest")
    return manifest, resolved_plat, digest, entry


def _legacy_top_layer_id(manifest: dict) -> str:
    layers = manifest.get("Layers") or []
    if not layers:
        raise ArchiveError("docker save manifest.json has no layers")
    last = _normalize_member(str(layers[-1]))
    return last.split("/", 1)[0]


def cmd_transcode(args: argparse.Namespace) -> int:
    out = sys.stdout.buffer
    writer = TarWriter(out)
    buf = _SmallBuffer()
    seen_names: set[str] = set()
    platform = None
    if args.platform:
        try:
            p_os, p_arch = args.platform.split("/", 1)
        except ValueError as exc:
            raise ArchiveError(f"invalid --platform: {args.platform!r}") from exc
        platform = (p_os.strip(), p_arch.strip())

    try:
        tf = tarfile.open(fileobj=sys.stdin.buffer, mode="r|")
    except tarfile.TarError as exc:
        raise ArchiveError(f"cannot read image archive: {exc}") from exc

    with tf:
        for member in tf:
            if not member.isfile():
                continue
            name = _normalize_member(member.name)
            seen_names.add(name)
            if _is_metadata_name(name) and member.size <= SMALL_MEMBER_LIMIT:
                data = _read_member(tf, member, SMALL_MEMBER_LIMIT)
                buf.add(name, data, member.mode)
                continue
            stream = tf.extractfile(member)
            if stream is None:
                continue
            writer.add_stream(name, member.size, stream, mode=member.mode)

    has_oci = "oci-layout" in buf.by_name or "oci-layout" in seen_names
    has_index = "index.json" in buf.by_name
    has_manifest = "manifest.json" in buf.by_name

    if has_oci and has_index:
        try:
            index = json.loads(buf.by_name["index.json"])
        except json.JSONDecodeError as exc:
            raise ArchiveError("OCI index.json is not valid JSON") from exc
        blobs = {k: v for k, v in buf.by_name.items() if k.startswith("blobs/")}
        manifest, plat, digest, src_entry = _pick_oci_manifest(
            index, blobs, name=args.name, platform=platform,
        )
        entry = dict(src_entry)
        entry.pop("size", None)
        raw = blobs.get(f"blobs/sha256/{digest.split(':', 1)[-1]}") or blobs.get(digest) or b""
        entry["mediaType"] = "application/vnd.oci.image.manifest.v1+json"
        entry["digest"] = digest
        entry["size"] = len(raw) if raw else int(entry.get("size") or 0)
        if plat:
            entry["platform"] = plat
        annotations = dict(entry.get("annotations") or {})
        if args.name:
            annotations["org.opencontainers.image.ref.name"] = args.name
        elif not annotations.get("org.opencontainers.image.ref.name"):
            annotations["org.opencontainers.image.ref.name"] = (
                f"docker-drive-import:{int(time.time())}"
            )
        entry["annotations"] = annotations
        label = str(annotations.get("org.opencontainers.image.ref.name") or args.name)
        flat = {"schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [entry]}
        buf.emit_except(writer, {"index.json", "manifest.json"})
        writer.add_bytes("index.json", (json.dumps(flat) + "\n").encode())
        writer.close()
        print(json.dumps({"format": "oci", "selected": digest, "name": label}),
              file=sys.stderr)
        return 0

    if has_manifest:
        try:
            manifest_doc = json.loads(buf.by_name["manifest.json"])
        except json.JSONDecodeError as exc:
            raise ArchiveError("docker save manifest.json is not valid JSON") from exc
        entries = manifest_doc if isinstance(manifest_doc, list) else [manifest_doc]
        if not entries:
            raise ArchiveError("docker save manifest.json is empty")
        repo_tags = [str(t) for e in entries for t in (e.get("RepoTags") or [])]
        if args.name:
            name = args.name
        elif repo_tags:
            name = repo_tags[0]
        else:
            raise ArchiveError("archive has no repository/tag information; "
                               "pass the expected image name explicitly")
        if ":" not in name:
            name += ":latest"
        # Validate that referenced members exist in this archive.
        for e in entries:
            for layer in e.get("Layers") or []:
                if _normalize_member(str(layer)) not in seen_names:
                    raise ArchiveError(f"archive is incomplete: missing layer {layer!r}")
            cfg = e.get("Config")
            if cfg and _normalize_member(str(cfg)) not in seen_names:
                raise ArchiveError(f"archive is incomplete: missing config {cfg!r}")
        buf.emit_except(writer, set())
        if "repositories" not in buf.by_name:
            chosen = next((e for e in entries if name in (e.get("RepoTags") or [])), entries[0])
            top = _legacy_top_layer_id(chosen)
            repo, tag = name.split(":", 1)
            writer.add_bytes("repositories",
                             (json.dumps({repo: {tag: top}}) + "\n").encode())
        writer.close()
        print(json.dumps({"format": "legacy", "name": name}), file=sys.stderr)
        return 0

    raise ArchiveError(
        "unrecognized image archive: neither OCI layout nor docker save manifest found"
    )


# ------------------------------------------------------------------------ verify


def cmd_verify(args: argparse.Namespace) -> int:
    """Read an archive on stdin and validate its structure.

    Prints one JSON object on stdout.  Exit code 0 valid, 2 invalid.
    """
    result: dict = {"valid": False, "format": "", "layer_sha256": "", "config_sha256": ""}
    tf = tarfile.open(fileobj=sys.stdin.buffer, mode="r|")
    try:
        buf = _SmallBuffer()
        seen: set[str] = set()
        layer_hasher = None
        layer_name = None
        layer_size = None
        with tf:
            for member in tf:
                if not member.isfile():
                    continue
                name = _normalize_member(member.name)
                seen.add(name)
                if name.endswith("/layer.tar"):
                    if layer_name is not None:
                        raise ArchiveError("multiple layer.tar members are not supported")
                    layer_name = name
                    layer_size = member.size
                    layer_hasher = hashlib.sha256()
                    stream = tf.extractfile(member)
                    assert stream is not None
                    remaining = member.size
                    while remaining > 0:
                        chunk = stream.read(min(CHUNK, remaining))
                        if not chunk:
                            raise ArchiveError(f"layer {name!r} is truncated")
                        layer_hasher.update(chunk)
                        remaining -= len(chunk)
                    continue
                if member.size <= SMALL_MEMBER_LIMIT:
                    data = _read_member(tf, member, SMALL_MEMBER_LIMIT)
                    buf.add(name, data, member.mode)
                else:
                    # Large non-layer member: just drain it.
                    stream = tf.extractfile(member)
                    assert stream is not None
                    remaining = member.size
                    while remaining > 0:
                        chunk = stream.read(min(CHUNK, remaining))
                        if not chunk:
                            raise ArchiveError(f"member {name!r} is truncated")
                        remaining -= len(chunk)
    except tarfile.TarError as exc:
        raise ArchiveError(f"archive is not a valid tar stream: {exc}") from exc

    if layer_name and layer_hasher:
        result["layer_sha256"] = layer_hasher.hexdigest()
        result["layer_size"] = layer_size
    if "manifest.json" in buf.by_name:
        try:
            manifest_doc = json.loads(buf.by_name["manifest.json"])
        except json.JSONDecodeError as exc:
            raise ArchiveError("manifest.json is not valid JSON") from exc
        entries = manifest_doc if isinstance(manifest_doc, list) else [manifest_doc]
        result["format"] = "legacy"
        layers = [str(l) for e in entries for l in (e.get("Layers") or [])]
        configs = [str(e.get("Config")) for e in entries if e.get("Config")]
        if layer_name and layers and _normalize_member(layers[0]) != layer_name:
            raise ArchiveError(f"manifest references {layers[0]!r} but archive contains {layer_name!r}")
        for cfg in configs:
            if _normalize_member(cfg) in buf.by_name:
                config_bytes = buf.by_name[_normalize_member(cfg)]
                result["config_sha256"] = hashlib.sha256(config_bytes).hexdigest()
                try:
                    config_doc = json.loads(config_bytes)
                except json.JSONDecodeError as exc:
                    raise ArchiveError("image config is not valid JSON") from exc
                diff_ids = [str(x).split(":", 1)[-1]
                            for x in ((config_doc.get("rootfs") or {}).get("diff_ids") or [])]
                if result["layer_sha256"] and diff_ids and \
                        result["layer_sha256"] not in diff_ids:
                    raise ArchiveError(
                        "layer content does not match the image config diff_ids"
                    )
        if args.expected_layer_sha256 and \
                result["layer_sha256"] != args.expected_layer_sha256:
            raise ArchiveError("layer SHA-256 mismatch")
        result["valid"] = bool(layer_name and layers)
    elif "index.json" in buf.by_name and "oci-layout" in seen:
        result["format"] = "oci"
        result["valid"] = True
        if args.expected_layer_sha256:
            raise ArchiveError("layer comparison is not supported for OCI archives")
    if not result["valid"]:
        raise ArchiveError("archive structure is not a recognized image archive")
    if args.expected_config_sha256 and result["config_sha256"] and \
            result["config_sha256"] != args.expected_config_sha256:
        raise ArchiveError("config SHA-256 mismatch")
    print(json.dumps(result))
    return 0


# -------------------------------------------------------------------------- main


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="image_archive", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("produce", help="stream a canonical image archive to stdout")
    p.add_argument("--rootfs", required=True)
    p.add_argument("--config", required=True, help="JSON image config template")
    p.add_argument("--repo", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--layer-id", default="")
    p.add_argument("--architecture", default="")
    p.add_argument("--os", default="")
    p.add_argument("--created", default="")
    p.add_argument("--tar-bin", default="tar")
    p.add_argument("--tar-flag", action="append", default=[])
    p.add_argument("--meta-out", default="", help="write result JSON to this file")
    p.set_defaults(func=cmd_produce)

    p = sub.add_parser("transcode", help="transcode an image archive for udocker load")
    p.add_argument("--name", default="", help="expected repo:tag")
    p.add_argument("--platform", default="", help="os/arch to select from multi-platform archives")
    p.set_defaults(func=cmd_transcode)

    p = sub.add_parser("verify", help="validate an image archive read from stdin")
    p.add_argument("--expected-layer-sha256", default="")
    p.add_argument("--expected-config-sha256", default="")
    p.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return int(args.func(args))
    except ArchiveError as exc:
        _die(str(exc))
        return 1
    except BrokenPipeError:
        return 1


if __name__ == "__main__":
    sys.exit(main())
