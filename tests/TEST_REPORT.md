# Docker-Drive v2 — Runtime-Independent Test Report

Date: 2026-11-30
Host: Debian GNU/Linux 13 (trixie), kernel 6.12, x86_64, 6 vCPU, 9 GiB RAM,
161 GiB free disk.
Python: 3.13.5
Docker: 29.10.1 (containerd snapshotter, overlayfs)
uDocker: 1.3.17 with PRoot (`proot-x86_64-4_8_0`)
rclone: 1.76.0
GNU tar: 1.35 (host + `debian:trixie` helper image)
Compression: pigz 2.8 (level 1)

The v1 report (real Google Drive end-to-end run) is preserved as
[`TEST_REPORT_V1.md`](TEST_REPORT_V1.md).

## What was executed here

Most execution used a **local rclone backend** (`:local:/tmp/...`) with
isolated disposable remote roots, containers, volumes and bind directories.
No production backup or production container was touched. In addition, a
focused Docker→Docker run was executed against **real Google Drive** under an
isolated `Docker-Images-Test/focus-*` directory (see below). Authentication
expiry and rate-limit failures were additionally **simulated** with
fault-injecting rclone wrappers. The production Drive directory
`Docker-Images` was never read or written.

| Suite | Result | Notes |
|---|---|---|
| `python3 -m unittest discover -s tests` | **OK — 47 tests** | 2 Docker-helper tests skipped by default, run explicitly below |
| `DDM_RUN_DOCKER_TESTS=1 python3 -m unittest tests.test_helpers` | **OK — 2 tests** | 20 MiB sparse file; malicious tar (`../` and absolute path) rejected |
| `python3 tests/integration_test.py` (v1 Docker flow) | **PASSED** | existing end-to-end test, unmodified behaviour |
| `python3 tests/runtime_matrix_test.py` | **71 PASS, 0 FAIL, 0 SKIP** | all four workflows + legacy + failures + interruption + concurrency |
| `python3 tests/runtime_matrix_test.py --large` | **76 PASS, 0 FAIL, 0 SKIP** | all matrix checks + 512 MiB random + 8 GiB sparse |
| real Google Drive focused Docker→Docker | **PASS** | push 9m54s, pull 3m47s, verify 4m11s, 5/5 artifacts OK |

Reports are machine-readable in `tests/results/runtime-matrix-*.json`.

## Runtime matrix — executed checks (71)

Timing note: many Docker test containers run `sleep`, which ignores SIGTERM as
PID 1, so each Docker stop takes the full 30 s graceful timeout before SIGKILL.
Use `--stop-timeout` in real deployments where appropriate; the streaming
measurements above include that wait.

### Docker → Docker (regression, new path)
- push, immutable publish, `latest` update, deep `dverify`
- source container, named volume and anonymous volumes removed after publish
- external bind retained without authorization (existing safety policy)
- restore: named volume, 2 anonymous volumes, directory bind, read-only file
  bind, port remapping, env, working directory, hostname, command
- restored data round-trip, `640` permissions, timestamp, symlink, hard link
- 8 MiB sparse file: logical size preserved
- extended attribute (`user.ddm-test`) preserved
- read-only flag preserved (`RW=false`)

### Docker → uDocker
- image transcoded from Docker 29 nested-OCI to flat OCI, loaded by uDocker
- restore with 3 volume data sets + directory bind + read-only file bind
- content, env, working directory, permissions, symlink, hard link verified by
  running the restored container
- sparse logical size preserved; host-side allocation stayed 8 KiB (sparse)
- xattr preserved through host GNU tar extraction
- read-only limitation reported explicitly (uDocker cannot enforce `ro`)
- container created and started detached; `start.sh` is mode 0700

### uDocker → Docker
- re-push from a restored uDocker instance (mount recovery from metadata)
- bind data update (`v2`) published and restored
- portable `ddm-image-1` archive loaded by Docker, content/config verified by
  `RootFS.Layers` diff-id + config fingerprint
- file bind restored at the original path
- read-only intent preserved when the target is Docker

