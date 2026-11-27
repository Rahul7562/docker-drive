# Real End-to-End Test Report

Date: 2026-11-27  
Server: Debian GNU/Linux 13 (trixie), kernel 6.12, x86_64  
Docker: 29.10.1  
rclone: 1.76.0  
Python: 3.13.5  
GNU tar: 1.35 (helper `debian:trixie`)  
Compression: pigz 2.8 (level 1)  
Production container `env-1` was running before, during and after testing and
was never stopped, modified or deleted. Production Drive directory
`googledrive:gdrive/Docker-Images` remained empty/untouched.

All tests used an isolated remote:

```text
googledrive:gdrive/Docker-Images-Test/e2e-ddmtest140548
```

Local raw logs are preserved in `tests/results/`.

## Unit tests

```text
python3 -m unittest discover -s tests -v
Ran 19 tests in 0.004s
OK (skipped=2)
```

The two skipped tests are Docker-backed helper tests. Run explicitly:

```text
DDM_RUN_DOCKER_TESTS=1 python3 -m unittest tests.test_helpers -v
Ran 2 tests in 5.609s
OK
```

They verified:

- a 20 MiB sparse file produced a 452-byte compressed archive and restored as
  20 MiB apparent size / 12 KiB allocated, with correct content at both ends;
- a malicious tar containing `../escape.txt` and an absolute path was rejected
  by GNU tar with no write to the parent directory or `/tmp`.

Unit coverage also includes target/tag parsing, Docker tag/latest reservation,
safe path joining, protected deletion roots, checksum parsing/build, manifest
path validation, latest-reference resolution (not alphabetical sorting),
image-reference generation, port override/conflict logic, and shared
volume/bind detection.

## Mandatory end-to-end scenarios

| # | Test | Result | Evidence |
|---|---|---|---|
| 1 | Create disposable Debian container | **PASS** | `ddmtest140548` on `debian:trixie` |
| 2 | Install packages/create files | **PASS** | `less`, `attr`, `acl` installed; files in `/root` |
| 3 | Attach named volume | **PASS** | `ddmvol-ddmtest140548-named:/data/named` |
| 4 | Attach anonymous volume | **PASS** | random-name volume at `/data/anon` |
| 5 | Attach bind workspace | **PASS** | `/home/rahul/ddm-e2e/work-...:/workspace` |
| 6 | Populate all storage | **PASS** | files, dirs, symlink, hardlink, ACL, xattr, 1234:2345 ownership, 2020 timestamp |
| 7 | Push `0.0.1` | **PASS** | 63.22 MiB uploaded; complete marker + latest published |
| 8 | Verify uploaded archives | **PASS** | staged read-back, size checks, final SHA-256 + gzip; `dverify` verified 7 components |
| 9 | Confirm exclusively owned local resources removed | **PASS** | container, image tag and 2 volumes removed; external bind retained by documented safety policy |
| 10 | Pull `0.0.1` | **PASS** | isolated directory, container `ddmtest140548--0.0.1` running |
| 11 | Verify packages/filesystem | **PASS** | `less` installed; root files, dirs, symlink and hardlink present |
| 12 | Verify volumes/workspace | **PASS** | named, anonymous and bind contents all restored |
| 13 | Verify hashes, permissions, ownership | **PASS (archive SHA + content/metadata checks)** | archive SHA-256 verified; `perm.txt` 1234:2345, mode 640+ACL mask, 2020 timestamp, ACL and `user.ddmtest` xattr; inode equality for hardlinks; symlink target |
| 14 | Modify restored container | **PASS** | v2 files in root, named, anonymous and bind storage |
| 15 | Push `0.0.2` | **PASS** | 63.22 MiB; app-owned instance dir/volumes/network fully removed |
| 16 | Pull `latest` and `0.0.1` | **PASS** | `ddmtest140548--latest` (0.0.2) and `--0.0.1` restored into same directory |
| 17 | Both containers run simultaneously | **PASS** | both `running` with distinct container IDs |
| 18 | Volume data independent | **PASS** | latest-only files absent in 0.0.1; new writes did not leak |
| 19 | Push one instance without affecting other | **PASS** | `dpush ...:0.0.3 --from ...--latest`; 0.0.1 stayed running with intact data |
| 20 | Simulated failed upload leaves local data | **PASS** | source restarted, container/volumes/binds intact, derived image removed, no remote version/latest |
| 21 | Corrupted backup fails safely | **PASS** | `dverify` exit 6 (size mismatch); `dpull` failed during gzip/image load; no container/volume/network/image/directory left |
| 22 | Duplicate tags and existing container conflicts | **PASS** | duplicate push exit 3, source still running; existing container pull exit 3, no overwrite |
| 23 | Shared-volume and unsafe-directory protection | **PASS** | shared volume retained while other container running; external bind retained by default; authorized bind deletion succeeded; protected-root deletion tests pass |
| 24 | No full-sized temporary archives | **PASS** | watcher saw no >1 MiB file in app temp dir during a real push; temp dir empty afterward; only small metadata files created |
| 25 | Measure local disk reclaimed | **PASS (reported by app)** | 61.06 MiB (v0.0.1), 38.51 MiB (v0.0.2), 176 KiB and 240 KiB (small BusyBox envs); filesystem free-space deltas |

