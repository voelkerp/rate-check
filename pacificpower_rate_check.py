#!/usr/bin/env python3
"""
Check Pacific Power's Oregon Price Summary PDF for the Schedule 4 (Residential)
Combined Effective Rate (cents per kWh) and notify when it changes.

Setup:
    pip install pypdf requests
    python pacificpower_rate_check.py --ntfy-topic some-long-random-topic-name

The ntfy topic (optional, for push notifications) can be given with
--ntfy-topic, or via the NTFY_TOPIC environment variable. The command-line
option wins if both are set. Without either, alerts are only printed.

Schedule it DAILY (cron, Task Scheduler, etc.). Behavior on each run:

  0. If a rate-change notification was never delivered (ntfy was unreachable),
     retry it now. This happens on every run, whether or not a check is due.
  1. If the last successful check was less than CHECK_INTERVAL_DAYS (default 7)
     days ago, do nothing more.
  2. Otherwise send a cheap HEAD request. If the PDF's ETag / Last-Modified
     match what we saw last time, skip the download and just record the check.
  3. If they differ (or are unavailable), download and parse the PDF, and
     notify if the rate or "in effect as of" date changed.
  4. As a safety net against unreliable headers, a full download is forced if
     none has happened in FULL_REFRESH_DAYS (default 30).

A failed check never updates the state, so the next daily run retries.
Use --force to skip steps 1-2 and always download.

State file fields related to notifications:
  pending_notification   {title, message, created_at} while undelivered
  last_notification_at   UTC timestamp of the last successful ntfy delivery
"""
import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path

import requests
from pypdf import PdfReader

URL = ("https://www.pacificpower.net/content/dam/pcorp/documents/en/pacificpower/"
       "rates-regulation/oregon/tariffs/Oregon_Price_Summary.pdf")
STATE_FILE = Path(os.environ.get("STATE_FILE", Path(__file__).with_name("rate_state.json")))
CHECK_INTERVAL_DAYS = int(os.environ.get("CHECK_INTERVAL_DAYS", "7"))
FULL_REFRESH_DAYS = int(os.environ.get("FULL_REFRESH_DAYS", "30"))
HEADERS = {"User-Agent": "rate-checker/1.0"}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(message: str) -> None:
    """Print a message prefixed with the current UTC date and time."""
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} {message}", flush=True)


def days_since(iso_date: str | None) -> int | None:
    return (date.today() - date.fromisoformat(iso_date)).days if iso_date else None


def head_validators() -> dict | None:
    """Cheap check: return the PDF's ETag / Last-Modified, or None if unavailable."""
    try:
        r = requests.head(URL, timeout=30, headers=HEADERS, allow_redirects=True)
        r.raise_for_status()
    except Exception as e:
        log(f"HEAD request failed ({e}); will do a full download instead.")
        return None
    v = {"etag": r.headers.get("ETag"), "last_modified": r.headers.get("Last-Modified")}
    return v if (v["etag"] or v["last_modified"]) else None


def fetch_pdf() -> tuple[str, dict]:
    r = requests.get(URL, timeout=60, headers=HEADERS)
    r.raise_for_status()
    reader = PdfReader(BytesIO(r.content))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    validators = {"etag": r.headers.get("ETag"), "last_modified": r.headers.get("Last-Modified")}
    return text, validators


def parse(text: str) -> dict:
    # Isolate the Schedule 4 (Residential) section
    start = text.find("Schedule 4 (Residential)")
    if start == -1:
        raise ValueError("Could not find 'Schedule 4 (Residential)' section")
    end = text.find("Schedule 15", start)
    section = text[start:end if end != -1 else None]

    # On the 'up to 2,000 kWh' row, the Combined Effective Rate is the last
    # number before the '¢/kWh' unit marker.
    m = re.search(r"up to 2,000 kWh per month(.*?)¢\s*/\s*kWh", section, re.S)
    if not m:
        raise ValueError("Could not find the 'up to 2,000 kWh' energy charge row")
    numbers = re.findall(r"-?\d+\.\d+", m.group(1))
    if not numbers:
        raise ValueError("No numbers found on the energy charge row")
    rate = float(numbers[-1])
    if not 1 <= rate <= 100:  # sanity check on cents/kWh
        raise ValueError(f"Parsed rate {rate} looks wrong; layout may have changed")

    d = re.search(r"In Effect as of ([A-Za-z]+ \d{1,2}, \d{4})", text)
    return {"rate_cents_per_kwh": rate, "effective_date": d.group(1) if d else None}


