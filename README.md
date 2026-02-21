# USTA Court Booker

Automated tennis court booking system for USTA CourtReserve (Billie Jean King National Tennis Center).

## Features

- **Speed-optimized booking** - Fires requests with latency compensation to compete with other bots
- **Staggered burst firing** - Sends 5 requests at [-200ms, -150ms, -100ms, -50ms, 0ms] offsets
- **Mobile-friendly web UI** - Book from your iPhone with a tap
- **Multi-account support** - Book for different family members
- **48-hour window handling** - Automatically waits for booking windows to open
- **Push notifications** - Get alerts via ntfy.sh when bookings succeed/fail
- **Auto-restart on failure** - Heartbeat monitoring restarts dead processes
- **Session refresh** - Re-authenticates before each booking attempt for long waits

## How It Works

1. Submit a booking request via web UI or CLI
2. Script categorizes time slots by booking window status
3. For slots with open windows: fires immediately
4. For future slots: waits until T-30s, re-authenticates, warms connections, fires at T-0

## Setup

### 1. Clone and Configure

```bash
git clone https://github.com/YOUR_USERNAME/usta-court-booker.git
cd usta-court-booker

# Create accounts.json from example
cp accounts.example.json accounts.json
# Edit with your credentials (see "Finding Member IDs" below)
```

### 2. Configure Notifications

Edit `book_court_fast.py` and `webhook_server.py`:
```python
NTFY_TOPIC = "your-unique-topic"  # Create at https://ntfy.sh/
```

Install the ntfy app on your phone and subscribe to your topic.

### 3. Run Locally (Testing)

```bash
# Preview availability
python3 book_court_fast.py --preview --date 02/15/2026

# Book a court
python3 book_court_fast.py --date 02/15/2026 --start 9 --end 12

# Start webhook server
python3 webhook_server.py
```

### 4. Deploy to Cloud (Recommended)

For best results, deploy to a cloud VM close to CourtReserve servers:

1. Create a free Oracle Cloud VM (US-Ashburn region recommended)
2. Copy files to the VM
3. Set up as systemd service for 24/7 operation
4. Access web UI from your phone

## Finding Member IDs

To get your member IDs for `accounts.json`:

1. Log into CourtReserve with your account
2. Open browser developer tools (F12)
3. Go to the booking page
4. Look at network requests for `CreateReservation`
5. Find `member_id`, `org_member_id`, `org_member_family_id` in the payload

## Configuration

### accounts.json

```json
{
  "accounts": {
    "PersonName": {
      "username": "email@example.com",
      "password": "password",
      "member_id": "1234567",
      "org_member_id": "7654321",
      "org_member_family_id": "123456",
      "first_name": "Person",
      "last_name": "Name"
    }
  },
  "default": "PersonName"
}
```

### Organization IDs

These are for Billie Jean King National Tennis Center. Change if using a different facility:

```python
ORG_ID = "5881"
SCHEDULER_ID = "294"
COST_TYPE_ID = "78549"
RESERVATION_TYPE_ID = "13375"
COURT_TYPE_ID = "4"
```

## CLI Options

| Option | Description |
|--------|-------------|
| `--date MM/DD/YYYY` | Target booking date |
| `--start N` | Start hour (e.g., 9 for 9:00 AM) |
| `--end N` | End hour (e.g., 12 for 12:00 PM) |
| `--duration N` | Hours to book (default: 1.0) |
| `--account NAME` | Account name from accounts.json |
| `--preview` | Preview availability for date |
| `--sync` | Measure network latency |
| `--early-ms N` | Override latency compensation |

## API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/` | GET | Web booking UI |
| `/book` | POST | Start booking (requires auth) |
| `/requests` | GET | List pending/completed requests |
| `/requests/{id}` | DELETE | Cancel a request (requires auth) |
| `/availability?date=YYYY-MM-DD` | GET | Get slot availability |
| `/accounts` | GET | List available accounts |
| `/health` | GET | Health check |

## Files

| File | Description |
|------|-------------|
| `book_court_fast.py` | Main booking engine |
| `webhook_server.py` | HTTP server + web UI backend |
| `book.html` | Mobile-friendly booking interface |
| `accounts.json` | Your account credentials (not in git) |
| `accounts.example.json` | Example config template |

## Dependencies

**None!** Uses only Python standard library (Python 3.9+).

## Payment Note

The script creates a reservation **hold** but does NOT complete payment. You have **15 minutes** to pay on the CourtReserve website.

## License

MIT
