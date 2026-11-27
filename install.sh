#!/usr/bin/env bash
#
# Docker Drive Environment Manager installer.
#
# One-line install:
#   curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/main/install.sh | bash
#
# Local checkout install:
#   git clone https://github.com/Rahul7562/docker-drive.git
#   cd docker-drive
#   ./install.sh
#
# Environment overrides:
#   DOCKER_DRIVE_HOME   install directory (default: ~/.local/share/docker-drive)
#   DDM_BIN_DIR         command directory (default: ~/.local/bin)
#   DOCKER_DRIVE_PYTHON python interpreter (default: python3)
#   DDM_REPO_OWNER      GitHub owner (default: Rahul7562)
#   DDM_REPO_NAME       GitHub repository (default: docker-drive)
#   DDM_REF             branch/tag/commit to download (default: main)
#   DDM_SOURCE_DIR      install from a local directory instead of GitHub
#
set -euo pipefail

REPO_OWNER="${DDM_REPO_OWNER:-Rahul7562}"
REPO_NAME="${DDM_REPO_NAME:-docker-drive}"
REPO_REF="${DDM_REF:-main}"
INSTALL_DIR="${DOCKER_DRIVE_HOME:-$HOME/.local/share/docker-drive}"
BIN_DIR="${DDM_BIN_DIR:-$HOME/.local/bin}"
PYTHON_BIN="${DOCKER_DRIVE_PYTHON:-python3}"
ACTION="install"
PURGE=0
TMP_DIR=""

COMMANDS=(dpush dpull dlist dverify dstatus)

say()  { printf '%s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
err()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

cleanup() {
    if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
        rm -rf "$TMP_DIR"
    fi
}
trap cleanup EXIT

usage() {
    cat <<EOF
Docker Drive Environment Manager installer

Usage:
  install.sh [--uninstall [--purge]] [--help]

  --uninstall  remove the application and its command entry points
  --purge      with --uninstall, also remove config.json and runtime data

Environment:
  DOCKER_DRIVE_HOME   default: \$HOME/.local/share/docker-drive
  DDM_BIN_DIR         default: \$HOME/.local/bin
  DDM_REF             git ref to download (default: main)
  DDM_SOURCE_DIR      install from a local checkout directory
EOF
}

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --uninstall|uninstall) ACTION="uninstall" ;;
            --purge) PURGE=1 ;;
            --help|-h) usage; exit 0 ;;
            *) err "unknown argument: $1 (try --help)" ;;
        esac
        shift
    done
}

require_basic_tools() {
    command -v "$PYTHON_BIN" >/dev/null 2>&1 || err "python3 is required but was not found"
    "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)' \
        || err "Python 3.8 or newer is required"
    command -v tar >/dev/null 2>&1 || err "tar is required but was not found"
}

check_optional_tools() {
    command -v docker >/dev/null 2>&1 || warn "docker was not found; install Docker before using dpush/dpull"
    command -v rclone >/dev/null 2>&1 || warn "rclone was not found; install and configure rclone before using dpush/dpull"
    command -v pigz >/dev/null 2>&1 || say "INFO: pigz not found; gzip will be used (slower)."
    command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 \
        || warn "neither curl nor wget was found; the one-line installer needs one of them"
}

download() {
    local url="$1" output="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --retry 3 --retry-delay 2 -o "$output" "$url"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$output" "$url"
    else
        err "neither curl nor wget is available; install one or use DDM_SOURCE_DIR"
    fi
}

resolve_source() {
    # Local checkout next to this script.
    local script="${BASH_SOURCE[0]:-}"
    if [ -n "${DDM_SOURCE_DIR:-}" ]; then
        [ -f "$DDM_SOURCE_DIR/docker_drive.py" ] || err "DDM_SOURCE_DIR does not contain docker_drive.py: $DDM_SOURCE_DIR"
        printf '%s\n' "$DDM_SOURCE_DIR"
        return
    fi
    if [ -n "$script" ] && [ -f "$script" ]; then
        local script_dir
        script_dir="$(cd "$(dirname "$script")" && pwd)"
        if [ -f "$script_dir/docker_drive.py" ]; then
            printf '%s\n' "$script_dir"
            return
        fi
    fi

    # Piped install: download the repository tarball.
    command -v tar >/dev/null 2>&1 || err "tar is required to extract the repository"
    TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/docker-drive-install.XXXXXX")"
    local archive="$TMP_DIR/repo.tar.gz"
    local primary="https://codeload.github.com/$REPO_OWNER/$REPO_NAME/tar.gz/refs/heads/$REPO_REF"
    local fallback="https://github.com/$REPO_OWNER/$REPO_NAME/archive/refs/heads/$REPO_REF.tar.gz"
    if ! download "$primary" "$archive" 2>/dev/null; then
        say "INFO: primary download failed, trying $fallback"
        download "$fallback" "$archive"
    fi
    tar -xzf "$archive" -C "$TMP_DIR"
    local extracted
    extracted="$(find "$TMP_DIR" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
    [ -n "$extracted" ] || err "failed to extract the repository archive"
    printf '%s\n' "$extracted"
}

