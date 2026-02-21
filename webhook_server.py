#!/usr/bin/env python3
"""
USTA Court Booker - Webhook Server for iOS Shortcuts
=====================================================

Simple HTTP server that accepts booking requests and triggers the booking script.

Usage:
    python3 webhook_server.py                    # Start on default port 8080
    python3 webhook_server.py --port 9000        # Custom port

iOS Shortcut calls:
    POST http://your-ip:8080/book
    Headers: X-Auth-Token: your-secret-token
    Body: {"date": "02/15/2026", "start": 9, "end": 12}

Security:
    Set BOOKING_TOKEN environment variable or it will be generated on first run.
"""

import http.server
import http.cookiejar
import json
import subprocess
import sys
import os
import signal
import threading
import fcntl
import urllib.request
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# Timezone handling: USTA bookings are always in Eastern Time
EST_TZ = ZoneInfo("America/New_York")
UTC_TZ = timezone.utc

def est_to_utc(dt_naive: datetime) -> datetime:
    """
    Convert a naive datetime (assumed to be in EST/EDT) to UTC.
    Handles daylight saving time automatically.
    """
    # Attach EST timezone to the naive datetime
    dt_est = dt_naive.replace(tzinfo=EST_TZ)
    # Convert to UTC
    dt_utc = dt_est.astimezone(UTC_TZ)
    # Return as naive UTC for consistency with datetime.utcnow()
    return dt_utc.replace(tzinfo=None)

def get_utc_now() -> datetime:
    """Get current time in UTC (naive datetime for comparison)."""
    return datetime.utcnow()

# Configuration
DEFAULT_PORT = 8080
SCRIPT_DIR = Path(__file__).parent.absolute()
BOOKER_SCRIPT = SCRIPT_DIR / "book_court_fast.py"
BOOKING_PAGE = SCRIPT_DIR / "book.html"
ACCOUNTS_FILE = SCRIPT_DIR / "accounts.json"
REQUESTS_FILE = SCRIPT_DIR / "pending_requests.json"
LOCKFILE = SCRIPT_DIR / ".webhook_server.lock"

# API Configuration
BASE_URL = "https://app.courtreserve.com"
ORG_ID = "5881"
SCHEDULER_ID = "294"
COST_TYPE_ID = "78549"
BOOKING_WINDOW_HOURS = 48


def load_accounts() -> dict:
    """Load accounts from accounts.json."""
    if ACCOUNTS_FILE.exists():
        with open(ACCOUNTS_FILE) as f:
            return json.load(f)
    return {"accounts": {}, "default": None}


# =============================================================================
# REQUEST MANAGEMENT
# =============================================================================

def generate_request_id() -> str:
    """Generate unique request ID with timestamp."""
    import time
    return f"req_{int(time.time() * 1000)}"


def load_requests() -> dict:
    """Load requests from file with file locking."""
    if not REQUESTS_FILE.exists():
        return {"requests": {}}

    try:
        with open(REQUESTS_FILE, 'r') as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                data = json.load(f)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return data
    except (json.JSONDecodeError, IOError):
        return {"requests": {}}


def save_request(request: dict):
    """Save or update a single request with file locking."""
    # Load existing data
    data = load_requests()

    # Update request
    data["requests"][request["id"]] = request

    # Write back with locking
    with open(REQUESTS_FILE, 'w') as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            json.dump(data, f, indent=2)
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def kill_booking_process(pid: int) -> bool:
    """Kill a booking subprocess. Returns True if killed or already dead."""
    try:
        # First try SIGTERM
        os.kill(pid, signal.SIGTERM)
        # Give it a moment to die gracefully
        import time
        time.sleep(0.5)
        # Check if still alive
        try:
            os.kill(pid, 0)
            # Still alive, use SIGKILL
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass  # Already dead
        return True
    except OSError:
        # Process doesn't exist
        return True


def cleanup_old_requests():
    """Keep only requests from the last 7 days. Never delete pending/running."""
    data = load_requests()
    cutoff = datetime.now() - timedelta(days=7)
    cutoff_str = cutoff.isoformat()

    to_delete = []
    for req_id, req in data["requests"].items():
        # Never delete active requests
        if req.get("status") in ("pending", "running"):
            continue
        # Delete if older than cutoff
        if req.get("created_at", "") < cutoff_str:
            to_delete.append(req_id)

    if to_delete:
        for req_id in to_delete:
            del data["requests"][req_id]

        with open(REQUESTS_FILE, 'w') as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                json.dump(data, f, indent=2)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

        print(f"[*] Cleaned up {len(to_delete)} old requests")