Notes on #13 and #25:

- Individual file contents were byte-compared and every archive was checked
  against a SHA-256 recorded during streaming. A separate pre-recorded
  per-file hash table was not captured for the Debian environment; the archive
  SHA-256 plus content comparison is stronger evidence for transport integrity.
- Reclaimed size is measured as filesystem free-space delta. Docker may retain
  shared base/image layers, so it can differ from the sum of image sizes.
  `docker system df` showed shared layers remained, as required.

## Additional tests

| Test | Result | Detail |
|---|---|---|
| Bind-mounted individual file | **PASS** | `config.txt:/config/config.txt:ro`; restored 640, read-only mount enforced |
| `--keep-local` | **PASS** | source container, image, volumes, bind file and data retained |
| Port conflict detection | **PASS** | host port 18080 held; pull exit 3, no silent change |
| Explicit port override | **PASS** | `--port 18081:80`; Docker publishes 18081, data restored |
| Explicit auto-remap | **PASS** | dry-run with held 18080 remapped to 52897 and created nothing |
| Ambiguous source selection | **PASS** | two eligible instances → exit 3 with explicit `--from` commands |
| `--from` selection | **PASS** | dry-run selected the requested instance |
| Local lock | **PASS** | held flock → exit 8 after timeout |
| Failed push with existing `latest` | **PASS** | latest stayed `0.0.2`; source restarted; failed image tag removed |
| Push restored container | **PASS** | modified 0.0.1 instance pushed as 0.0.2/0.0.3 |
| `dlist` / `dlist env` | **PASS** | correct latest from `latest.json`, sizes and statuses |
| `dverify` | **PASS** | 7 components, 63.23 MiB, SHA-256 + gzip |
| `dverify` corrupted artifact | **PASS** | exit 6 |
| `dstatus` | **PASS** | local containers, managed mounts, cloud versions, storage, metadata count |
| Compose file | **PASS** | `docker compose config` accepted every generated file tested |
| Help/entry points from `/` | **PASS** | all five `--help` commands worked from `/` |
| Remote target validation | **PASS** | initial missing-directory failure was safe; fixed exit-code handling |
| Rate-limit behavior | **PASS (slow)** | Drive rate limiting caused 6–9 minute operations; retries/pacing completed successfully |
| Sparse/ACL/xattr/hardlink/symlink | **PASS** | helper and full push/pull tests |
| Malicious tar traversal | **PASS** | blocked; no host escape |

## Timings observed

