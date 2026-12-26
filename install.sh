#!/usr/bin/env bash
#
# Docker Drive Environment Manager installer.
#
# One-line install:
#   curl -fsSL https://raw.githubusercontent.com/Rahul7562/docker-drive/udocker-drive/install.sh | bash
#
# Local checkout install:
#   git clone https://github.com/Rahul7562/docker-drive.git
#   cd docker-drive
#   ./install.sh
#
# The installer:
#   * installs the application under ~/.local/share/docker-drive
#   * creates the dpush/dpull/dlist/dverify/dstatus commands in ~/.local/bin
#   * adds the command directory to ~/.bashrc automatically (backed up)
#   * detects or helps configure an rclone remote
#   * writes config.json and prints its exact location and cloud path
#
# Environment overrides:
#   DOCKER_DRIVE_HOME   install directory (default: ~/.local/share/docker-drive)
#   DDM_BIN_DIR         command directory (default: ~/.local/bin)
#   DDM_BASHRC          shell rc file to edit (default: ~/.bashrc)
#   DOCKER_DRIVE_PYTHON python interpreter (default: python3)
#   DDM_RCLONE_BIN      rclone executable (default: rclone)
#   DDM_REMOTE          rclone remote (e.g. "gdrive:") or local/FUSE Drive path (e.g. "/path/to/MyDrive")
#   DDM_REMOTE_ROOT     remote directory (default: Docker-Images)
#   DDM_REPO_OWNER      GitHub owner (default: Rahul7562)
#   DDM_REPO_NAME       GitHub repository (default: docker-drive)
#   DDM_REF             branch/tag/commit to download (default: udocker-drive)
#   DDM_SOURCE_DIR      install from a local directory instead of GitHub
#
set -euo pipefail

REPO_OWNER="${DDM_REPO_OWNER:-Rahul7562}"
REPO_NAME="${DDM_REPO_NAME:-docker-drive}"
REPO_REF="${DDM_REF:-udocker-drive}"
INSTALL_DIR="${DOCKER_DRIVE_HOME:-$HOME/.local/share/docker-drive}"
BIN_DIR="${DDM_BIN_DIR:-$HOME/.local/bin}"
BASHRC="${DDM_BASHRC:-$HOME/.bashrc}"
PYTHON_BIN="${DOCKER_DRIVE_PYTHON:-python3}"
RCLONE_BIN="${DDM_RCLONE_BIN:-rclone}"
REMOTE="${DDM_REMOTE:-}"
REMOTE_ROOT="${DDM_REMOTE_ROOT:-Docker-Images}"
ACTION="install"
PURGE=0
WITH_DEPS=0
WITH_UDOCKER=0
EDIT_BASHRC=1
CONFIGURE_RCLONE="auto"
LOCAL_REMOTE=0
RCLONE_READY=0
CONFIG_CREATED=0
CONFIGURED_TARGET=""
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
  install.sh [options]

Options:
  --with-deps           install missing system tools (Docker, rclone, pigz)
                        with apt-get, dnf, yum, pacman, zypper or apk
  --with-udocker        install uDocker (rootless) under ~/.local/share
                        when no operational runtime is present
  --remote SPEC         rclone remote (e.g. gdrive:) or local/FUSE Drive path
                        (e.g. /path/to/MyDrive or file:///path/to/MyDrive)
  --remote-root PATH    remote directory (default: Docker-Images)
  --configure-rclone    run "rclone config" if no remote is configured
  --no-rclone           skip rclone detection/installation/configuration and checks
  --no-bashrc           do not edit the shell rc file; print the PATH line
  --bashrc PATH         edit this shell rc file instead of ~/.bashrc
  --uninstall           remove application files and commands (keeps config.json/data)
  --purge               with --uninstall, also remove config.json and runtime data
  --help                show this help

After installation:
  config file : \$DOCKER_DRIVE_HOME/config.json
  cloud path  : <rclone.remote><rclone.root>/<environment>/<version>/  (rclone)
                or <rclone.remote>/<rclone.root>/<environment>/<version>/ (local/FUSE)
EOF
}

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --uninstall|uninstall) ACTION="uninstall" ;;
            --purge) PURGE=1 ;;
            --with-deps|--install-deps) WITH_DEPS=1 ;;
            --with-udocker|--install-udocker) WITH_UDOCKER=1 ;;
            --configure-rclone) CONFIGURE_RCLONE=1 ;;
            --no-rclone|--skip-rclone) CONFIGURE_RCLONE=0 ;;
            --no-bashrc|--skip-bashrc) EDIT_BASHRC=0 ;;
            --remote)
                shift
                [ $# -gt 0 ] || err "--remote requires a value, e.g. --remote gdrive:"
                REMOTE="$1"
                ;;
            --remote-root)
                shift
                [ $# -gt 0 ] || err "--remote-root requires a value"
                REMOTE_ROOT="$1"
                ;;
            --bashrc)
                shift
                [ $# -gt 0 ] || err "--bashrc requires a path"
                BASHRC="$1"
                ;;
            --help|-h) usage; exit 0 ;;
            *) err "unknown argument: $1 (try --help)" ;;
        esac
        shift
    done
}