def validate_requests_on_startup():
    """Mark orphaned pending/running requests as failed on startup."""
    data = load_requests()
    modified = False
    orphaned_requests = []

    for req_id, req in data["requests"].items():
        if req.get("status") in ("pending", "running"):
            pid = req.get("pid")
            if pid:
                try:
                    os.kill(pid, 0)  # Check if process exists
                except OSError:
                    # Process doesn't exist, mark as failed
                    req["status"] = "failed"
                    req["error"] = "Server restarted while request was in progress"
                    req["completed_at"] = datetime.now().isoformat()
                    modified = True
                    orphaned_requests.append(req)
                    print(f"[*] Marked orphaned request {req_id} as failed")
            else:
                # No PID means it never started
                req["status"] = "failed"
                req["error"] = "Server restarted before request could start"
                req["completed_at"] = datetime.now().isoformat()
                modified = True
                orphaned_requests.append(req)

    if modified:
        with open(REQUESTS_FILE, 'w') as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                json.dump(data, f, indent=2)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

        # Send notification for orphaned requests
        for req in orphaned_requests:
            notify(
                "Booking Request Lost",
                f"Server restarted - request cancelled\n"
                f"Account: {req.get('account', 'Unknown')}\n"
                f"Date: {req.get('date', '?')} {req.get('start_hour', '?')}:00-{req.get('end_hour', '?')}:00\n"
                f"Please resubmit if needed.",
                priority="high",
                tags="warning"
            )


# Heartbeat monitoring interval (check every 2 minutes)
HEARTBEAT_CHECK_INTERVAL = 120
# Max age before heartbeat is considered stale (10 minutes)
HEARTBEAT_MAX_AGE = 600


def restart_booking_process(req: dict) -> str:
    """Restart a booking process for a request. Returns new request_id."""
    print(f"[*] Restarting booking for request {req.get('id')}")

    # Create new request based on old one
    new_request_id = generate_request_id()

    # Extract booking parameters from old request
    date = req.get("date")
    start = req.get("start_hour")
    end = req.get("end_hour")
    duration = req.get("duration", 1.0)
    account = req.get("account")

    # Mark old request as restarted (not failed, for tracking)
    data = load_requests()
    if req["id"] in data.get("requests", {}):
        old_req = data["requests"][req["id"]]
        old_req["status"] = "restarted"
        old_req["error"] = f"Process died, restarted as {new_request_id}"
        old_req["completed_at"] = datetime.now().isoformat()
        save_request(old_req)

    # Start new booking process
    notify(
        "Booking Process Restarted",
        f"Process died and was automatically restarted.\n"
        f"Account: {account}\n"
        f"Date: {date} {start}:00-{end}:00\n"
        f"New request ID: {new_request_id}",
        priority="high",
        tags="warning,rocket"
    )

    return run_booking(date, start, end, duration, account)


def check_heartbeats():
    """Check all active requests for stale heartbeats and restart if needed."""
    data = load_requests()
    now = datetime.now()

    for req_id, req in data.get("requests", {}).items():
        status = req.get("status")

        # Only check active requests
        if status not in ("pending", "running", "waiting"):
            continue

        pid = req.get("pid")
        last_heartbeat = req.get("last_heartbeat")

        # Check if process is alive
        process_alive = False
        if pid:
            try:
                os.kill(pid, 0)
                process_alive = True
            except OSError:
                pass

        # If process is dead, restart
        if not process_alive and pid:
            print(f"[!] Process {pid} for request {req_id} is dead, restarting...")
            restart_booking_process(req)
            continue

        # If process is alive but heartbeat is stale, it might be stuck
        if process_alive and last_heartbeat:
            try:
                heartbeat_time = datetime.fromisoformat(last_heartbeat)
                age = (now - heartbeat_time).total_seconds()

                if age > HEARTBEAT_MAX_AGE:
                    print(f"[!] Request {req_id} heartbeat stale ({age:.0f}s old), process {pid} may be stuck")
                    # Kill the stuck process and restart
                    kill_booking_process(pid)
                    print(f"[*] Killed stuck process {pid}, restarting...")
                    restart_booking_process(req)
            except ValueError:
                pass  # Invalid heartbeat timestamp


def heartbeat_monitor_thread():
    """Background thread that periodically checks heartbeats."""
    import time
    print(f"[*] Heartbeat monitor started (checking every {HEARTBEAT_CHECK_INTERVAL}s)")

    while True:
        time.sleep(HEARTBEAT_CHECK_INTERVAL)
        try:
            check_heartbeats()
        except Exception as e:
            print(f"[!] Heartbeat check error: {e}")


