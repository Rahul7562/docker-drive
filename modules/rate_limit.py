"""Google Drive / rclone rate-limit protection, diagnostics, and backoff helpers.

Pure, testable logic with zero side effects on data-integrity verification:
- Detects Google Drive remotes and shared default rclone OAuth client_id usage.
- Classifies rclone errors (rate limit, daily quota exhausted, transient network,
  auth, not found) so retries and hints are accurate.
- Computes jittered exponential backoff delays.
- Builds deduplicated rclone CLI flags where user extra_flags take precedence
  without being silently clobbered by internal transfer flags.
"""

from __future__ import annotations

import configparser
import os
import random
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional, Sequence


# Error signatures from rclone / Google Drive API.
_DAILY_QUOTA_RE = re.compile(
    r"(?:upload\s*limit\s*exceeded|download\s*quota\s*exceeded|"
    r"daily\s*limit\s*exceeded|user\s*rate\s*limit\s*exceeded.*750|"
    r"drive-stop-on-(?:upload|download)-limit|quota\s*exceeded\s*for\s*this\s*file)",
    re.IGNORECASE,
)

_RATE_LIMIT_RE = re.compile(
    r"(?:ratelimitexceeded|userratelimitexceeded|sharingratelimitexceeded|"
    r"error\s*403.*rate|429\s*too\s*many\s*requests|too\s*many\s*requests|"
    r"backenderror|pacer:\s*low\s*level\s*retry|queries\s*per\s*minute|"
    r"quota\s*exceeded.*per\s*(?:user|100\s*seconds|minute))",
    re.IGNORECASE,
)

_AUTH_RE = re.compile(
    r"(?:invalid_grant|unauthorized|error\s*401|couldn't\s*fetch\s*token|"
    r"token\s*expired|failed\s*to\s*refresh\s*token|access_denied)",
    re.IGNORECASE,
)

_NOT_FOUND_RE = re.compile(
    r"(?:directory\s*not\s*found|object\s*not\s*found|file\s*not\s*found|"
    r"error\s*404|notfound)",
    re.IGNORECASE,
)