# ---------------------------------------------------------------- dependencies

sudo_prefix() {
    if [ "$(id -u)" -eq 0 ]; then
        return 0
    fi
    if command -v sudo >/dev/null 2>&1; then
        printf '%s\n' "sudo"
    fi
}

run_privileged() {
    local sudo_cmd
    sudo_cmd="$(sudo_prefix)"
    if [ -n "$sudo_cmd" ]; then
        "$sudo_cmd" "$@"
    else
        "$@"
    fi
}

is_local_remote_spec() {
    case "$1" in
        /*|~*|file://*) return 0 ;;
        *) return 1 ;;
    esac
}

install_dependencies() {
    local want_rclone=1
    if [ "$CONFIGURE_RCLONE" = "0" ] || [ "$LOCAL_REMOTE" -eq 1 ]; then
        want_rclone=0
    fi
    local missing=()
    local tool
    for tool in python3 tar gzip; do
        command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
    done
    if [ "$want_rclone" -eq 1 ]; then
        command -v rclone >/dev/null 2>&1 || missing+=("rclone")
    fi
    command -v pigz >/dev/null 2>&1 || missing+=("pigz")
    if ! command -v docker >/dev/null 2>&1 && ! command -v udocker >/dev/null 2>&1; then
        missing+=("docker")
    fi
    if [ "${#missing[@]}" -eq 0 ]; then
        return 0
    fi

    local pkg_hint="docker.io pigz"
    [ "$want_rclone" -eq 1 ] && pkg_hint="docker.io rclone pigz"
    local pkg_hint_alt="docker pigz"
    [ "$want_rclone" -eq 1 ] && pkg_hint_alt="docker rclone pigz"

    say "Missing tools: ${missing[*]}"
    if [ "$WITH_DEPS" -ne 1 ]; then
        say "Install hints (choose your distribution):"
        say "  Debian/Ubuntu : sudo apt-get update && sudo apt-get install -y $pkg_hint"
        say "  Fedora/RHEL   : sudo dnf install -y $pkg_hint_alt"
        say "  Arch          : sudo pacman -Sy --noconfirm $pkg_hint_alt"
        say "  openSUSE      : sudo zypper install -y $pkg_hint_alt"
        say "  Alpine        : sudo apk add $pkg_hint_alt"
        say "Re-run with --with-deps to let this installer try the above automatically."
        return 0
    fi

    if [ "$(id -u)" -ne 0 ] && [ -z "$(sudo_prefix)" ]; then
        warn "installing dependencies requires root or sudo; run as root or install manually"
        return 0
    fi

    local extra_pkgs=(pigz)
    [ "$want_rclone" -eq 1 ] && extra_pkgs+=(rclone)

    if command -v apt-get >/dev/null 2>&1; then
        run_privileged apt-get update
        run_privileged apt-get install -y ca-certificates curl python3 tar gzip docker.io "${extra_pkgs[@]}"
    elif command -v dnf >/dev/null 2>&1; then
        run_privileged dnf install -y python3 tar gzip docker "${extra_pkgs[@]}"
    elif command -v yum >/dev/null 2>&1; then
        run_privileged yum install -y python3 tar gzip docker "${extra_pkgs[@]}"
    elif command -v pacman >/dev/null 2>&1; then
        run_privileged pacman -Sy --noconfirm python tar gzip docker "${extra_pkgs[@]}"
    elif command -v zypper >/dev/null 2>&1; then
        run_privileged zypper install -y python3 tar gzip docker "${extra_pkgs[@]}"
    elif command -v apk >/dev/null 2>&1; then
        run_privileged apk add python3 tar gzip docker "${extra_pkgs[@]}"
    else
        warn "no supported package manager found; install Docker and pigz${want_rclone:+ (and rclone)} manually"
        return 0
    fi

    if command -v systemctl >/dev/null 2>&1; then
        run_privileged systemctl enable --now docker >/dev/null 2>&1 || \
            warn "could not start the Docker service; start it manually"
    fi
    if [ "$(id -u)" -ne 0 ] && command -v getent >/dev/null 2>&1 && getent group docker >/dev/null 2>&1; then
        local current_user="${USER:-$(id -un)}"
        if ! id -nG "$current_user" 2>/dev/null | grep -qw docker; then
            say "Adding $current_user to the docker group (log out and back in for it to apply)..."
            run_privileged usermod -aG docker "$current_user" || warn "could not add $current_user to the docker group"
        fi
    fi

    if [ "$want_rclone" -eq 1 ]; then
        command -v rclone >/dev/null 2>&1 || warn "rclone is still not available; install it manually"
    fi
    command -v pigz >/dev/null 2>&1 || warn "pigz is still not available; install it manually"
    command -v docker >/dev/null 2>&1 || \
        warn "Docker is not installed; uDocker can be used instead (see below)"
}

install_udocker() {
    if command -v udocker >/dev/null 2>&1 && udocker version >/dev/null 2>&1; then
        say "uDocker is already installed."
        return 0
    fi
    local version="${DDM_UDOCKER_VERSION:-1.3.17}"
    local dest="${UDOCKER_DIR:-$HOME/.local/share/udocker-$version}"
    local url="https://github.com/indigo-dc/udocker/releases/download/$version/udocker-$version.tar.gz"
    local tmp
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/udocker-install.XXXXXX")"
    say "Installing uDocker $version into $dest"
    if ! download "$url" "$tmp/udocker.tar.gz"; then
        warn "could not download uDocker $version"
        rm -rf "$tmp"
        return 0
    fi
    mkdir -p "$tmp/extract" "$(dirname "$dest")"
    tar -xzf "$tmp/udocker.tar.gz" -C "$tmp/extract" || {
        warn "could not extract uDocker"
        rm -rf "$tmp"
        return 0
    }
    local extracted
    extracted="$(find "$tmp/extract" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
    if [ -z "$extracted" ]; then
        warn "uDocker archive was empty"
        rm -rf "$tmp"
        return 0
    fi
    rm -rf "$dest"
    mv "$extracted" "$dest"
    rm -rf "$tmp"
    if [ ! -x "$dest/udocker/udocker" ]; then
        warn "uDocker extraction did not produce $dest/udocker/udocker"
        return 0
    fi
    if ! ( cd "$dest" && "$PYTHON_BIN" "$dest/udocker/maincmd.py" install ); then
        warn "uDocker tools installation failed; run: cd $dest && $PYTHON_BIN ./udocker/maincmd.py install"
    fi
    mkdir -p "$BIN_DIR"
    cat > "$BIN_DIR/udocker" <<EOF
#!/usr/bin/env bash
exec "$PYTHON_BIN" "$dest/udocker/maincmd.py" "\$@"
EOF
    chmod 755 "$BIN_DIR/udocker"
    if "$BIN_DIR/udocker" version >/dev/null 2>&1; then
        say "uDocker installed: $BIN_DIR/udocker"
        case ":$PATH:" in
            *":$BIN_DIR:"*) ;;
            *) PATH="$BIN_DIR:$PATH"; export PATH ;;
        esac
    else
        warn "uDocker command did not run correctly; check $dest"
    fi
}

require_basic_tools() {
    command -v "$PYTHON_BIN" >/dev/null 2>&1 || err "python3 is required but was not found"
    "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)' \
        || err "Python 3.8 or newer is required"
    command -v tar >/dev/null 2>&1 || err "tar is required but was not found"
}

check_optional_tools() {
    local docker_ok=0 udocker_ok=0
    if command -v docker >/dev/null 2>&1; then
        if { command -v timeout >/dev/null 2>&1 && timeout 20 docker info >/dev/null 2>&1; } \
           || { ! command -v timeout >/dev/null 2>&1 && docker info >/dev/null 2>&1; }; then
            docker_ok=1
            say "Runtime: Docker is installed and operational (preferred)."
        else
            warn "Docker is installed but its daemon is not reachable; uDocker will be used when available"
        fi
    fi
    if command -v udocker >/dev/null 2>&1 && udocker version >/dev/null 2>&1; then
        udocker_ok=1
        say "Runtime: uDocker is installed (used when Docker is unavailable)."
    fi
    if [ "$docker_ok" -eq 0 ] && [ "$udocker_ok" -eq 0 ]; then
        warn "no operational container runtime found"
        say "Install Docker Engine, or uDocker for rootless/restricted environments:"
        say "  re-run this installer with --with-udocker, or follow:"
        say "  curl -fsSL https://github.com/indigo-dc/udocker/releases/download/1.3.17/udocker-1.3.17.tar.gz | tar xz -C \$HOME/.local/share"
        say "  cd \$HOME/.local/share/udocker-1.3.17 && python3 ./udocker/maincmd.py install"
    fi
    command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 \
        || warn "neither curl nor wget was found; the one-line installer needs one of them"
}

# ---------------------------------------------------------------- source fetch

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

# ---------------------------------------------------------------- rclone setup

prompt_tty() {
    local prompt="$1" answer=""
    if [ ! -r /dev/tty ] || [ ! -w /dev/tty ]; then
        return 1
    fi
    printf '%s' "$prompt" >/dev/tty
    if ! IFS= read -r answer </dev/tty; then
        return 1
    fi
    case "$answer" in
        ""|y|Y|yes|YES) return 0 ;;
        *) return 1 ;;
    esac
}

detect_remote() {
    if command -v "$RCLONE_BIN" >/dev/null 2>&1; then
        "$RCLONE_BIN" listremotes 2>/dev/null | head -n 1 || true
    fi
}

run_rclone_config() {
    if ! command -v "$RCLONE_BIN" >/dev/null 2>&1; then
        warn "$RCLONE_BIN is not installed; cannot run rclone config"
        return 1
    fi
    if [ -r /dev/tty ] && [ -w /dev/tty ]; then
        say "Starting rclone config. Create a remote (for example: name 'gdrive', type 'drive')."
        "$RCLONE_BIN" config </dev/tty >/dev/tty 2>&1 || {
            warn "rclone config did not complete successfully"
            return 1
        }
        return 0
    fi
    warn "no interactive terminal available; run rclone config manually"
    return 1
}

setup_rclone() {
    if [ -n "$REMOTE" ]; then
        if is_local_remote_spec "$REMOTE"; then
            LOCAL_REMOTE=1
        else
            case "$REMOTE" in
                *:) ;;
                *) REMOTE="$REMOTE:" ;;
            esac
        fi
    fi

    if [ "$LOCAL_REMOTE" -eq 1 ]; then
        local resolved_path=""
        resolved_path="$(DDM_SPEC="$REMOTE" DDM_ROOT="$REMOTE_ROOT" "$PYTHON_BIN" - <<'PY' 2>/dev/null || true
import os, sys, urllib.parse
spec = os.environ["DDM_SPEC"]
root = os.environ["DDM_ROOT"].strip().strip("/")
if spec.startswith("file://"):
    u = urllib.parse.urlsplit(spec)
    if u.netloc not in ("", "localhost"):
        sys.exit(1)
    base = urllib.parse.unquote(u.path or "")
else:
    base = os.path.expanduser(spec)
if not base.startswith("/"):
    sys.exit(1)
parts = [p for p in root.split("/") if p and p != "."]
if any(p == ".." for p in parts):
    sys.exit(1)
out = os.path.normpath(base.rstrip("/") + "/" + "/".join(parts)) if parts else (os.path.normpath(base) or "/")
print(out)
PY
)"
        if [ -n "$resolved_path" ] && [ -d "$resolved_path" ]; then
            RCLONE_READY=1
        elif [ -n "$resolved_path" ]; then
            warn "local/FUSE Drive path does not exist yet: $resolved_path (verify mount before running dpush)"
        else
            warn "could not validate local/FUSE Drive path: $REMOTE (root: $REMOTE_ROOT)"
        fi
        CONFIGURED_TARGET="$resolved_path"
        return 0
    fi

    if [ "$CONFIGURE_RCLONE" = "0" ]; then
        if [ -z "$REMOTE" ]; then
            REMOTE="gdrive:"
        fi
        return 0
    fi

    local detected=""
    if [ -n "$REMOTE" ]; then
        :
    else
        detected="$(detect_remote)"
        if [ -n "$detected" ]; then
            REMOTE="$detected"
        fi
    fi

    if [ -z "$REMOTE" ]; then
        local should_configure=0
        if [ "$CONFIGURE_RCLONE" = "1" ]; then
            should_configure=1
        elif prompt_tty "No rclone remote found. Run 'rclone config' now? [Y/n] "; then
            should_configure=1
        fi
        if [ "$should_configure" -eq 1 ]; then
            run_rclone_config || true
            detected="$(detect_remote)"
            if [ -n "$detected" ]; then
                REMOTE="$detected"
            fi
        fi
    fi

    if [ -z "$REMOTE" ]; then
        REMOTE="gdrive:"
        warn "no rclone remote is configured"
        say ""
        say "Set up cloud storage manually:"
        say "  1. Run:  rclone config"
        say "  2. Create a remote (example name: gdrive, storage type: drive)"
        say "  3. Re-run this installer, or edit $INSTALL_DIR/config.json and set:"
        say "       \"rclone\": { \"remote\": \"gdrive:\", \"root\": \"$REMOTE_ROOT\" }"
        say ""
    fi

    if command -v "$RCLONE_BIN" >/dev/null 2>&1; then
        local target="${REMOTE}${REMOTE_ROOT}"
        CONFIGURED_TARGET="$target"
        if [ -n "$REMOTE_ROOT" ]; then
            if "$RCLONE_BIN" mkdir "$target" >/dev/null 2>&1; then
                RCLONE_READY=1
            else
                warn "could not create/access the rclone target: $target"
            fi
        else
            RCLONE_READY=1
        fi
    fi
}

# ---------------------------------------------------------------- config file

write_config() {
    if [ ! -f "$INSTALL_DIR/config.json" ]; then
        DDM_DETECTED_REMOTE="$REMOTE" DDM_REMOTE_ROOT="$REMOTE_ROOT" "$PYTHON_BIN" - \
            "$INSTALL_DIR/config.example.json" "$INSTALL_DIR/config.json" <<'PY'
import json
import os
import stat
import sys

example, target = sys.argv[1], sys.argv[2]
with open(example, "r", encoding="utf-8") as fh:
    config = json.load(fh)
config.setdefault("rclone", {})["remote"] = os.environ.get("DDM_DETECTED_REMOTE", "gdrive:")
config["rclone"]["root"] = os.environ.get("DDM_REMOTE_ROOT", "Docker-Images")
with open(target, "w", encoding="utf-8") as fh:
    json.dump(config, fh, indent=2)
    fh.write("\n")
os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
PY
        CONFIG_CREATED=1
        say "  config : $INSTALL_DIR/config.json (created)"
    else
        CONFIG_CREATED=0
        say "  config : keeping existing $INSTALL_DIR/config.json"
    fi
}

print_config_help() {
    local effective_remote="" effective_root="" display_path="" is_local="0"
    local parsed_lines=()
    local line=""
    while IFS= read -r line; do
        parsed_lines+=("$line")
    done < <("$PYTHON_BIN" - "$INSTALL_DIR/config.json" <<'PY'
import json, os, sys, urllib.parse
cfg = json.load(open(sys.argv[1], "r", encoding="utf-8"))
remote = str(cfg.get("rclone", {}).get("remote", "") or "")
root = str(cfg.get("rclone", {}).get("root", "") or "")
if remote.startswith(("file://", "/", "~")):
    if remote.startswith("file://"):
        u = urllib.parse.urlsplit(remote)
        if u.netloc not in ("", "localhost") or not u.path.startswith("/"):
            base = remote
        else:
            base = urllib.parse.unquote(u.path)
    else:
        base = os.path.expanduser(remote)
    parts = [p for p in root.strip("/").split("/") if p and p != "."]
    path = os.path.normpath(base.rstrip("/") + "/" + "/".join(parts)) if parts else (os.path.normpath(base) or "/")
    print(remote)
    print(root or "<empty>")
    print(path)
    print("1")
else:
    r = remote if remote.endswith(":") or not remote else remote + ":"
    print(remote or "<not set>")
    print(root or "<empty>")
    print(r + root.strip("/"))
    print("0")
PY
)
    effective_remote="${parsed_lines[0]:-}"
    effective_root="${parsed_lines[1]:-}"
    display_path="${parsed_lines[2]:-}"
    is_local="${parsed_lines[3]:-0}"
    if [ "$CONFIG_CREATED" -eq 0 ] && [ "$display_path" != "$CONFIGURED_TARGET" ]; then
        # Existing config.json differs from what setup_rclone probed; do not report stale readiness.
        RCLONE_READY=0
    fi
    say ""
    say "Configuration:"
    say "  file        : $INSTALL_DIR/config.json"
    if [ "$is_local" = "1" ]; then
        LOCAL_REMOTE=1
        if [ -d "$display_path" ]; then
            RCLONE_READY=1
        else
            RCLONE_READY=0
        fi
        say "  backend     : direct local/FUSE filesystem (no rclone needed)"
        say "  remote      : $effective_remote"
        say "  remote root : $effective_root"
        say "  backup path : $display_path/<environment>/<version>/"
    else
        LOCAL_REMOTE=0
        say "  backend     : rclone ($RCLONE_BIN)"
        say "  remote      : $effective_remote"
        say "  remote root : $effective_root"
        say "  cloud path  : $display_path/<environment>/<version>/"
    fi
    say ""
    say "Change storage backend by editing \"rclone\" in $INSTALL_DIR/config.json:"
    say "  rclone remote   : { \"remote\": \"gdrive:\", \"root\": \"Docker-Images\" }"
    say "  local/FUSE path : { \"remote\": \"/path/to/MyDrive\", \"root\": \"docker-drive\" }"
    say "Zero-leftover preset: $INSTALL_DIR/config.zero-leftover.example.json"
    say ""
    if [ "$is_local" = "1" ]; then
        if [ "$RCLONE_READY" -eq 1 ]; then
            say "Storage check: $display_path is reachable."
        else
            say "Storage check: create or mount $display_path before running dpush."
        fi
    elif [ "$RCLONE_READY" -eq 1 ]; then
        say "Remote check: $display_path is reachable."
    elif [ "$CONFIGURE_RCLONE" != "0" ]; then
        say "If the remote is not ready:"
        say "  1. Install rclone:  https://rclone.org/install/"
        say "  2. Configure it:    rclone config"
        say "  3. Edit:            $INSTALL_DIR/config.json"
        say "  4. Test it:         $RCLONE_BIN lsd ${effective_remote:-gdrive:}"
        say ""
        say "Optional client-side encryption (rclone crypt):"
        say "  rclone config create gdrive-crypt crypt remote '$display_path'"
        say "  then set \"remote\": \"gdrive-crypt:\", \"root\": \"\" in config.json"
    fi
}

# ---------------------------------------------------------------- shell rc

path_export_line() {
    if [ "$BIN_DIR" = "$HOME/.local/bin" ]; then
        printf '%s\n' 'export PATH="$HOME/.local/bin:$PATH"'
    else
        printf 'export PATH="%s:$PATH"\n' "$BIN_DIR"
    fi
}

update_shell_rc() {
    local line
    line="$(path_export_line)"
    if [ "$EDIT_BASHRC" -ne 1 ]; then
        say ""
        say "Skipped shell rc update. Add this to $BASHRC manually:"
        say "  # Docker Drive Environment Manager"
        say "  $line"
        return 0
    fi

    local rc="$BASHRC"
    mkdir -p "$(dirname "$rc")"
    touch "$rc"
    if grep -qF "$BIN_DIR" "$rc" 2>/dev/null; then
        say ""
        say "PATH already contains $BIN_DIR in $rc"
        return 0
    fi
    local backup="$rc.docker-drive.bak.$(date +%Y%m%d-%H%M%S)"
    cp -p "$rc" "$backup"
    {
        printf '\n# Docker Drive Environment Manager\n'
        printf '%s\n' "$line"
    } >> "$rc"
    say ""
    say "Shell integration:"
    say "  updated : $rc"
    say "  backup  : $backup"
    say "  apply   : source $rc   (or open a new terminal)"
}

remove_shell_rc_block() {
    local rc="$BASHRC"
    [ -f "$rc" ] || return 0
    if ! grep -q '# Docker Drive Environment Manager' "$rc" 2>/dev/null; then
        return 0
    fi
    cp -p "$rc" "$rc.docker-drive-uninstall.bak.$(date +%Y%m%d-%H%M%S)"
    "$PYTHON_BIN" - "$rc" "$BIN_DIR" <<'PY'
import os
import sys

path, bin_dir = sys.argv[1], sys.argv[2]
with open(path, "r", encoding="utf-8") as fh:
    lines = fh.read().splitlines()
result = []
skip_next = False
for line in lines:
    if skip_next:
        skip_next = False
        if "export PATH=" in line and bin_dir in line:
            continue
    if line.strip() == "# Docker Drive Environment Manager":
        skip_next = True
        continue
    result.append(line)
with open(path, "w", encoding="utf-8") as fh:
    fh.write("\n".join(result).rstrip("\n") + "\n")
PY
    say "  cleaned : $rc"
}

# ---------------------------------------------------------------- install

install_app() {
    if [ -n "$REMOTE" ] && is_local_remote_spec "$REMOTE"; then
        LOCAL_REMOTE=1
    fi
    install_dependencies
    require_basic_tools
    if [ "$WITH_UDOCKER" -eq 1 ]; then
        if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
            say "Docker is operational; uDocker installation skipped (--with-udocker is opt-in)."
        else
            install_udocker
        fi
    fi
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

    (cd "$src" && tar \
        --exclude='./.git' \
        --exclude='./config.json' \
        --exclude='__pycache__' \
        --exclude='*.pyc' \
        --exclude='*.log' \
        --exclude='./tests/results' \
        -cf - .) | tar -xf - -C "$INSTALL_DIR"

    chmod 644 "$INSTALL_DIR/config.example.json" 2>/dev/null || true
    chmod 644 "$INSTALL_DIR/config.zero-leftover.example.json" 2>/dev/null || true
    chmod 755 "$INSTALL_DIR/docker_drive.py" 2>/dev/null || true

    setup_rclone
    write_config

    local cmd
    for cmd in "${COMMANDS[@]}"; do
        [ -f "$INSTALL_DIR/bin/$cmd" ] || err "installer payload is missing bin/$cmd"
        sed "s|@INSTALL_DIR@|${INSTALL_DIR//|/\\|}|g" "$INSTALL_DIR/bin/$cmd" > "$BIN_DIR/$cmd"
        chmod 755 "$BIN_DIR/$cmd"
    done

    update_shell_rc

    "$PYTHON_BIN" -m py_compile "$INSTALL_DIR/docker_drive.py" \
        || err "python compilation check failed"
    "$BIN_DIR/dpush" --help >/dev/null 2>&1 \
        || err "installed dpush entry point failed its help check"

    say ""
    say "Installed successfully:"
    for cmd in "${COMMANDS[@]}"; do
        say "  $BIN_DIR/$cmd"
    done

    print_config_help

    say "Next steps:"
    if [ "$EDIT_BASHRC" -eq 1 ]; then
        say "  1. source $BASHRC"
    else
        say "  1. Add the PATH line shown above to $BASHRC, then run: source $BASHRC"
    fi
    say "  2. Verify runtime: docker info   (or: udocker version)"
    if [ "$RCLONE_READY" -eq 1 ]; then
        say "  3. Start using it: dpush <container>:<tag>"
    elif [ "$LOCAL_REMOTE" -eq 1 ]; then
        say "  3. Verify/mount the local Drive path in $INSTALL_DIR/config.json"
        say "  4. Start using it: dpush <container>:<tag>"
    elif [ "$CONFIGURE_RCLONE" = "0" ]; then
        say "  3. Configure rclone or a local/FUSE Drive path in $INSTALL_DIR/config.json"
        say "  4. Start using it: dpush <container>:<tag>"
    else
        say "  3. Set up rclone as shown above"
        say "  4. Start using it: dpush <container>:<tag>"
    fi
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
    remove_shell_rc_block
    if [ "$PURGE" -eq 1 ]; then
        rm -rf "$INSTALL_DIR"
        say "  removed $INSTALL_DIR (including config.json and runtime data)"
    elif [ -d "$INSTALL_DIR" ]; then
        local item
        for item in "$INSTALL_DIR"/*; do
            [ -e "$item" ] || continue
            case "$(basename "$item")" in
                config.json|instances|logs|locks|tmp) continue ;;
                *) rm -rf "$item" ;;
            esac
        done
        say "  removed application files from $INSTALL_DIR"
        say "  kept config.json and runtime data (use --uninstall --purge to remove everything)"
    fi
    say "Uninstall complete."
}

parse_args "$@"

case "$ACTION" in
    install)   install_app ;;
    uninstall) uninstall_app ;;
    *)         err "unknown action: $ACTION" ;;
esac
