"""
main.py
-------
Orchestrator for the Gmail Unsubscribe Tool.

Ties together:
  - GmailClient     → discovers emails with List-Unsubscribe headers
  - StateManager    → ensures each URL is only visited once (idempotency)
  - UnsubscribeBrowser → visits URLs using async Playwright
  - CsvLogger       → records results to subscription_log.csv

Run:
  python main.py [--max-emails N] [--headed] [--dry-run]
"""

import argparse
import gmail_client as _gmail_module
import asyncio
import logging
import logging.handlers
import os
import sys
from datetime import datetime, timezone

from browser_automation import UnsubscribeBrowser, VisitResult, VisitStatus
from csv_logger import CsvLogger
from gmail_client import EmailRecord, GmailClient
from state_manager import StateManager

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

LOGS_DIR = "logs"


class _FlushingFileHandler(logging.FileHandler):
    """
    A FileHandler that calls flush() after every emit so that log lines are
    written to disk immediately.  This makes `tail -f` work in real-time and
    ensures no lines are lost if the process is killed mid-run.
    """

    def emit(self, record: logging.LogRecord) -> None:  # type: ignore[override]
        super().emit(record)
        self.flush()


def _make_log_path() -> str:
    """Return a timestamped log-file path inside the logs/ directory."""
    os.makedirs(LOGS_DIR, exist_ok=True)
    # Use local time for the filename so it matches what the user sees.
    stamp = datetime.now().strftime("%Y-%m-%dT%H%M%S")
    return os.path.join(LOGS_DIR, f"run_{stamp}.log")


