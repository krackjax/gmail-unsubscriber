"""
state_manager.py
----------------
Idempotency layer: tracks which unsubscribe URLs and senders have already
been processed so they are never visited twice.

Storage format: processed_list.json
  {
    "urls": {
      "https://example.com/unsub?id=abc": {
        "first_seen": "2024-01-15T10:30:00+00:00",
        "status": "SUCCESS",
        "url_hash": "<sha256>",
        "sender": "newsletter@example.com"
      }
    },
    "senders": {
      "newsletter@example.com": {
        "first_seen": "2024-01-15T10:30:00+00:00",
        "status": "SUCCESS",
        "url": "https://example.com/unsub?id=abc"
      }
    }
  }
"""

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from email.utils import parseaddr

logger = logging.getLogger(__name__)

DEFAULT_STATE_FILE = "processed_list.json"


class StateManager:
    """
    Manages a JSON file that tracks all previously processed unsubscribe URLs
    and unsubscribed senders.

    Thread-safety: not required here — the script is single-process.
    The file is loaded once at startup and flushed after every write so
    that a mid-run crash does not lose progress.
    """

    def __init__(self, path: str = DEFAULT_STATE_FILE) -> None:
        self._path = path
        self._data: dict[str, dict[str, dict]] = self._load()
        self._url_hashes: set[str] = self._build_url_hashes()

    # ------------------------------------------------------------------
    # Normalization / hashing helpers
    # ------------------------------------------------------------------

    @staticmethod
    def normalize_sender(sender: str) -> str:
        """Extract and lowercase the email address from a From header."""
        _, addr = parseaddr(sender or "")
        normalized = addr.strip().lower() if addr else (sender or "").strip().lower()
        return normalized

    @staticmethod
    def hash_url(url: str) -> str:
        """Return a deterministic SHA-256 hex digest for *url*."""
        return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _load(self) -> dict[str, dict[str, dict]]:
        """Load state from disk, migrating legacy flat format if needed."""
        if os.path.exists(self._path):
            try:
                with open(self._path, encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    if "urls" in raw and "senders" in raw:
                        data = {
                            "urls": raw.get("urls", {}),
                            "senders": raw.get("senders", {}),
                        }
                    else:
                        # Legacy flat {url: {first_seen, status}} format.
                        data = {"urls": raw, "senders": {}}
                    logger.info(
                        "Loaded %d processed URLs and %d unsubscribed senders from %s",
                        len(data["urls"]),
                        len(data["senders"]),
                        self._path,
                    )
                    return data
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning(
                    "Could not read state file %s (%s) — starting fresh.",
                    self._path, exc,
                )
        return {"urls": {}, "senders": {}}

    def _build_url_hashes(self) -> set[str]:
        """Index SHA-256 hashes of all known URLs for fast lookup."""
        hashes: set[str] = set()
        for url, meta in self._data["urls"].items():
            if isinstance(meta, dict) and meta.get("url_hash"):
                hashes.add(meta["url_hash"])
            hashes.add(self.hash_url(url))
        return hashes

    def _flush(self) -> None:
        """Persist the current in-memory state to disk."""
        try:
            with open(self._path, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2, ensure_ascii=False)
        except OSError as exc:
            logger.error("Failed to write state file %s: %s", self._path, exc)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def is_processed(self, url: str) -> bool:
        """Return True if *url* has already been visited (string or hash match)."""
        return url in self._data["urls"] or self.hash_url(url) in self._url_hashes

    def get_sender_status(self, sender: str) -> str | None:
        """Return the recorded status for *sender* if processed/skipped, else None."""
        norm = self.normalize_sender(sender)
        if not norm:
            return None
        entry = self._data["senders"].get(norm)
        if isinstance(entry, dict):
            return entry.get("status")
        return None

    def is_sender_processed(self, sender: str) -> bool:
        """Return True if *sender* has already been unsubscribed from or skipped by user."""
        return self.get_sender_status(sender) is not None

    def mark_processed(self, url: str, status: str, sender: str = "") -> None:
        """
        Record *url* as processed with the given *status* string.
        When *status* is "SUCCESS" or "USER_SKIPPED" and *sender* is provided,
        also records the normalized sender so future emails from that sender
        are skipped without asking again.
        Writes the updated state to disk immediately.
        """
        now = datetime.now(tz=timezone.utc).isoformat()
        url_hash = self.hash_url(url)
        norm_sender = self.normalize_sender(sender)

        entry: dict[str, str] = {
            "first_seen": now,
            "status": status,
            "url_hash": url_hash,
        }
        if norm_sender:
            entry["sender"] = norm_sender

        self._data["urls"][url] = entry
        self._url_hashes.add(url_hash)

        if status in {"SUCCESS", "USER_SKIPPED"} and norm_sender:
            self._data["senders"][norm_sender] = {
                "first_seen": now,
                "status": status,
                "url": url,
            }

        self._flush()

    @property
    def processed_count(self) -> int:
        """Total number of URLs that have been recorded."""
        return len(self._data["urls"])

    @property
    def unsubscribed_sender_count(self) -> int:
        """Total number of senders that have been successfully unsubscribed from."""
        return len(self._data["senders"])

    def all_processed_urls(self) -> set[str]:
        """Return a copy of all processed URLs."""
        return set(self._data["urls"].keys())
