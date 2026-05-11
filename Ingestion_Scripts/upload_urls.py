import csv
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

# ── Configuration ─────────────────────────────────────────────────────────────

BASE_DIR = Path(__file__).parent

# Path to the CSV listing URLs to upload (see README for required columns).
CSV_PATH = BASE_DIR / "your_urls_list.csv"

API_URL = "https://portal-api.magnatech.io/api/v2/external/sources/upload/sme/url"

PROGRESS_FILE = BASE_DIR / "upload_urls_progress.json"
LOG_FILE = BASE_DIR / "upload_urls_log.txt"

# 5 requests per 60-second window.
BATCH_SIZE = 5
BATCH_DELAY_SECONDS = 65


# ── Logging ───────────────────────────────────────────────────────────────────

def setup_logging() -> logging.Logger:
    logger = logging.getLogger("url_uploader")
    logger.setLevel(logging.DEBUG)

    formatter = logging.Formatter(
        fmt="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(formatter)

    file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)

    logger.addHandler(console)
    logger.addHandler(file_handler)
    return logger


# ── CSV parsing ───────────────────────────────────────────────────────────────

def parse_tags(raw: str) -> list[str]:
    """Split on ; or , (mixed usage in CSV), strip whitespace, drop empty strings."""
    parts = re.split(r"[,;\n]+", raw)
    return [t.strip() for t in parts if t.strip() and t.strip() != "-"]


def load_upload_queue(csv_path: Path) -> list[dict]:
    """
    Parse the CSV and return the final list of records to upload.

    Filtering rules:
      1. Skip rows with no URL.
      2. Skip rows with no SME ID.
      3. For duplicate (sme_id, url) pairs, keep only the first row.
    """
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    seen: set[tuple] = set()
    queue: list[dict] = []
    skipped_no_url = 0
    skipped_no_sme_id = 0
    skipped_duplicate = 0

    for row in rows:
        url = row.get("URL", "").strip()
        sme_id_raw = row.get("SME ID", "").strip()

        if not url:
            skipped_no_url += 1
            continue

        if not sme_id_raw:
            skipped_no_sme_id += 1
            continue

        key = (sme_id_raw, url)
        if key in seen:
            skipped_duplicate += 1
            continue
        seen.add(key)

        title = row.get("Link Name", "").strip() or None
        description = row.get("Description", "").strip() or None
        tags = parse_tags(row.get("Tags", ""))

        queue.append(
            {
                "sme_id": int(sme_id_raw),
                "url": url,
                "title": title,
                "description": description,
                "tags": tags,
            }
        )

    return queue, {
        "skipped_no_url": skipped_no_url,
        "skipped_no_sme_id": skipped_no_sme_id,
        "skipped_duplicate": skipped_duplicate,
    }


# ── Progress tracking ─────────────────────────────────────────────────────────

def load_progress(progress_file: Path) -> dict:
    if progress_file.exists():
        with open(progress_file, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_progress(progress_file: Path, progress: dict) -> None:
    with open(progress_file, "w", encoding="utf-8") as f:
        json.dump(progress, f, indent=2)


def progress_key(item: dict) -> str:
    return f"{item['sme_id']}:{item['url']}"


# ── API upload ────────────────────────────────────────────────────────────────

def upload_url(
    session: requests.Session,
    item: dict,
    api_key: str,
    logger: logging.Logger,
) -> dict:
    """
    Upload a single URL to the API.
    Returns a result dict with status, source_id, and error fields.
    """
    label = f"SME {item['sme_id']} | {item['url']}"

    payload: dict = {
        "sme_id": item["sme_id"],
        "url": item["url"],
    }

    if item["title"]:
        payload["title"] = item["title"]

    if item["description"]:
        payload["description"] = item["description"]

    if item["tags"]:
        payload["tags"] = item["tags"]

    while True:
        try:
            response = session.post(
                API_URL,
                headers={
                    "x-external-vulcan-api-key": api_key,
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=60,
            )

            if response.status_code == 200:
                source_id = response.json().get("data", {}).get("source", {}).get("id")
                logger.info(f"SUCCESS  {label}  →  source_id: {source_id}")
                return {"status": "success", "source_id": source_id, "error": None}

            if response.status_code == 429:
                body = response.json()
                retry_after = body.get("retry_after", 60)
                reset_time = body.get("reset_time", "")
                logger.warning(
                    f"RATE LIMITED  {label}  →  retry_after={retry_after}s  reset_time={reset_time}"
                )
                time.sleep(retry_after)
                continue

            error_msg = f"HTTP {response.status_code}: {response.text[:200]}"
            logger.error(f"FAILED   {label}  →  {error_msg}")
            return {"status": "failed", "source_id": None, "error": error_msg}

        except Exception as exc:
            error_msg = str(exc)
            logger.error(f"ERROR    {label}  →  {error_msg}")
            return {"status": "failed", "source_id": None, "error": error_msg}


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    logger = setup_logging()

    api_key = os.environ.get("VULCAN_API_KEY", "").strip()
    if not api_key:
        logger.error("VULCAN_API_KEY environment variable is not set.")
        sys.exit(1)

    logger.info("Loading upload queue from CSV...")
    queue, skip_summary = load_upload_queue(CSV_PATH)
    logger.info(f"Upload queue: {len(queue)} records.")

    if skip_summary["skipped_no_url"]:
        logger.info(f"  Skipped (no URL)      : {skip_summary['skipped_no_url']}")
    if skip_summary["skipped_no_sme_id"]:
        logger.warning(f"  Skipped (no SME ID)   : {skip_summary['skipped_no_sme_id']}  ← SME ID column missing/empty for these rows")
    if skip_summary["skipped_duplicate"]:
        logger.info(f"  Skipped (duplicate)   : {skip_summary['skipped_duplicate']}")

    if not queue:
        logger.info("No records to upload.")
        return

    progress = load_progress(PROGRESS_FILE)

    pending = [item for item in queue if progress.get(progress_key(item), {}).get("status") != "success"]
    already_done = len(queue) - len(pending)

    if already_done:
        logger.info(f"Skipping {already_done} already-uploaded records.")

    if not pending:
        logger.info("Nothing to upload. All records are already complete.")
        return

    total_batches = (len(pending) + BATCH_SIZE - 1) // BATCH_SIZE
    logger.info(f"Pending uploads: {len(pending)} records across {total_batches} batches.")

    results = {"success": 0, "failed": 0}

    with requests.Session() as session:
        for batch_num, batch_start in enumerate(range(0, len(pending), BATCH_SIZE), start=1):
            batch = pending[batch_start : batch_start + BATCH_SIZE]

            logger.info(f"── Batch {batch_num}/{total_batches} ({len(batch)} uploads) ──")

            for item in batch:
                result = upload_url(session, item, api_key, logger)

                progress[progress_key(item)] = {
                    **result,
                    "title": item["title"],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                save_progress(PROGRESS_FILE, progress)
                results[result["status"]] = results.get(result["status"], 0) + 1

            if batch_num < total_batches:
                logger.info(f"Rate limit pause: waiting {BATCH_DELAY_SECONDS}s before next batch...")
                time.sleep(BATCH_DELAY_SECONDS)

    logger.info("── Upload complete ──────────────────────────────────────────")
    logger.info(f"  Successful : {results['success']}")
    logger.info(f"  Failed     : {results['failed']}")
    logger.info(f"  Progress   : {PROGRESS_FILE}")
    logger.info(f"  Log        : {LOG_FILE}")


if __name__ == "__main__":
    main()
