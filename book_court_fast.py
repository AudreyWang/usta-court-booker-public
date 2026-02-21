#!/usr/bin/env python3
"""
USTA Court Booker - SPEED OPTIMIZED
====================================

Smart booking script that handles both immediate and timed booking:
- If booking window already opened → fires immediately
- If booking window not yet open → waits and fires with latency optimization

Usage:
    # Book any slot between 9am-12pm
    python3 book_court_fast.py --date 02/10/2026 --start 9 --end 12

    # Just measure latency
    python3 book_court_fast.py --sync
"""

# =============================================================================
# EARLY LOGGING - Capture errors from the very start
# =============================================================================
import sys
import os
from datetime import datetime as _dt

# Create log file path immediately
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_LOG_FILE = os.path.join(_SCRIPT_DIR, "booking_debug.log")

def _early_log(msg: str):
    """Log message to file immediately - used for early startup debugging."""
    try:
        with open(_LOG_FILE, 'a') as f:
            f.write(f"[{_dt.now().isoformat()}] {msg}\n")
            f.flush()
    except:
        pass  # Can't even log, nothing we can do

# Log startup immediately
_early_log(f"=== SCRIPT STARTING === PID={os.getpid()} args={sys.argv}")

try:
    import urllib.request
    import urllib.parse
    import urllib.error
    import http.cookiejar
    import http.client
    import json
    import re
    import uuid
    import time
    import argparse
    import threading
    from datetime import datetime, timedelta
    from typing import Tuple, List
    from email.utils import parsedate_to_datetime
    from dataclasses import dataclass
    from pathlib import Path
    from zoneinfo import ZoneInfo
    _early_log("All imports successful")
except Exception as _import_err:
    _early_log(f"IMPORT ERROR: {_import_err}")
    import traceback
    _early_log(traceback.format_exc())
    raise

# =============================================================================
# CONFIGURATION
# =============================================================================

BASE_URL = "https://app.courtreserve.com"
HOST = "app.courtreserve.com"
ORG_ID = "5881"
SCHEDULER_ID = "294"

# Court/reservation type IDs (same for all accounts)
RESERVATION_TYPE_ID = "13375"
COURT_TYPE_ID = "4"
COST_TYPE_ID = "78549"

BOOKING_WINDOW_HOURS = 48

# Timezone handling: USTA bookings are always in Eastern Time (EST/EDT)
EST_TZ = ZoneInfo("America/New_York")

def est_to_local(dt_naive: datetime) -> datetime:
    """
    Convert a naive datetime (assumed to be in EST/EDT) to server's local time.
    Handles daylight saving time automatically.
    Returns a naive datetime in server local time for use with datetime.now().
    """
    # Attach EST timezone to the naive datetime
    dt_est = dt_naive.replace(tzinfo=EST_TZ)
    # Convert to server's local timezone
    dt_local = dt_est.astimezone()
    # Return as naive datetime for consistency with datetime.now()
    return dt_local.replace(tzinfo=None)

# Speed tuning
PREFETCH_SECONDS = 30      # Fetch RequestData this many seconds before T-0
WARMUP_SECONDS = 2         # Warm connection this many seconds before T-0
LATENCY_SAMPLES = 5        # Number of samples for latency measurement
LATENCY_BUFFER_MS = 50     # Extra ms to add to measured latency

# Staggered burst configuration
BURST_OFFSETS_MS = [-200, -150, -100, -50, 0]  # Fire at these offsets relative to calculated T-0

# Notifications - change this to your own ntfy.sh topic
NTFY_TOPIC = "your-ntfy-topic"  # Create at https://ntfy.sh/
NTFY_URL = f"https://ntfy.sh/{NTFY_TOPIC}"

# Accounts configuration
SCRIPT_DIR = Path(__file__).parent.absolute()
ACCOUNTS_FILE = SCRIPT_DIR / "accounts.json"
REQUESTS_FILE = SCRIPT_DIR / "pending_requests.json"
TIMING_LOG_FILE = SCRIPT_DIR / "timing_log.json"


def log_booking_result(success: bool, slot: str, date: str, early_ms: float,
                       winning_offset: int = None, latency_ms: float = None):
    """Log booking results to learn optimal timing over time."""
    import fcntl

    entry = {
        "timestamp": datetime.now().isoformat(),
        "date": date,
        "slot": slot,
        "success": success,
        "early_ms": round(early_ms),
        "winning_offset_ms": winning_offset,
        "latency_ms": round(latency_ms) if latency_ms else None,
    }

    try:
        # Load existing log
        if TIMING_LOG_FILE.exists():
            with open(TIMING_LOG_FILE, 'r') as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_SH)
                try:
                    data = json.load(f)
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        else:
            data = {"results": [], "summary": {}}

        # Append new entry
        data["results"].append(entry)

        # Update summary stats
        if success and winning_offset is not None:
            wins = data.get("winning_offsets", {})
            key = str(winning_offset)
            wins[key] = wins.get(key, 0) + 1
            data["winning_offsets"] = wins

        # Keep last 100 entries
        if len(data["results"]) > 100:
            data["results"] = data["results"][-100:]

        # Write back
        with open(TIMING_LOG_FILE, 'w') as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                json.dump(data, f, indent=2)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    except (IOError, json.JSONDecodeError):
        pass  # Best effort logging


def load_accounts() -> dict:
    """Load accounts from accounts.json."""
    if not ACCOUNTS_FILE.exists():
        print(f"[!] accounts.json not found at {ACCOUNTS_FILE}")
        print("[!] Please create it with your account credentials.")
        return {"accounts": {}, "default": None}

    with open(ACCOUNTS_FILE) as f:
        return json.load(f)


def get_account(name: str = None) -> dict:
    """Get account credentials by name, or default account."""
    data = load_accounts()

    if not data["accounts"]:
        raise ValueError("No accounts configured in accounts.json")

    if name is None:
        name = data.get("default")

    if name not in data["accounts"]:
        available = ", ".join(data["accounts"].keys())
        raise ValueError(f"Account '{name}' not found. Available: {available}")

    return data["accounts"][name]


