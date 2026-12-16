#!/usr/bin/env python3
"""
Local Autopilot Daemon for Commodity & Equity Intraday Trading
Runs continuously on the local host to bypass Dhan cloud IP whitelisting restrictions.
Monitors MCX & NSE technical setups, manages stops/targets, places Limit orders directly
on Dhan, and pushes state updates to GitHub.
"""

import os
import sys
import socket
import time
import signal
import subprocess
import fcntl
from datetime import datetime
import pytz
import urllib3.util.connection as urllib_conn

# =========================================================================
# MANDATORY SINGLETON PROCESS GUARD
# Prevents duplicate daemon processes from running concurrently, which causes
# race conditions, state clobbering, and duplicate email alert dispatch.
# =========================================================================
LOCK_FILE = '/tmp/commodity_trader_daemon.lock'
lock_fd = None

def acquire_singleton_lock():
    global lock_fd
    try:
        lock_fd = open(LOCK_FILE, 'w')
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_fd.write(str(os.getpid()))
        lock_fd.flush()
    except (IOError, BlockingIOError):
        print(f"🛑 [SINGLETON GUARD] Another instance of local_trader_daemon is already active. Terminating duplicate process (PID {os.getpid()}) immediately.")
        sys.exit(0)

# Force IPv4 routing & bounded 20s global socket timeout so hung sockets/yfinance calls never stall cycles
try:
    urllib_conn.allowed_gai_family = lambda: socket.AF_INET
    socket.setdefaulttimeout(20)
except Exception:
    pass

_CAFFEINATE_PROC = None

