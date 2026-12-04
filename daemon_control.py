"""Shared daemon control, runtime override persistence, and cloud telemetry.

Coordinates remote commands between the web portal (via Supabase or the
optional direct VPS HTTP API), local runtime overrides, and ``web/daemon_status.json``
so either a Linux VPS or the local Mac can run ``local_trader_daemon.py`` safely
without conflicting duplicate executions.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import time
from datetime import datetime, timezone
import pytz
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUNTIME_OVERRIDES_FILE = os.path.join(BASE_DIR, "daemon_runtime_overrides.json")
DAEMON_STATUS_FILE = os.path.join(BASE_DIR, "web", "daemon_status.json")
DAEMON_LOG_FILE = os.path.join(BASE_DIR, "logs", "daemon.log")

DEFAULT_SUPABASE_URL = "https://cohupetijvykzmeliubg.supabase.co"
IST = pytz.timezone("Asia/Kolkata")

SUPPORTED_COMMANDS = {
    "PAUSE",
    "RESUME",
    "RUN_NOW",
    "AUTOPILOT_ON",
    "AUTOPILOT_OFF",
    "RESTART",
    "GIT_PULL_RESTART",
}

_PUBLIC_IP_CACHE = {"ip": None, "fetched_at": 0.0}
_SENSITIVE_PATTERNS = (
    re.compile(r"(Bearer\s+)[A-Za-z0-9\-_\.=]+", re.IGNORECASE),
    re.compile(r"(eyJ[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,})"),
    re.compile(
        r"((?:DHAN_ACCESS_TOKEN|DHAN_CLIENT_ID|SENDER_PASSWORD|TELEGRAM_BOT_TOKEN|SUPABASE_SERVICE_ROLE_KEY|DAEMON_CONTROL_TOKEN)\s*[=:]\s*)([^\s,;]+)",
        re.IGNORECASE,
    ),
)


def _atomic_write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def detect_host_mode() -> str:
    """Return ``CLOUD_VPS`` or ``MAC_LOCAL`` based on env override or OS."""
    raw = os.getenv("DAEMON_MODE", "").strip().lower()
    if raw in ("cloud", "vps", "cloud_vps", "server", "linux"):
        return "CLOUD_VPS"
    if raw in ("local", "mac", "mac_local", "laptop"):
        return "MAC_LOCAL"
    return "MAC_LOCAL" if sys.platform == "darwin" else "CLOUD_VPS"


def get_public_ip(ttl_seconds: int = 1800) -> str | None:
    """Return cached public IPv4 address for Dhan static-IP whitelist visibility."""
    now = time.time()
    if _PUBLIC_IP_CACHE["ip"] and (now - _PUBLIC_IP_CACHE["fetched_at"] < ttl_seconds):
        return _PUBLIC_IP_CACHE["ip"]
    for url in ("https://api.ipify.org", "https://checkip.amazonaws.com"):
        try:
            resp = requests.get(url, timeout=4)
            if resp.status_code == 200:
                candidate = resp.text.strip()
                if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", candidate):
                    _PUBLIC_IP_CACHE["ip"] = candidate
                    _PUBLIC_IP_CACHE["fetched_at"] = now
                    return candidate
        except Exception:
            continue
    return _PUBLIC_IP_CACHE["ip"]


def scrub_log_line(line: str) -> str:
    """Redact credentials, JWTs, or bearer tokens before exposing logs."""
    cleaned = line.rstrip("\r\n")
    for pattern in _SENSITIVE_PATTERNS:
        if pattern.groups >= 2:
            cleaned = pattern.sub(r"\1***REDACTED***", cleaned)
        else:
            cleaned = pattern.sub("***REDACTED***", cleaned)
    return cleaned


def read_recent_daemon_logs(log_path: str = DAEMON_LOG_FILE, max_lines: int = 25) -> list[str]:
    """Read and scrub the trailing lines of ``logs/daemon.log`` safely."""
    if not os.path.exists(log_path):
        return []
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 32768), os.SEEK_SET)
            chunk = fh.read().decode("utf-8", errors="replace")
        lines = [scrub_log_line(line) for line in chunk.splitlines() if line.strip()]
        return lines[-max_lines:]
    except Exception:
        return []


def load_runtime_overrides(path: str = RUNTIME_OVERRIDES_FILE) -> dict:
    """Load persisted runtime daemon overrides from disk."""
    defaults = {
        "paused": False,
        "autopilot_override": None,
        "pending_command": None,
        "pending_command_id": None,
        "last_command_id": None,
        "last_command": None,
        "last_command_ack_ist": None,
    }
    if not os.path.exists(path):
        return defaults
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            defaults.update(loaded)
    except Exception:
        pass
    return defaults


def save_runtime_overrides(overrides: dict, path: str = RUNTIME_OVERRIDES_FILE) -> dict:
    """Persist runtime daemon overrides atomically."""
    current = load_runtime_overrides(path)
    current.update(overrides)
    _atomic_write_json(path, current)
    return current


def apply_runtime_overrides(path: str = RUNTIME_OVERRIDES_FILE) -> dict:
    """Apply persisted overrides to ``os.environ`` after ``load_dotenv``."""
    overrides = load_runtime_overrides(path)
    auto_ov = overrides.get("autopilot_override")
    if isinstance(auto_ov, bool):
        os.environ["DHAN_AUTOPILOT_ENABLED"] = "true" if auto_ov else "false"
    return overrides


def queue_local_command(command: str, command_id: str | None = None, path: str = RUNTIME_OVERRIDES_FILE) -> dict:
    """Validate and queue a remote/API command into ``daemon_runtime_overrides.json``."""
    cmd = (command or "").strip().upper()
    if cmd not in SUPPORTED_COMMANDS:
        raise ValueError(f"Unsupported daemon command: {command}")
    cmd_id = command_id or f"cmd-{int(time.time() * 1000)}"
    updates: dict = {"pending_command": cmd, "pending_command_id": cmd_id}
    if cmd == "PAUSE":
        updates["paused"] = True
    elif cmd == "RESUME":
        updates["paused"] = False
    elif cmd == "AUTOPILOT_ON":
        updates["autopilot_override"] = True
        os.environ["DHAN_AUTOPILOT_ENABLED"] = "true"
    elif cmd == "AUTOPILOT_OFF":
        updates["autopilot_override"] = False
        os.environ["DHAN_AUTOPILOT_ENABLED"] = "false"
    return save_runtime_overrides(updates, path=path)


def _get_supabase_config() -> tuple[str, str | None]:
    url = (os.getenv("SUPABASE_URL") or DEFAULT_SUPABASE_URL).rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY")
    return url, key


def _supabase_headers(key: str) -> dict[str, str]:
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


def fetch_supabase_control_row(timeout: int = 5) -> dict | None:
    """Fetch ``daemon_control`` row ``primary`` from Supabase if configured & table exists."""
    url, key = _get_supabase_config()
    if not key:
        return None
    try:
        resp = requests.get(
            f"{url}/rest/v1/daemon_control?id=eq.primary&select=*",
            headers=_supabase_headers(key),
            timeout=timeout,
        )
        if resp.status_code == 200:
            rows = resp.json()
            return rows[0] if rows else None
    except Exception:
        pass
    return None


def upsert_supabase_control_row(payload: dict, timeout: int = 5) -> bool:
    """Upsert ``daemon_control`` row ``primary`` to Supabase if service/admin key is configured."""
    url, key = _get_supabase_config()
    if not key:
        return False
    try:
        headers = {
            **_supabase_headers(key),
            "Prefer": "resolution=merge-duplicates,return=minimal",
        }
        resp = requests.post(
            f"{url}/rest/v1/daemon_control",
            headers=headers,
            json={"id": "primary", **payload},
            timeout=timeout,
        )
        return resp.status_code in (200, 201, 204)
    except Exception:
        return False


def should_yield_to_cloud(
    host_mode: str,
    remote_row: dict | None,
    stale_seconds: int = 90,
    now_utc: datetime | None = None,
) -> tuple[bool, str | None]:
    """Prevent local Mac daemon from duplicating a live Cloud VPS daemon."""
    if host_mode != "MAC_LOCAL" or not remote_row:
        return False, None
    if os.getenv("ALLOW_LOCAL_CONCURRENT", "false").lower() in ("true", "1", "yes"):
        return False, None
    if remote_row.get("host_mode") != "CLOUD_VPS":
        return False, None
    if remote_row.get("status") not in ("RUNNING", "PAUSED", "MARKET_CLOSED"):
        return False, None
    hb_raw = remote_row.get("last_heartbeat_utc")
    if not hb_raw:
        return False, None
    try:
        hb_dt = datetime.fromisoformat(hb_raw.replace("Z", "+00:00"))
        ref_now = now_utc or datetime.now(timezone.utc)
        age = (ref_now - hb_dt).total_seconds()
        if age <= stale_seconds:
            host_label = remote_row.get("hostname") or "cloud-vps"
            return True, f"Cloud VPS ({host_label}) active {int(age)}s ago"
    except Exception:
        pass
    return False, None


def consume_pending_commands(path: str = RUNTIME_OVERRIDES_FILE) -> dict:
    """Consume any queued Supabase or local override command cleanly.

    Returns ``{"action": str | None, "command_id": str | None, "overrides": dict, "remote_row": dict | None}``.
    """
    overrides = load_runtime_overrides(path)
    remote_row = fetch_supabase_control_row()
    now_ist_str = datetime.now(IST).strftime("%Y-%m-%d %I:%M:%S %p IST")

    selected_cmd = None
    selected_id = None

    # Prefer new Supabase command over already-acked ones
    if remote_row:
        r_cmd = (remote_row.get("command") or "").strip().upper()
        r_id = remote_row.get("command_id")
        if r_cmd in SUPPORTED_COMMANDS and r_id and r_id != overrides.get("last_command_id"):
            selected_cmd = r_cmd
            selected_id = r_id

    # Direct VPS API queues commands into overrides["pending_command"]
    if not selected_cmd and overrides.get("pending_command"):
        local_cmd = str(overrides["pending_command"]).strip().upper()
        local_id = overrides.get("pending_command_id")
        if local_cmd in SUPPORTED_COMMANDS and local_id != overrides.get("last_command_id"):
            selected_cmd = local_cmd
            selected_id = local_id

    if selected_cmd:
        if selected_cmd == "PAUSE":
            overrides["paused"] = True
        elif selected_cmd == "RESUME":
            overrides["paused"] = False
        elif selected_cmd == "AUTOPILOT_ON":
            overrides["autopilot_override"] = True
        elif selected_cmd == "AUTOPILOT_OFF":
            overrides["autopilot_override"] = False

        overrides["pending_command"] = None
        overrides["pending_command_id"] = None
        overrides["last_command"] = selected_cmd
        overrides["last_command_id"] = selected_id
        overrides["last_command_ack_ist"] = now_ist_str
        save_runtime_overrides(overrides, path=path)
        apply_runtime_overrides(path=path)

    return {
        "action": selected_cmd,
        "command_id": selected_id,
        "overrides": overrides,
        "remote_row": remote_row,
    }


def publish_status_snapshot(
    status: str,
    iteration: int,
    dhan_info: dict | None = None,
    overrides: dict | None = None,
    yield_reason: str | None = None,
    status_file: str = DAEMON_STATUS_FILE,
    overrides_file: str = RUNTIME_OVERRIDES_FILE,
    sync_supabase: bool = True,
) -> dict:
    """Write ``web/daemon_status.json`` and optionally mirror status to Supabase."""
    ov = overrides if overrides is not None else load_runtime_overrides(overrides_file)
    host_mode = detect_host_mode()
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    autopilot_on = os.getenv("DHAN_AUTOPILOT_ENABLED", "false").lower() in ("true", "1", "yes")
    dhan_meta = dhan_info or {}

    snapshot = {
        "host_mode": host_mode,
        "hostname": socket.gethostname(),
        "platform": sys.platform,
        "public_ip": get_public_ip(),
        "status": status,
        "yield_reason": yield_reason,
        "paused": bool(ov.get("paused", False)),
        "autopilot_enabled": autopilot_on,
        "autopilot_source": "web_override" if isinstance(ov.get("autopilot_override"), bool) else "env",
        "iteration": int(iteration),
        "last_heartbeat_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last_cycle_ist": now_ist.strftime("%d %b %Y, %I:%M:%S %p IST"),
        "dhan_connected": bool(dhan_meta.get("connected", False)),
        "dhan_available_balance": dhan_meta.get("available_balance"),
        "dhan_token_status": dhan_meta.get("token_status", "UNKNOWN"),
        "last_command": ov.get("last_command"),
        "last_command_id": ov.get("last_command_id"),
        "last_command_ack_ist": ov.get("last_command_ack_ist"),
        "recent_logs": read_recent_daemon_logs(max_lines=25),
    }
    _atomic_write_json(status_file, snapshot)

    if sync_supabase and status != "YIELDED_TO_CLOUD":
        supa_payload = {
            **snapshot,
            "command": None,
            "command_status": f"ACK:{ov.get('last_command')}" if ov.get("last_command") else "IDLE",
        }
        snapshot["supabase_synced"] = upsert_supabase_control_row(supa_payload)
        _atomic_write_json(status_file, snapshot)
    return snapshot
