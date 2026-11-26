"""
gmail_client.py
---------------
Handles all Gmail API interactions:
  - OAuth 2.0 authentication (credentials.json → token.json)
  - Inbox pagination via the Gmail REST API
  - Extraction of List-Unsubscribe / List-Unsubscribe-Post headers

Rate-limiting strategy (2024 Gmail API quotas):
  - Each messages.get call costs 20 quota units.
  - Per-user limit: 6,000 units/minute  →  max 300 messages.get / min.
  - This module uses three layers of protection:
      1. BatchHttpRequest: pack up to BATCH_SIZE individual requests into one
         HTTP call, reducing quota units consumed per round trip is unchanged
         but network overhead drops dramatically.
      2. Token-bucket rate limiter: enforce a maximum units/second ceiling
         so we never burst past the per-minute cap.
      3. Exponential backoff with jitter: on any 403/429 response, wait and
         retry up to MAX_RETRIES times before giving up on that batch.

Setup (Google Cloud Console):
  1. Go to https://console.cloud.google.com/
  2. Create a new project (or select an existing one).
  3. Navigate to "APIs & Services" → "Library" and enable the "Gmail API".
  4. Navigate to "APIs & Services" → "OAuth consent screen":
       - Choose "External" as the user type.
       - Fill in the required app name, support email, and developer contact.
       - Add the scope: https://www.googleapis.com/auth/gmail.readonly
       - Add your Gmail address as a test user.
  5. Navigate to "APIs & Services" → "Credentials":
       - Click "Create Credentials" → "OAuth client ID".
       - Choose "Desktop app" as the application type.
       - Download the JSON file and save it as `credentials.json` in this project root.
  6. On first run this script will open a browser window to complete the OAuth flow
     and will save a `token.json` file for subsequent runs.
"""

import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from typing import Generator

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

CREDENTIALS_FILE = "credentials.json"
TOKEN_FILE = "token.json"

# --- Rate-limiting constants ---
# Gmail API: messages.get costs 20 units; per-user cap = 6,000 units/minute.
# We target 60 % of that ceiling: 3,600 units/min = 60 units/sec.
QUOTA_UNITS_PER_GET = 20
QUOTA_UNITS_PER_LIST = 5

# Maximum quota units we allow per second.
# 60 units/sec = 3,600 units/min = 60 % of the 6,000/min per-user cap.
# Lower this via --quota-rate if you still see 403s.
MAX_UNITS_PER_SECOND: float = 60.0

# Hard cap: only ever inspect the latest 100 inbox emails.
LATEST_INBOX_LIMIT = 100

# Number of message IDs to pack into a single BatchHttpRequest.
# Gmail API hard limit is 100 per batch.
BATCH_SIZE = 50

# Exponential-backoff settings for retriable errors (403 / 429).
MAX_RETRIES = 6
INITIAL_BACKOFF_S = 2.0
MAX_BACKOFF_S = 64.0
RETRIABLE_STATUS_CODES = {403, 429}

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class EmailRecord:
    """Lightweight container for a single email's unsubscribe metadata."""

    message_id: str
    sender: str
    subject: str
    # Raw header value, e.g. "<https://...>, <mailto:...>"
    unsubscribe_header: str
    # Whether the sender also supports one-click POST unsubscribe (RFC 8058).
    supports_one_click: bool = False
    # Parsed HTTP(S) URLs extracted from the header.
    http_urls: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------


def get_credentials() -> Credentials:
    """
    Load cached OAuth credentials from token.json, refreshing if expired.
    If no token exists the full browser-based OAuth flow is triggered.
    """
    creds: Credentials | None = None

    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            logger.info("Refreshing expired OAuth token…")
            creds.refresh(Request())
        else:
            logger.info("Starting OAuth flow — a browser window will open…")
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)

        with open(TOKEN_FILE, "w") as fh:
            fh.write(creds.to_json())
        logger.info("Token saved to %s", TOKEN_FILE)

    return creds


# ---------------------------------------------------------------------------
# Post-dispatch pacer
# ---------------------------------------------------------------------------