def _set_market_caffeinate(keep_awake):
    """Prevents macOS idle sleep during active NSE/MCX hours (09:00-23:55 IST) and releases off-hours."""
    global _CAFFEINATE_PROC
    if sys.platform != "darwin" or not os.path.exists("/usr/bin/caffeinate"):
        return
    if keep_awake:
        if _CAFFEINATE_PROC is None or _CAFFEINATE_PROC.poll() is not None:
            try:
                _CAFFEINATE_PROC = subprocess.Popen(
                    ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                print(f"☕ [ANTI-SLEEP] Caffeinate assertion enabled (PID {_CAFFEINATE_PROC.pid}) for market hours.")
            except Exception as e:
                print(f"⚠️ Caffeinate start error: {e}")
    else:
        if _CAFFEINATE_PROC is not None and _CAFFEINATE_PROC.poll() is None:
            try:
                _CAFFEINATE_PROC.terminate()
                _CAFFEINATE_PROC.wait(timeout=3)
                print("😴 [ANTI-SLEEP] Market closed — caffeinate released.")
            except Exception:
                try:
                    _CAFFEINATE_PROC.kill()
                except Exception:
                    pass
            _CAFFEINATE_PROC = None

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

from dotenv import load_dotenv
load_dotenv()

from main import load_config
from alerter import EmailAlerter
from price_checker import PriceChecker
from advisory_tracker import (
    check_and_execute_intraday_targets_and_stops,
    evaluate_realtime_technical_triggers
)
from dhan_live_executor import DhanLiveExecutor
import daemon_control

IST = pytz.timezone("Asia/Kolkata")
RUNNING = True

def handle_sigterm(signum, frame):
    global RUNNING
    print(f"\n[DAEMON] Received signal {signum}. Shutting down gracefully...")
    RUNNING = False

signal.signal(signal.SIGINT, handle_sigterm)
signal.signal(signal.SIGTERM, handle_sigterm)

def is_market_open():
    """
    Returns True if either NSE Equity (09:15-15:30) or MCX Commodity (09:00-23:30) is open.
    """
    now_ist = datetime.now(IST)
    if now_ist.weekday() >= 5: # Saturday, Sunday
        return False
    
    # 09:00 AM to 11:55 PM (23:55) IST (Covers Winter EST 11:45 PM square-off & 11:55 PM MCX close)
    hour = now_ist.hour
    minute = now_ist.minute
    total_minutes = hour * 60 + minute
    
    market_open_min = 9 * 60         # 09:00 AM
    market_close_min = 23 * 60 + 55  # 11:55 PM
    
    return market_open_min <= total_minutes <= market_close_min

DATA_SYNC_FILES = [
    "web/advisory_trades_tracker.json",
    "web/alerts_state.json",
    "web/circuits_data.json",
    "web/circuits_history_30d.json",
    "web/circuits_history_60d.json",
    "web/mcx_daily_history.json",
    "web/near_alerts.json",
    "web/nifty_crossover_oversold.json",
    "web/stock_investments_tracker.json",
    "web/golden_cross_history.json",
    "web/daemon_status.json",
]

CORE_TRADE_SYNC_FILES = [f for f in DATA_SYNC_FILES if f != "web/daemon_status.json"]
_LAST_STATUS_GIT_SYNC_TS = 0.0
_LAST_STATUS_GIT_STATE = None
_LAST_GH_PAGES_SYNC_TS = 0.0


def _should_commit_status_file(status_snapshot=None):
    """Commit ``web/daemon_status.json`` only on state transitions or every 10 minutes."""
    global _LAST_STATUS_GIT_STATE
    if not status_snapshot:
        return False
    state_sig = (
        status_snapshot.get("host_mode"),
        status_snapshot.get("status"),
        status_snapshot.get("paused"),
        status_snapshot.get("autopilot_enabled"),
        status_snapshot.get("public_ip"),
    )
    if state_sig != _LAST_STATUS_GIT_STATE:
        return True
    return (time.time() - _LAST_STATUS_GIT_SYNC_TS) >= 600


def git_sync_changes(status_snapshot=None):
    """
    Syncs updated web tracker and circuit JSON data files to GitHub origin main.
    Guarded against staging HTML/CSS/JS frontend files to prevent accidental truncation or clobbering.
    Includes non-blocking timeouts (prevents hangs on Mac sleep/network drop) and rebase recovery.
    """
    global _LAST_STATUS_GIT_SYNC_TS, _LAST_STATUS_GIT_STATE, _LAST_GH_PAGES_SYNC_TS
    git_env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
        "GIT_HTTP_LOW_SPEED_TIME": "15"
    }

    def _run_git(args, **kwargs):
        kwargs.setdefault("timeout", 25)
        kwargs.setdefault("env", git_env)
        return subprocess.run(["git"] + args, **kwargs)

    try:
        # Pre-check: clean up any stale or orphaned rebase states
        if os.path.exists('.git/rebase-merge') or os.path.exists('.git/rebase-apply'):
            _run_git(["rebase", "--abort"], capture_output=True)
            import shutil
            shutil.rmtree('.git/rebase-merge', ignore_errors=True)
            shutil.rmtree('.git/rebase-apply', ignore_errors=True)

        core_status = _run_git(["status", "--porcelain"] + CORE_TRADE_SYNC_FILES, capture_output=True, text=True, check=True)
        has_core_changes = bool(core_status.stdout.strip())
        include_status = has_core_changes or _should_commit_status_file(status_snapshot)
        files_to_sync = DATA_SYNC_FILES if include_status else CORE_TRADE_SYNC_FILES

        status = _run_git(["status", "--porcelain"] + files_to_sync, capture_output=True, text=True, check=True)
        if status.stdout.strip() and (has_core_changes or include_status):
            print("[SYNC] Detected changes in data files. Pushing to GitHub...")
            _run_git(["add"] + files_to_sync, check=True)
            _run_git(["commit", "-m", "Auto-update trades and alerts via Local Daemon [skip ci]"], check=True)
            pull_res = _run_git(["pull", "--rebase", "-X", "theirs", "--autostash", "origin", "main"], capture_output=True, text=True)
            if pull_res.returncode != 0:
                print(f"[SYNC WARNING] Rebase failed ({pull_res.stderr.strip()}), auto-aborting rebase to protect working copy...")
                _run_git(["rebase", "--abort"], capture_output=True)
                import shutil
                shutil.rmtree('.git/rebase-merge', ignore_errors=True)
                shutil.rmtree('.git/rebase-apply', ignore_errors=True)
                _run_git(["pull", "origin", "main", "--no-rebase", "-X", "ours"], capture_output=True)
            _run_git(["push", "origin", "main"], check=True)
            if include_status and status_snapshot:
                _LAST_STATUS_GIT_SYNC_TS = time.time()
                _LAST_STATUS_GIT_STATE = (
                    status_snapshot.get("host_mode"),
                    status_snapshot.get("status"),
                    status_snapshot.get("paused"),
                    status_snapshot.get("autopilot_enabled"),
                    status_snapshot.get("public_ip"),
                )
            print("[SYNC] Successfully pushed to origin main.")
            if has_core_changes or (time.time() - _LAST_GH_PAGES_SYNC_TS) >= 120:
                try:
                    tree_res = _run_git(["rev-parse", "HEAD:web"], capture_output=True, text=True, check=True)
                    tree_sha = (tree_res.stdout or "").strip()
                    if tree_sha:
                        parent_res = _run_git(["rev-parse", "--verify", "refs/remotes/origin/gh-pages"], capture_output=True, text=True)
                        ct_args = ["commit-tree", tree_sha, "-m", "Publish live portal data"]
                        if parent_res.returncode == 0 and (parent_res.stdout or "").strip():
                            ct_args = ["commit-tree", tree_sha, "-p", parent_res.stdout.strip(), "-m", "Publish live portal data"]
                        cmt_res = _run_git(ct_args, capture_output=True, text=True, check=True)
                        cmt_sha = (cmt_res.stdout or "").strip()
                        if cmt_sha:
                            _run_git(["push", "origin", f"{cmt_sha}:refs/heads/gh-pages", "--force"], check=True)
                            _run_git(["update-ref", "refs/remotes/origin/gh-pages", cmt_sha], capture_output=True)
                            _LAST_GH_PAGES_SYNC_TS = time.time()
                            print("[SYNC] Published ./web tree to origin gh-pages.")
                except Exception as ghp_err:
                    print(f"[SYNC WARNING] gh-pages publish skipped: {ghp_err}")
    except Exception as e:
        print(f"[SYNC ERROR] Git sync failed: {e}")
        try:
            _run_git(["rebase", "--abort"], capture_output=True, timeout=10)
        except Exception:
            pass

