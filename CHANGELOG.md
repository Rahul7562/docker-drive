# Changelog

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