def list_accounts() -> list:
    """Return list of account names."""
    data = load_accounts()
    return list(data["accounts"].keys())


def update_request_status(request_id: str, status: str, **kwargs):
    """Update request status in pending_requests.json with file locking."""
    import fcntl
    from datetime import datetime

    if not request_id:
        return

    if not REQUESTS_FILE.exists():
        return

    try:
        # Read with shared lock
        with open(REQUESTS_FILE, 'r') as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                data = json.load(f)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

        if request_id not in data.get("requests", {}):
            return

        # Update fields
        request = data["requests"][request_id]
        request["status"] = status

        for key, value in kwargs.items():
            request[key] = value

        # Set completed_at for terminal states
        if status in ("completed", "failed", "cancelled"):
            request["completed_at"] = datetime.now().isoformat()

        # Write with exclusive lock
        with open(REQUESTS_FILE, 'w') as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                json.dump(data, f, indent=2)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    except (json.JSONDecodeError, IOError, KeyError):
        pass  # Ignore errors - request tracking is best-effort


def update_heartbeat(request_id: str, next_action: str = None):
    """
    Update heartbeat timestamp to prove process is still alive.
    Called periodically during long waits so server can detect dead processes.
    """
    import fcntl
    from datetime import datetime

    if not request_id:
        return

    if not REQUESTS_FILE.exists():
        return

    try:
        with open(REQUESTS_FILE, 'r') as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                data = json.load(f)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

        if request_id not in data.get("requests", {}):
            return

        request = data["requests"][request_id]
        request["last_heartbeat"] = datetime.now().isoformat()
        if next_action:
            request["next_action"] = next_action

        with open(REQUESTS_FILE, 'w') as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                json.dump(data, f, indent=2)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    except (json.JSONDecodeError, IOError, KeyError):
        pass  # Best effort


# =============================================================================
# NOTIFICATIONS
# =============================================================================

def notify(title: str, message: str, priority: str = "default", tags: str = ""):
    """Send notification via ntfy.sh"""
    try:
        headers = {
            "Title": title,
            "Priority": priority,
        }
        if tags:
            headers["Tags"] = tags

        req = urllib.request.Request(
            NTFY_URL,
            data=message.encode(),
            headers=headers,
            method="POST"
        )
        urllib.request.urlopen(req, timeout=5)
    except (urllib.error.URLError, urllib.error.HTTPError, OSError) as e:
        print(f"    [ntfy error: {e}]")


# =============================================================================
# LATENCY MEASUREMENT
# =============================================================================