### uDocker → uDocker
- same backup restored with uDocker; bind data and env verified by a one-off
  `udocker run`
- `--from <logical instance>` resolves the sanitized uDocker alias

### uDocker-native environment
- container created directly by uDocker (not by docker-drive), rootfs modified,
  explicit `--mount HOST:/data`, custom Env and long-running command
- pushed, then restored with **both** Docker and uDocker
- files, env, 4 MiB sparse file and bind data verified in both targets

### Legacy backup compatibility
- an existing v1-schema manifest (new optional fields removed, completion
  marker and `latest.json` re-hashed) restored successfully with Docker and
  uDocker without migration

### Failure scenarios (all executed)
- neither runtime installed → clear error listing both probes
- Docker installed, daemon down, `--runtime docker` → explicit failure, no
  fallback
- Docker installed, daemon down, `--runtime auto` with uDocker available → a
  complete real `dpush` was executed through uDocker and published successfully
- duplicate tag → exit 3, local data preserved
- upload failure → source still running, `latest` unchanged, no complete marker
- transient rate-limit error on first `rcat` → retried with backoff and
  succeeded
- expired authentication (every rclone call fails) → clear failure before the
  container is stopped; container still running; `latest` unchanged
- lock conflict → exit 8 (per-environment `flock`)
- corrupted image archive → `dverify` exit 6; `dpull` fails; no container, no
  instance directory
- architecture mismatch (`linux/s390x` manifest) → exit 3 before download
- dry run → no version, no `latest` change, no container changes
- concurrent pushes of two different environments → both succeed; Docker
  inspect race (container removed between `ps` and `inspect`) fixed and re-run
- interrupted push (`SIGKILL` during upload) → nothing published, `latest`
  unchanged, local container retained; retry of the same tag succeeds
- uDocker push with an explicit `--mount` and
  `--authorize-bind-delete PATH` → published, then the external bind was
  deleted and the container removed (`Local data: Removed`)
- stale incomplete restore directory → refused; `--replace-incomplete`
  replaces it; marker becomes `complete`
- disk-full during uDocker restore (`ulimit -f 500`, first load of a new image)
  → clean failure, no instance directory, no container
- second uDocker pull of the same version → existing image verified and reused
  (uDocker refuses to reload an existing tag)

## Large-file and resource measurements

512 MiB of incompressible random data + an 8 GiB sparse file in a Docker
volume (final frozen-code run):

| Measurement | Result |
|---|---|
| `dpush` wall time | **90.2 s** (including commit, compression, upload, staged verification, publish and independent remote verification) |
| Peak RSS, whole `dpush` process tree | **~85.4 MiB** (sampled from `/proc/*/status`) |
| Restored random file SHA-256 | **matches source** |
| Sparse file logical size | **8,589,934,592 bytes** preserved |
| Sparse file allocated size after restore | **8 KiB** (sparse preserved) |
| Temporary full-size archives | **none created** |

The 100 GB target was not executed: this host does not have a 100 GB data set
and the run would be dominated by network time. The architecture is identical
for larger files (streaming, bounded buffers, no temporary archive), but
100 GB remains to be validated on real infrastructure. Report this as an
unresolved validation gap, not as proven reliability.

## Real Google Drive observations

The target rclone remote is operational (`rclone lsd googledrive:gdrive`
succeeds) and uses rclone's shared OAuth client. A direct probe on this host
(the user also runs a long-lived `rclone mount googledrive:`):

| Probe | Result |
|---|---|
| `rclone copyto` 5-byte file | 3.8 s |
| `cat tiny.gz \| rclone rcat` (tpslimit 2) | first attempt 40 s, subsequent 3–5 s |
| `rclone cat` read-back | < 1 s |

The 40 s outlier and occasional 20–30 s metadata stalls are consistent with
shared-client Drive throttling/backoff, not local processing. rclone also
prints a notice that the **shared Google Drive client ID is being retired
during 2026**; a personal client ID is strongly recommended.

### Real Drive focused end-to-end — PASS