| Operation | Elapsed |
|---|---|
| Push Debian v0.0.1 (63.22 MiB compressed) | 9m 09s |
| Pull Debian v0.0.1 | 2m 43s |
| Push Debian v0.0.2 | 8m 06s |
| Pull Debian latest | 2m 29s |
| Pull Debian v0.0.1 (simultaneous) | 2m 42s |
| Push Debian v0.0.3 from latest | 6m 43s |
| `dverify` Debian v0.0.1 | 3m 49s |
| `dlist` (Drive rate-limited) | 45–65s |
| `dstatus` | 1m 02s |
| Small BusyBox push | 7m 20s–9m 04s |
| Failed small BusyBox upload | 3m 09s |
| Corrupted pull (fails before download completes) | seconds after metadata |
| Unit suite | 0.004s |
| Docker helper tests | 5.6s |

The dominant delay was Google Drive API pacing/rate limiting using rclone's
shared client_id. Upload itself commonly took 5–35 seconds; verification and
metadata/API calls dominated the rest. Rclone's own notice recommends a
personal client_id, which was not modified.

## Local disk measurements

At test start and end, the root filesystem was:

```text
/dev/vda1  197G  13G used  176G available
```

The application install (source, config, tests, preserved logs) is about 648 KiB.
No `.tar`, `.tar.gz` or full image archive was left anywhere in the home tree.

App-reported reclaimed space after verified publication:

```text
Debian v0.0.1: 61.06 MiB
Debian v0.0.2: 38.51 MiB
BusyBox port env: 176 KiB
BusyBox file env: 240 KiB
```

The small numbers for BusyBox reflect shared image layers and tiny data sets.
The Debian 0.0.1 figure reflects removal of the container writable layer and
instance data while the shared Debian base layers remained.

## What could not be tested safely

These were not performed on the production server, or would require disruptive
fault injection. They are documented as limitations and/or guarded in code:

- Real network partition, Google Drive 5xx outage, or API key revocation
  (upload failure was simulated with a failing rclone wrapper).
- Docker daemon crash/restart during a backup.
- Actual disk-full condition; space checks exist and are unit-covered only by
  inspection.
- Filesystem permission-denied scenarios.
- Two servers pushing the same environment/tag simultaneously. There is no
  remote mutex; the README documents this.
- Non-local/external volume drivers (code fails safely).
- tmpfs/socket/device mounts (code fails safely).
- Privileged/device restore (guards require explicit flags; not exercised).
- Real cross-platform restore (platform check tested by logic only).
- Exec-form healthcheck restoration fidelity via Docker CLI (the committed
  image preserves it; not separately asserted).
- Real rclone crypt remote encryption.
- Images larger than the tested 213 MiB uncompressed / 63 MiB compressed.

## Defects found and corrected during testing

1. rclone missing-directory exit codes were hidden by `--log-level ERROR`;
   fixed to treat exit 3/4 as not-found.
2. Volume restore attempted double gzip decompression; fixed to extract the
   already-decompressed tar stream.
3. Docker reports host architecture as `x86_64` while image manifests use
   `amd64`; added architecture normalization.
4. Per-instance network was looked up after the instance directory had been
   deleted; moved lookup before deletion.
5. Fast `dlist` used the wrong tree prefix for the latest reference; fixed and
   verified `LATEST` output.
6. A lock timeout could leave an empty run temp directory; run directory is now
   created only after the lock is acquired.
7. Dry-run described app-owned binds as “retained”; corrected to say they are
   deleted with the app-owned instance.
8. Progress output polluted non-TTY logs; progress is now TTY-only.
9. Staging deep verification caused two full remote reads before publication;
   default now verifies metadata/sizes in staging and does the mandatory full
   SHA-256/gzip verification on the published copy once.
10. Cleanup protected-path list contained a hard-coded user path; replaced with
    configurable `cleanup.protected_paths` plus dynamic home/cwd/data/Docker
    roots.

## Cleanup performed

All disposable test containers, volumes, networks, test images, local test
directories, app test metadata, the failing rclone wrapper, and the isolated
remote test directory were removed. The production `env-1` container is still
running. Production `googledrive:gdrive/Docker-Images` is unchanged and empty.