_TRANSIENT_NET_RE = re.compile(
    r"(?:connection\s*reset|broken\s*pipe|i/o\s*timeout|tls\s*handshake\s*timeout|"
    r"temporary\s*failure\s*in\s*name\s*resolution|unexpected\s*eof|"
    r"error\s*50[0234]|internal\s*server\s*error|service\s*unavailable|"
    r"bad\s*gateway|context\s*deadline\s*exceeded|http2:\s*client\s*connection\s*lost)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RemoteProfile:
    """Non-secret metadata inspected from rclone.conf for the active remote."""

    remote_name: str
    remote_type: str = "unknown"
    has_custom_client_id: Optional[bool] = None
    config_found: bool = False

    @property
    def is_drive(self) -> bool:
        return self.remote_type.lower() == "drive"

    @property
    def uses_shared_drive_client_id(self) -> bool:
        return self.is_drive and self.has_custom_client_id is False


@dataclass(frozen=True)
class ErrorClassification:
    kind: str  # "rate_limit" | "quota_exhausted" | "transient_network" | "auth" | "not_found" | "other"
    retryable: bool
    summary: str


def extract_remote_name(remote_spec: str) -> str:
    """Return the rclone remote section name from 'googledrive:gdrive/Docker-Images' -> 'googledrive'."""
    spec = (remote_spec or "").strip()
    if ":" not in spec:
        return ""
    name = spec.split(":", 1)[0].strip()
    # Local filesystem paths like '/tmp/...' have no remote section name.
    if not name or "/" in name or "\\" in name:
        return ""
    return name


def inspect_rclone_remote(config_path: Optional[str], remote_spec: str) -> RemoteProfile:
    """Inspect rclone.conf for remote type and custom client_id without exposing secrets."""
    remote_name = extract_remote_name(remote_spec)
    if not remote_name:
        return RemoteProfile(remote_name="", remote_type="local", has_custom_client_id=None, config_found=False)

    path = os.path.expanduser(config_path or "~/.config/rclone/rclone.conf")
    if not path or not os.path.isfile(path):
        return RemoteProfile(remote_name=remote_name, remote_type="unknown", has_custom_client_id=None, config_found=False)

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
    except Exception:
        return RemoteProfile(remote_name=remote_name, remote_type="unknown", has_custom_client_id=None, config_found=False)

    if not parser.has_section(remote_name):
        return RemoteProfile(remote_name=remote_name, remote_type="unknown", has_custom_client_id=None, config_found=True)

    sec = parser[remote_name]
    rtype = (sec.get("type") or "unknown").strip().lower()
    if rtype == "drive":
        cid = (sec.get("client_id") or "").strip()
        return RemoteProfile(
            remote_name=remote_name,
            remote_type=rtype,
            has_custom_client_id=bool(cid),
            config_found=True,
        )
    return RemoteProfile(
        remote_name=remote_name,
        remote_type=rtype,
        has_custom_client_id=None,
        config_found=True,
    )


def classify_rclone_error(stderr: str, returncode: int = 1) -> ErrorClassification:
    """Classify an rclone stderr message to decide retryability and actionable hints."""
    text = stderr or ""
    if _DAILY_QUOTA_RE.search(text):
        return ErrorClassification("quota_exhausted", False, "Google Drive daily upload/download quota reached")
    if _RATE_LIMIT_RE.search(text):
        return ErrorClassification("rate_limit", True, "Google Drive / rclone API rate limit (403/429)")
    if _AUTH_RE.search(text):
        return ErrorClassification("auth", False, "rclone remote authentication failed")
    if _TRANSIENT_NET_RE.search(text):
        return ErrorClassification("transient_network", True, "transient network or backend 5xx error")
    if returncode in (3, 4) or _NOT_FOUND_RE.search(text):
        return ErrorClassification("not_found", False, "remote path not found")
    return ErrorClassification("other", False, "rclone command failed")


def compute_backoff(
    attempt: int,
    base_delay: float = 5.0,
    max_delay: float = 60.0,
    *,
    is_rate_limit: bool = False,
    rng: Optional[Callable[[float, float], float]] = None,
) -> float:
    """Compute bounded exponential backoff with jitter (attempt >= 1).

    For rate-limit errors, enforces a higher floor so we don't immediately slam
    Google Drive again before the token bucket refills.
    """
    att = max(1, int(attempt))
    base = max(0.5, float(base_delay))
    cap = max(base, float(max_delay))
    if is_rate_limit:
        base = max(base, 10.0)
        cap = max(cap, base)
    raw = min(cap, base * (2 ** (att - 1)))
    uniform = rng or random.uniform
    # Equal jitter: [raw/2, raw] — predictable floor + spread across retries.
    delay = uniform(raw * 0.5, raw)
    return round(max(0.1, min(cap, delay)), 2)


def _extract_flag_names(flags: Sequence[str]) -> set[str]:
    """Return normalized '--flag' names present in a list of CLI arguments."""
    names: set[str] = set()
    i = 0
    while i < len(flags):
        tok = str(flags[i]).strip()
        if tok.startswith("--"):
            name = tok.split("=", 1)[0]
            names.add(name)
        i += 1
    return names


def build_rclone_flags(
    rclone_cfg: dict[str, Any],
    *,
    is_drive_remote: bool,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Build deduplicated global rclone flags from config without clobbering user extra_flags.

    Precedence (highest to lowest):
      1. Explicit per-command args passed by caller (extra_args)
      2. Explicit user rclone.extra_flags in config.json
      3. Structured rclone.* config fields (transfers, checkers, tpslimit, drive_*, ...)
    """
    user_extra = [str(f) for f in (rclone_cfg.get("extra_flags") or []) if str(f).strip()]
    occupied = _extract_flag_names(user_extra) | _extract_flag_names(extra_args)

    managed: list[str] = []

    def add_opt(flag: str, value: Any) -> None:
        if flag in occupied:
            return
        if value is None or value == "" or value is False:
            return
        if value is True:
            managed.append(flag)
        else:
            managed.extend([flag, str(value)])
        occupied.add(flag)

    # Concurrency & throughput smoothing
    transfers = int(rclone_cfg.get("transfers", 1) or 0)
    if transfers > 0:
        add_opt("--transfers", transfers)

    checkers = int(rclone_cfg.get("checkers", 2) or 0)
    if checkers > 0:
        add_opt("--checkers", checkers)

    tpslimit = float(rclone_cfg.get("tpslimit", 0) or 0)
    if tpslimit > 0:
        add_opt("--tpslimit", f"{tpslimit:g}")
        tps_burst = int(rclone_cfg.get("tpslimit_burst", 0) or 0)
        if tps_burst > 0:
            add_opt("--tpslimit-burst", tps_burst)

    buffer_size = str(rclone_cfg.get("buffer_size") or "").strip()
    if buffer_size:
        add_opt("--buffer-size", buffer_size)

    # Bounded rclone internal retries & timeouts
    low_level = int(rclone_cfg.get("low_level_retries", 0) or 0)
    if low_level > 0:
        add_opt("--low-level-retries", low_level)

    rclone_retries = int(rclone_cfg.get("rclone_retries", 0) or 0)
    if rclone_retries > 0:
        add_opt("--retries", rclone_retries)

    rclone_retries_sleep = str(rclone_cfg.get("rclone_retries_sleep") or "").strip()
    if rclone_retries_sleep:
        add_opt("--retries-sleep", rclone_retries_sleep)

    timeout = int(rclone_cfg.get("timeout_seconds", 0) or 0)
    if timeout > 0:
        add_opt("--timeout", f"{timeout}s")

    contimeout = int(rclone_cfg.get("contimeout_seconds", 0) or 0)
    if contimeout > 0:
        add_opt("--contimeout", f"{contimeout}s")

    # Google Drive specific tuning — prevents burst-induced 403 rateLimitExceeded
    if is_drive_remote:
        chunk_size = str(rclone_cfg.get("drive_chunk_size") or "").strip()
        if chunk_size:
            add_opt("--drive-chunk-size", chunk_size)

        pacer_min = str(rclone_cfg.get("drive_pacer_min_sleep") or "").strip()
        if pacer_min:
            add_opt("--drive-pacer-min-sleep", pacer_min)

        pacer_burst = int(rclone_cfg.get("drive_pacer_burst", 0) or 0)
        if pacer_burst > 0:
            add_opt("--drive-pacer-burst", pacer_burst)

        if bool(rclone_cfg.get("drive_stop_on_upload_limit", True)):
            add_opt("--drive-stop-on-upload-limit", True)

        if bool(rclone_cfg.get("drive_stop_on_download_limit", False)):
            add_opt("--drive-stop-on-download-limit", True)

    # Logging defaults (allow user extra_flags to override e.g. --log-level NOTICE)
    add_opt("--log-level", "ERROR")
    add_opt("--stats", "0")

    return managed + user_extra


def shared_client_id_notice(profile: RemoteProfile) -> Optional[str]:
    """Return a concise actionable notice if the active Drive remote uses rclone's shared client_id."""
    if not profile.uses_shared_drive_client_id:
        return None
    return (
        f"rclone remote '{profile.remote_name}:' is using rclone's shared default Google Drive OAuth client_id "
        "(shared global quota -> frequent 403 rateLimitExceeded & pacer stalls). "
        f"Create your own OAuth client_id (https://rclone.org/drive/#making-your-own-client-id) and run: "
        f"rclone config update {profile.remote_name} client_id <YOUR_ID> client_secret <YOUR_SECRET>"
    )


def error_hint_for(classification: ErrorClassification, profile: RemoteProfile) -> str:
    """Produce an accurate troubleshooting hint based on error classification."""
    if classification.kind == "rate_limit":
        if profile.uses_shared_drive_client_id:
            return (
                f"Google Drive rate-limited this request. Remote '{profile.remote_name}:' uses rclone's shared client_id. "
                "Configure a personal Google Cloud OAuth client_id/client_secret in rclone.conf, "
                "lower rclone.tpslimit/transfers in config.json, or avoid concurrent rclone mount/CLI activity."
            )
        return (
            "Google Drive rate-limited this request. Lower rclone.tpslimit / rclone.transfers in config.json "
            "or wait briefly before retrying; ensure no other heavy rclone jobs are saturating the same remote."
        )
    if classification.kind == "quota_exhausted":
        return (
            "Google Drive daily transfer quota (e.g., 750 GB/day upload limit) was exceeded. "
            "Wait for the 24-hour rolling quota window to reset before retrying."
        )
    if classification.kind == "auth":
        return f"Re-authenticate rclone with: rclone config reconnect {profile.remote_name}:"
    if classification.kind == "transient_network":
        return "Transient network/Google backend error. Re-run the command; existing verified backups are unaffected."
    return f"Check rclone connectivity with: rclone lsd {profile.remote_name}:"


def detect_concurrent_rclone_processes(remote_name: str, *, exclude_pid: Optional[int] = None) -> list[str]:
    """Best-effort detection of background rclone processes (e.g., rclone mount) sharing the same remote."""
    if not remote_name:
        return []
    me = exclude_pid if exclude_pid is not None else os.getpid()
    try:
        p = subprocess.run(
            ["ps", "-eo", "pid=,args="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        if p.returncode != 0:
            return []
    except Exception:
        return []

    target_token = f"{remote_name}:"
    matches: list[str] = []
    for line in (p.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid == me:
            continue
        cmd = parts[1]
        if "rclone" in cmd and target_token in cmd:
            matches.append(f"pid={pid}: {cmd[:140]}")
    return matches
