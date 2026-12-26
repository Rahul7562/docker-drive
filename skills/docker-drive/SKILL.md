---
name: docker-drive
description: Use when running Docker/OCI containers without root via udocker, backing up or restoring container state to Google Drive (via mounted local/FUSE path or rclone) with dpush/dpull/dlist/dverify/dstatus, or troubleshooting execmode (P1/F1-F4), zero-leftover cleanup, or direct-path vs rclone storage.
---

# Docker-Drive (Docker / uDocker + rclone or Direct Drive Path)

Back up and restore versioned, runtime-independent container environments using
`docker-drive` (`2.0.0`) over either:

1. **Direct local/FUSE Drive path backend** (no `rclone` needed) — activated
   automatically when `rclone.remote` or `--remote` / `DOCKER_DRIVE_REMOTE_ROOT`
   starts with `/`, `~`, or `file://` (rejects non-local hosts, query/fragment, and decoded `..`).
2. **`rclone` backend** (optional) — used for remote specs like `gdrive:` or
   `:local:/path`.

Check runtime and backend first instead of guessing:

```bash
dstatus
```

## Core Rules (Verify Before Acting)

- **Runtime selection:** Docker Engine is used when `docker info` succeeds;
  otherwise `udocker` is used (`--runtime docker|udocker` or
  `DOCKER_DRIVE_RUNTIME` forces one with no silent fallback).
- **No `:local:` confusion:** `:local:/path` invokes the `rclone` CLI. Use a
  plain absolute path (`/path/to/MyDrive`), `~/...`, or `file:///path/to/MyDrive`
  for the direct Python filesystem backend. Local paths do **not** take a
  trailing `:`.
- **Storage path validation:** Confirm the resolved `REMOTE:` path in `dstatus`
  is actually mounted (for example via `df -T` or `readlink -f`). Writing to an
  unmounted directory silently fills local disk instead of Drive.
- **Execmode selection:** `udocker.execmode: "auto"` probes `ptrace(PTRACE_TRACEME)`
  and picks `P1` when allowed or `F1` when blocked. It does **not** auto-probe
  `F2`–`F4` or silently patch ELF binaries. Pass `--execmode F2|F3|F4`
  explicitly only when required.
- **`F1`–`F4` archive portability:** `dpush` resets `F1`–`F4` containers to `P1`
  temporarily before archiving `ROOT/` (restoring symlinks, `ld.so`, and ELF
  interpreters) and restores the prior mode on `--keep-local` or failure.
- **Container name sanitization:** uDocker rejects `.`, `/`, spaces, and
  brackets in container names. `dpull` keeps readable instance directories
  (`env--0.0.1`) while sanitizing the uDocker container alias with a short hash
  (`env--0_0_1-<hash>`). Use `udocker ps` or `dpull` output for the exact alias.
- **`--from` ownership rule:** `dpush <env>:<tag> --from <name>` fails with a
  conflict unless `<name> == <env>` or the container's environment label matches
  `<env>`.
- **Immutable tags:** Published tags cannot be overwritten. Always bump tags
  (`0.0.1`, `0.0.2`, ...). Use `--replace-incomplete` only for failed/partial
  staging or restore directories.
- **Instance cleanup & `~` guard:** By default (`cleanup.allow_outside_home:
  false`), `dpush` only deletes app-owned restore directories inside `~` and
  retains directories outside `~` (e.g. `/tmp`) with an explicit notice. Always
  run `dpull` inside `~` (e.g. `~/workspace`), or pass `--allow-outside-home`
  explicitly. Protected system roots, `remote_root`, and descendants inside
  `remote_root` are always blocked.
- **Bind mounts:** uDocker does not track `-v` bind mounts. Pass
  `--mount HOST:CONT[:ro]` to `dpush` for unmanaged binds. External binds are
  retained by default unless `--authorize-bind-delete ABS_PATH` or
  `--delete-binds --yes` is passed. Note uDocker 1.3.x has no `:ro` bind flag
  (mounts become read-write; `dpull` warns explicitly).
