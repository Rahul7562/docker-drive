# Changelog

## 2.0.1 (`udocker-drive`) — direct Drive backend, zero-leftover opt-in, portability & hardening

### Added

- Direct local/FUSE Drive filesystem backend alongside optional `rclone`:
  activated when `rclone.remote`, `--remote`, or `DOCKER_DRIVE_REMOTE_ROOT`
  starts with `/`, `~`, or `file://` (supports `file://localhost/...` and
  percent-encoded paths; rejects remote hosts and `..` traversal).
- Zero-leftover configuration preset (`config.zero-leftover.example.json`),
  keeping safe conservative defaults in `config.example.json`.
- Explicit CLI flags:
  - `dpush`: `--zero-leftover`, `--purge-source-image`,
    `--no-purge-source-image`, `--prune-udocker-layers`, `--allow-outside-home`,
    `--remote`;
  - `dpull`: `--execmode auto|P1|P2|F1|F2|F3|F4`, `--drop-image`,
    `--no-drop-image`, `--remote`;
  - `dlist`, `dverify`, `dstatus`: `--remote`.
- `cleanup.allow_outside_home` config option (default `false`) to explicitly
  opt in to deleting app-owned restore dirs outside `~` while still blocking
  protected system roots and `remote_root`.
- `docs/QUICKSTART.md` and generic reusable agent skill at
  `skills/docker-drive/SKILL.md`.
- `uDocker data` vs `tooling` breakdown in `dstatus` and post-cleanup summary.

### Fixed

- `rclone_manager.py`: hardened `purge()` against `..`, top-level roots,
  paths outside `remote_root`, and trailing-slash symlinks pointing at
  `remote_root`; added ISO-8601 UTC `ModTime` and broken-symlink resilience to
  `list_json()`/`stat()`; made local writes/uploads/copies atomic (temp +
  `fsync` + `os.replace`); restricted `move_file()` copy fallback to `EXDEV`;
  removed empty `_staging/` after `dpush`.
- `stream.py`: opened local destination before spawning producers/`gzip` with
  `{label}` context; guarded `os.write` returning `0` and mid-stream `os.read`
  `OSError`; added `os.fsync` before close; reported `SpaceError` / actual
  `OSError` (no misleading `"rclone closed the upload stream early"`); skipped
  unused `rclone` stderr temp files in local mode.
- `config.py`: fixed `file://localhost/...`, empty `file://`, non-local
  `file://host/...`, `/` with empty root, percent-encoded `..` and
  query/fragment rejection in `file://` URIs, and `rclone.root` `..` traversal.
- `udocker_manager.py` & `backup_manager.py`: reset `F1`–`F4` containers to
  `P1` temporarily before archiving `ROOT/` (preventing leaked host-absolute
  symlinks, patched `ld.so`, and patched ELF interpreters, including zero-symlink
  `F2`–`F4` containers via `is_container_portable()`) and restored prior
  execmode on `--keep-local` or failure; improved `running_pids()` (flagged
  `python -u maincmd.py`, `ld-linux`/`ROOT/` exec, `FAKECHROOT_BASE` with or
  without trailing `/`) and descendant signaling; excluded `proot` from
  `run_argv` capture; fixed nested empty dir pruning in `prune_unused_layers()`
  with a `<topdir>` lock; honored `was_running`, `inst["pid"]`, and `names`;
  avoided purging staging during `--dry-run` and duplicate staging purge on
  failure; rejected contradictory purge/no-purge flags.
- `cleanup.py`: reported outside-`~` retention explicitly; added `remote_root`
  (and all descendants inside `remote_root`) to protected deletion checks for
  both binds and instance dirs; kept instance metadata if container removal
  fails; used `config.udocker["stop_timeout_seconds"]` for uDocker.
- `restore_manager.py`: validated `execmode` early (including `--dry-run`);
  rejected `--execmode`/`--drop-image` on Docker and contradictory
  `--drop-image`/`--no-drop-image`; blocked deleting descendants of
  `remote_root` during cleanup/replace; honored `cleanup.prune_udocker_layers`
  when dropping images and printed freed count/bytes; warned explicitly when
  `:ro` mounts cannot be enforced by uDocker.
- `version_manager.py`: ignored leftover `.ddm-tmp-*` files in
  `list_versions_fast()`.
- `stream.py`: unlinked local destination if `Popen` fails after opening it and
  closed `prev_stdout` on setup failure.