install_app() {
    require_basic_tools
    check_optional_tools

    local src
    src="$(resolve_source)"
    [ -f "$src/docker_drive.py" ] || err "source directory is missing docker_drive.py: $src"

    say "Installing Docker Drive Environment Manager"
    say "  source : $src"
    say "  app    : $INSTALL_DIR"
    say "  bin    : $BIN_DIR"

    mkdir -p "$INSTALL_DIR" "$BIN_DIR"
    chmod 700 "$INSTALL_DIR" 2>/dev/null || true

    # Copy source, never overwriting an existing config.json.
    (cd "$src" && tar \
        --exclude='./.git' \
        --exclude='./config.json' \
        --exclude='__pycache__' \
        --exclude='*.pyc' \
        --exclude='*.log' \
        --exclude='./tests/results' \
        -cf - .) | tar -xf - -C "$INSTALL_DIR"

    chmod 644 "$INSTALL_DIR/config.example.json" 2>/dev/null || true
    chmod 755 "$INSTALL_DIR/docker_drive.py" 2>/dev/null || true

    # Generate config.json from the example, detecting the first rclone remote.
    if [ ! -f "$INSTALL_DIR/config.json" ]; then
        local detected_remote=""
        if command -v rclone >/dev/null 2>&1; then
            detected_remote="$(rclone listremotes 2>/dev/null | head -n 1 || true)"
        fi
        detected_remote="${detected_remote:-gdrive:}"
        DDM_DETECTED_REMOTE="$detected_remote" "$PYTHON_BIN" - \
            "$INSTALL_DIR/config.example.json" "$INSTALL_DIR/config.json" <<'PY'
import json
import os
import stat
import sys

example, target = sys.argv[1], sys.argv[2]
with open(example, "r", encoding="utf-8") as fh:
    config = json.load(fh)
config.setdefault("rclone", {})["remote"] = os.environ.get("DDM_DETECTED_REMOTE", "gdrive:")
config["rclone"]["root"] = "Docker-Images"
with open(target, "w", encoding="utf-8") as fh:
    json.dump(config, fh, indent=2)
    fh.write("\n")
os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
print(f"  config : {target} (remote {config['rclone']['remote']}, root {config['rclone']['root']})")
PY
    else
        say "  config : keeping existing $INSTALL_DIR/config.json"
    fi

    # Install command entry points.
    local cmd
    for cmd in "${COMMANDS[@]}"; do
        [ -f "$INSTALL_DIR/bin/$cmd" ] || err "installer payload is missing bin/$cmd"
        sed "s|@INSTALL_DIR@|${INSTALL_DIR//|/\\|}|g" "$INSTALL_DIR/bin/$cmd" > "$BIN_DIR/$cmd"
        chmod 755 "$BIN_DIR/$cmd"
    done

    # Verify the payload.
    "$PYTHON_BIN" -m py_compile "$INSTALL_DIR/docker_drive.py" \
        || err "python compilation check failed"
    "$BIN_DIR/dpush" --help >/dev/null 2>&1 \
        || err "installed dpush entry point failed its help check"

    say ""
    say "Installed successfully:"
    for cmd in "${COMMANDS[@]}"; do
        say "  $BIN_DIR/$cmd"
    done
    say ""
    say "Next steps:"
    if command -v rclone >/dev/null 2>&1; then
        say "  1. Confirm your rclone remote and edit $INSTALL_DIR/config.json if needed."
        say "     Test it with: rclone lsd <remote>:"
    else
        say "  1. Install rclone, configure a remote, then edit $INSTALL_DIR/config.json."
    fi
    say "  2. Add this to ~/.bashrc if $BIN_DIR is not already in PATH:"
    say ""
    say "     # Docker Drive Environment Manager"
    if [ "$BIN_DIR" = "$HOME/.local/bin" ]; then
        say "     export PATH=\"\$HOME/.local/bin:\$PATH\""
    else
        say "     export PATH=\"$BIN_DIR:\$PATH\""
    fi
    say ""
    say "  3. Reload your shell: source ~/.bashrc"
    say "  4. Run: dpush <container>:<tag>"
}

uninstall_app() {
    say "Uninstalling Docker Drive Environment Manager"
    local cmd
    for cmd in "${COMMANDS[@]}"; do
        if [ -f "$BIN_DIR/$cmd" ] && grep -q 'docker_drive.py' "$BIN_DIR/$cmd" 2>/dev/null; then
            rm -f "$BIN_DIR/$cmd"
            say "  removed $BIN_DIR/$cmd"
        fi
    done
    if [ -f "$INSTALL_DIR/config.json" ]; then
        local backup="$HOME/docker-drive-config-$(date +%Y%m%d-%H%M%S).json"
        cp -p "$INSTALL_DIR/config.json" "$backup"
        say "  config backup: $backup"
    fi
    rm -rf "$INSTALL_DIR"
    say "  removed $INSTALL_DIR"
    if [ "$PURGE" -eq 1 ]; then
        say "  (runtime data under the install directory was removed as well)"
    fi
    say "Uninstall complete."
}

parse_args "$@"

case "$ACTION" in
    install)   install_app ;;
    uninstall) uninstall_app ;;
    *)         err "unknown action: $ACTION" ;;
esac