def send_ntfy(title: str, message: str, topic: str) -> bool:
    """Send one ntfy message. Returns True only if the server accepted it."""
    try:
        r = requests.post(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"),
                          headers={"Title": title}, timeout=30)
        r.raise_for_status()
        return True
    except Exception as e:
        log(f"Could not send ntfy notification: {e}")
        return False


def alert_transient(title: str, message: str, topic: str | None) -> None:
    """Print, and best-effort push. Not retried (used for 'check FAILED' alerts,
    which naturally repeat on the next run if the problem persists)."""
    log(f"{title}: {message}")
    if topic:
        send_ntfy(title, message, topic)


def deliver_pending(state: dict, topic: str | None, retry: bool = True) -> None:
    """Try to send a stored, undelivered notification; clear it on success."""
    pending = state.get("pending_notification")
    if not pending:
        return
    if not topic:
        log("A notification is pending but no ntfy topic is configured; keeping it.")
        return
    if retry:
        log(f"Retrying undelivered notification from {pending.get('created_at')}...")
    if send_ntfy(pending["title"], pending["message"], topic):
        state.pop("pending_notification", None)
        state["last_notification_at"] = utcnow()
        save(state)
        log("Notification delivered.")
    else:
        log("Notification not delivered; will retry on the next run.")


def save(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def main() -> int:
    ap = argparse.ArgumentParser(description="Check Pacific Power's Oregon residential rate.")
    ap.add_argument("--ntfy-topic", default=os.environ.get("NTFY_TOPIC"),
                    help="ntfy.sh topic for push notifications (default: $NTFY_TOPIC)")
    ap.add_argument("--force", action="store_true",
                    help="skip the schedule and header check; always download the PDF")
    args = ap.parse_args()
    force, topic = args.force, args.ntfy_topic

    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    today = date.today().isoformat()

    # Step 0: retry any notification that never got through.
    deliver_pending(state, topic)

    # Step 1: not due yet -> do nothing more.
    age = days_since(state.get("last_checked_date"))
    if not force and age is not None and age < CHECK_INTERVAL_DAYS:
        log(f"Last checked {age} day(s) ago; next check in {CHECK_INTERVAL_DAYS - age} day(s).")
        return 0

    # Step 2: cheap HEAD check. Skip the download if the PDF hasn't changed.
    full_age = days_since(state.get("last_full_fetch_date"))
    full_refresh_due = full_age is None or full_age >= FULL_REFRESH_DAYS
    if not force and not full_refresh_due and state.get("rate_cents_per_kwh") is not None:
        v = head_validators()
        if v and v == {"etag": state.get("etag"), "last_modified": state.get("last_modified")}:
            log("PDF unchanged (headers match); skipping download.")
            state["last_checked_date"] = today
            save(state)
            return 0

    # Step 3: full download and parse.
    try:
        text, validators = fetch_pdf()
        current = parse(text)
    except Exception as e:  # layout change, network error, etc.
        alert_transient("Pacific Power rate check FAILED", str(e), topic)
        return 1  # state untouched -> retry next run

    old = state.get("rate_cents_per_kwh", "n/a")
    changed = (state.get("rate_cents_per_kwh") != current["rate_cents_per_kwh"]
               or state.get("effective_date") != current["effective_date"])

    state.update(current)
    state.update(validators)
    state["last_checked_date"] = today
    state["last_full_fetch_date"] = today
    state["checked_at"] = utcnow()

    if changed:
        title = "Pacific Power residential rate"
        message = (f"{current['rate_cents_per_kwh']} ¢/kWh (was {old}), "
                   f"in effect as of {current['effective_date']}")
        log(f"{title}: {message}")
        if topic:
            # Store first, so a crash or failed send can't lose the alert.
            # A newer change replaces any older undelivered one.
            state["pending_notification"] = {"title": title, "message": message,
                                             "created_at": utcnow()}
            save(state)
            deliver_pending(state, topic, retry=False)
    else:
        log(f"No change: {current['rate_cents_per_kwh']} ¢/kWh ({current['effective_date']})")

    save(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
