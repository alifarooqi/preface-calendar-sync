import argparse
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build

# --- CONFIGURATION ---
def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(
            f"Environment variable {name} is required. "
            f"Set it via shell export, a sourced .env file, or GitHub Actions secrets."
        )
    return value


PREFACE_LOGIN = _required_env("PREFACE_LOGIN")
PREFACE_PASSWORD = _required_env("PREFACE_PASSWORD")
CALENDAR_ID = _required_env("GOOGLE_CALENDAR_ID")
SCOPES = ["https://www.googleapis.com/auth/calendar"]
TZ = ZoneInfo("Asia/Hong_Kong")
SYNC_SOURCE = "preface-sync"

PORTAL_BASE = "https://portal.preface.ai"
NOMAD_ORIGIN = "https://nomad.preface.ai"
LOGIN_PATH = "/api/np/users/login"
PROFILE_PATH = "/api/np/user/profile"
CALENDAR_PATH = "/api/np/nomad/show_calendar"
SYNC_DAYS = 60


def _nomad_headers(jwt=None):
    """Common headers for portal.preface.ai calls. Adds Bearer auth when jwt given."""
    headers = {
        "content-type": "application/json; charset=utf-8",
        "preface-client": "np-web",
        "origin": NOMAD_ORIGIN,
        "referer": f"{NOMAD_ORIGIN}/",
    }
    if jwt:
        headers["authorization"] = f"Bearer {jwt}"
    return headers

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)


def get_calendar_service():
    """Authenticates as a service account using service-account.json."""
    credentials = service_account.Credentials.from_service_account_file(
        "service-account.json",
        scopes=SCOPES,
    )
    return build("calendar", "v3", credentials=credentials)


def _login():
    """POST /api/np/users/login and return the JWT from the Authorization response header."""
    log.info("Logging in to portal.preface.ai as %s", PREFACE_LOGIN)
    response = requests.post(
        f"{PORTAL_BASE}{LOGIN_PATH}",
        json={"user": {"login": PREFACE_LOGIN, "password": PREFACE_PASSWORD}},
        headers=_nomad_headers(),
        timeout=30,
    )
    response.raise_for_status()

    auth = response.headers.get("authorization") or response.headers.get("Authorization")
    if not auth or not auth.lower().startswith("bearer "):
        raise RuntimeError(
            "Login succeeded but no Bearer token found in response headers. "
            "The portal API may have changed."
        )
    return auth[7:]


def _get_user_id(jwt):
    """GET /api/np/user/profile and return the user's numeric id."""
    response = requests.get(
        f"{PORTAL_BASE}{PROFILE_PATH}",
        headers=_nomad_headers(jwt),
        timeout=30,
    )
    response.raise_for_status()
    return response.json()["data"]["id"]


def sync_window():
    """Return (start_date, end_date) covering today through SYNC_DAYS from now."""
    now = datetime.now(TZ)
    return now.date(), (now + timedelta(days=SYNC_DAYS)).date()


def fetch_schedule(start_date, end_date):
    """Fetches booked classes and pencilled slots for the given date range."""
    start_date = start_date.isoformat()
    end_date = end_date.isoformat()

    jwt = _login()
    user_id = _get_user_id(jwt)
    log.info("Fetching schedule for user %s, %s → %s", user_id, start_date, end_date)

    response = requests.get(
        f"{PORTAL_BASE}{CALENDAR_PATH}",
        params={"user_id": user_id, "start_date": start_date, "end_date": end_date},
        headers=_nomad_headers(jwt),
        timeout=30,
    )
    response.raise_for_status()

    data = response.json().get("data", {})
    schedules = data.get("schedules", [])
    log.info("Received %d booked class(es)", len(schedules))

    events = []
    for s in schedules:
        events.append({
            "summary": f"{s.get('title', '')} - {s.get('student_name', '')}".strip(" -"),
            "start": s["time"],
            "end": s["endTime"],
            "location": s.get("address", "") or "",
            "description": s.get("admin_remarks") or "",
            "type": "class",
        })

    pencil_marks = data.get("pencil_marks", [])
    log.info("Received %d pencilled slot(s)", len(pencil_marks))

    for mark in pencil_marks:
        start = mark.get("started_at")
        end = mark.get("ended_at")
        if not start or not end:
            log.warning("Skipping pencilled slot on %s: missing time", mark.get("date"))
            continue

        reason = (mark.get("reason") or "").strip()
        # The portal uses placeholders like "/" when no reason was given.
        summary = f"✏️ {reason}" if reason not in {"", "/", "-"} else "✏️ Pencilled slot"

        events.append({
            "summary": summary,
            "start": start,
            "end": end,
            "location": mark.get("location", "") or "",
            "description": _pencil_description(mark),
            "type": "pencil",
        })

    if not events:
        log.warning("No events returned from the API.")

    return events