def fetch_availability(account: dict, target_date: datetime, start_hour: int = 7, end_hour: int = 23) -> dict:
    """
    Fetch availability for a date, returning JSON-friendly data.
    """
    # Login
    cookie_jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))

    req = urllib.request.Request(
        f"{BASE_URL}/Online/Account/Login/{ORG_ID}",
        headers={"User-Agent": "Mozilla/5.0"}
    )
    opener.open(req, timeout=10)

    login_data = json.dumps({
        "IsApiCall": True,
        "UserNameOrEmail": account["username"],
        "Password": account["password"],
    }).encode()

    req = urllib.request.Request(
        f"{BASE_URL}/Online/Account/Login?id={ORG_ID}",
        data=login_data,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Content-Type": "application/json",
            "reactsubmit": "true",
        }
    )
    opener.open(req, timeout=10)

    # Fetch availability from API
    date_iso = target_date.strftime("%Y-%m-%dT05:00:00.000Z")
    json_data = {
        "startDate": date_iso,
        "orgId": ORG_ID,
        "TimeZone": "America/New_York",
        "KendoDate": {"Year": target_date.year, "Month": target_date.month, "Day": target_date.day},
        "UiCulture": "en-US",
        "CostTypeId": COST_TYPE_ID,
        "CustomSchedulerId": SCHEDULER_ID,
        "ReservationMinInterval": "60",
    }

    form_data = urllib.parse.urlencode({
        "sort": "",
        "group": "",
        "filter": "",
        "jsonData": json.dumps(json_data),
    }).encode()

    req = urllib.request.Request(
        f"{BASE_URL}/Online/Reservations/ReadConsolidated/{ORG_ID}",
        data=form_data,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
        }
    )

    with opener.open(req, timeout=10) as resp:
        data = json.loads(resp.read().decode())

    items = data.get("Data", [])

    # Parse slots
    slots_data = {}
    max_courts = 0

    for item in items:
        slot_id = item.get("Id", "")
        available = item.get("AvailableCourts", 0)

        if not slot_id.startswith("Indoor"):
            continue

        try:
            datetime_part = slot_id.replace("Indoor", "").strip()
            slot_dt_utc = datetime.strptime(datetime_part, "%m/%d/%Y %H:%M:%S")
            slot_dt_est = slot_dt_utc - timedelta(hours=5)

            if slot_dt_est.date() == target_date.date():
                slots_data[slot_dt_est] = available
                max_courts = max(max_courts, available)
        except:
            continue

    total_courts = max_courts if max_courts > 0 else 12
    now = get_utc_now()  # Use UTC for comparison

    # Build response
    slots = []
    current_slot = target_date.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    end_slot = target_date.replace(hour=end_hour, minute=0, second=0, microsecond=0)

    while current_slot < end_slot:
        # Window opens 48h before slot in EST, convert to UTC
        window_opens_est = current_slot - timedelta(hours=BOOKING_WINDOW_HOURS)
        window_opens = est_to_utc(window_opens_est)
        available = slots_data.get(current_slot)

        # Window status
        window_open = now >= window_opens
        if window_open:
            time_until = None
        else:
            time_until = (window_opens - now).total_seconds()

        # Status indicator
        if available is None:
            status = "unknown"
        elif available == 0:
            status = "full"
        elif available >= total_courts * 0.8:
            status = "open"
        elif available >= total_courts * 0.5:
            status = "light"
        elif available >= total_courts * 0.25:
            status = "moderate"
        else:
            status = "high"

        slots.append({
            "time": current_slot.strftime("%-I:%M %p"),
            "hour": current_slot.hour,
            "minute": current_slot.minute,
            "available": available if available is not None else -1,
            "total": total_courts,
            "windowOpen": window_open,
            "windowOpensAt": window_opens.isoformat() if not window_open else None,
            "secondsUntilWindow": int(time_until) if time_until else 0,
            "status": status,
        })

        current_slot += timedelta(minutes=30)

    return {
        "date": target_date.strftime("%Y-%m-%d"),
        "dateDisplay": target_date.strftime("%A %B %d, %Y"),
        "totalCourts": total_courts,
        "slots": slots,
    }

# Token for authentication (set via environment or auto-generated)
TOKEN_FILE = SCRIPT_DIR / ".webhook_token"

# Notifications - change this to your own ntfy.sh topic
NTFY_TOPIC = "your-ntfy-topic"  # Create at https://ntfy.sh/
NTFY_URL = f"https://ntfy.sh/{NTFY_TOPIC}"


def get_or_create_token() -> str:
    """Get auth token from env, file, or generate new one."""
    # Check environment first
    if os.environ.get("BOOKING_TOKEN"):
        return os.environ["BOOKING_TOKEN"]

    # Check token file
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()

    # Generate new token
    import secrets
    token = secrets.token_urlsafe(24)
    TOKEN_FILE.write_text(token)
    TOKEN_FILE.chmod(0o600)
    print(f"Generated new auth token: {token}")
    print(f"Saved to: {TOKEN_FILE}")
    print(f"Use this in your iOS Shortcut header: X-Auth-Token: {token}")
    return token


