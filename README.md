# Docker Drive Environment Manager

[![tests](https://github.com/Rahul7562/docker-drive/actions/workflows/test.yml/badge.svg)](https://github.com/Rahul7562/docker-drive/actions/workflows/test.yml)
[![release](https://img.shields.io/github/v/release/Rahul7562/docker-drive)](https://github.com/Rahul7562/docker-drive/releases)
[![license: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Commit Docker containers into versioned images, stream them and their persistent
data to Google Drive with [rclone](https://rclone.org/), verify every artifact,
and then safely remove local resources to keep disk usage minimal.

Why / Use Cases

	• Free up disk space on low-storage VPS/cloud VMs by offloading idle containers to Google Drive.
	• Export Docker images (docker save) and persistent volumes without needing a paid container registry (Docker Hub, ECR, GAR).
	• Migrate stateful containers between servers with full port, env, and volume fidelity.


It provides five commands:

| Command | Purpose |
|---|---|
| `dpush` | Back up a local container/environment as a new immutable version |
| `dpull` | Restore a published version as an isolated local instance |
| `dlist` | List cloud environments and versions |
| `dverify` | Deep-verify a published backup against its SHA-256 checksums |
| `dstatus` | Show local containers, cloud versions and storage usage |

No daemon, database, web server, registry or continuously running service.

---

## One-line install

```bash
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/main/install.sh | bash
```

The installer is fully automated:

- checks Python 3.8+, `tar`, `gzip`, and optionally Docker, rclone and pigz;
- installs the application to `~/.local/share/docker-drive`;
- creates the `dpush`, `dpull`, `dlist`, `dverify` and `dstatus` commands in
  `~/.local/bin`;
- **automatically adds the command directory to `~/.bashrc`** (a timestamped
  backup of the file is saved first, and the update is skipped if the path is
  already present);
- detects your rclone remote, or offers to run `rclone config` when an
  interactive terminal is available;
- warns when the remote is still using rclone's shared Google Drive OAuth
  client_id;
- writes `config.json` and prints its exact location, the resolved cloud path
  and how to change it;
- verifies the installation.

After it finishes:

```bash
source ~/.bashrc
dstatus
```

The installer never stores cloud credentials itself. It either uses an
existing rclone remote or walks you into `rclone config`; credentials remain in
your rclone configuration.

### Where `config.json` lives and how to set it up

```text
~/.local/share/docker-drive/config.json
```

The installer creates it from `config.example.json` and fills in the detected
rclone remote. The two keys that decide where backups are stored are:

```json
{
  "rclone": {
    "remote": "gdrive:",
    "root": "Docker-Images"
  }
}
```

That means backups live under:

```text
gdrive:Docker-Images/<environment>/<version>/
```

To point it somewhere else:

```bash
nano ~/.local/share/docker-drive/config.json
# then verify:
rclone lsd gdrive:
dstatus
```

If no rclone remote exists yet:

```bash
rclone config
# create a remote, for example:
#   name: gdrive
#   storage: drive
# then edit config.json if the remote name differs
```

Other useful keys:

- `rclone.config_path` — path to `rclone.conf`; leave as the default unless
  your rclone configuration lives elsewhere.
- `compression.program` — `auto`, `gzip` or `pigz`; `compression.level` 1–9.
- `restore.port_conflict` — `fail` (default) or `auto`.
- `cleanup.protected_paths` — extra host paths that must never be deleted.
- `rclone.tpslimit`, `rclone.transfers` and related pacing keys — see
  [Performance and rate limits](#performance-and-rate-limits).

### Personal rclone OAuth client (the real rate-limit fix)

rclone ships with a **shared default Google Drive OAuth client_id**. Every
rclone user on that shared client competes for the same project quota, which is
why pushes and pulls can stall for minutes with
`403 rateLimitExceeded` / `userRateLimitExceeded`.

A personal OAuth client gives you your own Google Cloud project quota. As of
December 2026 the default **Standard Tier** limits are:

| Limit | Value |
|---|---|
| Per minute, per project | 1,000,000 quota units |
| Per minute, per user, per project | 325,000 quota units |
| Upload limit per user | 750 GB/day across My Drive and shared drives |
| Daily egress per project | 1 TiB (not enforced yet) |

Method costs: read `files.get` = 5 units, list = 100 units, edit/upload =
50 units, download (`alt=media`) = 200 units.

Create your own client:

1. Open <https://console.cloud.google.com/> and create a project.
2. **APIs & Services → Library → Google Drive API → Enable**.
3. **OAuth consent screen**: choose External, add your own Google account as a
   test user, and fill the required fields. If you leave the app in testing
   mode, refresh tokens expire periodically; publish it if you want long-lived
   tokens.
4. **Credentials → Create credentials → OAuth client ID → Desktop app**.
   Copy the **client ID** and **client secret**.
5. Update rclone and re-authenticate:

   ```bash
   rclone config update googledrive client_id YOUR_CLIENT_ID client_secret YOUR_CLIENT_SECRET
   rclone config reconnect googledrive:
   ```

6. Restart any long-running `rclone mount` processes. They cache credentials in
   memory at startup and keep using the old client until restarted.

Verify:

```bash
dstatus
```

The `RCLONE / RATE-LIMIT` section should say:

```text
OAuth client_id : custom (OK)
```

If it says `SHARED DEFAULT`, the personal client is not active yet.

The installer and `dpush` also print a warning when a shared client_id is
detected. The application never edits `rclone.conf` or performs OAuth
authentication for you.

### Installer options

| Option | Meaning |
|---|---|
| `--with-deps` | Install missing Docker/rclone/pigz with the system package manager. |
| `--remote NAME:` | Use this rclone remote instead of auto-detection. |
| `--remote-root PATH` | Remote directory, default `Docker-Images`. |
| `--configure-rclone` | Run `rclone config` if no remote is configured. |
| `--no-rclone` | Skip rclone detection, configuration and remote checks. |
| `--no-bashrc` | Do not edit the shell rc; print the PATH line instead. |
| `--bashrc PATH` | Edit a different shell rc file. |
| `--uninstall` | Remove the commands, PATH block and application directory. |
| `--purge` | Remove config.json and runtime data during uninstall (a config backup is still saved). |

Examples:

```bash
# Fully automatic, including system packages
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/main/install.sh | bash -s -- --with-deps

# Use a specific remote and root
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/main/install.sh | bash -s -- --remote gdrive: --remote-root Docker-Images

# Skip shell rc editing
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/main/install.sh | bash -s -- --no-bashrc
```

### Install missing system dependencies automatically

On a fresh machine you can let the installer install missing tools with
`apt-get`, `dnf`, `yum`, `pacman`, `zypper` or `apk`:

```bash
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/main/install.sh | bash -s -- --with-deps
```

This may ask for `sudo`. It installs Docker, rclone, pigz and the basic archive
tools when they are missing, and tries to enable the Docker service. Cloud
credentials are never configured automatically; run `rclone config` yourself.

### Requirements

| Requirement | Needed for |
|---|---|
| Linux with Python 3.8+ | application orchestration |
| Docker Engine | `dpush` / `dpull` |
| rclone with a configured remote | cloud storage |
| `tar`, `gzip` (or `pigz`) | streaming archives |
| GNU tar helper image (`debian:trixie`) | ACL/xattr/sparse preservation |

The helper image can be pulled manually if it is not present:

```bash
docker pull debian:trixie
```

### Manual install

```bash
git clone https://github.com/Rahul7562/docker-drive.git
cd docker-drive
./install.sh
```

Install to custom locations:

```bash
DOCKER_DRIVE_HOME="$HOME/tools/docker-drive" \
DDM_BIN_DIR="$HOME/bin" \
./install.sh
```

Install a specific branch, tag or commit:

```bash
DDM_REF=v1.0.0 ./install.sh
```

Install from a local directory without downloading:

```bash
DDM_SOURCE_DIR=/path/to/docker-drive ./install.sh
```

### Uninstall

```bash
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/main/install.sh | bash -s -- --uninstall
```

The uninstaller removes the command entry points, the PATH block it added to
`~/.bashrc`, and the application directory, and saves a timestamped backup of
`config.json` in your home directory. Cloud backups are never touched.

---

## Quick start

```bash
# 1. Back up a container as version 0.0.1
dpush env-1:0.0.1

# The container is removed after a successful, verified backup.
dlist
dverify env-1:0.0.1

# 2. Restore it when you need to work again
cd ~/projects
dpull env-1:latest

# 3. Work inside the restored instance
docker exec -it env-1--latest bash

# 4. Save the next version
dpush env-1:0.0.2 --from env-1--latest

# Or keep the local instance after the backup
dpush env-1:0.0.2 --from env-1--latest --keep-local
```

---

## How it works

### `dpush`

1. Parses `<container>:<tag>` and validates Docker, rclone and the target.
2. Selects the source container (explicit `--from`, or the only eligible one).
3. Inspects the container configuration and **every mount**. Unsupported mounts
   fail before the container is stopped.
4. Rejects duplicate version tags. Published versions are immutable.
5. Stops the container gracefully and commits it to
   `docker-drive/<env>:<tag>`.
6. Streams the image directly to Google Drive:
   `docker save | pigz | rclone rcat`.
7. Streams every volume/bind through a root GNU-tar helper.
8. Uploads `container-config.json`, `manifest.json` and `checksums.sha256`.
9. Copies staging to the final version directory (server-side).
10. Independently downloads every published artifact and verifies size,
    SHA-256 and gzip integrity.
11. Writes `complete.json` last and updates `latest.json`.
12. Only then removes local resources.

The completion marker is never written before every component passes
verification, and `latest` is never updated after a failure.

### `dpull`

1. Resolves `latest` from `latest.json` (never alphabetical sorting).
2. Validates the completion marker, manifest and checksums.
3. Checks local disk space, container/volume/network name conflicts and host
   port conflicts.
4. Creates an isolated directory in the current working directory:
   `<env>--<ref>/`.
5. Streams the image through `rclone cat | gunzip | docker load`, verifying
   SHA-256 while streaming.
6. Extracts volume and bind archives into the instance directory, verifying
   SHA-256 while streaming.
7. Reconstructs the configuration, creates the container and starts it.
8. Reports the running state, or the actual exit code if it does not run.

The container is never started until all required data is restored and
verified.

---

## Command reference

## `dpush <container>:<tag>`

Creates a new immutable backup version and, by default, removes the local
container and its exclusively owned resources after successful publication.

```bash
dpush env-1:0.0.1
dpush env-1:0.0.2 --from env-1--latest
dpush env-1:0.0.3 --keep-local
dpush env-1:0.0.4 --dry-run
```

### Options

| Option | Description |
|---|---|
| `--from CONTAINER` | Select the source container explicitly. Required when multiple local instances of the environment exist. |
| `--keep-local` | Keep the source container, image tag, volumes and bind data. The container is still stopped during the backup and restarted afterward if it was running. |
| `--dry-run` | Inspect, validate, print the plan and exit without changing anything. |
| `--replace-incomplete` | Purge an existing **incomplete** remote version directory. Published versions are never replaced. |
| `--delete-binds` | Interactively authorize deletion of external bind paths after a successful backup. |
| `--authorize-bind-delete PATH` | Non-interactive authorization for one external bind path. Repeat for multiple paths. |
| `--yes` | With `--delete-binds`, authorize all listed paths without prompting. |
| `--stop-timeout SECONDS` | Graceful Docker stop timeout (default 30). |
| `--compression-level 1-9` | Override the configured gzip/pigz level. |
| `--lock-timeout SECONDS` | How long to wait for the per-environment local lock (default 60). |
| `--remote-lock-timeout SECONDS` | How long to wait for the per-remote serialization lock (default 1800, from config). |
| `--no-remote-lock` | Disable remote serialization for this run (may increase rate-limit errors). |
| `--no-progress` | Disable transfer progress output. |
| `--help` | Show help. |

### Source selection rules

- `--from` is always used when supplied.
- Otherwise, exactly one eligible local instance is selected automatically.
- Zero instances → error.
- Multiple instances → error listing the explicit `--from` choices.

```bash
# Ambiguous example output
ERROR: multiple local instances of 'env-1' exist; choose one explicitly:
  dpush env-1:0.0.3 --from env-1
  dpush env-1:0.0.3 --from env-1--latest
  dpush env-1:0.0.3 --from env-1--0.0.1
```

### Example output

```text
$ dpush env-1:0.0.2

[1/8] Inspecting container and mounts
  Source      : env-1--latest (running)
  Mounts      : 2 volume(s), 1 bind(s)
[2/8] Validating Docker, Google Drive and version
  Target      : gdrive:Docker-Images/env-1/0.0.2
  Image ref   : docker-drive/env-1:0.0.2
[3/8] Stopping container and committing image
  Stopped env-1--latest
  Committed   : sha256:... -> docker-drive/env-1:0.0.2
[4/8] Streaming image to Google Drive
  Uploaded    : 63.21 MiB (1.85 MiB/s, 34.2s)
[5/8] Backing up persistent volumes and bind mounts
  volume /data/anon       411 B compressed
  volume /data/named     1.00 KiB compressed
  bind   /workspace       799 B compressed
[6/8] Verifying backup integrity
  Checked     : 5 staged artifact(s), manifest and checksums read-back
[7/8] Publishing version and updating latest
  Verified    : all published artifacts (SHA-256 + gzip)
  Published   : env-1:0.0.2; latest updated
[8/8] Cleaning up local resources

SUCCESS

Environment : env-1
Version     : 0.0.2
Cloud backup: Verified (all artifacts SHA-256 checked remotely)
Local data  : Removed
Uploaded    : 63.22 MiB
Elapsed     : 8m06s
Free space  : 175.83 GiB -> 175.86 GiB
Reclaimed   : 38.51 MiB (filesystem free-space delta)
```

### What gets deleted after a successful `dpush`

| Resource | Deleted? |
|---|---|
| Selected container | Yes |
| Committed image and exclusively owned `docker-drive/*` tags | Yes |
| Exclusively owned named volumes | Yes |
| Exclusively owned anonymous volumes | Yes |
| App-owned restore instance directory (binds, volumes, Compose, metadata) | Yes |
| App-managed per-instance network | Yes |
| External bind paths | **No, unless explicitly authorized** |
| Volumes/binds shared with another container | No |
| Base images and shared layers | No |

Use `--dry-run` to see the exact plan and `--keep-local` to skip all cleanup.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | General/operational failure |
| 2 | Usage or configuration error |
| 3 | Conflict: ambiguous source, duplicate tag, existing container, port conflict |
| 4 | Backup published but local cleanup incomplete |
| 5 | Restored but container is not running |
| 6 | Verification/integrity failure |
| 7 | Insufficient local disk space |
| 8 | Local lock timeout |

---

## `dpull <container>:<tag>`

Restores a published version as an isolated instance in the current directory.

```bash
cd ~/projects
dpull env-1:latest
dpull env-1:0.0.1
dpull env-1:0.0.2 --port 18080:80
```

### Options

| Option | Description |
|---|---|
| `--dry-run` | Resolve, validate, check conflicts and print the plan. |
| `--port [IP:]HOST:CONTAINER[/PROTO]` | Override a published host port. Repeat for multiple ports. |
| `--auto-remap-ports` | Explicitly allow conflicting host ports to be remapped to free ports. Never happens silently. |
| `--allow-devices` | Restore device mappings after review. |
| `--allow-privileged` | Restore privileged mode, dangerous capabilities or weak security options after review. |
| `--allow-platform-mismatch` | Allow a backup built for another platform (requires binfmt/QEMU). |
| `--lock-timeout SECONDS` | Local environment lock wait. |
| `--remote-lock-timeout SECONDS` | Per-remote serialization lock wait (default 1800, from config). |
| `--no-remote-lock` | Disable remote serialization for this run. |
| `--no-progress` | Disable transfer progress output. |
| `--help` | Show help. |

### Instance naming

| Requested | Container name | Directory |
|---|---|---|
| `env-1:latest` | `env-1--latest` | `./env-1--latest/` |
| `env-1:0.0.1` | `env-1--0.0.1` | `./env-1--0.0.1/` |
| `env-1:0.0.2` | `env-1--0.0.2` | `./env-1--0.0.2/` |

Multiple versions can run at the same time. Each has its own container,
writable filesystem, volumes, bind data, network and metadata.

### Restored layout

```text
~/projects/env-1--0.0.1/
├── volumes/
│   ├── volume-001/
│   └── volume-002/
├── binds/
│   └── workspace/
├── manifest.json
├── container-config.json
├── checksums.sha256
├── complete.json
├── docker-compose.yml
└── .docker-drive-instance.json
```

- Named/anonymous volumes are restored as bind-backed local Docker volumes
  under `volumes/`, so data is directly visible while named-volume semantics
  are preserved.
- Bind directory mounts are restored under `binds/<name>/`.
- Bind file mounts are restored under `binds/<name>/<file>`.
- Original absolute host paths are never written during restore.

### Example output

```text
$ dpull env-1:latest

[1/7] Resolving and validating backup
  Requested   : env-1:latest
  Resolved    : env-1:0.0.2
  Container   : env-1--latest
  Image       : docker-drive/env-1:0.0.2
[2/7] Checking disk space and name conflicts
  Directory   : /home/you/projects/env-1--latest
  Disk space  : OK
[3/7] Creating isolated restore layout
[4/7] Streaming image and loading into Docker
  Loaded      : docker-drive/env-1:0.0.2 (213.38 MiB uncompressed, 63.21 MiB transferred)
[5/7] Restoring volumes and bind mounts
  Restored    : volumes/volume-001.tar.gz -> volumes/volume-001
  Restored    : binds/workspace.tar.gz -> binds/workspace
[6/7] Reconstructing container configuration
  Created     : env-1--latest (b5e700bb5b1e)
[7/7] Verifying container state

SUCCESS

Environment : env-1
Requested   : latest
Resolved    : 0.0.2
Container   : env-1--latest (running, exit 0)
Image       : docker-drive/env-1:0.0.2
Directory   : /home/you/projects/env-1--latest
Volumes     : env-1--latest-volume-001, env-1--latest-volume-002
Binds       : /home/you/projects/env-1--latest/binds/workspace
Elapsed     : 2m42s

Access:
  docker exec -it env-1--latest bash
  docker exec -it env-1--latest sh
  docker attach env-1--latest
```

### Port conflicts

Conflicts fail by default and are never changed silently:

```text
ERROR: port conflict(s) detected:
  host port *:18080/tcp is already in use on the host
HINT:  Publish different ports with --port HOST:CONTAINER, or use --auto-remap-ports explicitly.
```

Options:

```bash
# Explicit override
dpull env-1:0.0.1 --port 18081:80

# Bind to a specific host IP
dpull env-1:0.0.1 --port 127.0.0.1:18081:80

# UDP
dpull env-1:0.0.1 --port 18081:53/udp

# Explicit automatic remapping for conflicting ports
dpull env-1:0.0.1 --auto-remap-ports
```

### Restore conflicts

A `dpull` fails without overwriting if:

- the instance directory already exists;
- the container name already exists;
- a target Docker volume or network already exists;
- a required host port is in use;
- there is not enough free disk space.

---

## `dlist [container]`

Lists cloud environments, or all versions of one environment.

```bash
dlist
dlist env-1
```

Example:

```text
$ dlist
ENVIRONMENT              LATEST               VERSIONS
env-1                    0.0.3                       3
env-2                    1.0.0                       1

$ dlist env-1
TAG                            SIZE  STATUS
0.0.1                     63.23 MiB  VERIFIED
0.0.2                     63.23 MiB  VERIFIED
0.0.3                     63.23 MiB  LATEST

Latest: 0.0.3    Location: gdrive:Docker-Images/env-1
```

`LATEST` always comes from `latest.json`, never from alphabetical sorting.
Incomplete directories are shown as `INCOMPLETE` and are never restorable.
`dlist` is a fast listing; use `dverify` for full content verification.

---

## `dverify <container>:<tag>`

Downloads every artifact and verifies:

- the completion marker and manifest identity;
- the manifest SHA-256 and size;
- the checksums file;
- every artifact's size;
- every artifact's SHA-256;
- gzip integrity for `.tar.gz` files.

```bash
dverify env-1:0.0.1
dverify env-1:latest
```

Options:

| Option | Description |
|---|---|
| `--lock-timeout SECONDS` | Local lock wait. |
| `--remote-lock-timeout SECONDS` | Per-remote serialization lock wait (default 1800, from config). |
| `--no-remote-lock` | Disable remote serialization for this run. |
| `--no-progress` | Disable transfer progress output. |

Example:

```text
COMPONENT                                      SIZE  STATUS
binds/workspace.tar.gz                       664 B  OK
container-config.json                      5.20 KiB  OK
image.tar.gz                              63.21 MiB  OK
volumes/volume-001.tar.gz                     306 B  OK
volumes/volume-002.tar.gz                     927 B  OK
manifest.json                              6.04 KiB  OK
complete.json                                   0 B  OK

VERIFIED: env-1:0.0.1 — 7 component(s), 63.23 MiB
```

Exit code 6 on verification failure.

---

## `dstatus`

Shows local containers, managed mounts, cloud versions and local storage usage.

```bash
dstatus
```

Example:

```text
LOCAL CONTAINERS
  NAME                             STATE        ENV            VERSION        IMAGE
  env-1--0.0.1                     running      env-1          0.0.1          docker-drive/env-1:0.0.1
      bind    /workspace               /home/you/projects/env-1--0.0.1/binds/workspace
      volume  /data/named              env-1--0.0.1-volume-002
  env-1                            running      -              -              debian:trixie

CLOUD VERSIONS
  ENVIRONMENT              LATEST             VERSIONS  PUBLISHED
  env-1                    0.0.3                     3   ...

LOCAL STORAGE
  Images             5 item(s)       233.8MB  ...
  ...
```

---

## Common workflows

### First backup and restore

```bash
# Back up the running container
dpush env-1:0.0.1

# Confirm the cloud version
dlist env-1
dverify env-1:0.0.1

# Restore it for use
mkdir -p ~/projects && cd ~/projects
dpull env-1:0.0.1
docker exec -it env-1--0.0.1 bash
```

### Create the next version from a restored instance

```bash
cd ~/projects
dpull env-1:latest
docker exec -it env-1--latest bash

# ... make changes ...

dpush env-1:0.0.2 --from env-1--latest
```

After success, `latest` points to `0.0.2`. Older versions remain restorable.

### Keep working in the same container after a backup

```bash
dpush env-1:0.0.2 --from env-1--latest --keep-local
```

`--keep-local` still stops the container while the backup runs, but:

- restarts it afterward if it was running;
- keeps the container, volumes, binds and committed image tag;
- performs no local cleanup.

### Restore several versions at once

```bash
cd ~/projects
dpull env-1:latest
dpull env-1:0.0.1
dpull env-1:0.0.2
```

Each creates its own directory and container. Different environments can be
pulled in parallel:

```bash
cd ~/projects
dpull env-1:latest &
dpull env-2:1.0.0 &
wait
```

The same environment is serialized by its local lock, so pull versions of one
environment sequentially.

### Dry runs

```bash
dpush env-1:0.0.4 --dry-run
dpull env-1:latest --dry-run
```

Dry runs validate everything and print the plan without stopping containers,
uploading, downloading, creating directories or deleting anything.

---

## External binds, volumes and cleanup

A **bind mount** maps a real host path into a container:

```text
/home/you/project/workspace  ->  /workspace
```

An **external bind** is a host path not created by this application:

```text
/home/you/project/workspace
/home/you/project/config.yaml
```

An **app-owned bind** is created by `dpull` inside an instance directory:

```text
~/projects/env-1--latest/binds/workspace
```

During `dpush`, external binds are always backed up, but they are **retained by
default**. Deleting a user’s project directory just because a container mounted
it would be dangerous.

To delete them after a verified backup:

```bash
dpush env-1:0.0.4 \
  --authorize-bind-delete /home/you/project/workspace
```

Interactive authorization:

```bash
dpush env-1:0.0.4 --delete-binds
```

Even with authorization, the app refuses to delete:

- paths used by another container;
- paths overlapping another mount;
- `/`, `~`, the current directory, the app data directory, the Docker data
  root, the rclone cloud mount and configured protected paths;
- symlinks;
- a parent path containing another bind source that was not authorized.

App-owned restore instance directories are deleted automatically on the next
successful push, including their `binds/` and `volumes/` contents.

Named and anonymous Docker volumes are deleted when no other container uses
them. Shared volumes are retained and reported.

### Cleanup failure

If cleanup cannot complete:

- the cloud backup is still valid and published;
- `dpush` exits with code 4;
- the summary lists retained and failed resources;
- it never claims cleanup succeeded.

---

## Configuration

`config.json` is created during installation and lives at:

```text
~/.local/share/docker-drive/config.json
```

Example:

```json
{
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
    "drive_stop_on_upload_limit": true,
    "drive_stop_on_download_limit": false,
    "fast_list": true,
    "buffer_size": "16M",
    "low_level_retries": 20,
    "rclone_retries": 3,
    "rclone_retries_sleep": "15s",
    "contimeout_seconds": 60,
    "timeout_seconds": 600,
    "retries": 3,
    "retry_delay_seconds": 5,
    "retry_max_delay_seconds": 60,
    "serialize_remote_ops": true,
    "remote_lock_timeout_seconds": 1800,
    "extra_flags": []
  },
  "compression": {
    "program": "auto",
    "level": 1,
    "threads": 0
  },
  "docker": {
    "helper_image": "debian:trixie",
    "stop_timeout_seconds": 30,
    "container_label_prefix": "com.docker-drive"
  },
  "restore": {
    "port_conflict": "fail",
    "instance_separator": "--"
  },
  "cleanup": {
    "delete_binds": false,
    "protected_paths": []
  },
  "verification": {
    "verify_gzip": true,
    "verify_staging": false
  },
  "ui": {
    "progress": true
  }
}
```

| Key | Meaning |
|---|---|
| `rclone.remote` | rclone remote name, e.g. `gdrive:` |
| `rclone.root` | directory inside the remote |
| `rclone.config_path` | rclone config file; leave empty for the default |
| `rclone.transfers` / `checkers` | server-side copy concurrency |
| `rclone.tpslimit` / `tpslimit_burst` | cap rclone transactions per second to avoid bursts |
| `rclone.drive_chunk_size` | Drive upload chunk size (e.g. `64M`, `128M`) |
| `rclone.drive_pacer_min_sleep` / `drive_pacer_burst` | minimum pacing sleep and burst between Drive calls |
| `rclone.drive_stop_on_upload_limit` | stop cleanly on the 750 GB/day Drive upload limit |
| `rclone.fast_list` | use fast recursive listings where possible |
| `rclone.buffer_size` | in-memory stream buffer size |
| `rclone.low_level_retries` / `rclone_retries` | rclone's own retry counts and sleep |
| `rclone.contimeout_seconds` / `timeout_seconds` | connection and operation timeouts |
| `rclone.retries` / `retry_delay_seconds` / `retry_max_delay_seconds` | application-level stream attempts and backoff bounds |
| `rclone.serialize_remote_ops` / `remote_lock_timeout_seconds` | serialize operations per remote and lock wait |
| `rclone.extra_flags` | extra flags added to every rclone call; these take precedence |
| `compression.program` | `auto`, `gzip` or `pigz` |
| `compression.level` | 1 (fast) to 9 (smallest) |
| `compression.threads` | pigz threads; 0 = automatic |
| `docker.helper_image` | local image containing GNU tar |
| `docker.stop_timeout_seconds` | graceful stop timeout |
| `restore.port_conflict` | `fail` or `auto` |
| `restore.instance_separator` | separator in `env--version` names |
| `cleanup.protected_paths` | extra host paths that must never be deleted |
| `verification.verify_staging` | also deep-read staging before publishing |
| `ui.progress` | transfer progress display |

### How the remote path is resolved

The effective remote is:

```text
<rclone.remote><rclone.root>/<environment>/<version>/
```

For example:

```text
gdrive:Docker-Images/env-1/0.0.1/
```

If your rclone remote is named differently, or your target directory is nested,
edit `config.json`:

```json
"rclone": {
  "remote": "googledrive:",
  "root": "gdrive/Docker-Images"
}
```

The application does not modify rclone configuration or credentials.

### Environment overrides

| Variable | Purpose |
|---|---|
| `DOCKER_DRIVE_HOME` | alternate application directory |
| `DOCKER_DRIVE_CONFIG` | alternate config file |
| `DOCKER_DRIVE_REMOTE_ROOT` | full remote path override, e.g. `gdrive:Docker-Images-Test/run-1` |
| `DOCKER_DRIVE_RCLONE` | alternate rclone executable |
| `DOCKER_DRIVE_DOCKER` | alternate Docker executable |
| `DOCKER_DRIVE_PYTHON` | Python interpreter for command wrappers |
| `DOCKER_DRIVE_DEBUG=1` | print tracebacks for unexpected errors |

---

## Cloud storage layout

```text
Docker-Images/
├── _staging/<env>--<tag>--<run-id>/     # incomplete, never restorable
├── env-1/
│   ├── latest.json
│   ├── 0.0.1/
│   │   ├── image.tar.gz
│   │   ├── manifest.json
│   │   ├── container-config.json
│   │   ├── checksums.sha256
│   │   ├── complete.json
│   │   ├── volumes/
│   │   │   ├── volume-001.tar.gz
│   │   │   └── volume-002.tar.gz
│   │   └── binds/
│   │       └── workspace.tar.gz
│   └── 0.0.2/
└── env-2/
    └── 1.0.0/
```

Each environment has independent version management.

### Metadata

- `manifest.json` records environment, version, schema, UTC timestamps, source
  container, image ID, platform/architecture, archive names, compressed sizes,
  SHA-256 hashes, mount mappings, configuration reference and completion
  status.
- `checksums.sha256` covers every data artifact.
- `complete.json` hashes the manifest and checksums file and is written last.
- `latest.json` points to the most recently published complete version.

Google Drive has no transactional multi-file operations, so publication is
layered: staging → server-side copy → independent verification → completion
marker → latest reference.

---

## Version management

- Tags are immutable by default.
- Duplicate tags are rejected before the source container is stopped.
- `latest` is reserved and cannot be pushed as a tag.
- `latest` is only updated after a complete, verified publication.
- Older versions remain restorable without changing `latest`.
- Arbitrary valid Docker tags are supported, not only semantic versions.

```bash
dpush env-1:0.0.1
dpush env-1:0.0.2
dpush env-1:release-2026.11
dpush env-1:A.B_C-9
```

---

## Container configuration preservation

The manifest captures and restore reproduces:

- environment variables;
- entrypoint and command;
- working directory;
- user and hostname;
- exposed ports and published port mappings;
- restart policy;
- mount destinations, read-only flags and options;
- CPU, memory, swap, shared memory and PID limits;
- labels;
- health checks;
- device mappings, capabilities and security options;
- TTY and interactive flags;
- platform and architecture.

Restored instances use a new isolated per-instance bridge network. Host
PID/IPC/user namespaces are refused. Privileged mode, device mappings,
dangerous capabilities and weak security options require explicit
`--allow-*` flags.

A valid `docker-compose.yml` is generated in every restored instance for
documentation and manual use. The actual container is created with
`docker create` so every option is controlled.

### Secrets

Environment variables and inspect metadata can contain credentials.

- Local metadata files are mode `0600`; the application directory is `0700`.
- Secret values are never printed by the CLI.
- Remote metadata is ordinary Drive data. For client-side encryption, configure
  an rclone `crypt` remote over the target and point `rclone.remote`/
  `rclone.root` at it:

```bash
rclone config create gdrive-crypt crypt \
  remote 'gdrive:Docker-Images' filename_encryption standard
```

Then set:

```json
"rclone": { "remote": "gdrive-crypt:", "root": "" }
```

---

## Volume and bind data fidelity

Backups use a root helper container with GNU tar and preserve, where the
filesystem supports it:

- files and directory structure;
- permissions;
- numeric UID/GID and ownership;
- timestamps;
- symbolic links;
- hard links;
- extended attributes;
- POSIX ACLs;
- sparse files.

Non-local volume drivers, sockets, device nodes, FIFOs and tmpfs mounts fail
safely rather than being silently omitted.

Restore extraction runs inside a root helper container whose only host mount is
the intended target directory. Absolute paths, `..` traversal and symlink
escapes cannot reach other host paths. Restored mount sources are checked to be
inside the instance directory and not symlinks.

---

## Performance and rate limits

### What causes the stalls

Google Drive API quota is per OAuth project and per user. rclone's default
shared client_id is used by many people at once, so it is the main source of
`403 rateLimitExceeded`, `userRateLimitExceeded` and multi-minute pacer stalls.
The fix is a personal OAuth client — see
[Personal rclone OAuth client](#personal-rclone-oauth-client-the-real-rate-limit-fix).

Code-side protections in this project reduce the pressure and make behavior
predictable:

- Rate-limit, daily-quota, transient-network, auth and not-found errors are
  classified separately. Only rate limits, daily quotas and transient errors
  are retried.
- Retries use bounded exponential backoff with jitter, honoring `Retry-After`
  when present.
- A **per-remote serialization lock** prevents two `docker-drive` processes on
  this machine from hammering the same remote at once. It is enabled by default
  and controlled by `rclone.serialize_remote_ops` /
  `rclone.remote_lock_timeout_seconds`, or per run with
  `--remote-lock-timeout` / `--no-remote-lock`.
- Conservative defaults: `transfers=1`, `checkers=2`, `tpslimit=2`,
  `drive_chunk_size=64M`, `drive_pacer_min_sleep=200ms`,
  `drive_stop_on_upload_limit=true`, `fast_list=true`.
- `dpush` stops cleanly on the Drive 750 GB/day upload limit instead of
  retrying into a wall.
- `dstatus` shows the effective OAuth client, pacing values, lock state and any
  background rclone processes sharing the remote.

### Choosing your own pacing values

Edit `~/.local/share/docker-drive/config.json`:

```json
"rclone": {
  "transfers": 1,
  "checkers": 2,
  "tpslimit": 2,
  "tpslimit_burst": 2,
  "drive_chunk_size": "64M",
  "drive_pacer_min_sleep": "200ms",
  "drive_pacer_burst": 10,
  "serialize_remote_ops": true,
  "remote_lock_timeout_seconds": 1800
}
```

If you have a personal OAuth client and want more throughput, raise
`transfers`/`tpslimit` gradually. Lower them if you see repeated 403/429
errors. `rclone.extra_flags` can add any rclone option and takes precedence
over the built-in flags.

The serialization lock is **local to this machine**. It does not coordinate
multiple servers pushing to the same remote; do not run concurrent pushes for
the same environment from different servers.

### Google Drive limits to remember

| Limit | Value |
|---|---|
| Per minute, per project | 1,000,000 quota units |
| Per minute, per user, per project | 325,000 quota units |
| Upload limit per user | 750 GB/day across My Drive and shared drives |
| Daily egress per project | 1 TiB (not enforced yet) |

Method costs: read 5 units, list 100 units, edit/upload 50 units, download
200 units. Stay within per-minute quotas and there is no daily request limit.

A running `rclone mount` shares the same OAuth client and quota. If you use
one, either pause it during large backups or give it its own client/remote.
`dstatus` lists detected background rclone processes.

### Measured effect

On the server where this was developed, with the personal client active and the
new pacing defaults:

| Operation | Before | After |
|---|---|---|
| `dlist` (six environments) | 45–65s | ~11s |
| `dstatus` | ~62s | ~14s |

Image push/pull time still depends on image size, network and Drive load. The
personal client is the biggest improvement; the pacing, backoff and lock reduce
collisions and wasted retries.

`dpush` still uploads the image once and independently downloads the published
copy once for full SHA-256 + gzip verification. Set
`verification.verify_staging` to `true` only if you also want an extra staging
read-back before publishing.

---

## Troubleshooting

### The target remote does not exist or cannot be accessed

```bash
rclone lsd gdrive:
rclone lsd gdrive:Docker-Images
```

Check `rclone.remote` and `rclone.root` in `config.json`. The application never
modifies or repairs rclone authentication.

### Docker daemon is not reachable

```bash
docker info
```

Ensure Docker is running and your user can access `/var/run/docker.sock` (for
example, via the `docker` group).

### Helper image is missing

```bash
docker pull debian:trixie
```

Or set `docker.helper_image` to another local image containing GNU tar.

### Failed push

No source data is deleted. The staging directory is removed, the derived
committed image is removed, and the source container is restarted if it was
running. Fix the cause and re-run the same tag.

### Incomplete version directory

A version without `complete.json` is never restorable. If you are sure it is
stale:

```bash
dpush env-1:0.0.2 --replace-incomplete
```

Published versions are never replaced.

### Corrupted backup

`dverify` exits 6. Older versions are unaffected. Keep local data until
verification passes.

### Local lock timeout

Another operation holds the per-environment lock. Check running processes and
the lock directory:

```text
~/.local/share/docker-drive/locks/
```

Do not delete a lock file while its process is active.

### Google Drive rate limits / 403 / 429

Check the diagnostics first:

```bash
dstatus
```

Look at the `RCLONE / RATE-LIMIT` section:

- `OAuth client_id : SHARED DEFAULT` means you are on rclone's shared client.
  Follow [Personal rclone OAuth client](#personal-rclone-oauth-client-the-real-rate-limit-fix).
- A high number of concurrent rclone processes or an `rclone mount` sharing the
  remote can keep the quota busy. Pause the mount during large backups.
- If errors continue, lower `rclone.tpslimit`, `rclone.transfers` and
  `rclone.checkers`, then retry. Backoff and retries are automatic but quota
  still has to recover.

### Drive upload limit reached (750 GB/day)

Google Drive imposes a 750 GB/day upload limit per user across My Drive and
shared drives. `rclone.drive_stop_on_upload_limit=true` makes `dpush` stop
cleanly instead of retrying. Wait for the daily reset (midnight Pacific Time) or
reduce how many large images you push that day.

### Cleanup incomplete

The backup is valid and published. Review the retained/failed resource list in
the output and `dstatus`, then remove only resources you have confirmed are
exclusively owned. The app never runs `docker system prune`.

---

## Testing

Unit tests:

```bash
python3 -m unittest discover -s tests -v
```

The suite includes `tests/test_rate_limit.py`, which covers shared-vs-custom
OAuth client detection, error classification, jittered backoff, rclone flag
construction, per-remote lock serialization and stream retry/cleanup behavior.

Docker helper tests (sparse files, ACL/xattr handling and malicious tar
extraction):

```bash
DDM_RUN_DOCKER_TESTS=1 python3 -m unittest tests.test_helpers -v
```

Real end-to-end integration test against an isolated Drive directory:

```bash
export DOCKER_DRIVE_REMOTE_ROOT='gdrive:Docker-Images-Test/run-001'
python3 tests/integration_test.py
```

The integration test creates disposable containers, volumes and binds,
publishes two versions, restores them simultaneously, injects an upload
failure, verifies that a corrupted backup fails safely, and cleans up its own
resources. It refuses to run unless the remote override contains
`Docker-Images-Test` (or `DDM_TEST_CONFIRM=1` is set).

A detailed real-server test report is in
[`tests/TEST_REPORT.md`](tests/TEST_REPORT.md).

---

## Architecture

```text
docker_drive.py        CLI parser and dispatch
modules/
├── config.py          configuration, remote path, paths and labels
├── util.py            errors, locks, hashing, safe paths, formatting
├── stream.py          streaming upload/download pipelines with hashing
├── docker_manager.py  inspect, commit/save/load, helper tar, create, cleanup
├── rclone_manager.py  native rclone operations and verification
├── volume_manager.py  mount classification and ownership analysis
├── version_manager.py cloud layout, manifests, publish, latest, verify, list
├── backup_manager.py  dpush orchestration and failure handling
├── restore_manager.py dpull orchestration, ports, compose, container create
├── cleanup.py         conservative local cleanup
└── status.py          dlist, dverify, dstatus
```

Standard-library Python only. No third-party Python packages are required.

---

## Limitations

- Google Drive has no atomic multi-file publication or cross-server lock. The
  per-remote serialization lock is local to one machine; do not push the same
  environment/tag from multiple servers simultaneously.
- A running `rclone mount` uses the same OAuth client and Drive quota as the
  app. Pause it during large backups or give it a separate client/remote.
- Google Drive enforces a 750 GB/day upload limit per user; very large or very
  frequent pushes can hit it even with a personal OAuth client.
- A full image archive is streamed for each version; Docker incremental layer
  uploads are not assumed.
- Docker may retain shared base/image layers used by other environments.
- External bind paths are retained unless explicitly authorized.
- Only the local Docker volume driver is supported.
- tmpfs and other ephemeral mount types fail safely.
- Host PID/IPC/user namespaces are not restored; host networking is replaced by
  an isolated bridge network and reported.
- Compose is generated as documentation; the container is created directly.
- ACL/xattr/sparse fidelity depends on GNU tar and the filesystem.
- Restore hashes artifacts while streaming; corruption is detected before the
  container starts, and partial resources are cleaned up.
- `latest` is updated as a separate final step after the completion marker. If
  it fails, the version is valid but local data is retained and the command
  reports failure.
- Remote metadata is not encrypted by default; use rclone crypt for secrets.
- Bind/volume source or destination paths containing `:` are rejected because
  of Docker’s `-v` syntax.

---

## FAQ

### Why does `dpush` stop the container?

Committing a live container filesystem is possible, but archiving volumes and
bind mounts while writes are happening can produce an inconsistent backup.
Stopping gives a point-in-time snapshot without requiring storage-level
snapshots. `--keep-local` restarts the container after the backup.

### What does `--from` do?

It selects which local container to snapshot. It does not choose a cloud
version and does not pull anything.

### What does `--keep-local` do?

Uploads and verifies the backup, then keeps the local container, image tag,
volumes and binds. The container is still stopped during the backup and is
restarted afterward if it was running.

### Can I pull several versions at once?

Yes, run one `dpull` per version. Different environments can run in parallel;
versions of the same environment serialize on its lock.

### Are external binds deleted on `dpush`?

No, not by default. They are backed up and retained. Authorize deletion with
`--authorize-bind-delete PATH` or `--delete-binds`.

### Would one large archive per backup be faster?

Not significantly. The image bytes and Drive rate limiting dominate; one file
reduces API overhead but not transfer volume, and it reduces per-artifact
verification and retry granularity. Optimize rclone authentication and
concurrency instead.

---

## License

MIT — see [`LICENSE`](LICENSE).