An isolated directory `googledrive:gdrive/Docker-Images-Test/focus-*` was used
for one Docker→Docker environment (`busybox`, no volumes, `RF_FOO=bar`):

| Step | Result | Time |
|---|---|---|
| `dpush real-focus:1.0.0` | published, all artifacts verified remotely, local data removed | **9m54s** |
| `dpull real-focus:1.0.0` | container running, `RF_FOO=bar` preserved | **3m47s** |
| `dverify real-focus:1.0.0` | 5/5 components OK (SHA-256 + gzip) | **4m11s** |
| `dlist real-focus` | `1.0.0 LATEST`, 2.13 MiB | < 1s |

The multi-workflow matrix was also started against real Drive twice but was
**not completed**: with `--tpslimit=100` a 300-byte upload stalled, and with
`--tpslimit=2` individual `lsjson --stat` calls took 24 s+ because of
shared-client quota contention (the host also runs a long-lived
`rclone mount googledrive:`). It was stopped after the first workflow; its
isolated directory was purged. The local-backend matrix covers all workflows.
This real-Drive limitation is environmental (shared OAuth client), not an
application failure, and is reported as a validation gap for "full matrix on
real Drive".

## Real-world issues found and fixed during testing

1. **5-minute stall on publish with retry-heavy rclone configs.** The user's
   config had `--retries-sleep=60s` and `--retries=5`; deleting a temp file
   that had just been moved spent 300 s retrying "not found". `update_latest`
   no longer deletes after a successful move, and optional deletions probe
   with `lsjson --stat` first.
2. **GNU tar `-f /dev/stdin` mishandles short pipe reads.** Streaming into
   `udocker load -i /dev/stdin` failed with "Unaligned block" whenever the
   producer was slower than tar. `udocker load -` uses `tar -f -`, which is
   correct; the load pipeline was switched.
3. **Nested OCI index emitted by Docker 25+.** uDocker 1.3.17 cannot load it.
   A streaming transcoder now selects the host platform and emits a flat OCI
   index; legacy Docker-save archives get the `repositories` file uDocker
   needs.
4. **Platform-less OCI index entries.** Modern single-platform `docker save`
   omits `platform`; the transcode filter now accepts unknown platform
   metadata instead of rejecting valid archives.
5. **Protected-path self-equality bug.** The cleanup code added an app-owned
   instance directory to its own protected list, so the existing integration
   test failed to delete it. The exact target is now excluded from the
   protection check while ancestors like `$HOME`/`$CWD` remain protected.
6. **Multi-consumer pipe wiring.** The second consumer of a download pipeline
   inherited the parent's stdin instead of the first stage's stdout; fixed and
   covered by a unit test.
7. **Retry classification.** A dead rclone also makes `docker save` exit
   non-zero (broken pipe). Transport failures now retry; only a failure with a
   healthy downstream is treated as a non-retryable producer failure.
8. **Concurrent `docker inspect` race.** `docker ps -aq` followed by batch
   `docker inspect` failed when another process removed a container in
   between. The manager now retries vanished IDs individually and surfaces
   real daemon errors.
9. **uDocker rejects `.` in names.** Restored names are sanitized with a short
   hash while the instance directory keeps the normal name.
10. **uDocker refuses to reload an existing tag.** Interrupted restores could
    leave an unusable tag. Restores verify an existing image and reuse it, or
    remove and reload it when verification fails.
11. **Docker-committed runtime paths are mode 000** (`/proc`, `/sys`, `/dev`,
    `/lib/modules`, `/etc/resolv.conf`, `/etc/host.conf`). uDocker push now
    excludes these runtime-managed paths and records
    `image.excluded_runtime_paths`; both runtimes recreate them at start.
12. **uDocker bind mounts are not persisted by uDocker.** Restores write mount
    metadata into the container directory; pushes recover it automatically.
    External mounts with no metadata require `--mount`.

## Compatibility decisions

- **Docker push format is unchanged** (`docker save | pigz | rclone rcat`).
  Existing Docker→Docker backups and commands keep working.