def _pencil_description(mark):
    """Description for a pencilled slot, noting it is tentative and who pencilled it."""
    pencilled_by = (mark.get("pencilled_by_name") or "").strip()
    note = "Tentative slot pencilled in Preface — not yet confirmed."
    return f"{note} Pencilled by {pencilled_by}." if pencilled_by else note


def _window_bounds(start_date, end_date):
    """Return (time_min, time_max) ISO strings for the inclusive sync window.

    Google Calendar's timeMax is exclusive, so it points at midnight on the
    day after end_date.
    """
    time_min = datetime(start_date.year, start_date.month, start_date.day, tzinfo=TZ)
    time_max = datetime(end_date.year, end_date.month, end_date.day, tzinfo=TZ) + timedelta(days=1)
    return time_min.isoformat(), time_max.isoformat()


def _parse_dt(value):
    """Parse a portal or Google Calendar timestamp into an aware datetime."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    # The portal omits the offset; those timestamps are Hong Kong local time.
    return dt.replace(tzinfo=TZ) if dt.tzinfo is None else dt


def _event_bounds(event):
    """Return (start, end) datetimes from a Google Calendar API event."""
    def _one(field):
        raw = event.get(field) or {}
        value = raw.get("dateTime") or raw.get("date")
        return _parse_dt(value) if value else None

    return _one("start"), _one("end")


def _slot_key(start, end):
    """Identify a slot by the time it occupies, regardless of title or formatting."""
    return (start.timestamp(), end.timestamp())


def _list_synced_events(service, start_date, end_date):
    """Return every event tagged source=preface-sync inside the date range."""
    time_min, time_max = _window_bounds(start_date, end_date)

    # Collect first: deleting while paginating invalidates the page tokens.
    events = []
    page_token = None
    while True:
        events_result = service.events().list(
            calendarId=CALENDAR_ID,
            timeMin=time_min,
            timeMax=time_max,
            privateExtendedProperty=f"source={SYNC_SOURCE}",
            singleEvents=True,
            orderBy="startTime",
            maxResults=2500,
            pageToken=page_token,
        ).execute()
        events.extend(events_result.get("items", []))
        page_token = events_result.get("nextPageToken")
        if not page_token:
            break
    return events


def clear_synced_events(service, start_date, end_date, dry_run=False):
    """Deletes previously synced events for dates inside the sync window.

    The deleted range matches the fetched range exactly. Deleting whole
    months would wipe synced events from the current month that fall before
    today, and those can never be re-created because the portal is only asked
    for today onwards.

    Still clearing the whole window rather than only dates that currently
    have events matters for pencilled slots: a pencil mark can be withdrawn
    or confirmed without ever becoming a class, so there may be no current
    event to derive its date from and its synced copy would linger.
    """
    log.info("Clearing synced events from %s to %s...", start_date, end_date)

    for event in _list_synced_events(service, start_date, end_date):
        summary = event.get("summary", "")
        log.info("Deleting stale event: %s (%s)", summary, event["start"].get("dateTime"))
        if not dry_run:
            service.events().delete(calendarId=CALENDAR_ID, eventId=event["id"]).execute()


def _event_body(ev):
    """Build the Google Calendar request body for one fetched event."""
    event_body = {
        "summary": ev["summary"],
        "location": ev["location"],
        "start": {"dateTime": ev["start"], "timeZone": "Asia/Hong_Kong"},
        "end": {"dateTime": ev["end"], "timeZone": "Asia/Hong_Kong"},
        "extendedProperties": {
            "private": {
                "source": SYNC_SOURCE,
                "type": ev.get("type", "class"),
            },
        },
    }
    if ev.get("type") == "pencil":
        # Pencilled slots are held but not confirmed: keep them visible as
        # tentative while still blocking the time in availability lookups.
        event_body["status"] = "tentative"
        event_body["transparency"] = "opaque"
    description = ev.get("description") or ""
    if description:
        event_body["description"] = description
    return event_body


def _create_event(service, ev, dry_run=False):
    """Insert one fetched event, logging instead of raising on failure."""
    if dry_run:
        desc = ev.get("description") or ""
        log.info(
            "[DRY RUN] Would create: %s at %s%s",
            ev["summary"],
            ev["start"],
            f"\n    {desc}" if desc else "",
        )
        return

    try:
        created_event = service.events().insert(calendarId=CALENDAR_ID, body=_event_body(ev)).execute()
        log.info("Created: %s at %s", created_event.get("summary"), ev["start"])
    except Exception as e:
        log.error("Failed to create event %r: %s", ev["summary"], e)


def sync_to_google_calendar(events, service, start_date, end_date, dry_run=False):
    """Pushes events into Google Calendar, clearing old synced entries first."""
    if not events:
        log.info("No events found to sync.")
        return

    clear_synced_events(service, start_date, end_date, dry_run=dry_run)

    log.info("Writing %d events into Google Calendar...", len(events))
    for ev in events:
        _create_event(service, ev, dry_run=dry_run)


def backfill_past_events(service, days, dry_run=False):
    """Re-adds synced events for the `days` before today.

    Only slots that are not already on the calendar are written, so running
    this repeatedly (or over a range the daily sync never lost) does not
    create duplicates. Matching is by occupied time, not title: a class whose
    title was edited in Google, or a pencil mark later confirmed as a class,
    still occupies the same slot and must not be added again. Old synced
    events from before the `type` property existed are matched the same way.

    Whether the portal still returns a given past date depends on its history
    retention; dates it has forgotten simply contribute no events.
    """
    if days < 1:
        raise ValueError("backfill days must be at least 1")

    today = datetime.now(TZ).date()
    start_date, end_date = today - timedelta(days=days), today - timedelta(days=1)

    occupied = set()
    for event in _list_synced_events(service, start_date, end_date):
        bounds = _event_bounds(event)
        if all(bounds):
            occupied.add(_slot_key(*bounds))
    log.info("%d slot(s) already on the calendar for %s → %s", len(occupied), start_date, end_date)

    events = fetch_schedule(start_date, end_date)
    missing = []
    for ev in events:
        key = _slot_key(_parse_dt(ev["start"]), _parse_dt(ev["end"]))
        if key in occupied:
            continue
        # The portal can return two bookings in one slot; only add it once.
        occupied.add(key)
        missing.append(ev)

    log.info("Re-adding %d missing event(s)...", len(missing))
    for ev in missing:
        _create_event(service, ev, dry_run=dry_run)

    # print rather than log: production runs silence logging to keep PII out of
    # public Actions logs, but a manual backfill needs to report what it did.
    print(f"{start_date} → {end_date}: portal returned {len(events)}, added {len(missing)}.")


def main():
    arg_parser = argparse.ArgumentParser(description="Sync Preface class schedule to Google Calendar")
    arg_parser.add_argument("--dry-run", action="store_true", help="Print actions without modifying the calendar")
    arg_parser.add_argument(
        "--backfill",
        type=int,
        metavar="DAYS",
        help="Re-add synced events from the DAYS before today, skipping slots already present, then exit",
    )
    args = arg_parser.parse_args()

    # Production runs go through GitHub Actions; on a public repo those logs
    # become visible to anyone. Suppress routine output (which would otherwise
    # leak student PII — names, times, locations) when not in dry-run mode.
    # Errors still surface via Python's traceback on uncaught exceptions.
    if not args.dry_run:
        logging.getLogger().setLevel(logging.CRITICAL)

    service = get_calendar_service()

    if args.backfill is not None:
        if args.backfill < 1:
            arg_parser.error("--backfill must be at least 1 day")
        backfill_past_events(service, args.backfill, dry_run=args.dry_run)
        log.info("Backfill complete!")
        return

    start_date, end_date = sync_window()
    events = fetch_schedule(start_date, end_date)
    sync_to_google_calendar(events, service, start_date, end_date, dry_run=args.dry_run)
    log.info("Sync complete!")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log.error("An error occurred: %s", e)
        raise