- **Zero-leftover accounting:** "0 B local" means `0 B` of container, image,
  layer, and repo data. Fixed uDocker engine binaries under
  `~/.udocker/{bin,lib,doc}` stay installed.
- **Limits — do not claim support:** `docker build`, `docker compose`,
  `docker.sock`, named volumes, bridge networks, cgroups, resource limits,
  health checks, devices, capabilities, and `:ro` bind enforcement are **not**
  supported by uDocker.
- **FUSE caching caveat:** On mounted FUSE Drive paths, publish copies from
  `_staging/<run>` to `<env>/<tag>` (double transfer unless cached), and
  read-back verification validates what the mount exposes (which may be local
  page cache until synced to Drive).
- **Empty `_staging/` cleanup:** `dpush` removes `_staging/` automatically when
  empty after finishing. Never purge `remote_root` itself.

## Standard Workflow

1. **Create a container (first time):**
   ```bash
   udocker pull debian:bookworm-slim
   udocker create --name=myenv debian:bookworm-slim
   udocker setup --execmode=F1 myenv    # or P1 where ptrace is allowed
   udocker run --nobanner myenv /bin/sh
   ```
2. **Back up and reclaim local data:**
   ```bash
   dpush myenv:0.0.1 --zero-leftover    # or omit if config enables zero-leftover
   dstatus                              # confirm: uDocker data 0 B
   ```
   Pipeline order: `[1/8]` inspect -> `[2/8]` validate/stage -> `[3/8]` stop
   processes (and reset `F* -> P1` if needed) -> `[4/8]` stream image -> `[5/8]`
   stream mounts + metadata -> `[6/8]` verify staged metadata/artifacts (deep
   if `verification.verify_staging=true`) -> `[7/8]` copy to `<env>/<tag>`,
   deep-verify published SHA-256 + gzip, write `complete.json`, update
   `latest.json` -> `[8/8]` clean up local resources and remove empty `_staging/`.
3. **Restore and continue (prefer a directory under `~`):**
   ```bash
   cd ~/workspace
   dpull myenv:latest
   udocker run --nobanner myenv--latest /bin/sh
   ```
   `dpull` validates metadata, checks `execmode` early (fails fast before
   download; rejects `--execmode`/`--drop-image` on Docker), extracts `ROOT/`,
   configures `execmode`, optionally drops the duplicate loaded image tag
   (`--drop-image` or `udocker.drop_image_after_create: true`), and prunes
   orphans when `cleanup.prune_udocker_layers: true`.
4. **Save next version:**
   ```bash
   dpush myenv:0.0.2 --zero-leftover
   ```

## Command Quick Reference

| Command | Key Flags |
| --- | --- |
| `dpush` | `<env>:<tag> [--from NAME] [--runtime auto\|docker\|udocker] [--mount HOST:CONT[:ro]] [--zero-leftover] [--purge-source-image \| --no-purge-source-image] [--prune-udocker-layers] [--allow-outside-home] [--authorize-bind-delete PATH] [--delete-binds --yes] [--keep-local] [--dry-run] [--replace-incomplete] [--stop-timeout SEC] [--remote SPEC]` |
| `dpull` | `<env>:<tag\|latest> [--runtime auto\|docker\|udocker] [--execmode auto\|P1\|P2\|F1\|F2\|F3\|F4] [--drop-image \| --no-drop-image] [--replace-incomplete] [--dry-run] [--allow-platform-mismatch] [--remote SPEC]` |
| `dlist` | `[env] [--remote SPEC]` |
| `dverify` | `<env>:<tag\|latest> [--remote SPEC]` |
| `dstatus` | `[--runtime auto\|docker\|udocker] [--remote SPEC]` |

## Config Files

- Safe defaults: `config.example.json` (opt-in zero-leftover flags).
- Zero-leftover preset: `config.zero-leftover.example.json`.
- Active config: `~/.local/share/docker-drive/config.json` (mode `0600`).