- **uDocker push produces a portable single-layer Docker/OCI archive**
  (`ddm-image-1`) accepted by both `docker load` and `udocker load`. Layer
  history is not preserved; filesystem content and image config are.
- **Manifest schema stays 1 with optional new fields.** Old manifests restore
  unchanged. New fields: `runtime`, `image.id_kind`, `image.layer_sha256`,
  `image.config_sha256`, `image.config_fingerprint`, `image.archive_format`,
  `image.excluded_runtime_paths`.
- **Cloud layout is unchanged** (`<env>/<tag>/`, `latest.json`,
  `_staging/`, `complete.json`, `checksums.sha256`).
- **uDocker volume semantics**: named volumes become bind-mounted directories
  with identical data; restoring that backup on Docker mounts the same data
  back at the original container paths as ordinary binds (the named-volume
  identity is not part of a uDocker source). This is reported in manifest
  notes.
- **Docker `RootFS.Layers` / uDocker `rootfs.diff_ids`** are used to verify
  portable image content after load, because containerd-mode Docker does not
  preserve a config-digest image ID.
- **uDocker file ownership** on restore is the invoking user (rootless
  runtime); Docker-sourced numeric ownership is not reproduced on a uDocker
  target. This is reported.

## Not executed / unresolved validation gaps

- **Real Google Drive full multi-workflow matrix**: not completed (shared
  OAuth client throttling); a focused real-Drive Docker→Docker push/pull/
  verify passed. OAuth expiry and injected rate-limit errors were simulated.
- **100 GB** archives: not executed (512 MiB random + 8 GiB sparse executed).
- **POSIX ACLs**: `setfacl`/`getfacl` are not installed on this host, so ACL
  round-trips were not executed. `--acls` is passed to both tar backends; xattr
  and sparse round-trips were executed.
- **Docker versions other than 29.10.1** and **uDocker versions other than
  1.3.17**: legacy Docker-save archives were simulated by rewriting the
  manifest, not by running an older daemon. uDocker 1.2 uses the same CLI
  surface but was not executed.
- **Non-amd64 architectures** (arm64, ppc64le, s390x): the architecture
  mismatch guard was tested; cross-architecture execution was not.
- **Actual Kaggle notebook**: not available; the rootless PRoot/uDocker path is
  the same mechanism and was executed on this host. No `/proc` restriction was
  imposed during tests.
- **SIGKILL during `dpull`**: stale-directory recovery was tested with a
  synthetic incomplete marker; a real mid-download SIGKILL leaves a root-owned
  partial directory under Docker that needs the documented cleanup.
- **Partial cleanup failures** (e.g. immutable files): the code path returns
  exit 4 with retained/failed lists, but a real immutable-file failure was not
  executed.
- **IPv6/SCTP port publishing** and Docker Swarm/rootless-Docker modes were not
  tested.
- **Google Drive >100 GB chunk-size tuning** is documented but not measured.

## How to reproduce

```bash
# hermetic unit tests
python3 -m unittest discover -s tests -v

# Docker helper tests
DDM_RUN_DOCKER_TESTS=1 python3 -m unittest tests.test_helpers -v

# existing Docker end-to-end regression
export DOCKER_DRIVE_REMOTE_ROOT=':local:/tmp/ddm-test'
python3 tests/integration_test.py

# full runtime matrix (add --large for 512MiB + 8GiB sparse)
export DOCKER_DRIVE_UDOCKER="$(command -v udocker)"
export DOCKER_DRIVE_REMOTE_ROOT=':local:/tmp/ddm-matrix'
export DDM_TEST_CONFIRM=1
python3 tests/runtime_matrix_test.py --large
```

## Honest conclusion

The four runtime workflows, legacy backups, streaming, integrity verification,
interruption safety, locking, concurrency and the documented failure modes
passed on this host with real Docker and real uDocker. Large-file behaviour was
validated at 512 MiB/8 GiB with bounded memory and sparse preservation. It is
**not** claimed that 100 GB transfers, real Google Drive throttling, ACLs,
other uDocker versions or non-amd64 targets have been proven; those remain
explicit validation gaps listed above.
