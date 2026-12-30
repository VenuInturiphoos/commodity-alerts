#!/usr/bin/env python3
"""Optional Authenticated HTTP Control API for Cloud VPS Hosting.

Runs alongside ``local_trader_daemon.py`` on a cloud VPS (fronted by Caddy/Nginx
TLS or SSH tunnel) so the web portal can fetch live daemon status, tail logs,
and dispatch control commands immediately with bearer-token verification.
"""

from __future__ import annotations

import hmac
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dotenv import load_dotenv

import daemon_control

load_dotenv(os.path.join(daemon_control.BASE_DIR, ".env"))

DEFAULT_ALLOWED_ORIGINS = os.getenv("DAEMON_API_CORS_ORIGINS", "*")


def _is_authorized(auth_header: str | None, expected_token: str | None) -> bool:
    """Verify ``Authorization: Bearer <token>`` fail-closed when token is configured."""
    if not expected_token:
        return False
    if not auth_header or not auth_header.startswith("Bearer "):
        return False
    supplied = auth_header[len("Bearer "):].strip()
    return hmac.compare_digest(supplied, expected_token)


def _execute_restart(use_git_pull: bool) -> dict:
    """Optionally fast-forward pull from git and restart systemd service cleanly."""
    pull_msg = None
    if use_git_pull:
        proc = subprocess.run(
            ["git", "pull", "--ff-only", "origin", "main"],
            cwd=daemon_control.BASE_DIR,
            capture_output=True,
            text=True,
            timeout=25,
        )
        pull_msg = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            raise RuntimeError(f"git pull failed: {pull_msg}")

    service_name = os.getenv("SYSTEMD_SERVICE_NAME", "commodity-trader")
    restarted_via = "override_signal"
    if sys.platform.startswith("linux") and os.path.exists("/bin/systemctl"):
        try:
            subprocess.Popen(["systemctl", "restart", service_name])
            restarted_via = f"systemctl:{service_name}"
        except Exception:
            pass
    return {"pull_output": pull_msg, "restarted_via": restarted_via}


class DaemonControlHandler(BaseHTTPRequestHandler):
    """HTTP JSON request handler for daemon telemetry and remote commands."""

    server_version = "CommodityDaemonAPI/1.0"

    def _send_json(self, status_code: int, body: dict) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", DEFAULT_ALLOWED_ORIGINS)
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _require_auth(self) -> bool:
        expected = os.getenv("DAEMON_CONTROL_TOKEN", "").strip()
        if not expected:
            self._send_json(503, {"error": "DAEMON_CONTROL_TOKEN is not configured on host"})
            return False
        if not _is_authorized(self.headers.get("Authorization"), expected):
            self._send_json(401, {"error": "Unauthorized"})
            return False
        return True

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send_json(204, {})

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/health":
            self._send_json(200, {"ok": True, "service": "commodity-daemon-api"})
            return
        if self.path.rstrip("/") == "/status":
            if not self._require_auth():
                return
            status_data = {}
            if os.path.exists(daemon_control.DAEMON_STATUS_FILE):
                with open(daemon_control.DAEMON_STATUS_FILE, "r", encoding="utf-8") as fh:
                    status_data = json.load(fh)
            status_data["recent_logs"] = daemon_control.read_recent_daemon_logs(max_lines=30)
            status_data["overrides"] = daemon_control.load_runtime_overrides()
            self._send_json(200, status_data)
            return
        if self.path.rstrip("/") == "/options/status":
            from nifty_options_engine import NiftyOptionsEngine, PREDEFINED_STRATEGIES
            engine = NiftyOptionsEngine()
            self._send_json(200, {
                "strategies": PREDEFINED_STRATEGIES,
                "deployed": engine.get_deployed_strategies(),
            })
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/options/deploy":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 8192))
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                from nifty_options_engine import NiftyOptionsEngine
                engine = NiftyOptionsEngine()
                res = engine.set_deployed_strategy(
                    strategy_key=str(payload.get("strategy_key", "")),
                    enabled=bool(payload.get("enabled", True)),
                    lots=int(payload.get("lots", 1)),
                    mode=str(payload.get("mode", "INTRADAY")),
                )
                self._send_json(200, {"ok": True, "strategy": res})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
            return
        if self.path.rstrip("/") != "/command":
            self._send_json(404, {"error": "Not found"})
            return
        if not self._require_auth():
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(min(length, 8192))
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            command = str(payload.get("command", "")).strip().upper()
            command_id = payload.get("command_id")
            if command not in daemon_control.SUPPORTED_COMMANDS:
                self._send_json(400, {"error": f"Unsupported command: {command}"})
                return

            result = {"ok": True, "command": command}
            overrides = daemon_control.queue_local_command(command, command_id=command_id)
            result["overrides"] = overrides
            if command in ("RESTART", "GIT_PULL_RESTART"):
                result.update(_execute_restart(use_git_pull=(command == "GIT_PULL_RESTART")))
            self._send_json(200, result)
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


def main() -> None:
    host = os.getenv("DAEMON_API_HOST", "127.0.0.1")
    port = int(os.getenv("DAEMON_API_PORT", "8765"))
    if not os.getenv("DAEMON_CONTROL_TOKEN", "").strip():
        print("❌ [DAEMON API] Refusing to start without DAEMON_CONTROL_TOKEN in environment.")
        sys.exit(1)
    server = ThreadingHTTPServer((host, port), DaemonControlHandler)
    print(f"🌐 [DAEMON API] Listening on http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
