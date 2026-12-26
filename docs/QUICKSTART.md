# Quick Start (`udocker-drive`)

Run rootless OCI/Docker Hub containers with `udocker` (or Docker Engine when
available) and store versioned backups either through **rclone** or directly on
a **mounted local/FUSE Drive path** — no `dockerd` required.

## 1. Install

```bash
curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/udocker-drive/install.sh \
  | bash -s -- --with-udocker --no-rclone --remote /path/to/MyDrive --remote-root docker-drive
source ~/.bashrc
```

Prefer rclone instead of a mounted Drive path? Drop `--no-rclone` and pass
`--remote gdrive: --remote-root Docker-Images` (or configure `rclone config`).

## 2. Optional zero-leftover preset

Copy `config.zero-leftover.example.json` to
`~/.local/share/docker-drive/config.json` and set `rclone.remote` to your
mounted Drive path (or rclone remote). Key settings:

- `runtime.udocker_start_on_restore: false` — avoid auto-starting containers
  after `dpull`
- `udocker.execmode: "auto"` — chooses `P1` when `ptrace` works, otherwise `F1`
  (never auto-patches ELF binaries; pass `--execmode F2|F3|F4` explicitly if
  needed)
- `udocker.drop_image_after_create: true` — drop duplicate loaded image tags
  after `ROOT/` is extracted
- `cleanup.remove_source_image: true` — remove unused source/base image tags
  after verified `dpush`
- `cleanup.prune_udocker_layers: true` — prune orphaned `~/.udocker/layers` and
  empty `~/.udocker/repos` dirs
- `cleanup.allow_outside_home: false` — safe default; only deletes app-owned
  restore dirs inside `~` unless you opt in with `--allow-outside-home` or set
  it to `true`

See `config.example.json` for safe conservative defaults (opt-in per command
via `--zero-leftover`, `--purge-source-image`, `--prune-udocker-layers`,
`--drop-image`, and `--allow-outside-home`).

## 3. Core workflow (uDocker + direct Drive path)

```bash
# Check detected runtime, storage backend, and local uDocker data bytes
dstatus

# Create a container from Docker Hub (first time)
udocker pull debian:bookworm-slim
udocker create --name=myenv debian:bookworm-slim
udocker setup --execmode=F1 myenv    # use P1 where ptrace is allowed
udocker run --nobanner myenv /bin/sh

# Back up to Drive, verify SHA-256 + gzip, and reclaim local data
dpush myenv:0.0.1 --zero-leftover
dstatus                              # uDocker data: 0 B (engine tooling remains)

# Restore later inside ~ (so future dpush cleans up the instance dir by default)
cd ~/workspace
dpull myenv:latest
udocker run --nobanner myenv--latest /bin/sh

# Save the next immutable version
dpush myenv:0.0.2 --zero-leftover
```

## 4. Common options

- **Preview without changes:** `dpush myenv:0.0.2 --dry-run` /
  `dpull myenv:latest --dry-run`
- **Keep local copy after push:** `dpush myenv:0.0.2 --keep-local`
- **Override backend for one command:** `--remote /path/to/drive` or
  `--remote gdrive:Docker-Images` on `dpush`, `dpull`, `dlist`, `dverify`,
  `dstatus`
- **Keep source/base image when config enables removal:**
  `dpush myenv:0.0.2 --no-purge-source-image`
- **Keep loaded image tag on pull when config enables dropping:**
  `dpull myenv:latest --no-drop-image`
- **Clean up an app-owned instance restored outside `~` (e.g. `/tmp`):**
  `dpush myenv:0.0.2 --allow-outside-home` (protected system roots and
  `remote_root` remain blocked)
- **Check Drive backups:** `dlist`, `dlist myenv`, `dverify myenv:latest`

## 5. Key caveats

- **No `:ro` bind mounts in uDocker:** uDocker 1.3.x ignores read-only flags on
  `--volume`; `dpull` warns explicitly if a backup contains `:ro` mounts.
- **No automatic bind discovery in uDocker:** pass `--mount HOST:CONT[:ro]` to
  `dpush` for unmanaged binds, or keep state inside `ROOT/` or `dpull`'s
  instance directory.
- **Execmode portability (`F1`–`F4`):** `dpush` resets `F1`–`F4` containers to
  `P1` temporarily before archiving `ROOT/` (restoring original symlinks,
  `ld.so`, and ELF interpreters) and restores the original mode if
  `--keep-local` is passed or the push fails.
- **FUSE caching caveat:** On a local/FUSE Drive mount, `copy_tree` performs a
  local read + write (double transfer unless cached), and SHA-256 read-back
  verifies what the mount exposes (which may be local page cache until the FUSE
  daemon finishes syncing to cloud storage).
- **Tooling overhead:** Engine binaries under `~/.udocker/{bin,lib,doc}` stay
  on disk; "0 B local" means `0 B` of container, image, layer, and repo data.