def _probe_dhan_health(dhan_exec):
    """Query Dhan balance/token status safely without raising."""
    try:
        funds = dhan_exec.get_fund_limits()
        if funds.get("status") == "success":
            return {
                "connected": True,
                "available_balance": funds.get("available_balance", 0.0),
                "token_status": "VALID",
            }
        err_txt = str(funds).lower()
        tok_status = "EXPIRED" if ("token" in err_txt or "auth" in err_txt or "401" in err_txt) else "WARNING"
        return {"connected": False, "available_balance": None, "token_status": tok_status}
    except Exception:
        return {"connected": False, "available_balance": None, "token_status": "ERROR"}


def _handle_restart_command(action, iteration, dhan_health, overrides):
    """Handle RESTART or GIT_PULL_RESTART cleanly by pulling if requested and re-execing."""
    if action == "GIT_PULL_RESTART":
        try:
            print("🔄 [REMOTE CONTROL] Pulling latest origin/main before restart...")
            res = subprocess.run(
                ["git", "pull", "--ff-only", "origin", "main"],
                capture_output=True,
                text=True,
                timeout=25,
            )
            print(f"[GIT PULL] {(res.stdout or res.stderr or '').strip()}")
        except Exception as pull_err:
            print(f"⚠️ Git pull failed before restart: {pull_err}")
    daemon_control.publish_status_snapshot(
        status="RESTARTING",
        iteration=iteration,
        dhan_info=dhan_health,
        overrides=overrides,
    )
    print("♻️ [REMOTE CONTROL] Re-executing daemon process...")
    os.execv(sys.executable, [sys.executable] + sys.argv)


def _interruptible_sleep(total_secs, stop_on_remote=True):
    """Sleep in 5s increments, returning early if a remote wake/restart command arrives."""
    slept = 0
    while slept < total_secs and RUNNING:
        step = min(5, total_secs - slept)
        time.sleep(step)
        slept += step
        if stop_on_remote and RUNNING:
            ov = daemon_control.load_runtime_overrides()
            if ov.get("pending_command") in ("RUN_NOW", "RESUME", "RESTART", "GIT_PULL_RESTART"):
                return ov["pending_command"]
            # Check Supabase every ~15s during waits
            if slept % 15 == 0:
                row = daemon_control.fetch_supabase_control_row()
                if row and row.get("command") in ("RUN_NOW", "RESUME", "RESTART", "GIT_PULL_RESTART") and row.get("command_id") != ov.get("last_command_id"):
                    return row.get("command")
    return None