def _pace(units_used: int, elapsed_s: float) -> None:
    """
    Sleep for whatever time remains to keep quota consumption at or below
    MAX_UNITS_PER_SECOND, based on how long the API call *actually* took.

    Strategy: dispatch first, pace after.
      - Calculate the minimum wall-clock time the batch *should* have taken
        at the target rate: min_duration = units / MAX_UNITS_PER_SECOND.
      - Subtract the time the network already spent: remaining = min_duration - elapsed_s.
      - Sleep only the remainder (floored at 0).

    This avoids the pre-sleep hang that a token bucket causes when a single
    batch requires more units than the bucket can hold.
    """
    min_duration_s = units_used / MAX_UNITS_PER_SECOND
    remaining_s = min_duration_s - elapsed_s
    if remaining_s > 0:
        logger.debug(
            "Pacing: %.1fs elapsed for %d units (min %.1fs) → sleeping %.1fs.",
            elapsed_s, units_used, min_duration_s, remaining_s,
        )
        time.sleep(remaining_s)


# ---------------------------------------------------------------------------
# Exponential backoff helper
# ---------------------------------------------------------------------------


def _call_with_backoff(func, description: str = "API call"):
    """
    Call *func()* and retry with exponential backoff + jitter on 403/429.

    Args:
        func:        Zero-argument callable that performs the API operation.
        description: Human-readable label used in log messages.

    Returns:
        The return value of func() on success.

    Raises:
        HttpError: Re-raised after MAX_RETRIES exhausted, or for non-retriable errors.
    """
    backoff = INITIAL_BACKOFF_S

    for attempt in range(MAX_RETRIES + 1):
        try:
            return func()

        except HttpError as exc:
            status = exc.status_code if hasattr(exc, "status_code") else exc.resp.status

            is_rate_limit = (
                status in RETRIABLE_STATUS_CODES
                and "rateLimitExceeded" in str(exc)
            )

            if is_rate_limit and attempt < MAX_RETRIES:
                # Full jitter: sleep for a random fraction of the backoff window.
                jitter = random.uniform(0.5, 1.0)
                sleep_s = min(backoff * jitter, MAX_BACKOFF_S)
                logger.warning(
                    "Rate limit hit for %s (attempt %d/%d). "
                    "Backing off %.1fs…",
                    description, attempt + 1, MAX_RETRIES, sleep_s,
                )
                time.sleep(sleep_s)
                backoff = min(backoff * 2, MAX_BACKOFF_S)
            else:
                # Non-retriable error or retries exhausted.
                raise


# ---------------------------------------------------------------------------
# URL extraction
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"<?(https?://[^<>\s,]+)>?", re.IGNORECASE)


def _extract_http_urls(header_value: str) -> list[str]:
    """Return all HTTP/HTTPS URLs found inside a List-Unsubscribe header."""
    return _URL_RE.findall(header_value)


# ---------------------------------------------------------------------------
# Gmail API helpers
# ---------------------------------------------------------------------------


def _get_header(headers: list[dict], name: str) -> str:
    """Case-insensitive lookup of a header by name; returns '' if missing."""
    name_lower = name.lower()
    for h in headers:
        if h.get("name", "").lower() == name_lower:
            return h.get("value", "")
    return ""


def _build_email_record(message_id: str, payload: dict) -> EmailRecord | None:
    """
    Build an EmailRecord from a fully fetched Gmail message payload.
    Returns None if the message has no List-Unsubscribe header.
    """
    headers = payload.get("headers", [])
    unsub_header = _get_header(headers, "List-Unsubscribe")
    if not unsub_header:
        return None

    sender = _get_header(headers, "From")
    subject = _get_header(headers, "Subject")
    post_header = _get_header(headers, "List-Unsubscribe-Post")
    supports_one_click = "List-Unsubscribe=One-Click" in post_header
    http_urls = _extract_http_urls(unsub_header)

    return EmailRecord(
        message_id=message_id,
        sender=sender,
        subject=subject,
        unsubscribe_header=unsub_header,
        supports_one_click=supports_one_click,
        http_urls=http_urls,
    )


# ---------------------------------------------------------------------------
# Batch message fetcher
# ---------------------------------------------------------------------------