AUTH_TOKEN = get_or_create_token()


def notify(title: str, message: str, priority: str = "default", tags: str = ""):
    """Send notification via ntfy.sh"""
    try:
        headers = {"Title": title, "Priority": priority}
        if tags:
            headers["Tags"] = tags
        req = urllib.request.Request(NTFY_URL, data=message.encode(), headers=headers, method="POST")
        urllib.request.urlopen(req, timeout=5)
    except Exception as e:
        print(f"[ntfy error: {e}]")


def run_booking(date: str, start: int, end: int, duration: float = 1.0, account: str = None) -> str:
    """Run booking script in background. Returns request_id."""
    # Generate request ID
    request_id = generate_request_id()

    # Parse date to calculate window_opens_at
    # Booking times are always in Eastern Time (EST/EDT)
    # Convert to UTC for server-side storage and comparison
    try:
        target_date = datetime.strptime(date, "%m/%d/%Y")
        # Window opens 48h before the slot, in Eastern Time
        window_opens_est = target_date.replace(hour=start, minute=0) - timedelta(hours=BOOKING_WINDOW_HOURS)
        # Convert EST to UTC (handles daylight saving automatically)
        window_opens = est_to_utc(window_opens_est)
    except ValueError:
        window_opens = None

    # Create initial request record
    request = {
        "id": request_id,
        "created_at": datetime.now().isoformat(),
        "account": account or "default",
        "date": date,
        "start_hour": start,
        "end_hour": end,
        "duration": duration,
        "status": "pending",
        "pid": None,
        "window_opens_at": window_opens.isoformat() if window_opens else None,
        "result": None,
        "completed_at": None,
        "error": None
    }
    save_request(request)

    cmd = [
        sys.executable,
        str(BOOKER_SCRIPT),
        "--date", date,
        "--start", str(start),
        "--end", str(end),
        "--duration", str(duration),
        "--request-id", request_id
    ]

    if account:
        cmd.extend(["--account", account])

    print(f"[*] Running: {' '.join(cmd)}")

    # Start subprocess and capture PID
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True
        )

        # Update request with PID
        request["pid"] = proc.pid
        save_request(request)

        print(f"[*] Started booking process with PID {proc.pid}, request_id={request_id}")

        # Calculate dynamic timeout based on when window opens
        # Timeout = time until window opens + 30 min buffer for booking process
        if window_opens:
            time_until_window = (window_opens - datetime.now()).total_seconds()
            # At minimum 30 min, at maximum add 30 min buffer after window
            timeout_seconds = max(1800, time_until_window + 1800)
        else:
            timeout_seconds = 86400  # 24 hours default if we can't calculate

        # Monitor in background thread
        def monitor():
            log_file = SCRIPT_DIR / "booking_debug.log"
            def log_debug(msg):
                try:
                    with open(log_file, 'a') as f:
                        f.write(f"[{datetime.now().isoformat()}] [monitor:{request_id}] {msg}\n")
                except:
                    pass

            log_debug(f"Monitor thread started for PID {proc.pid}, timeout={timeout_seconds:.0f}s")
            exit_code = None
            stdout_content = ""

            try:
                stdout_content, _ = proc.communicate(timeout=timeout_seconds)
                exit_code = proc.returncode
                log_debug(f"Process finished with exit code: {exit_code}")
                log_debug(f"Stdout length: {len(stdout_content) if stdout_content else 0}")

                print(f"[*] Booking {request_id} finished with exit code: {exit_code}")
                if stdout_content:
                    lines = stdout_content.strip().split('\n')
                    # Log full output to file
                    log_debug("=== SUBPROCESS OUTPUT START ===")
                    for line in lines:
                        log_debug(line)
                    log_debug("=== SUBPROCESS OUTPUT END ===")
                    # Print last 10 lines to console
                    for line in lines[-10:]:
                        print(f"    {line}")

                # Update request status based on exit code
                if exit_code == 0:
                    # Check if booking script already updated status
                    data = load_requests()
                    current_status = data.get("requests", {}).get(request_id, {}).get("status")
                    if current_status in ("pending", "running"):
                        # Script didn't update status, mark as completed
                        log_debug(f"Script exited 0 but status still {current_status}, marking completed")
                        save_request({
                            **data["requests"][request_id],
                            "status": "completed",
                            "result": "Completed (exit code 0)",
                            "completed_at": datetime.now().isoformat()
                        })
                else:
                    # Non-zero exit code, mark as failed
                    log_debug(f"Script exited with error code {exit_code}")
                    data = load_requests()
                    if request_id in data.get("requests", {}):
                        req_data = data["requests"][request_id]
                        current_status = req_data.get("status")
                        if current_status in ("pending", "running"):
                            last_lines = stdout_content.strip().split('\n')[-3:] if stdout_content else []
                            error_msg = f"Exit code {exit_code}: {' | '.join(last_lines)}"[:200]
                            save_request({
                                **req_data,
                                "status": "failed",
                                "error": error_msg,
                                "completed_at": datetime.now().isoformat()
                            })
                            # Send failure notification (only if not already sent by booking script)
                            if "BOOKED" not in stdout_content and "All slots failed" not in stdout_content:
                                notify(
                                    "Booking FAILED",
                                    f"Exit code {exit_code}\n"
                                    f"Account: {req_data.get('account', 'Unknown')}\n"
                                    f"Date: {req_data.get('date', '?')} {req_data.get('start_hour', '?')}:00\n"
                                    f"Error: {' '.join(last_lines)[:100]}",
                                    priority="high",
                                    tags="x"
                                )

            except subprocess.TimeoutExpired:
                timeout_hrs = timeout_seconds / 3600
                log_debug(f"Process timed out after {timeout_hrs:.1f} hours")
                print(f"[!] Booking {request_id} timed out after {timeout_hrs:.1f} hours")
                proc.kill()
                proc.wait()  # Reap the zombie
                data = load_requests()
                if request_id in data.get("requests", {}):
                    req_data = data["requests"][request_id]
                    save_request({
                        **req_data,
                        "status": "failed",
                        "error": f"Timed out after {timeout_hrs:.1f} hours",
                        "completed_at": datetime.now().isoformat()
                    })
                    # Send failure notification
                    notify(
                        "Booking FAILED - Timeout",
                        f"Request timed out after {timeout_hrs:.1f} hours\n"
                        f"Account: {req_data.get('account', 'Unknown')}\n"
                        f"Date: {req_data.get('date', '?')} {req_data.get('start_hour', '?')}:00\n"
                        f"Please check server status and resubmit.",
                        priority="high",
                        tags="x,warning"
                    )

            except Exception as e:
                log_debug(f"Monitor error: {e}")
                import traceback
                log_debug(traceback.format_exc())
                print(f"[!] Booking {request_id} monitor error: {e}")
                # Still try to update status and notify
                try:
                    data = load_requests()
                    if request_id in data.get("requests", {}):
                        req_data = data["requests"][request_id]
                        save_request({
                            **req_data,
                            "status": "failed",
                            "error": f"Monitor error: {e}",
                            "completed_at": datetime.now().isoformat()
                        })
                        # Send failure notification
                        notify(
                            "Booking FAILED - Error",
                            f"Monitor error: {e}\n"
                            f"Account: {req_data.get('account', 'Unknown')}\n"
                            f"Date: {req_data.get('date', '?')} {req_data.get('start_hour', '?')}:00\n"
                            f"Please check server logs and resubmit.",
                            priority="high",
                            tags="x,warning"
                        )
                except:
                    pass

            log_debug("Monitor thread exiting")

        thread = threading.Thread(target=monitor, daemon=True)
        thread.start()
        print(f"[*] Monitor thread started: {thread.is_alive()}")

    except Exception as e:
        request["status"] = "failed"
        request["error"] = str(e)
        request["completed_at"] = datetime.now().isoformat()
        save_request(request)
        print(f"[!] Failed to start booking process: {e}")

    # Cleanup old requests
    cleanup_old_requests()

    return request_id


