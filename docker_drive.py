"""Docker Drive Manager — entry point and CLI."""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from pathlib import Path

# Never depend on the current working directory.
BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from modules import util  # noqa: E402
from modules.config import load_config  # noqa: E402
from modules.backup_manager import run_push  # noqa: E402
from modules.restore_manager import run_pull  # noqa: E402
from modules.status import cmd_list, cmd_verify, cmd_status  # noqa: E402


EPILOG_COMMON = """\
Examples:
  dpush env-1:0.0.1
  dpush env-1:0.0.2 --from env-1--latest
  dpull env-1:latest
  dpull env-1:0.0.1 --port 18080:80
  dlist env-1
  dverify env-1:0.0.1
  dstatus

Runtime:       Docker is used when operational, otherwise uDocker (auto-detected).
               Force one with --runtime docker|udocker or DOCKER_DRIVE_RUNTIME.
Configuration: ~/.local/share/docker-drive/config.json
Remote:        resolved from config.json or --remote (rclone remote e.g. gdrive:Docker-Images,
               or direct local/FUSE Drive path e.g. /path/to/MyDrive/docker-drive)
"""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="docker-drive",
        description="Manage Docker environments and their backups on Google Drive.",
        epilog=EPILOG_COMMON,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"docker-drive {util.TOOL_VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("dpush", help="back up a container/environment and remove local resources",
                       description="Commit, stream, verify and publish a Docker or uDocker environment, then safely remove its local resources.",
                       epilog=EPILOG_COMMON, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("target", metavar="<container>:<tag>", help="environment name and new immutable version tag")
    p.add_argument("--from", dest="from_container", metavar="CONTAINER",
                   help="explicit source container when multiple local instances exist")
    p.add_argument("--runtime", choices=("auto", "docker", "udocker"), default=None,
                   help="force a container runtime for this command (default: auto-detect)")
    p.add_argument("--mount", action="append", metavar="HOST:CONTAINER[:ro]", default=[],
                   help="uDocker only: explicitly include a bind mount (uDocker does not track mounts)")
    p.add_argument("--keep-local", action="store_true", help="do not remove the source container, image, volumes or bind data")
    p.add_argument("--purge-source-image", action="store_true",
                   help="also remove unused non-docker-drive/* base image tags after verified upload")
    p.add_argument("--no-purge-source-image", action="store_true",
                   help="keep non-docker-drive/* base image tags even if config enables cleanup.remove_source_image")
    p.add_argument("--prune-udocker-layers", action="store_true",
                   help="uDocker only: prune orphaned layers and empty repo dirs after verified upload")
    p.add_argument("--zero-leftover", action="store_true",
                   help="storage-saver cleanup: remove unused source image tags and prune orphaned uDocker layers")
    p.add_argument("--allow-outside-home", action="store_true",
                   help="allow removing an app-owned restore instance directory located outside ~ (protected roots stay blocked)")
    p.add_argument("--remote", metavar="REMOTE_OR_PATH", default=None,
                   help="override configured rclone remote or local/FUSE Drive path for this command")
    p.add_argument("--dry-run", action="store_true", help="inspect and print the plan; make no changes")
    p.add_argument("--replace-incomplete", action="store_true",
                   help="purge an existing INCOMPLETE version directory (never a published version)")
    p.add_argument("--delete-binds", action="store_true",
                   help="interactively authorize deletion of external bind-mounted host paths after success")
    p.add_argument("--authorize-bind-delete", action="append", metavar="PATH", default=[],
                   help="explicitly authorize deletion of one external bind source (repeatable)")
    p.add_argument("--yes", action="store_true",
                   help="with --delete-binds, authorize all external bind deletions non-interactively")
    p.add_argument("--stop-timeout", type=int, metavar="SECONDS",
                   help="graceful container stop timeout (Docker or uDocker processes)")
    p.add_argument("--compression-level", type=int, choices=range(1, 10), metavar="1-9",
                   help="override configured compression level")
    p.add_argument("--lock-timeout", type=float, default=60, metavar="SECONDS")
    p.add_argument("--no-progress", action="store_true", help="disable transfer progress display")
    p.set_defaults(func=run_push)

    p = sub.add_parser("dpull", help="restore a published environment version",
                       description="Resolve, stream-verify and restore a version into an isolated directory in the current working directory.",
                       epilog=EPILOG_COMMON, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("target", metavar="<container>:<tag>", help="environment name and tag (or latest)")
    p.add_argument("--dry-run", action="store_true", help="resolve and validate; make no changes")
    p.add_argument("--port", action="append", metavar="[IP:]HOST:CONTAINER[/PROTO]", default=[],
                   help="explicitly override a published host port (repeatable)")
    p.add_argument("--auto-remap-ports", action="store_true",
                   help="explicitly allow conflicting host ports to be remapped to free ports")
    p.add_argument("--allow-devices", action="store_true", help="restore device mappings after review")
    p.add_argument("--allow-privileged", action="store_true",
                   help="restore privileged mode / dangerous capabilities / weak security options after review")
    p.add_argument("--allow-platform-mismatch", action="store_true",
                   help="allow restoring a backup built for another platform (requires binfmt/QEMU)")
    p.add_argument("--replace-incomplete", action="store_true",
                   help="replace a local restore directory left by an interrupted dpull")
    p.add_argument("--runtime", choices=("auto", "docker", "udocker"), default=None,
                   help="force a container runtime for this command (default: auto-detect)")
    p.add_argument("--execmode", choices=("auto", "P1", "P2", "F1", "F2", "F3", "F4"), default=None,
                   help="uDocker only: execution mode to configure after container creation (default: config/auto)")
    p.add_argument("--drop-image", action="store_true",
                   help="uDocker only: remove loaded image tag after container ROOT/ is extracted (prunes orphans if cleanup.prune_udocker_layers is true)")
    p.add_argument("--no-drop-image", action="store_true",
                   help="uDocker only: keep loaded image tag even if config enables udocker.drop_image_after_create")
    p.add_argument("--remote", metavar="REMOTE_OR_PATH", default=None,
                   help="override configured rclone remote or local/FUSE Drive path for this command")
    p.add_argument("--lock-timeout", type=float, default=60, metavar="SECONDS")
    p.add_argument("--no-progress", action="store_true", help="disable transfer progress display")
    p.set_defaults(func=run_pull)

    p = sub.add_parser("dlist", help="list cloud environments and versions",
                       description="List cloud environments, or all versions of one environment.",
                       epilog=EPILOG_COMMON, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("environment", nargs="?", metavar="CONTAINER", help="show versions for this environment")
    p.add_argument("--remote", metavar="REMOTE_OR_PATH", default=None,
                   help="override configured rclone remote or local/FUSE Drive path for this command")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("dverify", help="verify a published backup",
                       description="Verify the completion marker, manifest, checksums and every remote artifact using SHA-256 and gzip integrity.",
                       epilog=EPILOG_COMMON, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("target", metavar="<container>:<tag>", help="environment and version (or latest)")
    p.add_argument("--remote", metavar="REMOTE_OR_PATH", default=None,
                   help="override configured rclone remote or local/FUSE Drive path for this command")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("dstatus", help="show local and cloud status",
                       description="Show local containers, managed mounts, cloud versions and local storage usage. "
                                   "Docker is used when operational, otherwise uDocker.",
                       epilog=EPILOG_COMMON, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--runtime", choices=("auto", "docker", "udocker"), default=None,
                   help="force a container runtime for this command (default: auto-detect)")
    p.add_argument("--remote", metavar="REMOTE_OR_PATH", default=None,
                   help="override configured rclone remote or local/FUSE Drive path for this command")
    p.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(remote_override=getattr(args, "remote", None))
        if getattr(args, "compression_level", None) is not None:
            config.compression_level = int(args.compression_level)
        if getattr(args, "stop_timeout", None) is not None:
            if int(args.stop_timeout) < 0:
                raise util.UsageError("--stop-timeout must be >= 0")
            config.docker["stop_timeout_seconds"] = int(args.stop_timeout)
            config.udocker["stop_timeout_seconds"] = int(args.stop_timeout)
        return int(args.func(args, config))
    except util.AppError as exc:
        print(f"\nERROR: {exc.message}", file=sys.stderr)
        if exc.hint:
            print(f"HINT:  {exc.hint}", file=sys.stderr)
        return int(exc.exit_code)
    except KeyboardInterrupt:
        print("\nERROR: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 1
    except Exception as exc:
        print(f"\nERROR: unexpected failure: {exc}", file=sys.stderr)
        if os.environ.get("DOCKER_DRIVE_DEBUG") == "1":
            traceback.print_exc()
        return util.EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