- `docker_drive.py`: fixed `--stop-timeout 0` truthy check and stale epilog.
- `install.sh`: stopped appending `:` to local/`file://` remotes; skipped
  `rclone` under `--with-deps --no-rclone` and local remotes; pinned uDocker
  download URL to `1.3.17`; defaulted `REPO_REF` to `udocker-drive`; made
  `--uninstall` preserve `config.json`/runtime data while `--purge` deletes
  everything; fixed paths containing spaces and stale `Remote check: ... is
  reachable.` output in `print_config_help()`.
- Tests & CI: added `gzip` fallback in `tests/test_helpers.py`, closed leaked
  file handles and subprocess pipes (`-W error::ResourceWarning` clean),
  made `tests/integration_test.py` backend-aware (direct filesystem failure
  injection via fake `pigz`/`gzip` wrapper), reset `config.json` before the
  direct-backend CI step, installed `pigz` in CI, and triggered CI on
  `udocker-drive`.

## 2.0.0 — runtime-independent backups

### Added

- Automatic Docker/uDocker runtime detection. Docker is preferred while
  `docker info` succeeds; uDocker is used when Docker is missing, inaccessible
  or its daemon is down. Neither operational → one clear error.
- `--runtime auto|docker|udocker` on `dpush`, `dpull` and `dstatus`, plus
  `DOCKER_DRIVE_RUNTIME` and `runtime.preference`.
- uDocker support for backup and restore:
  - `dpush` streams a portable single-layer image archive from the container
    root filesystem (no commit required, no temporary full-sized archive);
  - `dpull` transcodes Docker 25+ nested OCI archives on the fly and streams
    them into `udocker load -`;
  - detached restore start, `start.sh` launcher and process-tree stop;
  - mount recovery from docker-drive instance metadata, plus `--mount` for
    unmanaged external binds.
- Portable `ddm-image-1` format loadable by both `docker load` and
  `udocker load`, with layer diff-id and config-fingerprint verification.
- `--replace-incomplete` on `dpull` for interrupted restore directories.
- Runtime-aware `dstatus` (also lists the other available runtime).
- `--with-udocker` installer option.
- New configuration sections: `runtime`, `udocker`, `io`; new rclone keys
  `retry_max_delay_seconds`, `low_level_retries`, `chunk_size`; new
  verification key `verify_image_content`.
- New test suites: runtime/archive/stream unit tests, host-tar safety tests,
  and a full four-workflow end-to-end runtime matrix.
- CI job running the existing Docker end-to-end regression.

### Changed

- Streaming retries now distinguish transport failures (retried with
  exponential backoff + jitter) from deterministic producer failures (not
  retried). Interrupted uploads still restart from scratch; this is documented
  rather than overstated.
- `rclone.extra_flags` are guaranteed on every rclone invocation, including
  image, volume, bind, metadata and verification operations.
- `docker inspect` is resilient to containers removed concurrently by another
  docker-drive process.
- Cleanup no longer stalls for minutes when an optional temp object is already
  missing under retry-heavy rclone configurations.
- The portable-image manifest records the runtime, detection results, content
  digests, config fingerprint and excluded runtime paths. All new fields are
  optional for readers.
- uDocker restores sanitize container names (`.` is illegal) while keeping the
  documented instance directory name.

### Compatibility

- **Existing Docker-Drive backups require no migration.** The v1 manifest
  schema is unchanged; optional fields are added. Backups created by v1 are
  restored by Docker and uDocker (legacy archives are transcoded when needed).
- The Google Drive layout (`<env>/<tag>/`, `latest.json`, `_staging/`,
  `complete.json`, `checksums.sha256`) is unchanged.
- Existing commands, arguments and flags are preserved. Docker → Docker keeps
  using the native `docker save`/`docker load` format.
- Tag immutability, completion-marker ordering, SHA-256 verification, locking,
  cleanup authorization and protected-path rules are preserved.

### Known limitations

See `README.md` → *Limitations* and `tests/TEST_REPORT.md` → *Not executed /
unresolved validation gaps*. Notably: uDocker cannot reproduce named volumes,
networks, limits, health checks, capabilities, devices, read-only mounts or
persistent `udocker run` env/user/workdir options; 100 GB transfers, real Drive
throttling, ACLs and non-amd64 targets were not executed in the recorded test
run.