def _batch_fetch(service, message_ids: list[str]) -> list[EmailRecord]:
    """
    Fetch up to BATCH_SIZE messages in a single BatchHttpRequest, then pace.

    Dispatch-first strategy:
      1. Build and execute the batch immediately (no pre-sleep).
      2. Measure how long the HTTP round-trip took.
      3. Sleep only the remaining time needed to honour MAX_UNITS_PER_SECOND.

    Returns a list of EmailRecord objects (only messages with unsubscribe URLs).
    """
    records: list[EmailRecord] = []
    per_message_errors: dict[str, Exception] = {}

    def _make_callback(msg_id: str):
        """Closure that captures msg_id and writes into outer scope collections."""
        def callback(request_id, response, exception):
            if exception:
                per_message_errors[msg_id] = exception
                return
            if response:
                record = _build_email_record(msg_id, response.get("payload", {}))
                if record and record.http_urls:
                    records.append(record)
        return callback

    # Build the batch request.
    batch = service.new_batch_http_request()
    for msg_id in message_ids:
        batch.add(
            service.users().messages().get(
                userId="me",
                id=msg_id,
                format="metadata",
                metadataHeaders=[
                    "From",
                    "Subject",
                    "List-Unsubscribe",
                    "List-Unsubscribe-Post",
                ],
            ),
            callback=_make_callback(msg_id),
            request_id=msg_id,
        )

    # Dispatch immediately, then pace based on actual elapsed time.
    t0 = time.monotonic()
    _call_with_backoff(batch.execute, description=f"batch({len(message_ids)} msgs)")
    elapsed = time.monotonic() - t0

    units_used = len(message_ids) * QUOTA_UNITS_PER_GET
    _pace(units_used, elapsed)

    # Log any per-message errors from the batch response.
    for msg_id, exc in per_message_errors.items():
        logger.warning("Batch sub-request failed for message %s: %s", msg_id, exc)

    return records


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class GmailClient:
    """
    High-level wrapper around the Gmail REST API.

    Handles rate-limiting internally so callers don't need to worry about
    quota exhaustion.

    Usage:
        client = GmailClient()
        for record in client.iter_unsubscribe_emails(max_results=500):
            print(record.sender, record.http_urls)
    """

    def __init__(self) -> None:
        creds = get_credentials()
        self._service = build("gmail", "v1", credentials=creds)
        logger.info(
            "Gmail API service initialised. Rate target: %.0f units/sec "
            "(%.0f msgs/min, cap is 300/min).",
            MAX_UNITS_PER_SECOND,
            (MAX_UNITS_PER_SECOND / QUOTA_UNITS_PER_GET) * 60,
        )

    def iter_unsubscribe_emails(
        self,
        query: str = "in:inbox",
        max_results: int = LATEST_INBOX_LIMIT,
    ) -> Generator[EmailRecord, None, None]:
        """
        Inspect at most the latest 100 inbox emails and yield EmailRecord objects
        for those that carry a List-Unsubscribe HTTP(S) URL.

        Messages are fetched in batches of BATCH_SIZE to minimise HTTP round
        trips and keep quota consumption predictable.
        """
        limit = min(max_results or LATEST_INBOX_LIMIT, LATEST_INBOX_LIMIT)

        # --- Fetch the latest `limit` message stubs (id + threadId only) ---
        try:
            t0 = time.monotonic()
            resp = _call_with_backoff(
                lambda: self._service.users().messages().list(
                    userId="me",
                    q=query,
                    maxResults=limit,
                ).execute(),
                description=f"messages.list (latest {limit})",
            )
            _pace(QUOTA_UNITS_PER_LIST, time.monotonic() - t0)
        except HttpError as exc:
            logger.error("Gmail API list error: %s", exc)
            return

        stubs = resp.get("messages", [])
        if not stubs:
            logger.info("No inbox messages found.")
            return

        ids = [s["id"] for s in stubs[:limit]]
        logger.info(
            "Inspecting latest %d inbox messages (hard cap: %d) for List-Unsubscribe headers.",
            len(ids), LATEST_INBOX_LIMIT,
        )

        yielded = 0
        for chunk_start in range(0, len(ids), BATCH_SIZE):
            chunk = ids[chunk_start: chunk_start + BATCH_SIZE]

            try:
                records = _batch_fetch(self._service, chunk)
            except HttpError as exc:
                logger.error(
                    "Batch fetch failed for chunk [%d:%d]: %s",
                    chunk_start, chunk_start + len(chunk), exc,
                )
                continue

            for record in records:
                yielded += 1
                yield record

            logger.info(
                "  Chunk [%d:%d] → %d unsubscribable emails found (total so far: %d).",
                chunk_start, chunk_start + len(chunk), len(records), yielded,
            )
