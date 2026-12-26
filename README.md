# Docker Drive Environment Manager

[![tests](https://github.com/Rahul7562/docker-drive/actions/workflows/test.yml/badge.svg)](https://github.com/Rahul7562/docker-drive/actions/workflows/test.yml)
[![release](https://img.shields.io/github/v/release/Rahul7562/docker-drive)](https://github.com/Rahul7562/docker-drive/releases)
[![license: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Back up containers into versioned, runtime-independent images, stream them and
their persistent data to Google Drive — either with [rclone](https://rclone.org/)
or directly onto a mounted local/FUSE Drive folder — verify every artifact, and
then safely remove local resources to keep disk usage minimal.

> **Quick start for rootless uDocker + direct Drive / zero-leftover:** see
> [`docs/QUICKSTART.md`](docs/QUICKSTART.md),
> [`config.zero-leftover.example.json`](config.zero-leftover.example.json), and
> the reusable agent skill at
> [`skills/docker-drive/SKILL.md`](skills/docker-drive/SKILL.md).

Docker-Drive works with **Docker Engine** and **[uDocker](https://github.com/indigo-dc/udocker)**
(the rootless container tool for restricted environments). The runtime is
detected automatically: Docker is preferred when it is installed, accessible
and operational; otherwise uDocker is used. Backups move freely in all four
directions: Docker → Docker, Docker → uDocker, uDocker → Docker and
uDocker → uDocker.

Why / Use Cases

	• Free up disk space on low-storage VPS/cloud VMs by offloading idle containers to Google Drive.
	• Export container images and persistent volumes without a paid registry (Docker Hub, ECR, GAR).
	• Migrate stateful containers between servers with full port, env, volume and configuration fidelity.
	• Save and restore environments in restricted environments such as Kaggle notebooks,
	  HPC clusters and shared servers where Docker is unavailable but uDocker works without root.


It provides five commands (unchanged):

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
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/udocker-drive/install.sh | bash
```

The installer is fully automated:

- checks Python 3.8+, `tar`, `gzip`, and optionally Docker, uDocker, rclone and pigz;
- installs the application to `~/.local/share/docker-drive`;
- creates the `dpush`, `dpull`, `dlist`, `dverify` and `dstatus` commands in
  `~/.local/bin`;
- **automatically adds the command directory to `~/.bashrc`** (a timestamped
  backup of the file is saved first, and the update is skipped if the path is
  already present);
- detects your rclone remote (or uses a mounted local/FUSE Drive path when
  `--remote /path/to/MyDrive --no-rclone` is given), or offers to run
  `rclone config` when an interactive terminal is available;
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

### Installer options

| Option | Meaning |
|---|---|
| `--with-deps` | Install missing Docker/rclone/pigz with the system package manager. |
| `--with-udocker` | Install uDocker (rootless) under `~/.local/share` when no operational runtime is present. |
| `--remote SPEC` | Use this rclone remote (e.g. `gdrive:`) or local/FUSE Drive path (e.g. `/path/to/MyDrive` or `file:///path/to/MyDrive`). |
| `--remote-root PATH` | Remote directory, default `Docker-Images`. |
| `--configure-rclone` | Run `rclone config` if no remote is configured. |
| `--no-rclone` | Skip rclone detection, installation, configuration and remote checks. |
| `--no-bashrc` | Do not edit the shell rc; print the PATH line instead. |
| `--bashrc PATH` | Edit a different shell rc file. |
| `--uninstall` | Remove commands, PATH block and application files (keeps `config.json` and runtime data). |
| `--purge` | With `--uninstall`, also remove `config.json` and runtime data. |

Examples:

```bash
# Fully automatic, including system packages
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/udocker-drive/install.sh | bash -s -- --with-deps

# Use an rclone remote and root
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/udocker-drive/install.sh | bash -s -- --remote gdrive: --remote-root Docker-Images

# Use rootless uDocker + direct mounted Drive path (no rclone)
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/udocker-drive/install.sh | bash -s -- --with-udocker --no-rclone --remote /path/to/MyDrive --remote-root docker-drive

# Skip shell rc editing
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/udocker-drive/install.sh | bash -s -- --no-bashrc
```

### Install missing system dependencies automatically

On a fresh machine you can let the installer install missing tools with
`apt-get`, `dnf`, `yum`, `pacman`, `zypper` or `apk`:

```bash
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/udocker-drive/install.sh | bash -s -- --with-deps --with-udocker
```

This may ask for `sudo`. It installs Docker, pigz and the basic archive tools
when missing (plus `rclone` unless `--no-rclone` or a local/FUSE `--remote` is
given), and tries to enable the Docker service. uDocker is user-local (not a
distribution package); the installer detects it and prints the official install
command when no runtime is operational. Cloud credentials are never configured
automatically; run `rclone config` yourself when using the rclone backend.

### Requirements

| Requirement | Needed for |
|---|---|
| Linux with Python 3.8+ | application orchestration |
| Docker Engine **or** uDocker | `dpush` / `dpull` (one operational runtime) |
| rclone remote **or** mounted local/FUSE Drive path | backup storage |
| `tar`, `gzip` (or `pigz`) | streaming archives |
| GNU tar helper image (`debian:trixie`) | Docker ACL/xattr/sparse preservation |
| GNU tar on the host | uDocker ACL/xattr/sparse preservation |

`docker info` must succeed for Docker to be selected. If Docker is installed but
the daemon is not reachable, uDocker is used instead. A forced runtime
(`--runtime docker|udocker`) never falls back silently.

Docker helper image (pull once if it is not present):

```bash
docker pull debian:trixie
```

uDocker installation (no root required):

```bash
curl -fsSL https://github.com/indigo-dc/udocker/releases/download/1.3.17/udocker-1.3.17.tar.gz \
  | tar xz -C "$HOME/.local/share"
cd "$HOME/.local/share/udocker-1.3.17"
python3 ./udocker/maincmd.py install          # downloads the rootless tools (proot)
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/udocker" <<'EOF'
#!/usr/bin/env bash
exec python3 "$HOME/.local/share/udocker-1.3.17/udocker/maincmd.py" "$@"
EOF
chmod +x "$HOME/.local/bin/udocker"
```

or let the installer do it: `./install.sh --with-udocker`.

Any recent uDocker 1.2/1.3 release uses the same CLI surface. The implementation
is tested with **uDocker 1.3.17** (PRoot); 1.2 was not executed in this
repository. uDocker is user-local and not a distribution package, so the
installer only installs it when explicitly asked (`--with-udocker`); otherwise
it detects it and explains how to install it.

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
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/udocker-drive/install.sh | bash -s -- --uninstall
```

Without `--purge`, the uninstaller removes the command entry points, the PATH
block it added to `~/.bashrc`, and the application files while keeping
`config.json` and runtime data under `~/.local/share/docker-drive`. Pass
`--uninstall --purge` to remove `config.json` and runtime data too. Cloud
backups are never touched.

---

## Quick start

The same commands work on Docker and uDocker hosts; nothing changes in normal
usage. Use `dstatus` to see which runtime was selected.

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
docker exec -it env-1--latest bash      # Docker host
# or, on a uDocker host (the exact name is printed by dpull):
./env-1--latest/start.sh --foreground
udocker run --nobanner env-1--latest bash

# 4. Save the next version
dpush env-1:0.0.2 --from env-1--latest

# Or keep the local instance after the backup
dpush env-1:0.0.2 --from env-1--latest --keep-local
```

---

## How it works

### `dpush`

1. Parses `<container>:<tag>`, detects the runtime (Docker preferred, uDocker
   otherwise) and validates rclone and the target.
2. Selects the source container (explicit `--from`, or the only eligible one).
3. Inspects the container configuration and **every mount**. Unsupported mounts
   fail before the container is stopped.
4. Rejects duplicate version tags. Published versions are immutable.
5. Stops the container gracefully (on Docker commits it to
   `docker-drive/<env>:<tag>`; on uDocker temporarily resets `F1`–`F4` → `P1`
   for portable archiving).
6. Streams the image directly to Google Drive:
   - Docker: `docker save | pigz | rclone rcat` (native format);
   - uDocker: `portable-image-producer | pigz | rclone rcat` where the
     producer tars the container rootfs into a Docker/uDocker-loadable image.
7. Streams every volume/bind through GNU tar (root helper on Docker, host tar
   on uDocker).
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
5. Streams the image through `rclone cat | gunzip | docker load` (or through
   the platform transcoder into `udocker load -`), verifying SHA-256 while
   streaming. Existing uDocker images are reused only after their content is
   verified against the manifest; broken tags are removed and reloaded.
6. Extracts volume and bind archives into the instance directory, verifying
   SHA-256 while streaming.
7. Reconstructs the configuration, creates the container and starts it
   (`docker start`, or a detached `udocker run` on uDocker).
8. Reports the running state, or the actual exit code/launcher if it does not
   run.

The container is never started until all required data is restored and
verified.

---

## Runtime detection and interoperability

### Selection rules

1. `docker info` succeeds → **Docker** is used.
2. Docker is missing, not accessible, or its daemon is down → **uDocker**
   is used when `udocker version` and `udocker ps` succeed.
3. Neither is operational → a single error lists why both failed.
4. `--runtime docker|udocker` (or `DOCKER_DRIVE_RUNTIME`, or
   `runtime.preference` in `config.json`) forces one runtime and **never**
   falls back. If a forced runtime disappears mid-operation, the command
   fails; it is not retried on the other runtime.

The selected runtime is recorded in the backup manifest (`runtime` block) and
shown by `dpush`, `dpull` and `dstatus`. A backup is always restored into the
runtime selected on the restoring host, regardless of which runtime created it.

### The four supported workflows

| Source runtime | Target runtime | Image archive | Verified in this repository |
|---|---|---|---|
| Docker | Docker | native `docker save` (unchanged v1 behaviour) | yes (`tests/integration_test.py`) |
| Docker | uDocker | transcoded on the fly to a flat OCI layout uDocker can load | yes (`tests/runtime_matrix_test.py`) |
| uDocker | Docker | portable single-layer Docker/OCI archive (`ddm-image-1`) | yes |
| uDocker | uDocker | same portable archive | yes |

Modern Docker (25+) writes an OCI image index that contains a **nested**
multi-platform index. uDocker 1.3.17 cannot load that nested layout, so
`dpull --runtime udocker` streams the archive through a transcoder that
selects the correct platform manifest and writes a flat OCI index. Old
docker-save archives (legacy `manifest.json`) are passed through and, when
needed, get the legacy `repositories` file uDocker requires. Transcoding is
streaming; it never writes a full-sized temporary archive.

### Portable image archives (`ddm-image-1`)

`dpush` on uDocker builds a single-layer image archive from the container
root filesystem:

```text
manifest.json                 [{Config, RepoTags, Layers}]
<config-sha256>.json          image config (env, cmd, entrypoint, workdir, labels, diff_ids)
<layer-id>/layer.tar          uncompressed rootfs tar
<layer-id>/VERSION            "1.0"
<layer-id>/json               {"id": "<layer-id>"}
repositories                  {repo: {tag: layer-id}}
```

Both `docker load` and `udocker load` accept this format. The layer is streamed
with GNU tar (`--numeric-owner --acls --xattrs --sparse`), and the outer tar is
written with the exact member size computed by a counting pass, so **no
full-sized temporary archive is created**. The layer SHA-256 (Docker's
`diff_id`) and the config SHA-256 are recorded and verified after loading.

Restore verification is content-based: the loaded image's `RootFS`/`diff_ids`
must match the recorded layer digest and its `Env`/`Cmd`/`Entrypoint`/
`WorkingDir`/`User`/`Labels` projection must match the recorded fingerprint.
Old v1 manifests keep using the strict committed image-ID check on Docker.

### What uDocker cannot represent

uDocker has no named volumes, container networks, port registry, restart
policies, resource limits, health checks, capabilities, devices, read-only
binds or persistent mount registry. These are never silently applied or
discarded:

- known limits are printed before the restore and summarised as
  `NOT RESTORED` information;
- volumes that were restored *into* uDocker become bind-mounted directories,
  so the data is fully preserved and can be backed up again (they are restored
  as ordinary bind mounts when the next pull target is Docker);
- a read-only mount that cannot be made read-only under uDocker is still
  mounted with its data intact, and the lost read-only flag is reported;
- `dpush` on uDocker reads its mount list from the docker-drive restore
  metadata stored with the container. uDocker itself does not persist
  `-v`/`-e`/`--user`/`--workdir` options passed to `udocker run`. Use
  `--mount HOST:CONTAINER[:ro]` to include external binds that have no
  metadata.

### uDocker container names

uDocker rejects `/`, `.`, spaces and brackets in name aliases. Restored
instances therefore use the same directory name as on Docker
(`env-1--0.0.1`) but the uDocker name replaces those characters with `_` and
appends a short hash to prevent collisions, for example
`env-1--0_0_1-ff56b9`. `--from env-1--0.0.1` still works because the logical
instance name is stored in the instance metadata.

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
| `--keep-local` | Keep the source container, image tag, volumes and bind data. The container is still stopped during the backup (and any `F1`–`F4` execmode temporarily reset to `P1` is restored) and restarted afterward if it was running. |
| `--purge-source-image` | Also remove unused non-`docker-drive/*` source/base image tags after a verified upload (still retained if referenced by another container). |
| `--no-purge-source-image` | Keep non-`docker-drive/*` source/base image tags even if `cleanup.remove_source_image` is `true` in config. |
| `--prune-udocker-layers` | uDocker only: prune orphaned `~/.udocker/layers` blobs and empty `~/.udocker/repos` directories after verified upload. Rejected on Docker. |
| `--zero-leftover` | Storage-saver cleanup: enables both `--purge-source-image` and (on uDocker) `--prune-udocker-layers`. |
| `--allow-outside-home` | Allow removing an app-owned restore instance directory located outside `~` (e.g. `/tmp`). Protected system roots and `remote_root` remain blocked. |
| `--remote SPEC` | Override the configured rclone remote or local/FUSE Drive path for this command. |
| `--dry-run` | Inspect, validate, print the plan (including cleanup flags, execmode reset, and outside-`~` status) and exit without changing anything. |
| `--replace-incomplete` | Purge an existing **incomplete** remote version directory. Published versions are never replaced. |
| `--delete-binds` | Interactively authorize deletion of external bind paths after a successful backup. |
| `--authorize-bind-delete PATH` | Non-interactive authorization for one external bind path. Repeat for multiple paths. |
| `--yes` | With `--delete-binds`, authorize all listed paths without prompting. |
| `--stop-timeout SECONDS` | Graceful stop timeout for Docker or uDocker processes (default 30; `0` allowed). |
| `--compression-level 1-9` | Override the configured gzip/pigz level. |
| `--lock-timeout SECONDS` | How long to wait for the per-environment local lock (default 60). |
| `--no-progress` | Disable transfer progress output. |
| `--runtime docker\|udocker` | Force the container runtime for this command (default: auto-detect). |
| `--mount HOST:CONTAINER[:ro]` | uDocker only: explicitly include a bind mount that uDocker does not track. Repeatable. Rejected on Docker (mounts are discovered automatically). |
| `--help` | Show help. |

### Source selection rules

- `--from` is always used when supplied, and the selected container must either
  be named `<env>` or carry the environment label matching `<env>` (prevents
  accidentally pushing container A into environment B's history).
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
| `--replace-incomplete` | Remove a local restore directory left by an interrupted `dpull` (only when its marker says `install_status: incomplete` and no container owns it). |
| `--runtime docker\|udocker` | Force the container runtime for this command (default: auto-detect). |
| `--execmode auto\|P1\|P2\|F1\|F2\|F3\|F4` | uDocker only (rejected on Docker; validated before download including `--dry-run`). `auto` picks `P1` when `ptrace` works and `F1` when blocked; pass `F2`–`F4` explicitly if needed. |
| `--drop-image` | uDocker only (rejected on Docker): remove the loaded image tag after `ROOT/` is extracted (also prunes orphaned layers when `cleanup.prune_udocker_layers` is `true`). |
| `--no-drop-image` | uDocker only: keep the loaded image tag even if `udocker.drop_image_after_create` is `true` in config. |
| `--remote SPEC` | Override the configured rclone remote or local/FUSE Drive path for this command. |
| `--lock-timeout SECONDS` | Local environment lock wait. |
| `--no-progress` | Disable transfer progress output. |
| `--help` | Show help. |

`dlist`, `dverify` and `dstatus` also accept `--remote SPEC` to inspect a
different rclone remote or local/FUSE Drive path without editing `config.json`.

### Instance naming

| Requested | Container name | Directory |
|---|---|---|
| `env-1:latest` | `env-1--latest` | `./env-1--latest/` |
| `env-1:0.0.1` | `env-1--0.0.1` | `./env-1--0.0.1/` |
| `env-1:0.0.2` | `env-1--0.0.2` | `./env-1--0.0.2/` |

Multiple versions can run at the same time. Each has its own container,
writable filesystem, volumes, bind data, network and metadata.

On uDocker the instance directory keeps this name; the uDocker container alias
uses `_` instead of `.` plus a short hash (see *uDocker container names*). The
`start.sh` launcher in the instance directory always prints the exact name.

When `dpull` runs on uDocker it creates the container and, by default, starts
it detached (like `docker start`) with the preserved environment, working
directory, command, entrypoint, user and mounts. Set
`runtime.udocker_start_on_restore` to `false` to only create it. Exit code 5
means the process exited immediately (for example an interactive shell without
a TTY); the launcher and `run.log` are still available.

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
├── docker-compose.yml        # Docker restores only (documentation)
├── start.sh                  # uDocker restores only (mode 0700; may contain env values)
├── run.log                   # uDocker restores only
└── .docker-drive-instance.json
```

- On Docker, named/anonymous volumes are restored as bind-backed local Docker
  volumes under `volumes/`, so data is directly visible while volume semantics
  are preserved.
- On uDocker, volume data is restored under `volumes/` and bind-mounted at the
  original container paths.
- Bind directory mounts are restored under `binds/<name>/`.
- Bind file mounts are restored under `binds/<name>/<file>`.
- Original absolute host paths are never written during restore.
- `.docker-drive-instance.json` is written with `install_status: incomplete`
  before any data is restored and updated to `complete` only after the
  container is created; `--replace-incomplete` recovers from a killed pull.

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
Runtime: Docker 29.10.1
  detected: docker: available (29.10.1); udocker: available (1.3.17)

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
dpush env-1:0.0.4 --dry-run --runtime udocker   # inspect a uDocker source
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
them. Shared volumes are retained and reported. uDocker has no named volumes;
its volume data lives in app-owned instance directories and is removed with
them.

Safety rules that apply on both runtimes:

- an app-owned instance directory is auto-deleted only when it lives under
  `$HOME` unless `--allow-outside-home` or `cleanup.allow_outside_home: true`
  is set (instances restored elsewhere are retained with an explicit notice);
- a bind path is never deleted if a protected path is nested inside it;
- a uDocker container is removed only after the backup is published and
  verified; its instance directory and bind data follow the same rules as
  Docker.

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
    "transfers": 4,
    "checkers": 8,
    "retries": 3,
    "retry_delay_seconds": 3,
    "retry_max_delay_seconds": 60,
    "low_level_retries": 10,
    "chunk_size": "",
    "timeout_seconds": 0,
    "extra_flags": []
  },
  "compression": {
    "program": "auto",
    "level": 1,
    "threads": 0
  },
  "runtime": {
    "preference": "auto",
    "detect_timeout_seconds": 20,
    "docker_bin": "",
    "udocker_bin": "",
    "udocker_python": "",
    "udocker_start_on_restore": true
  },
  "docker": {
    "helper_image": "debian:trixie",
    "stop_timeout_seconds": 30,
    "container_label_prefix": "com.docker-drive"
  },
  "udocker": {
    "tar_bin": "tar",
    "tar_flags": [],
    "stop_timeout_seconds": 30,
    "execmode": "auto",
    "drop_image_after_create": false
  },
  "restore": {
    "port_conflict": "fail",
    "instance_separator": "--"
  },
  "cleanup": {
    "delete_binds": false,
    "remove_source_image": false,
    "prune_udocker_layers": false,
    "allow_outside_home": false,
    "protected_paths": []
  },
  "verification": {
    "verify_gzip": true,
    "verify_staging": false,
    "verify_image_content": true
  },
  "io": {
    "chunk_size_mb": 4
  },
  "ui": {
    "progress": true
  }
}
```

| Key | Meaning |
|---|---|
| `rclone.remote` | rclone remote name (e.g. `gdrive:`), **or** a mounted local/FUSE Drive path (`/path/to/MyDrive`, `~/...`, or `file:///path/to/MyDrive`) to bypass `rclone` completely |
| `rclone.root` | directory inside the remote or local/FUSE path (`..` segments are rejected) |
| `rclone.config_path` | rclone config file; leave empty for the default |
| `rclone.transfers` / `checkers` | server-side copy concurrency |
| `rclone.retries` | upload attempts for streaming failures and rclone's own `--retries` |
| `rclone.retry_delay_seconds` / `retry_max_delay_seconds` | exponential retry backoff (with jitter) |
| `rclone.low_level_retries` | rclone `--low-level-retries` for chunk/network errors |
| `rclone.chunk_size` | optional `--drive-chunk-size` (e.g. `"64M"`; empty = rclone default) |
| `rclone.extra_flags` | extra flags added to **every** rclone call (image, volumes, binds, metadata, verification, listing) |
| `compression.program` | `auto`, `gzip` or `pigz` |
| `compression.level` | 1 (fast) to 9 (smallest) |
| `compression.threads` | pigz threads; 0 = automatic |
| `runtime.preference` | `auto`, `docker` or `udocker` |
| `runtime.docker_bin` / `udocker_bin` | explicit executables (env overrides win) |
| `runtime.udocker_python` | interpreter for a `udocker.py` installation |
| `runtime.udocker_start_on_restore` | start restored uDocker containers detached (default true) |
| `docker.helper_image` | local image containing GNU tar |
| `docker.stop_timeout_seconds` | graceful Docker stop timeout |
| `udocker.tar_bin` / `tar_flags` | host GNU tar and extra flags for uDocker archives |
| `udocker.stop_timeout_seconds` | signal timeout when stopping uDocker processes |
| `udocker.execmode` | `auto`, `P1`, `P2`, `F1`, `F2`, `F3`, or `F4` (`auto` chooses `P1` when `ptrace` works, else `F1`; never auto-patches ELF binaries) |
| `udocker.drop_image_after_create` | drop duplicate loaded uDocker image tags after `dpull` extracts `ROOT/` (default `false`; `true` in `config.zero-leftover.example.json`) |
| `restore.port_conflict` | `fail` or `auto` |
| `restore.instance_separator` | separator in `env--version` names |
| `cleanup.remove_source_image` | also remove unused non-`docker-drive/*` base image tags after verified `dpush` (default `false`) |
| `cleanup.prune_udocker_layers` | prune orphaned uDocker layers and empty repo dirs after `dpush` or `--drop-image` (default `false`) |
| `cleanup.allow_outside_home` | allow deleting app-owned restore dirs outside `~` (default `false`; protected system roots and `remote_root` remain blocked) |
| `cleanup.protected_paths` | extra host paths that must never be deleted |
| `verification.verify_staging` | also deep-read staging before publishing |
| `verification.verify_image_content` | verify loaded image layer/config content (default true) |
| `io.chunk_size_mb` | streaming copy buffer (default 4 MiB) |
| `ui.progress` | transfer progress display |

### How the remote path is resolved

Two storage backends are supported:

1. **Direct local/FUSE Drive path backend** (no `rclone` invoked): used whenever
   `rclone.remote`, `--remote`, or `DOCKER_DRIVE_REMOTE_ROOT` starts with `/`,
   `~`, or `file://` (including `file://localhost/...` and percent-encoded
   paths; non-local `file://` hosts and `..` traversal in `rclone.root` are
   rejected). Local paths do **not** take a trailing `:`.
   ```json
   "rclone": {
     "remote": "/path/to/mounted/MyDrive",
     "root": "docker-drive"
   }
   ```
   Effective path: `/path/to/mounted/MyDrive/docker-drive/<environment>/<version>/`.
   Always verify the path is actually mounted (otherwise writes hit local disk).
2. **`rclone` backend** (optional): used for rclone remote names (e.g.
   `gdrive:` or `:local:/path`).
   ```text
   <rclone.remote><rclone.root>/<environment>/<version>/
   ```
   For example: `gdrive:Docker-Images/env-1/0.0.1/`.

If your rclone remote is named differently, or your target directory is nested,
edit `config.json`:

```json
"rclone": {
  "remote": "googledrive:",
  "root": "gdrive/Docker-Images"
}
```

See [`config.zero-leftover.example.json`](config.zero-leftover.example.json) for
a ready-made zero-leftover preset. The application does not modify rclone
configuration or credentials.

### Environment overrides

| Variable | Purpose |
|---|---|
| `DOCKER_DRIVE_HOME` | alternate application directory |
| `DOCKER_DRIVE_CONFIG` | alternate config file |
| `DOCKER_DRIVE_REMOTE_ROOT` | full remote path override, e.g. `gdrive:Docker-Images-Test/run-1` |
| `DOCKER_DRIVE_RCLONE` | alternate rclone executable |
| `DOCKER_DRIVE_DOCKER` | alternate Docker executable |
| `DOCKER_DRIVE_UDOCKER` | alternate uDocker executable or `udocker.py` path |
| `DOCKER_DRIVE_UDOCKER_PYTHON` | Python interpreter for a `udocker.py` installation |
| `DOCKER_DRIVE_RUNTIME` | force `docker` or `udocker` for a command |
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
  container, image ID/content digests, runtime detection, platform/
  architecture, archive names, compressed sizes, SHA-256 hashes, mount
  mappings, excluded runtime paths, configuration reference and completion
  status. Manifests without the new optional fields (all v1 backups) are still
  restored by the same code path.
- `checksums.sha256` covers every data artifact.
- `complete.json` hashes the manifest and checksums file and is written last.
- `latest.json` points to the most recently published complete version.

Google Drive has no transactional multi-file operations, so publication is
layered: staging → server-side copy → independent verification → completion
marker → latest reference.

---

## Data safety guarantees

- Local containers, images, volumes and bind data are never removed until the
  complete remote backup has been independently downloaded, SHA-256 verified
  and gzip-checked, the completion marker is written, and `latest.json` is
  confirmed.
- The completion marker is written **last**; a version without it is never
  restorable. Published tags are immutable. `latest` is updated only after a
  verified publication.
- Every artifact is hashed while streaming. The remote copy is verified by
  reading it back, not by trusting the local hash.
- Restores verify each artifact against the manifest before the container is
  started. Portable image archives additionally verify the loaded layer
  digest and configuration fingerprint.
- Extraction refuses absolute paths, `..` traversal and symlink escapes
  (GNU tar exits non-zero; the restore is aborted and cleaned up). Restored
  mount sources must be inside the instance directory and not symlinks.
- An interrupted `dpull` is marked `install_status: incomplete`; the next run
  refuses to reuse the directory unless `--replace-incomplete` is passed, so a
  half-restored environment is never started or mistaken for complete.
- External bind data is retained unless deleted with explicit per-path
  authorization; protected paths, shared mounts and symlinks are never
  deleted.
- Secrets in environment variables stay in local metadata files mode 0600
  (application directory 0700, uDocker launcher 0700) and are never printed by
  the CLI. Remote metadata is plain Drive data; use rclone crypt for
  encryption.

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

A valid `docker-compose.yml` is generated in every Docker restored instance for
documentation and manual use. The actual container is created with
`docker create` so every option is controlled. uDocker restores write a
`start.sh` launcher (mode 0700, because env values may contain secrets) with
the exact `udocker run` arguments plus `run.log`.

On uDocker, the following configuration cannot be reproduced and is reported
explicitly instead of being silently dropped: privileged mode, devices,
capabilities, security options, host namespaces, memory/CPU/PID/shm/ulimit
limits, restart policies, log configuration, health checks, custom hostname/
domain, TTY flags and read-only mounts. Ports are published only in uDocker Pn
execution modes. Environment, command, entrypoint, working directory, user,
labels and mounts are preserved.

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

Docker backups use a root helper container with GNU tar; uDocker backups use
host GNU tar. Both preserve, where the filesystem and runtime support it:

- files and directory structure;
- permissions;
- numeric UID/GID and ownership (uDocker extracts files as the invoking user,
  because it is rootless; ownership is reported as a target-runtime limit);
- timestamps;
- symbolic links;
- hard links;
- extended attributes;
- POSIX ACLs;
- sparse files.

Non-local volume drivers, sockets, device nodes, FIFOs and tmpfs mounts fail
safely rather than being silently omitted on Docker. uDocker has no named
volumes; its bind sources are validated the same way.

Restore extraction on Docker runs inside a root helper container whose only
host mount is the intended target directory. On uDocker, GNU tar runs as the
user with `--no-same-owner`; GNU tar refuses absolute paths, `..` members and
symlink escapes (verified in the test suite), and the same post-extraction
checks reject symlinked or out-of-instance mount sources.

---

## Performance, large files and rate limits

- Everything is streamed: `producer | gzip | rclone rcat` for uploads and
  `rclone cat | gunzip | consumer` for restores. Python only copies bounded
  chunks (default 4 MiB); no full-sized archive ever touches local disk.
  The uDocker image producer additionally runs one counting pass over the
  rootfs so the outer tar member size is exact without a temporary file. This
  reads the uDocker rootfs twice (metadata + data) but keeps disk usage at
  zero; Docker pushes stream `docker save` only once.
- Compression defaults to `pigz -1` when available, falling back to `gzip -1`.
  `compression.level` 1–9 and `compression.threads` are honoured.
- Docker layer sharing is preserved for Docker-sourced archives; uDocker
  sources produce a single portable layer.
- `rclone.extra_flags` is applied to **every** rclone invocation: `rcat`,
  `cat`, server-side `copy`, `copyto`/`moveto`, `deletefile`, `mkdir`,
  `lsjson`, `lsf`, size and hash verification. Flags such as
  `--drive-chunk-size=128M`, `--tpslimit`, `--timeout` or `--retries-sleep`
  therefore behave consistently for images, volumes, binds and metadata.
- `rclone.low_level_retries` (default 10) lets rclone retry transient network
  errors and resume Google Drive chunked uploads **within one process**. A
  fully restarted `rcat` stdin stream cannot be resumed from byte zero and is
  not claimed to be: the upload restarts from scratch after a transport
  failure. Downloads use `rclone cat`, whose internal retries continue the
  remote read where the backend supports it.
- Transfer retries use exponential backoff with jitter
  (`retry_delay_seconds` → `retry_max_delay_seconds`). Producer failures
  (`docker save`, `tar`, an invalid archive) are **not** retried; transport
  failures are.
- 100 GB+ archives: set a personal rclone Google Drive client ID (the shared
  one is heavily rate-limited and rclone warns it is **being retired during
  2026**), keep `--drive-chunk-size` reasonable (64–128 MiB), and let
  `low_level_retries` do its job. A single `dpush`
  uploads the image once, then downloads the published copy once for
  independent SHA-256/gzip verification — budget roughly 2× the compressed
  size in Drive API traffic, not local disk.
- Pulling several environments at once multiplies Drive API traffic. Two
  concurrent pulls are reasonable; pulls of the same environment serialize on
  its local lock. Pushes of **different** environments can run in parallel.
- Memory stays bounded: a 512 MiB random image push measured ~87 MiB peak RSS
  for the whole process tree (see the test report).

---

## Troubleshooting

### Google Drive is very slow or returns rate-limit errors

rclone's log contains:

```text
NOTICE: googledrive: This remote uses rclone's shared Google Drive client_id,
which is being retired and will stop working during 2026. Create your own
client_id ...
```

Create a personal OAuth client ID and configure the Drive remote as described
in <https://rclone.org/drive/#making-your-own-client-id>. Under the shared
client, a 2 MiB push can take ~10 minutes and individual metadata calls can
stall for tens of seconds; Docker-Drive retries these operations with backoff,
but a personal client ID is the only real fix. You can also reduce concurrent
Drive use and avoid running an `rclone mount` on the same remote during large
backups.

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
example, via the `docker` group). If Docker is installed but unavailable,
docker-drive automatically uses an operational uDocker; `dstatus` shows both
probes. To force the failure instead of falling back, pass `--runtime docker`.

### Helper image is missing

```bash
docker pull debian:trixie
```

Or set `docker.helper_image` to another local image containing GNU tar.

### uDocker is installed but not selected

```bash
udocker version
udocker ps
```

Docker is always preferred while `docker info` succeeds. Force uDocker with
`--runtime udocker` or `DOCKER_DRIVE_RUNTIME=udocker`. If uDocker is installed
as `udocker.py`, set `runtime.udocker_python` or `DOCKER_DRIVE_UDOCKER_PYTHON`.

### uDocker cannot load a modern Docker archive

Fixed automatically: `dpull --runtime udocker` transcodes nested OCI indexes
on the fly. If you see an error mentioning `failed to extract container`, make
sure you are using this version (Docker 25+ saves are multi-index OCI). The
transcoder emits the flat OCI layout uDocker expects.

### uDocker fails to start processes in a restricted notebook

uDocker's default `P1` mode uses PRoot/`ptrace`. Some hardened kernels or
restricted sandboxes block `ptrace`. With `udocker.execmode: "auto"`, `dpull`
probes `PTRACE_TRACEME` and selects `F1` automatically when `ptrace` is blocked
(without auto-probing `F2`–`F4` or silently patching ELF binaries). If a
specific workload needs `F2`–`F4` or `P2`, pass it explicitly:

```bash
dpull env-1:latest --execmode F2    # fakechroot with patched ld.so
# or on an existing container:
udocker setup --execmode=F1 <container>
```

Note that `F3`/`F4` patch ELF binaries in place and enlarge `ROOT/`. `dpush`
resets `F1`–`F4` containers back to `P1` temporarily before archiving `ROOT/`
(restoring symlinks, `ld.so`, and ELF interpreters so archives stay portable) and
re-applies the prior mode if `--keep-local` is used or the push fails.

### uDocker container name errors

uDocker rejects `.` in container names. docker-drive sanitizes restored names
and keeps the instance directory readable (`env--0.0.1`); use `udocker ps` or
the printed launcher to see the exact alias.

### uDocker push hits `Permission denied` on `/proc`, `/sys`, `/etc/resolv.conf`

Those paths are runtime-managed by uDocker and are mode 000 after some Docker
commits. docker-drive excludes them from image archives and reports
`excluded_runtime_paths` in the manifest; Docker and uDocker recreate them at
container start. Other mode-000 files that you created yourself must be made
readable by their owner before pushing (the push fails loudly rather than
silently dropping them).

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

### Cleanup incomplete

The backup is valid and published. Review the retained/failed resource list in
the output and `dstatus`, then remove only resources you have confirmed are
exclusively owned. The app never runs `docker system prune`.

---

## Testing

Unit tests (hermetic; no daemon, no cloud):

```bash
python3 -m unittest discover -s tests -v
```

Docker helper tests (sparse files, malicious tar extraction):

```bash
DDM_RUN_DOCKER_TESTS=1 python3 -m unittest tests.test_helpers -v
```

Existing Docker end-to-end regression test:

```bash
export DOCKER_DRIVE_REMOTE_ROOT=':local:/tmp/ddm-test'
python3 tests/integration_test.py
```

Full runtime matrix (all four workflows, legacy backups, failures, interruption,
locks, rate limits, auth expiry, concurrency, sparse/xattr/permissions):

```bash
export DOCKER_DRIVE_UDOCKER="$(command -v udocker)"
export DOCKER_DRIVE_REMOTE_ROOT=':local:/tmp/ddm-matrix'
export DDM_TEST_CONFIRM=1
python3 tests/runtime_matrix_test.py            # add --large for 512MiB + 8GiB sparse
```

Any rclone backend works as the target (local, Drive, crypt). The matrix test
uses only disposable names and an isolated remote root; it purges that root
afterwards unless `--keep-cloud` is passed. Reports are written to
`tests/results/runtime-matrix-<id>.json`.

A detailed real-server test report is in
[`tests/TEST_REPORT.md`](tests/TEST_REPORT.md).

---

## Architecture

```text
docker_drive.py         CLI parser and dispatch
modules/
├── config.py           configuration, remote path, paths and labels
├── util.py             errors, locks, hashing, safe paths, formatting
├── runtime.py          Docker/uDocker detection, forced preference, session
├── stream.py           streaming upload/download pipelines with hashing/retry
├── docker_manager.py   Docker inspect, commit/save/load, helper tar, create
├── udocker_cli.py      uDocker CLI wrapper and output parsing
├── udocker_manager.py  uDocker inspect/load/create/start/stop + tar backend
├── image_archive.py    portable image producer, transcode and structure verify
├── rclone_manager.py   rclone CLI wrapper + direct local/FUSE filesystem backend
├── volume_manager.py   mount classification and ownership analysis
├── version_manager.py  cloud layout, manifests, publish, latest, verify, list
├── backup_manager.py   dpush orchestration and failure handling
├── restore_manager.py  dpull orchestration, ports, compose, launcher, create
├── cleanup.py          conservative local cleanup
└── status.py           dlist, dverify, dstatus
```

Standard-library Python only. No third-party Python packages are required.

---

## Limitations

- Google Drive has no atomic multi-file publication or cross-server lock. Do
  not push the same environment/tag from multiple servers simultaneously.
- A full image archive is streamed for each version; incremental layer uploads
  are not assumed.
- Docker may retain shared base/image layers used by other environments.
- External bind paths are retained unless explicitly authorized.
- On Docker, only the local volume driver is supported; tmpfs and other
  ephemeral mount types fail safely.
- uDocker has no named volumes, networks, restart policies, limits, health
  checks, capabilities, devices or persistent mount/env/user/workdir state.
  Known gaps are printed before/after restore; data mounts are preserved as
  bind mounts. See *What uDocker cannot represent*.
- uDocker container names cannot contain `.`; aliases are sanitized with a
  short hash while instance directories keep the normal name.
- uDocker runtime paths (`/proc`, `/sys`, `/dev`, `/lib/modules`,
  `/etc/resolv.conf`, `/etc/host.conf`) are excluded from image archives and
  recreated by the target runtime. They are listed in the manifest.
- uDocker extracts files as the invoking user, so numeric ownership from a
  Docker-sourced volume is not reproduced on a uDocker target.
- uDocker 1.3.17's `rmi` reference-counts digest-named layer symlinks but not
  the `container.json` symlink, so removing one tag can delete an image config
  shared by other tags. By default, docker-drive only removes `docker-drive/*`
  image tags that are unused by containers; when `cleanup.remove_source_image`
  is `true` (or `--purge-source-image` / `--zero-leftover` is passed), unused
  non-`docker-drive/*` source/base image tags are removed too (still retained
  if used by another container). A restore that finds an unusable local image
  removes and reloads it from the verified backup. If you manually share one
  image configuration under several tags, remove them deliberately.
- uDocker 1.3.x has no `:ro` bind mount flag (`Uvolume.split` splits on the
  first `:` only); read-only mounts are attached read-write and `dpull` warns
  explicitly.
- On the direct local/FUSE Drive backend, publishing copies from
  `_staging/<run>` to `<env>/<tag>` (a local read plus write unless cached by
  the FUSE daemon), and SHA-256 read-back verifies what the mount exposes
  (which may be local page cache until the mount finishes syncing to cloud
  storage). Local writes use temp file + `fsync` + `os.replace`; `move_file()`
  falls back to copy+unlink only on `EXDEV`.
- App-owned restore directories outside `~` (e.g. `/tmp`) are retained with an
  explicit notice unless `--allow-outside-home` or `cleanup.allow_outside_home:
  true` is set. Protected system roots and `remote_root` are always blocked.
- `prune_unused_layers()` locks `<topdir>/.docker-drive-repo.lock` to serialize
  docker-drive processes, but external `udocker` CLI commands do not take this
  lock.
- On uDocker, "0 B local" means `0 B` of container, image, layer, and repo
  data; fixed engine binaries under `~/.udocker/{bin,lib,doc}` stay installed.
- Host PID/IPC/user namespaces are not restored; on Docker host networking is
  replaced by an isolated bridge network and reported.
- Compose is generated as documentation for Docker restores; the container is
  created directly.
- ACL/xattr/sparse fidelity depends on GNU tar and the filesystem.
- Restore hashes artifacts while streaming; corruption is detected before the
  container starts, and partial resources are cleaned up. A SIGKILL can leave a
  partial instance directory; `dpull --replace-incomplete` recovers it safely.
- `latest` is updated as a separate final step after the completion marker. If
  it fails, the version is valid but local data is retained and the command
  reports failure.
- Remote metadata is not encrypted by default; use rclone crypt for secrets.
  uDocker `start.sh` files are mode 0700 for the same reason.
- Bind/volume source or destination paths containing `:` are rejected because
  of Docker/uDocker `-v` syntax.
- A stdin `rclone rcat` stream cannot resume after a process-level failure; it
  restarts from scratch. Within one rclone process, Drive chunk retries do
  resume.

---

## FAQ

### Why does `dpush` stop the container?

Committing a live container filesystem is possible, but archiving volumes and
bind mounts while writes are happening can produce an inconsistent backup.
Stopping gives a point-in-time snapshot without requiring storage-level
snapshots. `--keep-local` restarts the container after the backup.

On uDocker there is no daemon: `dpush` finds the proot/udocker process tree for
the container, remembers the exact `udocker run` arguments, and stops it with
SIGTERM/SIGKILL. A failed push restarts the same command; a successful
`--keep-local` push does too.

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