def _configure_logging(verbose: bool = False) -> tuple[str, logging.Logger]:
    """
    Configure root-level logging to both stdout and a timestamped log file.

    Returns:
        (log_path, root_logger) so the caller can print the filename to the user.
    """
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s  %(levelname)-8s  %(name)s  %(message)s"
    datefmt = "%Y-%m-%dT%H:%M:%S"

    log_path = _make_log_path()

    # Console handler — stdout, line-buffered by default on most platforms.
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(logging.Formatter(fmt, datefmt=datefmt))

    # File handler — custom subclass that flushes after every line.
    file_handler = _FlushingFileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(fmt, datefmt=datefmt))

    logging.basicConfig(level=level, handlers=[console_handler, file_handler])

    return log_path


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# CLI argument parsing
# ---------------------------------------------------------------------------


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automate Gmail unsubscribing via List-Unsubscribe headers (latest 100 inbox emails).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        default=False,
        help="Run the browser in headed (visible) mode — useful for debugging.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Discover URLs but do NOT visit them or update state/log files.",
    )
    parser.add_argument(
        "--yes", "-y",
        action="store_true",
        default=False,
        help="Skip interactive confirmation prompts and unsubscribe automatically.",
    )
    parser.add_argument(
        "--quota-rate",
        type=float,
        default=_gmail_module.MAX_UNITS_PER_SECOND,
        metavar="UNITS",
        help=(
            "Gmail API quota units allowed per second. "
            "Default %(default)s (targets 60%% of the 6,000/min per-user cap). "
            "Lower this if you still see 403 rate-limit errors."
        ),
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        default=False,
        help="Enable DEBUG-level logging.",
    )
    parser.add_argument(
        "--delay-min",
        type=float,
        default=3.0,
        metavar="SECS",
        help="Minimum random delay (seconds) between browser requests.",
    )
    parser.add_argument(
        "--delay-max",
        type=float,
        default=7.0,
        metavar="SECS",
        help="Maximum random delay (seconds) between browser requests.",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Core async pipeline
# ---------------------------------------------------------------------------


def _prompt_unsubscribe_decision(
    idx: int,
    total: int,
    url: str,
    record: EmailRecord,
) -> str:
    """
    Ask the user whether to issue an unsubscribe request for *record*.
    Returns one of: 'y' (yes), 'n' (skip), 'a' (yes to all remaining), 'q' (quit).
    """
    print()
    print(f"[{idx}/{total}] Unsubscribe candidate:")
    print(f"  Sender : {record.sender}")
    print(f"  Subject: {record.subject}")
    print(f"  URL    : {url}")

    while True:
        try:
            choice = input(
                "  Unsubscribe? [y]es / [n]o (skip & don't ask again) / [a]ll / [q]uit [n]: "
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return "q"

        if choice in ("", "n", "no"):
            return "n"
        if choice in ("y", "yes"):
            return "y"
        if choice in ("a", "all"):
            return "a"
        if choice in ("q", "quit"):
            return "q"
        print("  Please enter 'y', 'n', 'a', or 'q'.")


async def run_pipeline(
    gmail: GmailClient,
    state: StateManager,
    csv_log: CsvLogger,
    args: argparse.Namespace,
) -> None:
    """
    Main async pipeline:
      1. Iterate emails from Gmail.
      2. For each unsubscribe URL, skip if already processed.
      3. Prompt user (unless --yes) and visit new URLs with Playwright.
      4. Record results to state manager and CSV log.
    """
    stats = {
        "found": 0,
        "skipped": 0,
        "user_skipped": 0,
        "visited": 0,
        "success": 0,
        "timeout": 0,
        "error": 0,
    }

    # Collect all NEW (unprocessed) URL → record mappings first so we can
    # open a single browser session for the whole batch.
    pending: list[tuple[str, EmailRecord]] = []
    seen_senders: set[str] = set()
    seen_url_hashes: set[str] = set()

    logger.info(
        "=== Phase 1: Searching latest %d inbox emails for unsubscribe URLs ===",
        _gmail_module.LATEST_INBOX_LIMIT,
    )

    for record in gmail.iter_unsubscribe_emails():
        norm_sender = StateManager.normalize_sender(record.sender)
        for url in record.http_urls:
            stats["found"] += 1
            url_hash = StateManager.hash_url(url)
            sender_status = state.get_sender_status(record.sender)

            if sender_status is not None or (
                norm_sender and norm_sender in seen_senders
            ):
                if sender_status == "USER_SKIPPED":
                    reason = "Skipped by user"
                    logger.info(
                        "SKIP (previously skipped by user): %s — %s",
                        norm_sender or record.sender, url,
                    )
                else:
                    reason = "Sender already unsubscribed"
                    logger.info(
                        "SKIP (sender already unsubscribed): %s — %s",
                        norm_sender or record.sender, url,
                    )
                stats["skipped"] += 1
                if not args.dry_run:
                    csv_log.append(
                        sender=record.sender,
                        subject=record.subject,
                        url=url,
                        status="SKIPPED",
                        detail=reason,
                    )
            elif state.is_processed(url) or url_hash in seen_url_hashes:
                logger.info("SKIP (already processed): %s", url)
                stats["skipped"] += 1
                # Still log to CSV so the skip is visible in the report.
                if not args.dry_run:
                    csv_log.append(
                        sender=record.sender,
                        subject=record.subject,
                        url=url,
                        status="SKIPPED",
                        detail="Already processed",
                    )
            else:
                pending.append((url, record))
                seen_url_hashes.add(url_hash)
                if norm_sender:
                    seen_senders.add(norm_sender)

    logger.info(
        "Phase 1 complete. %d URLs found, %d already processed, %d to visit.",
        stats["found"], stats["skipped"], len(pending),
    )

    if not pending:
        logger.info("Nothing new to unsubscribe from. All done!")
        return

    if args.dry_run:
        logger.info("[DRY RUN] Would visit %d URLs — exiting without visiting.", len(pending))
        for url, record in pending:
            logger.info("  → %s  (%s)", url, record.sender)
        return

    logger.info("=== Phase 2: Visiting unsubscribe URLs with Playwright ===")

    auto_approve = args.yes
    session_skipped_senders: set[str] = set()
    session_skipped_urls: set[str] = set()

    async with UnsubscribeBrowser(
        headless=not args.headed,
        delay_min=args.delay_min,
        delay_max=args.delay_max,
    ) as browser:

        for idx, (url, record) in enumerate(pending, start=1):
            norm_sender = StateManager.normalize_sender(record.sender)
            url_hash = StateManager.hash_url(url)

            if url_hash in session_skipped_urls or (
                norm_sender and norm_sender in session_skipped_senders
            ):
                stats["user_skipped"] += 1
                continue

            if not auto_approve:
                decision = await asyncio.to_thread(
                    _prompt_unsubscribe_decision, idx, len(pending), url, record
                )
                if decision == "q":
                    logger.info("Stopped by user at [%d/%d].", idx, len(pending))
                    break
                if decision == "n":
                    logger.info(
                        "USER SKIP (won't ask again): %s — %s",
                        norm_sender or record.sender, url,
                    )
                    session_skipped_urls.add(url_hash)
                    if norm_sender:
                        session_skipped_senders.add(norm_sender)
                    state.mark_processed(url, "USER_SKIPPED", sender=record.sender)
                    csv_log.append(
                        sender=record.sender,
                        subject=record.subject,
                        url=url,
                        status="USER_SKIPPED",
                        detail="Skipped by user",
                    )
                    stats["user_skipped"] += 1
                    continue
                if decision == "a":
                    auto_approve = True

            logger.info("[%d/%d] Visiting: %s", idx, len(pending), url)
            stats["visited"] += 1

            result: VisitResult = await browser.visit(url)

            # Map VisitStatus enum to a CSV-friendly string.
            status_str = result.status.name  # e.g. "SUCCESS", "TIMEOUT", "ERROR"

            # Update the idempotency store immediately so a crash mid-batch
            # doesn't re-visit already-processed URLs on the next run.
            state.mark_processed(url, status_str, sender=record.sender)

            # Append to CSV log.
            csv_log.append(
                sender=record.sender,
                subject=record.subject,
                url=url,
                status=status_str,
                detail=result.detail,
            )

            # Update stats.
            if result.status == VisitStatus.SUCCESS:
                stats["success"] += 1
            elif result.status == VisitStatus.TIMEOUT:
                stats["timeout"] += 1
            else:
                stats["error"] += 1

    # Print a summary table.
    logger.info("=== Run Summary ===")
    logger.info("  URLs found total : %d", stats["found"])
    logger.info("  Skipped (dup)    : %d", stats["skipped"])
    logger.info("  Skipped (user)   : %d", stats["user_skipped"])
    logger.info("  Visited          : %d", stats["visited"])
    logger.info("    ✓ Success      : %d", stats["success"])
    logger.info("    ⏱ Timeout      : %d", stats["timeout"])
    logger.info("    ✗ Error        : %d", stats["error"])
    logger.info("Results written to subscription_log.csv")
    logger.info("State written to processed_list.json")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    args = _parse_args()
    log_path = _configure_logging(verbose=args.verbose)

    logger.info("Gmail Unsubscribe Tool starting…")
    logger.info("Logging to: %s", os.path.abspath(log_path))

    # Apply CLI overrides to the gmail_client module-level constants BEFORE
    # constructing GmailClient so the token-bucket picks up the new values.
    _gmail_module.MAX_UNITS_PER_SECOND = args.quota_rate

    logger.info(
        "Rate-limit config: %.0f units/sec → %.0f msgs/min target.",
        args.quota_rate,
        (args.quota_rate / _gmail_module.QUOTA_UNITS_PER_GET) * 60,
    )

    # Instantiate the shared service objects.
    gmail = GmailClient()
    state = StateManager()
    csv_log = CsvLogger()

    # Hand off to the async pipeline.
    asyncio.run(run_pipeline(gmail, state, csv_log, args))

    logger.info("Done. Full log saved to: %s", os.path.abspath(log_path))


if __name__ == "__main__":
    main()