def measure_latency() -> Tuple[float, float]:
    """
    Measure network latency to server with multiple samples.
    Returns (recommended_early_ms, median_roundtrip_ms)
    """
    url = f"{BASE_URL}/Online/Account/Login/{ORG_ID}"
    roundtrips = []

    for _ in range(LATENCY_SAMPLES):
        local_before = time.perf_counter()
        req = urllib.request.Request(url)
        req.add_header("User-Agent", "Mozilla/5.0")

        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                pass
        except urllib.error.HTTPError:
            pass

        local_after = time.perf_counter()
        roundtrips.append((local_after - local_before) * 1000)
        time.sleep(0.2)

    # Use median for robustness
    roundtrips.sort()
    median_rt = roundtrips[len(roundtrips) // 2]
    one_way = median_rt / 2

    # Recommended early_ms = one-way latency + buffer
    recommended = one_way + LATENCY_BUFFER_MS

    return recommended, median_rt


# =============================================================================
# FAST HTTP CLIENT
# =============================================================================

class FastBooker:
    """Speed-optimized court booker using persistent connections."""

    def __init__(self, account: dict):
        """
        Initialize booker with account credentials.

        Args:
            account: Dict with keys: username, password, member_id,
                     org_member_id, org_member_family_id, first_name, last_name
        """
        self.account = account
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar)
        )
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept": "application/json, text/html, */*",
        }
        self.request_data = None
        self.csrf_token = None
        self.logged_in = False
        self.conn = None

    def _get_connection(self) -> http.client.HTTPSConnection:
        """Get or create persistent HTTPS connection."""
        if self.conn is None:
            self.conn = http.client.HTTPSConnection(HOST, timeout=10)
        return self.conn

    def _reset_connection(self):
        """Reset connection if it fails."""
        if self.conn:
            try:
                self.conn.close()
            except OSError:
                pass  # Ignore errors when closing failed connection
        self.conn = None

    def login(self) -> bool:
        """Login and establish session."""
        req = urllib.request.Request(
            f"{BASE_URL}/Online/Account/Login/{ORG_ID}",
            headers=self.headers
        )
        self.opener.open(req, timeout=10)

        login_data = json.dumps({
            "IsApiCall": True,
            "UserNameOrEmail": self.account["username"],
            "Password": self.account["password"],
        }).encode()

        req = urllib.request.Request(
            f"{BASE_URL}/Online/Account/Login?id={ORG_ID}",
            data=login_data,
            headers={
                **self.headers,
                "Content-Type": "application/json",
                "reactsubmit": "true",
            }
        )

        try:
            resp = self.opener.open(req, timeout=10)
            self.logged_in = resp.status == 200
            return self.logged_in
        except (urllib.error.URLError, urllib.error.HTTPError, OSError):
            return False

    def fetch_request_data(self) -> bool:
        """Fetch booking page and extract RequestData."""
        req = urllib.request.Request(
            f"{BASE_URL}/Online/Reservations/Bookings/{ORG_ID}?sId={SCHEDULER_ID}",
            headers=self.headers
        )

        with self.opener.open(req, timeout=10) as resp:
            html = resp.read().decode()

        match = re.search(r'requestData=([A-Za-z0-9%+/=]+)', html)
        self.request_data = urllib.parse.unquote(match.group(1)) if match else None

        for cookie in self.cookie_jar:
            if "RequestVerification" in cookie.name:
                self.csrf_token = cookie.value
                break

        return self.request_data is not None

    def build_payload(
        self,
        date: datetime,
        start_time: str,
        duration_minutes: int = 60
    ) -> str:
        """Pre-build the URL-encoded booking payload."""
        member_id = self.account["member_id"]
        lottery_guid = f"{uuid.uuid4()}_{ORG_ID}_{member_id}"
        date_str = f"{date.month}/{date.day}/{date.year} 12:00:00 AM"
        price = int(58 * (duration_minutes / 60))

        booking_data = {
            "__RequestVerificationToken": self.csrf_token or "",
            "Id": ORG_ID,
            "OrgId": ORG_ID,
            "MemberId": member_id,
            "MemberIds": "",
            "IsConsolidatedScheduler": "True",
            "HoldTimeForReservation": "15",
            "RequirePaymentWhenBookingCourtsOnline": "True",
            "AllowMemberToPickOtherMembersToPlayWith": "True",
            "ReservableEntityName": "Court",
            "IsAllowedToPickStartAndEndTime": "False",
            "CustomSchedulerId": SCHEDULER_ID,
            "IsConsolidated": "True",
            "IsToday": "False",
            "IsFromDynamicSlots": "False",
            "InstructorId": "",
            "InstructorName": "",
            "CanSelectCourt": "False",
            "IsCourtRequired": "False",
            "CostTypeAllowOpenMatches": "False",
            "IsMultipleCourtRequired": "False",
            "ReservationQueueId": "",
            "ReservationQueueSlotId": "",
            "RequestData": self.request_data,
            "IsMobileLayout": "False",
            "IsCaptchaEnabledForPlayer": "False",
            "ReservationLotteryGuid": lottery_guid,
            "Date": date_str,
            "SelectedCourtType": "Indoor",
            "SelectedCourtTypeId": COURT_TYPE_ID,
            "SelectedResourceId": "",
            "DisclosureText": "",
            "DisclosureName": "Open Court Time T & C",
            "IsResourceReservation": "False",
            "Token": "",
            "StartTime": start_time,
            "CourtTypeEnum": COURT_TYPE_ID,
            "MembershipId": COST_TYPE_ID,
            "UseMinTimeByDefault": "True",
            "IsEligibleForPreauthorization": "False",
            "MatchMakerSelectedRatingIdsString": "",
            "DurationType": "",
            "MaxAllowedCourtsPerReservation": "1",
            "SelectedResourceName": "",
            "ReservationTypeId": RESERVATION_TYPE_ID,
            "Duration": str(duration_minutes),
            "CourtId": "",
            "OwnersDropdown_input": "",
            "OwnersDropdown": "",
            "SelectedMembers[0].OrgMemberId": self.account["org_member_id"],
            "SelectedMembers[0].MemberId": member_id,
            "SelectedMembers[0].OrgMemberFamilyId": self.account["org_member_family_id"],
            "SelectedMembers[0].FirstName": self.account["first_name"],
            "SelectedMembers[0].LastName": self.account["last_name"],
            "SelectedMembers[0].Email": self.account["username"],
            "SelectedMembers[0].MembershipNumber": self.account["org_member_id"],
            "SelectedMembers[0].PaidAmt": "",
            "SelectedMembers[0].PriceToPay": str(price),
            "SelectedNumberOfGuests": "",
            "DisclosureAgree": "true",
            "X-Requested-With": "XMLHttpRequest",
        }

        return urllib.parse.urlencode(booking_data)

    def warm_connection(self):
        """Make a lightweight request to warm up TCP connection."""
        try:
            conn = self._get_connection()
            conn.request("HEAD", f"/Online/Reservations/Bookings/{ORG_ID}",
                        headers={"Host": HOST, "Connection": "keep-alive"})
            resp = conn.getresponse()
            resp.read()
            return True
        except (http.client.HTTPException, OSError):
            self._reset_connection()
            return False

    def fire_booking(self, payload: str) -> Tuple[bool, str, float]:
        """
        Fire a booking request.
        Returns: (success, message, latency_ms)
        """
        start_time = time.perf_counter()

        headers = {
            "Host": HOST,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{BASE_URL}/Online/Reservations/Bookings/{ORG_ID}?sId={SCHEDULER_ID}",
            "Connection": "keep-alive",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        }

        cookie_str = "; ".join([f"{c.name}={c.value}" for c in self.cookie_jar])
        if cookie_str:
            headers["Cookie"] = cookie_str

        path = f"/Online/ReservationsApi/CreateReservation/{ORG_ID}?uiCulture=en-US"

        try:
            conn = self._get_connection()
            conn.request("POST", path, body=payload.encode(), headers=headers)
            resp = conn.getresponse()
            content = resp.read().decode()

            latency = (time.perf_counter() - start_time) * 1000

            result = json.loads(content)
            is_valid = result.get("isValid") or result.get("IsValid")
            message = result.get("message") or result.get("Message") or "Unknown"

            return is_valid, message, latency

        except (http.client.HTTPException, OSError, json.JSONDecodeError) as e:
            latency = (time.perf_counter() - start_time) * 1000
            self._reset_connection()
            return False, str(e), latency


# =============================================================================
# STAGGERED BURST FIRING
# =============================================================================

class BurstFirer:
    """
    Fire multiple requests at staggered times for maximum chance of success.
    OPTIMIZED: Pre-warms TCP+TLS connections before fire time.
    """

    def __init__(self, cookie_jar: http.cookiejar.CookieJar):
        self.cookie_jar = cookie_jar
        self.results = []
        self.lock = threading.Lock()
        self.success_event = threading.Event()
        self.connections: List[http.client.HTTPSConnection] = []
        self.warmed = False

    def warm_connections(self, count: int = None):
        """
        Pre-establish TCP+TLS connections before fire time.
        Call this 2+ seconds before firing to eliminate connection overhead.
        """
        if count is None:
            count = len(BURST_OFFSETS_MS)

        self.connections = []
        warmup_path = f"/Online/Reservations/Bookings/{ORG_ID}?sId={SCHEDULER_ID}"

        for i in range(count):
            try:
                conn = http.client.HTTPSConnection(HOST, timeout=10)
                # Force TCP + TLS handshake with lightweight HEAD request
                conn.request(
                    "HEAD",
                    warmup_path,
                    headers={"Host": HOST, "Connection": "keep-alive"}
                )
                resp = conn.getresponse()
                resp.read()  # Drain response to complete the request
                self.connections.append(conn)
            except (http.client.HTTPException, OSError) as e:
                print(f"    [!] Failed to warm connection {i+1}: {e}")
                # Create connection anyway, will retry on fire
                self.connections.append(http.client.HTTPSConnection(HOST, timeout=10))

        self.warmed = True
        return len(self.connections)

    def _fire_at_offset_warmed(self, index: int, offset_ms: int, base_fire_time: datetime, payload: str):
        """Fire using a pre-warmed connection."""
        fire_time = base_fire_time + timedelta(milliseconds=offset_ms)

        # Get pre-warmed connection BEFORE busy-waiting
        conn = self.connections[index] if index < len(self.connections) else None

        # Busy-wait until fire time
        while datetime.now() < fire_time:
            if self.success_event.is_set():
                return
            pass

        if self.success_event.is_set():
            return

        start_time = time.perf_counter()

        headers = {
            "Host": HOST,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{BASE_URL}/Online/Reservations/Bookings/{ORG_ID}?sId={SCHEDULER_ID}",
            "Connection": "keep-alive",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        }

        cookie_str = "; ".join([f"{c.name}={c.value}" for c in self.cookie_jar])
        if cookie_str:
            headers["Cookie"] = cookie_str

        path = f"/Online/ReservationsApi/CreateReservation/{ORG_ID}?uiCulture=en-US"

        try:
            if conn is None:
                conn = http.client.HTTPSConnection(HOST, timeout=10)

            conn.request("POST", path, body=payload.encode(), headers=headers)
            resp = conn.getresponse()
            content = resp.read().decode()

            latency = (time.perf_counter() - start_time) * 1000

            result = json.loads(content)
            is_valid = result.get("isValid") or result.get("IsValid")
            message = result.get("message") or result.get("Message") or "Unknown"

            with self.lock:
                self.results.append({
                    "offset_ms": offset_ms,
                    "success": is_valid,
                    "message": message,
                    "latency_ms": latency,
                    "warmed": True
                })

            if is_valid:
                self.success_event.set()

        except (http.client.HTTPException, OSError, json.JSONDecodeError) as e:
            latency = (time.perf_counter() - start_time) * 1000
            with self.lock:
                self.results.append({
                    "offset_ms": offset_ms,
                    "success": False,
                    "message": str(e),
                    "latency_ms": latency,
                    "warmed": True
                })

    def _fire_at_offset_cold(self, offset_ms: int, base_fire_time: datetime, payload: str):
        """Fire with cold connection (original behavior, for fallback)."""
        fire_time = base_fire_time + timedelta(milliseconds=offset_ms)

        while datetime.now() < fire_time:
            if self.success_event.is_set():
                return
            pass

        if self.success_event.is_set():
            return

        start_time = time.perf_counter()

        headers = {
            "Host": HOST,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{BASE_URL}/Online/Reservations/Bookings/{ORG_ID}?sId={SCHEDULER_ID}",
            "Connection": "close",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        }

        cookie_str = "; ".join([f"{c.name}={c.value}" for c in self.cookie_jar])
        if cookie_str:
            headers["Cookie"] = cookie_str

        path = f"/Online/ReservationsApi/CreateReservation/{ORG_ID}?uiCulture=en-US"

        try:
            conn = http.client.HTTPSConnection(HOST, timeout=10)
            conn.request("POST", path, body=payload.encode(), headers=headers)
            resp = conn.getresponse()
            content = resp.read().decode()
            conn.close()

            latency = (time.perf_counter() - start_time) * 1000

            result = json.loads(content)
            is_valid = result.get("isValid") or result.get("IsValid")
            message = result.get("message") or result.get("Message") or "Unknown"

            with self.lock:
                self.results.append({
                    "offset_ms": offset_ms,
                    "success": is_valid,
                    "message": message,
                    "latency_ms": latency,
                    "warmed": False
                })

            if is_valid:
                self.success_event.set()

        except (http.client.HTTPException, OSError, json.JSONDecodeError) as e:
            latency = (time.perf_counter() - start_time) * 1000
            with self.lock:
                self.results.append({
                    "offset_ms": offset_ms,
                    "success": False,
                    "message": str(e),
                    "latency_ms": latency,
                    "warmed": False
                })

    def close_connections(self):
        """Close all pre-warmed connections."""
        for conn in self.connections:
            try:
                conn.close()
            except:
                pass
        self.connections = []
        self.warmed = False

    def fire_burst(self, base_fire_time: datetime, payload: str, offsets_ms: List[int] = None) -> List[dict]:
        """
        Fire multiple requests at staggered times.

        If warm_connections() was called, uses pre-warmed connections.
        Otherwise falls back to cold connections.

        Args:
            base_fire_time: The calculated T-0 time (already adjusted for latency)
            payload: Pre-built booking payload
            offsets_ms: List of offsets in ms relative to base_fire_time

        Returns:
            List of result dicts with offset_ms, success, message, latency_ms
        """
        if offsets_ms is None:
            offsets_ms = BURST_OFFSETS_MS

        self.results = []
        self.success_event.clear()

        threads = []

        if self.warmed and len(self.connections) >= len(offsets_ms):
            # Use pre-warmed connections
            for i, offset in enumerate(offsets_ms):
                t = threading.Thread(
                    target=self._fire_at_offset_warmed,
                    args=(i, offset, base_fire_time, payload)
                )
                threads.append(t)
        else:
            # Fallback to cold connections
            for offset in offsets_ms:
                t = threading.Thread(
                    target=self._fire_at_offset_cold,
                    args=(offset, base_fire_time, payload)
                )
                threads.append(t)

        for t in threads:
            t.start()

        for t in threads:
            t.join(timeout=10)

        return sorted(self.results, key=lambda x: x["offset_ms"])


# =============================================================================
# SLOT MANAGEMENT
# =============================================================================

def generate_slots(target_date: datetime, start_hour: int, end_hour: int) -> List[Tuple[str, datetime]]:
    """
    Generate list of 30-minute slots in the given range.
    Returns: [(time_str, display, window_opens_local), ...]

    Note: Booking times are in Eastern Time (EST/EDT).
    window_opens is converted to server local time for correct comparison with datetime.now()
    """
    slots = []
    for hour in range(start_hour, end_hour):
        for minute in [0, 30]:
            slot_time = target_date.replace(hour=hour, minute=minute, second=0, microsecond=0)
            # Window opens 48h before slot in EST
            window_opens_est = slot_time - timedelta(hours=BOOKING_WINDOW_HOURS)
            # Convert to server local time (handles DST automatically)
            window_opens = est_to_local(window_opens_est)
            time_str = f"{hour:02d}:{minute:02d}:00"
            display = f"{hour}:{minute:02d}"
            slots.append((time_str, display, window_opens))
    return slots


def categorize_slots(slots: List[Tuple[str, str, datetime]]) -> Tuple[List, List]:
    """
    Separate slots into past (window open) and future (window not open).
    """
    now = datetime.now()
    past = []
    future = []

    for time_str, display, window_opens in slots:
        if now >= window_opens:
            past.append((time_str, display, window_opens))
        else:
            future.append((time_str, display, window_opens))

    return past, future


# =============================================================================
# AVAILABILITY PREVIEW
# =============================================================================

def fetch_availability(opener, date: datetime) -> dict:
    """Fetch availability data for a date from the API."""
    date_iso = date.strftime("%Y-%m-%dT05:00:00.000Z")

    json_data = {
        "startDate": date_iso,
        "orgId": ORG_ID,
        "TimeZone": "America/New_York",
        "KendoDate": {"Year": date.year, "Month": date.month, "Day": date.day},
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
        return json.loads(resp.read().decode())


def preview_availability(account: dict, target_date: datetime, start_hour: int = 7, end_hour: int = 22):
    """
    Preview availability for a date, showing window opening times.
    Works for both past and future dates.
    """
    from datetime import timedelta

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

    # Fetch availability
    data = fetch_availability(opener, target_date)
    items = data.get("Data", [])

    # Parse slots
    slots = {}
    max_courts = 0

    for item in items:
        slot_id = item.get("Id", "")
        available = item.get("AvailableCourts", 0)
        court_ids = item.get("AvailableCourtIds", [])

        if not slot_id.startswith("Indoor"):
            continue

        try:
            datetime_part = slot_id.replace("Indoor", "").strip()
            slot_dt_utc = datetime.strptime(datetime_part, "%m/%d/%Y %H:%M:%S")
            slot_dt_est = slot_dt_utc - timedelta(hours=5)

            if slot_dt_est.date() == target_date.date():
                slots[slot_dt_est] = {
                    "available": available,
                    "court_ids": court_ids,
                }
                max_courts = max(max_courts, available)
        except (ValueError, KeyError):
            continue

    # Estimate total courts from max available (or default to 12)
    total_courts = max_courts if max_courts > 0 else 12

    # Print header
    now = datetime.now()
    days_away = (target_date.date() - now.date()).days

    print("=" * 70)
    print(f"AVAILABILITY PREVIEW: {target_date.strftime('%A %B %d, %Y')}")
    if days_away == 0:
        print("(Today)")
    elif days_away == 1:
        print("(Tomorrow)")
    elif days_away > 0:
        print(f"({days_away} days away)")
    print("=" * 70)
    print()
    print(f"{'Time':<10} {'Available':<12} {'Window Opens':<24} {'Status'}")
    print("-" * 70)

    # Generate all 30-min slots in range and display
    current_slot = target_date.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    end_slot = target_date.replace(hour=end_hour, minute=0, second=0, microsecond=0)

    while current_slot < end_slot:
        # Window opens 48h before slot in EST, convert to server local time
        window_opens_est = current_slot - timedelta(hours=BOOKING_WINDOW_HOURS)
        window_opens = est_to_local(window_opens_est)

        # Get availability for this slot
        slot_data = slots.get(current_slot, {"available": None, "court_ids": []})
        available = slot_data["available"]

        # Format time
        time_str = current_slot.strftime("%-I:%M %p")

        # Format availability
        if available is None:
            avail_str = "?"
        else:
            avail_str = f"{available}/{total_courts}"

        # Format window status
        if now >= window_opens:
            window_str = "OPEN NOW"
            window_style = ""
        else:
            time_until = window_opens - now
            days = time_until.days
            hours = time_until.seconds // 3600
            mins = (time_until.seconds % 3600) // 60

            window_date = window_opens.strftime("%a %-I:%M %p")
            if days > 0:
                window_str = f"{window_date} ({days}d {hours}h)"
            elif hours > 0:
                window_str = f"{window_date} ({hours}h {mins}m)"
            else:
                window_str = f"{window_date} ({mins}m)"

        # Competition indicator
        if available is None:
            status = "  ?"
        elif available == 0:
            status = "  FULL"
        elif available >= total_courts * 0.8:
            status = "  Wide open"
        elif available >= total_courts * 0.5:
            status = "  Light competition"
        elif available >= total_courts * 0.25:
            status = "  Moderate"
        else:
            status = "  HIGH DEMAND"

        print(f"{time_str:<10} {avail_str:<12} {window_str:<24} {status}")

        current_slot += timedelta(minutes=30)

    print("-" * 70)
    print()

    # Summary
    open_slots = sum(1 for s in slots.values() if s["available"] and s["available"] > 0)
    full_slots = sum(1 for s in slots.values() if s["available"] == 0)

    print(f"Summary: {open_slots} slots available, {full_slots} slots full")

    # Find best times
    best_slots = [(dt, s) for dt, s in slots.items()
                  if s["available"] and s["available"] >= total_courts * 0.5
                  and start_hour <= dt.hour < end_hour]
    best_slots.sort(key=lambda x: x[0])

    if best_slots:
        print(f"Best availability: {', '.join(dt.strftime('%-I:%M %p') for dt, _ in best_slots[:5])}")

    print("=" * 70)


# =============================================================================
# PRECISION TIMING
# =============================================================================

def busy_wait_until(target: datetime):
    """High-precision wait using busy-wait for final milliseconds."""
    while True:
        now = datetime.now()
        remaining = (target - now).total_seconds()

        if remaining <= 0:
            break
        elif remaining > 1:
            time.sleep(remaining - 0.5)
        elif remaining > 0.01:
            time.sleep(0.001)
        # else: busy-wait


# =============================================================================
# MAIN
# =============================================================================

def main():
    parser = argparse.ArgumentParser(
        description="USTA Court Booker - SPEED OPTIMIZED"
    )
    parser.add_argument("--date", help="Target date MM/DD/YYYY")
    parser.add_argument("--start", type=int, help="Start hour (e.g., 9 for 9:00 AM)")
    parser.add_argument("--end", type=int, help="End hour (e.g., 12 for 12:00 PM)")
    parser.add_argument("--duration", type=float, default=1.0, help="Duration in hours")
    parser.add_argument("--account", help="Account name from accounts.json")
    parser.add_argument("--early-ms", type=int, default=None, help="Override latency compensation")
    parser.add_argument("--burst", action="store_true", default=True, help="Use staggered burst firing (default: on)")
    parser.add_argument("--no-burst", action="store_true", help="Disable staggered burst, fire single request")
    parser.add_argument("--sync", action="store_true", help="Just measure latency and exit")
    parser.add_argument("--list-accounts", action="store_true", help="List available accounts and exit")
    parser.add_argument("--preview", action="store_true", help="Preview availability for the date (shows all slots)")
    parser.add_argument("--stats", action="store_true", help="Show timing statistics from past bookings")
    parser.add_argument("--request-id", help="Request ID for tracking (set by webhook server)")

    args = parser.parse_args()

    # List accounts mode
    if args.list_accounts:
        accounts = list_accounts()
        print("Available accounts:")
        for name in accounts:
            print(f"  - {name}")
        return

    # Sync mode
    if args.sync:
        print("Measuring network latency to server...")
        print("=" * 50)
        recommended, median_rt = measure_latency()
        print(f"  Median roundtrip: {median_rt:.0f}ms")
        print(f"  One-way latency:  {median_rt/2:.0f}ms")
        print(f"  Recommended --early-ms: {recommended:.0f}")
        return

    # Stats mode
    if args.stats:
        print("=" * 60)
        print("BOOKING TIMING STATISTICS")
        print("=" * 60)

        if not TIMING_LOG_FILE.exists():
            print("\nNo timing data yet. Book some courts first!")
            return

        with open(TIMING_LOG_FILE) as f:
            data = json.load(f)

        results = data.get("results", [])
        wins = [r for r in results if r.get("success")]
        losses = [r for r in results if not r.get("success")]

        print(f"\nTotal attempts: {len(results)}")
        print(f"Successes: {len(wins)}")
        print(f"Failures: {len(losses)}")

        if wins:
            print(f"\n--- Winning Offset Distribution ---")
            offset_counts = data.get("winning_offsets", {})
            if offset_counts:
                for offset, count in sorted(offset_counts.items(), key=lambda x: int(x[0])):
                    bar = "█" * count
                    print(f"  {int(offset):+4d}ms: {bar} ({count})")

            latencies = [r["latency_ms"] for r in wins if r.get("latency_ms")]
            if latencies:
                print(f"\n--- Winning Latency Stats ---")
                print(f"  Min: {min(latencies):.0f}ms")
                print(f"  Max: {max(latencies):.0f}ms")
                print(f"  Avg: {sum(latencies)/len(latencies):.0f}ms")

        print(f"\n--- Recent Results ---")
        for r in results[-10:]:
            status = "✓" if r.get("success") else "✗"
            offset = r.get("winning_offset_ms", "")
            offset_str = f" @{offset:+d}ms" if offset is not None else ""
            print(f"  {status} {r.get('date')} {r.get('slot')}{offset_str}")

        print("=" * 60)
        return

    # Preview mode
    if args.preview:
        if not args.date:
            parser.error("--date is required for --preview")

        target_date = datetime.strptime(args.date, "%m/%d/%Y")
        start_hour = args.start if args.start is not None else 7
        end_hour = args.end if args.end is not None else 22

        try:
            account = get_account(args.account)
        except ValueError as e:
            print(f"[!] Error: {e}")
            return

        preview_availability(account, target_date, start_hour, end_hour)
        return

    # Validate args for booking
    if not args.date or args.start is None or args.end is None:
        parser.error("--date, --start, and --end are required")

    # Load account
    try:
        account = get_account(args.account)
        account_name = args.account or load_accounts().get("default", "default")
    except ValueError as e:
        print(f"[!] Error: {e}")
        return

    target_date = datetime.strptime(args.date, "%m/%d/%Y")
    duration_minutes = int(args.duration * 60)

    print("=" * 60)
    print("USTA COURT BOOKER - SPEED OPTIMIZED")
    print("=" * 60)
    print(f"Account: {account_name} ({account['first_name']} {account['last_name']})")
    print(f"Target: {target_date.strftime('%A %m/%d/%Y')}")
    print(f"Range:  {args.start}:00 - {args.end}:00")
    print(f"Duration: {args.duration} hour(s)")
    print("=" * 60)

    # Generate and categorize slots
    slots = generate_slots(target_date, args.start, args.end)
    past_slots, future_slots = categorize_slots(slots)

    print(f"\nSlots: {len(past_slots)} windows open, {len(future_slots)} windows pending")

    booker = FastBooker(account)
    success = False

    # =========================================================================
    # PHASE 1: Try slots with windows already open (immediate, no timing)
    # =========================================================================
    if past_slots:
        print(f"\n{'='*60}")
        print("PHASE 1: Booking immediately (windows already open)")
        print("=" * 60)

        # Update status to running
        update_request_status(args.request_id, "running")

        print("\n[1] Logging in...")
        if not booker.login():
            print("    FAILED!")
            return
        print("    OK")

        print("\n[2] Fetching RequestData...")
        if not booker.fetch_request_data():
            print("    FAILED!")
            return
        print("    OK")

        for idx, (time_str, display, _) in enumerate(past_slots):
            print(f"\n[>] Trying {display}...", end=" ", flush=True)

            payload = booker.build_payload(target_date, time_str, duration_minutes)
            ok, message, latency = booker.fire_booking(payload)

            if ok:
                print(f"SUCCESS! ({latency:.0f}ms)")
                print(f"\n*** BOOKED {display}! Complete payment within 15 minutes ***")
                notify(
                    f"BOOKED {display}!",
                    f"Court booked for {target_date.strftime('%m/%d')} at {display}\n"
                    f"Latency: {latency:.0f}ms\n"
                    f"PAY WITHIN 15 MINUTES!",
                    priority="urgent",
                    tags="white_check_mark,tennis"
                )
                update_request_status(args.request_id, "completed", result=f"Booked {display}")
                success = True
                break
            else:
                print(f"Failed ({latency:.0f}ms)")
                remaining = len(past_slots) - idx - 1
                if remaining > 0:
                    notify(
                        f"Failed {display}",
                        f"Slot taken ({latency:.0f}ms)\nTrying {remaining} more slot(s)...",
                        priority="low",
                        tags="x"
                    )
                if "no available" not in message.lower():
                    print(f"    {message[:60]}")

    # =========================================================================
    # PHASE 2: Try slots with future windows (speed-optimized timing)
    # =========================================================================
    if not success and future_slots:
        print(f"\n{'='*60}")
        print("PHASE 2: Speed-optimized booking (waiting for windows)")
        print("=" * 60)

        # Send initial heartbeat showing what we're waiting for
        first_window = future_slots[0][2]
        time_until_first = first_window - datetime.now()
        hours_until = time_until_first.total_seconds() / 3600

        if hours_until >= 1:
            next_action = f"First slot {future_slots[0][1]} in {int(hours_until)}h {int((time_until_first.total_seconds() % 3600) / 60)}m"
        else:
            next_action = f"First slot {future_slots[0][1]} in {int(time_until_first.total_seconds() / 60)}m"

        update_heartbeat(args.request_id, next_action)

        # Measure latency (clock sync disabled - NTP is more reliable than HTTP Date headers)
        if args.early_ms is None:
            print("\n[1] Measuring network latency...")
            early_ms, median_rt = measure_latency()
            print(f"    Median roundtrip: {median_rt:.0f}ms")
            print(f"    One-way estimate: {median_rt/2:.0f}ms")
            print(f"    Firing {early_ms:.0f}ms early (includes {LATENCY_BUFFER_MS}ms buffer)")
        else:
            early_ms = args.early_ms
            print(f"\n[1] Using fixed --early-ms {early_ms}")

        # Notify that we're starting
        burst_info = f"Burst mode: {len(BURST_OFFSETS_MS)} requests" if not args.no_burst else "Single-shot mode"
        notify(
            "Booking Started",
            f"Target: {target_date.strftime('%m/%d')} {args.start}:00-{args.end}:00\n"
            f"Slots to try: {len(future_slots)}\n"
            f"Firing {early_ms:.0f}ms early\n"
            f"{burst_info}",
            priority="low",
            tags="hourglass"
        )

        # Process each future slot
        for i, (time_str, display, window_opens) in enumerate(future_slots):
            fire_time = window_opens - timedelta(milliseconds=early_ms)
            prefetch_time = fire_time - timedelta(seconds=PREFETCH_SECONDS)
            warmup_time = fire_time - timedelta(seconds=WARMUP_SECONDS)

            print(f"\n[SLOT {display}] Window opens: {window_opens.strftime('%I:%M:%S %p')}")

            now = datetime.now()

            # Wait for prefetch time
            if now < prefetch_time:
                wait_secs = (prefetch_time - now).total_seconds()
                print(f"    Waiting {wait_secs:.0f}s until T-{PREFETCH_SECONDS}s...")

                # Track when to send next heartbeat (every 5 minutes)
                last_heartbeat = datetime.now()
                heartbeat_interval = 300  # 5 minutes

                while datetime.now() < prefetch_time:
                    remaining = (prefetch_time - datetime.now()).total_seconds()

                    # Send heartbeat every 5 minutes during long waits
                    if (datetime.now() - last_heartbeat).total_seconds() >= heartbeat_interval:
                        hours_left = remaining / 3600
                        mins_left = (remaining % 3600) / 60
                        if hours_left >= 1:
                            next_action = f"Booking {display} in {int(hours_left)}h {int(mins_left)}m"
                        else:
                            next_action = f"Booking {display} in {int(mins_left)}m"
                        update_heartbeat(args.request_id, next_action)
                        last_heartbeat = datetime.now()

                    if remaining > 60:
                        mins = remaining / 60
                        print(f"    {mins:.1f} min remaining...", end="\r")
                        time.sleep(30)
                    elif remaining > 5:
                        print(f"    {remaining:.0f}s remaining...   ", end="\r")
                        time.sleep(2)
                    else:
                        time.sleep(0.5)
                print()

            # ALWAYS re-login before each slot attempt
            # Sessions expire during long waits (hours/days), so we refresh everything
            print(f"    [{PREFETCH_SECONDS}s] Re-authenticating...", end=" ", flush=True)
            if not booker.login():
                print("FAILED to login!")
                notify(
                    f"Login Failed for {display}",
                    f"Could not authenticate before booking window.\n"
                    f"Will retry for next slot if available.",
                    priority="high",
                    tags="warning"
                )
                continue
            print("OK")

            print(f"    Fetching RequestData...", end=" ", flush=True)
            if not booker.fetch_request_data():
                print("FAILED!")
                notify(
                    f"RequestData Failed for {display}",
                    f"Could not fetch booking token.\n"
                    f"Will retry for next slot if available.",
                    priority="high",
                    tags="warning"
                )
                continue
            print("OK")

            # Build payload
            payload = booker.build_payload(target_date, time_str, duration_minutes)

            # Wait for warmup
            now = datetime.now()
            if now < warmup_time:
                remaining = (warmup_time - now).total_seconds()
                print(f"    Waiting {remaining:.1f}s until T-{WARMUP_SECONDS}s...")
                busy_wait_until(warmup_time)

            # Warm connections
            if args.no_burst:
                print(f"    [{WARMUP_SECONDS}s] Warming connection...", end=" ", flush=True)
                booker.warm_connection()
                print("OK")
            else:
                # Pre-warm burst connections (OPTIMIZATION)
                print(f"    [{WARMUP_SECONDS}s] Warming {len(BURST_OFFSETS_MS)} burst connections...", end=" ", flush=True)
                burst_firer = BurstFirer(booker.cookie_jar)
                warmed_count = burst_firer.warm_connections(len(BURST_OFFSETS_MS))
                print(f"OK ({warmed_count} ready)")

            # Final countdown
            now = datetime.now()
            if now < fire_time:
                remaining = (fire_time - now).total_seconds()
                print(f"    Final countdown: {remaining:.2f}s")

                while datetime.now() < fire_time:
                    remaining = (fire_time - datetime.now()).total_seconds()
                    if remaining > 0.1:
                        print(f"    T-{remaining:.2f}s  ", end="\r")
                        time.sleep(0.05)

            # FIRE!
            use_burst = not args.no_burst
            remaining_slots = len(future_slots) - i - 1

            # Update status to running when we start attempting
            update_request_status(args.request_id, "running")

            if use_burst:
                print(f"    BURST FIRE! ({len(BURST_OFFSETS_MS)} pre-warmed requests at {BURST_OFFSETS_MS}ms)")
                # burst_firer was created and warmed above
                results = burst_firer.fire_burst(fire_time, payload)
                burst_firer.close_connections()  # Cleanup

                # Find if any succeeded
                ok = False
                message = ""
                latency = 0
                winning_offset = None

                for r in results:
                    status = "OK" if r["success"] else "FAIL"
                    print(f"      [{r['offset_ms']:+4d}ms] {status} - {r['latency_ms']:.0f}ms - {r['message'][:40]}")
                    if r["success"] and not ok:
                        ok = True
                        message = r["message"]
                        latency = r["latency_ms"]
                        winning_offset = r["offset_ms"]

                if ok:
                    print(f"\n    Winner: offset {winning_offset:+d}ms")
            else:
                print(f"    T-0 FIRE!        ")
                ok, message, latency = booker.fire_booking(payload)

            if ok:
                print(f"\n*** SUCCESS! Booked {display} ({latency:.0f}ms) ***")
                print(f"\n>>> Complete payment within 15 minutes <<<")
                offset_info = f" (offset: {winning_offset:+d}ms)" if use_burst and winning_offset is not None else ""
                notify(
                    f"BOOKED {display}!",
                    f"Court booked for {target_date.strftime('%m/%d')} at {display}\n"
                    f"Latency: {latency:.0f}ms{offset_info}\n"
                    f"PAY WITHIN 15 MINUTES!",
                    priority="urgent",
                    tags="white_check_mark,tennis"
                )
                update_request_status(args.request_id, "completed", result=f"Booked {display}")
                log_booking_result(True, display, args.date, early_ms, winning_offset, latency)
                success = True
                break
            else:
                print(f"    Result: FAILED ({latency:.0f}ms)")
                print(f"    {message[:70]}")

                if "no available" in message.lower():
                    print("    Another bot was faster. Trying next slot...")
                elif "window" in message.lower():
                    print("    Window check failed. Trying next slot...")

                # Notify failure
                if remaining_slots > 0:
                    next_slot = future_slots[i + 1][1]
                    notify(
                        f"Failed {display}",
                        f"Lost to faster bot ({latency:.0f}ms)\n"
                        f"Trying {next_slot} next ({remaining_slots} slots left)",
                        priority="default",
                        tags="x"
                    )
                else:
                    notify(
                        f"Failed {display}",
                        f"Lost to faster bot ({latency:.0f}ms)\n"
                        f"No more slots to try!",
                        priority="high",
                        tags="x,warning"
                    )

    # Final summary
    print(f"\n{'='*60}")
    if success:
        print("BOOKING SUCCESSFUL!")
    else:
        print("NO SLOTS BOOKED")
        print("All attempted slots were taken or unavailable.")
        notify(
            "All Slots Failed",
            f"Could not book any slot for {target_date.strftime('%m/%d')} {args.start}:00-{args.end}:00\n"
            f"All {len(past_slots) + len(future_slots)} attempts lost to faster bots.\n"
            f"Consider increasing --early-ms",
            priority="high",
            tags="disappointed"
        )
        update_request_status(
            args.request_id, "failed",
            error=f"All {len(past_slots) + len(future_slots)} slots were taken"
        )
        # Log the failure (use early_ms if we got to phase 2, else 0)
        log_early = early_ms if 'early_ms' in dir() else 0
        log_booking_result(False, f"{args.start}:00-{args.end}:00", args.date, log_early)
    print("=" * 60)


if __name__ == "__main__":
    _early_log(f"Entering main(), args: {sys.argv}")
    try:
        main()
        _early_log("main() completed normally")
    except SystemExit as e:
        _early_log(f"SystemExit: {e.code}")
        raise
    except Exception as e:
        _early_log(f"FATAL ERROR in main(): {e}")
        import traceback
        _early_log(traceback.format_exc())
        # Also try to update request status if we have a request_id
        try:
            import argparse
            parser = argparse.ArgumentParser()
            parser.add_argument("--request-id")
            args, _ = parser.parse_known_args()
            if args.request_id:
                update_request_status(args.request_id, "failed", error=f"Script crashed: {e}")
                _early_log(f"Updated request {args.request_id} to failed")
        except:
            pass
        raise