class BookingHandler(http.server.BaseHTTPRequestHandler):
    """Handle booking webhook requests."""

    def log_message(self, format, *args):
        """Custom log format."""
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {args[0]}")

    def send_json(self, status: int, data: dict):
        """Send JSON response."""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_OPTIONS(self):
        """Handle CORS preflight."""
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Auth-Token")
        self.end_headers()

    def check_auth(self) -> bool:
        """Verify auth token."""
        token = self.headers.get("X-Auth-Token", "")
        return token == AUTH_TOKEN

    def do_GET(self):
        """Handle GET requests."""
        if self.path == "/health":
            self.send_json(200, {"status": "ok", "service": "usta-court-booker"})
        elif self.path == "/requests":
            # Return all requests with display-friendly status
            data = load_requests()
            pending_running = []
            completed_failed = []
            now = get_utc_now()  # Use UTC since window_opens_at is in UTC

            for req_id, req in data.get("requests", {}).items():
                status = req.get("status", "unknown")

                # Skip cancelled requests
                if status == "cancelled":
                    continue

                # Calculate display status
                display_status = status
                window_opens_at = req.get("window_opens_at")
                sort_time = None  # For sorting pending/running by proximity

                if status == "pending":
                    # Always calculate time in real-time from window_opens_at
                    if window_opens_at:
                        try:
                            window_dt = datetime.fromisoformat(window_opens_at)
                            sort_time = window_dt
                            if now < window_dt:
                                delta = window_dt - now
                                total_secs = delta.total_seconds()
                                hours = int(total_secs // 3600)
                                mins = int((total_secs % 3600) // 60)
                                if hours >= 24:
                                    days = hours // 24
                                    hours = hours % 24
                                    display_status = f"Booking in {days}d {hours}h {mins}m"
                                elif hours > 0:
                                    display_status = f"Booking in {hours}h {mins}m"
                                else:
                                    display_status = f"Booking in {mins}m"
                            else:
                                display_status = "Booking now..."
                        except ValueError:
                            pass
                elif status == "running":
                    display_status = "Booking..."
                    if window_opens_at:
                        try:
                            sort_time = datetime.fromisoformat(window_opens_at)
                        except ValueError:
                            pass
                elif status == "completed":
                    display_status = req.get("result", "Completed")
                elif status == "failed":
                    display_status = f"Failed: {req.get('error', 'Unknown error')[:30]}"

                request_data = {
                    "id": req_id,
                    "created_at": req.get("created_at"),
                    "account": req.get("account"),
                    "date": req.get("date"),
                    "start_hour": req.get("start_hour"),
                    "end_hour": req.get("end_hour"),
                    "duration": req.get("duration"),
                    "status": status,
                    "display_status": display_status,
                    "result": req.get("result"),
                    "error": req.get("error"),
                    "completed_at": req.get("completed_at"),
                    "last_heartbeat": req.get("last_heartbeat"),
                    "cancellable": status in ("pending", "running"),
                    "_sort_time": sort_time.isoformat() if sort_time else ""
                }

                if status in ("pending", "running"):
                    pending_running.append(request_data)
                else:
                    completed_failed.append(request_data)

            # Sort pending/running by window_opens_at (soonest first)
            pending_running.sort(key=lambda x: x.get("_sort_time", ""))
            # Sort completed/failed by created_at descending (newest first)
            completed_failed.sort(key=lambda x: x.get("created_at", ""), reverse=True)

            # Combine: pending/running first, then completed/failed
            requests_list = pending_running + completed_failed

            # Remove internal sort field
            for req in requests_list:
                req.pop("_sort_time", None)

            self.send_json(200, {"requests": requests_list})
        elif self.path == "/accounts":
            # Return list of accounts (no auth required for account list)
            data = load_accounts()
            self.send_json(200, {
                "accounts": list(data.get("accounts", {}).keys()),
                "default": data.get("default")
            })
        elif self.path.startswith("/availability"):
            # Parse query params: /availability?date=2026-02-14&account=AccountName
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)

            date_str = params.get("date", [None])[0]
            account_name = params.get("account", [None])[0]

            if not date_str:
                self.send_json(400, {"error": "Missing 'date' parameter (YYYY-MM-DD)"})
                return

            try:
                target_date = datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                self.send_json(400, {"error": f"Invalid date format: {date_str}. Use YYYY-MM-DD"})
                return

            # Get account
            accounts_data = load_accounts()
            if account_name is None:
                account_name = accounts_data.get("default")

            if account_name not in accounts_data.get("accounts", {}):
                self.send_json(400, {"error": f"Account '{account_name}' not found"})
                return

            account = accounts_data["accounts"][account_name]

            try:
                availability = fetch_availability(account, target_date)
                self.send_json(200, availability)
            except Exception as e:
                self.send_json(500, {"error": f"Failed to fetch availability: {str(e)}"})

        elif self.path == "/" or self.path == "/book.html":
            # Serve the booking web page
            if BOOKING_PAGE.exists():
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(BOOKING_PAGE.read_bytes())
            else:
                self.send_json(404, {"error": "book.html not found"})
        elif self.path == "/apple-touch-icon.png" or self.path == "/favicon.png":
            # Serve the app icon for iOS home screen
            icon_path = SCRIPT_DIR / "apple-touch-icon.png"
            if icon_path.exists():
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(icon_path.read_bytes())
            else:
                self.send_json(404, {"error": "Icon not found"})
        else:
            self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        """Handle POST requests."""
        # Check auth
        if not self.check_auth():
            self.send_json(401, {"error": "Invalid or missing X-Auth-Token"})
            return

        if self.path != "/book":
            self.send_json(404, {"error": "Not found"})
            return

        # Parse body
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode()
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self.send_json(400, {"error": "Invalid JSON"})
            return

        # Validate required fields
        date = data.get("date")
        start = data.get("start")
        end = data.get("end")
        duration = data.get("duration", 1.0)
        account = data.get("account")  # Optional account name

        if not date:
            self.send_json(400, {"error": "Missing 'date' (format: MM/DD/YYYY)"})
            return
        if start is None:
            self.send_json(400, {"error": "Missing 'start' (hour, e.g., 9)"})
            return
        if end is None:
            self.send_json(400, {"error": "Missing 'end' (hour, e.g., 12)"})
            return

        # Validate date format
        try:
            parsed_date = datetime.strptime(date, "%m/%d/%Y")
        except ValueError:
            self.send_json(400, {"error": f"Invalid date format: {date}. Use MM/DD/YYYY"})
            return

        # Validate hours
        try:
            start = int(start)
            end = int(end)
            duration = float(duration)
        except ValueError:
            self.send_json(400, {"error": "start/end must be integers, duration must be number"})
            return

        if not (0 <= start <= 23 and 0 <= end <= 23):
            self.send_json(400, {"error": "Hours must be between 0 and 23"})
            return

        if start >= end:
            self.send_json(400, {"error": "Start hour must be before end hour"})
            return

        # Get account display name
        account_display = account or "default"

        # Start booking
        print(f"\n{'='*50}")
        print(f"BOOKING REQUEST from iPhone")
        print(f"  Account: {account_display}")
        print(f"  Date: {date} ({parsed_date.strftime('%A')})")
        print(f"  Time: {start}:00 - {end}:00")
        print(f"  Duration: {duration}h")
        print(f"{'='*50}")

        # Notify that booking started
        notify(
            "Booking Triggered",
            f"Account: {account_display}\nDate: {date}\nTime: {start}:00 - {end}:00",
            priority="default",
            tags="rocket"
        )

        # Start booking in background
        request_id = run_booking(date, start, end, duration, account)

        # Respond immediately
        self.send_json(200, {
            "status": "started",
            "request_id": request_id,
            "message": f"Booking started for {account_display}: {date} {start}:00-{end}:00",
            "note": "Results will be sent via push notification"
        })

    def do_DELETE(self):
        """Handle DELETE requests."""
        # Check auth
        if not self.check_auth():
            self.send_json(401, {"error": "Invalid or missing X-Auth-Token"})
            return

        # Parse request ID from path: /requests/{id}
        if not self.path.startswith("/requests/"):
            self.send_json(404, {"error": "Not found"})
            return

        request_id = self.path.replace("/requests/", "")
        if not request_id:
            self.send_json(400, {"error": "Missing request ID"})
            return

        # Load request
        data = load_requests()
        if request_id not in data.get("requests", {}):
            self.send_json(404, {"error": "Request not found"})
            return

        request = data["requests"][request_id]
        status = request.get("status")

        # Check if already completed
        if status in ("completed", "failed", "cancelled"):
            self.send_json(200, {
                "status": "already_completed",
                "message": f"Request already {status}"
            })
            return

        # Try to kill the process
        pid = request.get("pid")
        if pid:
            kill_booking_process(pid)
            print(f"[*] Killed booking process {pid} for request {request_id}")

        # Update request status
        request["status"] = "cancelled"
        request["completed_at"] = datetime.now().isoformat()
        request["error"] = "Cancelled by user"
        save_request(request)

        print(f"[*] Cancelled request {request_id}")

        self.send_json(200, {
            "status": "cancelled",
            "message": "Request cancelled successfully"
        })


_lockfile_fd = None  # Global to keep lockfile open

def acquire_lockfile() -> bool:
    """
    Acquire exclusive lockfile. Returns True if acquired, False if another instance holds it.
    This prevents multiple instances from running simultaneously.
    """
    global _lockfile_fd
    try:
        _lockfile_fd = open(LOCKFILE, 'w')
        fcntl.flock(_lockfile_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Write our PID to the lockfile
        _lockfile_fd.truncate(0)
        _lockfile_fd.write(str(os.getpid()))
        _lockfile_fd.flush()
        os.fsync(_lockfile_fd.fileno())
        return True
    except (IOError, OSError):
        return False


def check_port_available(port: int) -> tuple[bool, int | None]:
    """
    Check if port is available. Returns (is_available, pid_using_port).
    Does NOT attempt to kill anything - just reports the situation.
    """
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(('0.0.0.0', port))
        sock.close()
        return True, None
    except OSError:
        sock.close()

    # Port is in use, find who's using it
    try:
        result = subprocess.run(
            ['ss', '-tlnp', f'sport = :{port}'],
            capture_output=True, text=True, timeout=5
        )
        import re
        match = re.search(r'pid=(\d+)', result.stdout)
        if match:
            return False, int(match.group(1))
    except Exception:
        pass

    return False, None


def verify_single_instance(port: int):
    """
    Verify we are the only instance. Exit with clear error if not.
    This function NEVER kills other processes - it refuses to start instead.
    """
    # Step 1: Check if lockfile exists and read existing PID BEFORE trying to acquire
    other_pid = "unknown"
    if LOCKFILE.exists():
        try:
            with open(LOCKFILE, 'r') as f:
                other_pid = f.read().strip() or "unknown"
        except:
            pass

    # Step 2: Try to acquire lockfile
    if not acquire_lockfile():

        error_msg = f"""
╔══════════════════════════════════════════════════════════════════╗
║  FATAL: Another instance is already running (PID {other_pid})
║
║  This server refuses to start to prevent conflicts.
║
║  To fix:
║    1. Stop the other instance: sudo systemctl stop usta-court-booker
║    2. Or kill it manually: kill {other_pid}
║    3. Then start this instance
║
║  NEVER run multiple instances - they will fight for the port
║  and silently kill each other's booking processes.
╚══════════════════════════════════════════════════════════════════╝
"""
        print(error_msg, file=sys.stderr)
        # Send notification about the conflict
        notify(
            "FATAL: Duplicate Server Detected",
            f"Another webhook server is running (PID {other_pid}). "
            f"New instance refused to start to prevent conflicts. "
            f"Check systemd services for duplicates.",
            priority="urgent",
            tags="x,skull"
        )
        sys.exit(1)

    # Step 3: Check if port is available
    port_available, other_pid = check_port_available(port)
    if not port_available:
        # Port is in use but we have the lockfile - this means either:
        # 1. A rogue process from before the lockfile was implemented
        # 2. Something else entirely is using the port

        error_msg = f"""
╔══════════════════════════════════════════════════════════════════╗
║  FATAL: Port {port} is already in use by PID {other_pid}
║
║  This server refuses to start to prevent conflicts.
║
║  To fix:
║    1. Find what's using the port: ss -tlnp | grep {port}
║    2. Stop it: kill {other_pid}
║    3. Check for duplicate systemd services:
║       systemctl list-units | grep -i usta
║    4. Then start this instance
╚══════════════════════════════════════════════════════════════════╝
"""
        print(error_msg, file=sys.stderr)
        notify(
            "FATAL: Port Conflict",
            f"Port {port} is in use by PID {other_pid}. "
            f"Server refused to start. Check for duplicate services.",
            priority="urgent",
            tags="x,warning"
        )
        sys.exit(1)

    print(f"[*] Single instance verified (lockfile acquired, port {port} available)")


class ReuseAddrHTTPServer(http.server.HTTPServer):
    """HTTPServer with SO_REUSEADDR to prevent 'Address already in use' errors."""
    allow_reuse_address = True

    def server_bind(self):
        """Override to add SO_REUSEADDR before binding."""
        import socket
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Webhook server for iOS Shortcuts")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port to listen on (default: {DEFAULT_PORT})")
    args = parser.parse_args()

    # Verify booker script exists
    if not BOOKER_SCRIPT.exists():
        print(f"[!] Error: Booker script not found at {BOOKER_SCRIPT}")
        sys.exit(1)

    # CRITICAL: Verify we are the only instance
    # This will EXIT if another instance is detected - it will NEVER kill other processes
    verify_single_instance(args.port)

    # Validate pending requests on startup
    validate_requests_on_startup()
    cleanup_old_requests()

    # Start heartbeat monitor thread
    monitor = threading.Thread(target=heartbeat_monitor_thread, daemon=True)
    monitor.start()

    # Start server with SO_REUSEADDR
    server = ReuseAddrHTTPServer(("0.0.0.0", args.port), BookingHandler)

    # Get local IP for display
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except:
        local_ip = "YOUR_IP"

    print("=" * 60)
    print("USTA COURT BOOKER - WEBHOOK SERVER")
    print("=" * 60)
    print(f"Listening on: http://0.0.0.0:{args.port}")
    print(f"Booker script: {BOOKER_SCRIPT}")
    print(f"Auth token: {AUTH_TOKEN}")
    print("=" * 60)
    print(f"\n>>> Open on your iPhone: http://{local_ip}:{args.port}")
    print("\nEndpoints:")
    print(f"  GET  http://{local_ip}:{args.port}/             - Booking web page")
    print(f"  POST http://{local_ip}:{args.port}/book        - API endpoint")
    print(f"  GET  http://{local_ip}:{args.port}/requests    - List pending requests")
    print(f"  DELETE http://{local_ip}:{args.port}/requests/{{id}} - Cancel request")
    print(f"  GET  http://{local_ip}:{args.port}/health      - Health check")
    print("\n[*] Waiting for requests... (Ctrl+C to stop)\n")

    # Send startup notification
    notify(
        "Server Started",
        f"USTA Court Booker is now running.\nAny pending requests may need to be resubmitted.",
        priority="default",
        tags="white_check_mark"
    )

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[*] Shutting down...")
        server.shutdown()


if __name__ == "__main__":
    main()
