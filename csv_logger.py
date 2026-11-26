"""
csv_logger.py
-------------
Appends structured results to subscription_log.csv.

Columns:
  Date      - ISO-8601 timestamp (UTC)
  Sender    - From: header of the original email
  Subject   - Subject: header of the original email
  URL       - The unsubscribe URL that was visited
  Status    - SUCCESS | TIMEOUT | ERROR | SKIPPED
  Detail    - HTTP status code or error message
"""

import csv
import logging
import os
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DEFAULT_LOG_FILE = "subscription_log.csv"

_FIELDNAMES = ["Date", "Sender", "Subject", "URL", "Status", "Detail"]


class CsvLogger:
    """
    Append-only CSV logger for unsubscribe results.

    The file and header row are created automatically on first use.
    Subsequent runs append rows without touching the header.
    """

    def __init__(self, path: str = DEFAULT_LOG_FILE) -> None:
        self._path = path
        self._ensure_header()

    def _ensure_header(self) -> None:
        """Write the header row if the file doesn't exist yet."""
        if not os.path.exists(self._path):
            try:
                with open(self._path, "w", newline="", encoding="utf-8") as fh:
                    writer = csv.DictWriter(fh, fieldnames=_FIELDNAMES)
                    writer.writeheader()
                logger.info("Created log file: %s", self._path)
            except OSError as exc:
                logger.error("Could not create log file %s: %s", self._path, exc)

    def append(
        self,
        *,
        sender: str,
        subject: str,
        url: str,
        status: str,
        detail: str = "",
    ) -> None:
        """
        Append a single result row to the CSV file.

        Args:
            sender:  Email From: header value.
            subject: Email Subject: header value.
            url:     Unsubscribe URL that was (or would have been) visited.
            status:  One of SUCCESS, TIMEOUT, ERROR, SKIPPED.
            detail:  Optional extra context (HTTP status code, error message).
        """
        row = {
            "Date": datetime.now(tz=timezone.utc).isoformat(),
            "Sender": sender,
            "Subject": subject,
            "URL": url,
            "Status": status,
            "Detail": detail,
        }
        try:
            with open(self._path, "a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=_FIELDNAMES)
                writer.writerow(row)
        except OSError as exc:
            logger.error("Failed to write to log file %s: %s", self._path, exc)