def run_daemon():
    host_mode = daemon_control.detect_host_mode()
    daemon_control.apply_runtime_overrides()
    print("=" * 65)
    print(f"🚀 Autopilot Trading Daemon Starting ({host_mode})...")
    print(f"Time (IST): {datetime.now(IST).strftime('%Y-%m-%d %I:%M:%S %p')}")
    print(f"Dhan Client ID: {os.getenv('DHAN_CLIENT_ID', 'Not Set')[:4]}***")
    autopilot_on = os.getenv('DHAN_AUTOPILOT_ENABLED', 'false').lower() in ['true', '1', 'yes']
    print(f"Dhan Autopilot Enabled: {autopilot_on}")
    if not autopilot_on:
        print("🛡️ LIVE BROKER ORDERS DISABLED: System operating in 100% Paper Trading Mode.")
        print("   All trade signals, targets, and stops will be recorded and tracked virtually with ZERO real funds at risk.")
    print("=" * 65)
    
    config = load_config()
    alerter = EmailAlerter(config)
    checker = PriceChecker(config)
    dhan_exec = DhanLiveExecutor()
    
    dhan_health = _probe_dhan_health(dhan_exec)
    last_dhan_probe_ts = time.time()
    if dhan_health["connected"]:
        print(f"✅ Dhan Broker Connected. Available Balance: ₹{dhan_health['available_balance']:,.2f}")
    else:
        print(f"⚠️ Dhan Broker Check Status: {dhan_health['token_status']}")

    iteration = 0
    while RUNNING:
        status_snapshot = None
        try:
            now_ist = datetime.now(IST)
            now_str = now_ist.strftime("%I:%M:%S %p")
            load_dotenv(override=True)
            import importlib
            importlib.reload(daemon_control)
            daemon_control.apply_runtime_overrides()

            cmd_state = daemon_control.consume_pending_commands()
            action = cmd_state["action"]
            overrides = cmd_state["overrides"]

            if action in ("RESTART", "GIT_PULL_RESTART"):
                _handle_restart_command(action, iteration, dhan_health, overrides)

            yielded, yield_reason = daemon_control.should_yield_to_cloud(host_mode, cmd_state.get("remote_row"))
            if yielded:
                _set_market_caffeinate(False)
                print(f"☁️ [CLOUD LEASE GUARD] {yield_reason} — local Mac daemon yielding cleanly.")
                daemon_control.publish_status_snapshot(
                    status="YIELDED_TO_CLOUD",
                    iteration=iteration,
                    dhan_info=dhan_health,
                    overrides=overrides,
                    yield_reason=yield_reason,
                    sync_supabase=False,
                )
                _interruptible_sleep(30, stop_on_remote=False)
                continue

            force_run_now = (action == "RUN_NOW")
            if overrides.get("paused") and not force_run_now:
                _set_market_caffeinate(False)
                print(f"⏸️ [{now_str}] Daemon is PAUSED via Web Portal control. Waiting for RESUME or RUN_NOW...")
                status_snapshot = daemon_control.publish_status_snapshot(
                    status="PAUSED",
                    iteration=iteration,
                    dhan_info=dhan_health,
                    overrides=overrides,
                )
                _interruptible_sleep(15)
                continue
            
            if not is_market_open() and not force_run_now:
                _set_market_caffeinate(False)
                try:
                    import advisory_tracker
                    importlib.reload(advisory_tracker)
                    today_str = now_ist.strftime("%d %b %Y")
                    open_overdue = [
                        t for t in advisory_tracker.load_tracker().get("trades", [])
                        if t.get("date") != today_str
                        and not t.get("is_swing_trade")
                        and t.get("holding_type") != "MULTI_SESSION_SWING"
                        and t.get("paper_trade", {}).get("holding_type") != "MULTI_SESSION_SWING"
                        and (
                            t.get("paper_trade", {}).get("status") in ["ACTIVE", "PENDING_LIMIT", "PENDING_615", "PENDING_615_CHECK"]
                            or (t.get("eod_outcome", {}).get("outcome") == "PENDING" and t.get("paper_trade", {}).get("status") != "CLOSED")
                        )
                    ]
                    if open_overdue:
                        print(f"[{now_str}] Settling {len(open_overdue)} prior-session overdue intraday trade(s) after sleep/close...")
                        if advisory_tracker.exit_and_evaluate_eod_trades(checker, alerter):
                            git_sync_changes()
                except Exception as settle_err:
                    print(f"⚠️ Off-hours overdue EOD check error: {settle_err}")

                daemon_control.publish_status_snapshot(
                    status="MARKET_CLOSED",
                    iteration=iteration,
                    dhan_info=dhan_health,
                    overrides=overrides,
                )
                sleep_secs = 300
                if now_ist.weekday() < 5 and now_ist.hour < 9:
                    open_dt = now_ist.replace(hour=9, minute=0, second=5, microsecond=0)
                    until_open = int((open_dt - now_ist).total_seconds()) + 1
                    if 0 < until_open < sleep_secs:
                        sleep_secs = until_open
                print(f"[{now_str}] Market is closed (Mon-Fri 09:00 - 23:55 IST). Sleeping for {sleep_secs}s...")
                _interruptible_sleep(sleep_secs)
                continue

            if now_ist.hour == 9 and now_ist.minute == 0 and now_ist.second < 15:
                wait_s = 15 - now_ist.second
                print(f"[{now_str}] Waiting {wait_s}s for 09:00:15 AM IST MCX opening bell ticks...")
                time.sleep(wait_s)
                now_ist = datetime.now(IST)
                now_str = now_ist.strftime("%I:%M:%S %p")

            _set_market_caffeinate(True)
            iteration += 1
            try:
                import trader_engine_bridge
                import advisory_tracker
                import alerter as alerter_mod
                import dhan_live_executor as dhan_mod
                import pre_move_detector as pm_mod
                import price_checker as pc_mod
                importlib.reload(trader_engine_bridge)
                importlib.reload(alerter_mod)
                importlib.reload(advisory_tracker)
                importlib.reload(dhan_mod)
                importlib.reload(pm_mod)
                importlib.reload(pc_mod)
                check_and_execute_intraday_targets_and_stops = advisory_tracker.check_and_execute_intraday_targets_and_stops
                evaluate_realtime_technical_triggers = advisory_tracker.evaluate_realtime_technical_triggers
                alerter = alerter_mod.EmailAlerter(config)
                checker = pc_mod.PriceChecker(config)
                dhan_exec = dhan_mod.DhanLiveExecutor()
            except Exception as e:
                pass
            if force_run_now or (time.time() - last_dhan_probe_ts >= 300):
                dhan_health = _probe_dhan_health(dhan_exec)
                last_dhan_probe_ts = time.time()

            print(f"\n--- [Cycle #{iteration} ({host_mode}) | {now_str} IST] Evaluating Trades & Triggers ---")
            
            # 1. Manage Active Positions (Targets, Trailing Stops, Structural Exits)
            check_and_execute_intraday_targets_and_stops(checker, alerter)

            # 1b. EOD Commodity Settlement & Prior-Day Overdue Sweep (covers 11:20/11:45 PM IST close & Mac wakeups)
            try:
                timing = advisory_tracker.get_us_aligned_session_times(now_ist)
                cur_hm = (now_ist.hour, now_ist.minute)
                today_str = now_ist.strftime("%d %b %Y")
                tracker_snapshot = advisory_tracker.load_tracker().get("trades", [])
                has_unsettled = any(
                    not t.get("is_swing_trade")
                    and t.get("holding_type") != "MULTI_SESSION_SWING"
                    and t.get("paper_trade", {}).get("holding_type") != "MULTI_SESSION_SWING"
                    and (t.get("date") != today_str or cur_hm >= timing["eod_cutoff"])
                    and (
                        t.get("paper_trade", {}).get("status") in ["ACTIVE", "PENDING_LIMIT", "PENDING_615", "PENDING_615_CHECK"]
                        or (t.get("eod_outcome", {}).get("outcome") == "PENDING" and t.get("paper_trade", {}).get("status") != "CLOSED")
                    )
                    for t in tracker_snapshot
                )
                if has_unsettled:
                    advisory_tracker.exit_and_evaluate_eod_trades(checker, alerter)
                if now_ist.weekday() < 5 and now_ist.hour == 23 and now_ist.minute >= 50:
                    advisory_tracker.dispatch_daily_eod_digest(alerter=alerter, now_dt=now_ist)
            except Exception as eod_err:
                print(f"⚠️ Daemon EOD settlement check error: {eod_err}")

            # 2. Evaluate Real-Time Technical Triggers (Commodities & Intraday Stocks)
            evaluate_realtime_technical_triggers(checker, alerter)
            
            # 3. Clean up any stale limit orders on Dhan (Only when live autopilot is active)
            if os.getenv('DHAN_AUTOPILOT_ENABLED', 'false').lower() in ['true', '1', 'yes']:
                try:
                    stale_cancels = dhan_exec.check_and_cancel_stale_limit_orders(max_age_seconds=180)
                    if stale_cancels:
                        print(f"🧹 Stale limit orders cancelled on Dhan: {stale_cancels}")
                except Exception as e:
                    print(f"⚠️ Stale order cancel check error: {e}")

            status_snapshot = daemon_control.publish_status_snapshot(
                status="PAUSED" if overrides.get("paused") else "RUNNING",
                iteration=iteration,
                dhan_info=dhan_health,
                overrides=overrides,
            )
                
            # 4. Sync web tracking files to GitHub repository
            git_sync_changes(status_snapshot=status_snapshot)
            
        except Exception as e:
            print(f"❌ [Cycle Error]: {e}")
            import traceback
            traceback.print_exc()

        # Rapid 25-second cycle during market hours for fresh real-time ticks
        print(f"[{datetime.now(IST).strftime('%I:%M:%S %p')}] Cycle finished. Waiting 25s for next scan...")
        _interruptible_sleep(25)

    _set_market_caffeinate(False)
    print("\n🛑 Local Autopilot Trading Daemon stopped safely.")

if __name__ == "__main__":
    acquire_singleton_lock()
    run_daemon()
