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

# Path to the CSV listing files to upload (see README for required columns).
CSV_PATH = BASE_DIR / "your_files_list.csv"

# Root directory containing the files referenced by `File Name` in the CSV.
# build_file_index walks this tree recursively, so files can live in nested
# subfolders — only the basename has to match the CSV.
FILES_DIR = BASE_DIR / "your_files_directory"

# Optional extra directories to also include in the file index. Useful when
# some files live outside FILES_DIR (e.g. a separate ~/Downloads folder).
# Leave as an empty list if you don't need it.
EXTRA_FILES_DIRS: list[Path] = [
    # Path.home() / "Downloads" / "some_extra_folder",
]

API_URL = "https://portal-api.magnatech.io/api/v2/external/sources/upload/sme/file"

MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024  # 100 MB

PROGRESS_FILE = BASE_DIR / "upload_progress.json"
LOG_FILE = BASE_DIR / "upload_trial_log.txt"

# API allows 5 requests per 60-second window.
BATCH_SIZE = 5
BATCH_DELAY_SECONDS = 65


# ── Logging ───────────────────────────────────────────────────────────────────

def setup_logging() -> logging.Logger:
    logger = logging.getLogger("uploader")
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


# ── File index ────────────────────────────────────────────────────────────────

def build_file_index(base_dir: Path, extra_dirs: list[Path] | None = None) -> dict[str, Path]:
    """Walk the files directory and return a {filename: absolute_path} map."""
    index = {path.name: path for path in base_dir.rglob("*") if path.is_file()}
    for d in (extra_dirs or []):
        for path in d.rglob("*"):
            if path.is_file():
                index[path.name] = path
    return index


# ── CSV parsing ───────────────────────────────────────────────────────────────

def parse_tags(raw: str) -> list[str]:
    """Split a raw tags string into a clean list, dropping dashes and blanks."""
    parts = re.split(r"[,;\n]+", raw)
    return [t.strip() for t in parts if t.strip() and t.strip() != "-"]


def load_upload_queue(csv_path: Path, file_index: dict[str, Path]) -> list[dict]:
    """
    Parse the CSV and return the final list of records to upload.

    Filtering rules:
      1. Skip rows with no File Name.
      2. Skip rows whose file is not found on disk.
      3. For duplicate (sme_id, file_name) pairs, keep only the first row.
    """
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    seen: set[tuple] = set()
    queue: list[dict] = []

    for row in rows:
        file_name = row["File Name"].strip()
        sme_id_raw = row["SME ID"].strip()

        if not file_name:
            continue

        if file_name not in file_index:
            continue

        key = (sme_id_raw, file_name)
        if key in seen:
            continue
        seen.add(key)

        queue.append(
            {
                "sme_id": int(sme_id_raw),
                "document_name": row["Document Name"].strip(),
                "file_name": file_name,
                "file_path": file_index[file_name],
                "description": row.get("Document Description", "").strip() or None,
                "tags": parse_tags(row["Tags"]),
            }
        )

    return queue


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
    return f"{item['sme_id']}:{item['file_name']}"


# ── API upload ────────────────────────────────────────────────────────────────

def upload_file(
    session: requests.Session,
    item: dict,
    api_key: str,
    logger: logging.Logger,
) -> dict:
    """
    Upload a single file to the API.
    Returns a result dict with status, source_id, and error fields.
    """
    label = f"SME {item['sme_id']} | {item['file_name']}"

    file_size = item["file_path"].stat().st_size
    if file_size > MAX_FILE_SIZE_BYTES:
        size_mb = file_size / (1024 * 1024)
        logger.warning(f"SKIPPED  {label}  →  file size {size_mb:.2f} MB exceeds 100 MB limit")
        return {"status": "skipped", "source_id": None, "error": f"File size {size_mb:.2f} MB exceeds 100 MB limit"}

    form_data: dict = {"sme_id": str(item["sme_id"])}

    if item["description"]:
        form_data["description"] = item["description"]

    try:
        with open(item["file_path"], "rb") as file_obj:
            files_payload = [("file", (item["file_name"], file_obj, "application/octet-stream"))]
            for tag in item["tags"]:
                files_payload.append(("tags[]", (None, tag)))

            response = session.post(
                API_URL,
                headers={"x-external-vulcan-api-key": api_key},
                data=form_data,
                files=files_payload,
                timeout=600,
            )

        if response.status_code == 200:
            source_id = response.json().get("data", {}).get("source", {}).get("id")
            logger.info(f"SUCCESS  {label}  →  source_id: {source_id}")
            return {"status": "success", "source_id": source_id, "error": None}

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

    logger.info("Building file index from disk...")
    file_index = build_file_index(FILES_DIR, EXTRA_FILES_DIRS)
    logger.info(f"Found {len(file_index)} files on disk.")

    logger.info("Loading upload queue from CSV...")
    queue = load_upload_queue(CSV_PATH, file_index)
    logger.info(f"Upload queue: {len(queue)} records.")

    progress = load_progress(PROGRESS_FILE)

    pending = [item for item in queue if progress.get(progress_key(item), {}).get("status") != "success"]
    already_done = len(queue) - len(pending)

    if already_done:
        logger.info(f"Skipping {already_done} already-uploaded records.")

    if not pending:
        logger.info("Nothing to upload. All records are already complete.")
        return

    total_batches = (len(pending) + BATCH_SIZE - 1) // BATCH_SIZE
    estimated_minutes = (total_batches * BATCH_DELAY_SECONDS) / 60
    logger.info(f"Pending uploads: {len(pending)} records across {total_batches} batches.")
    logger.info(f"Estimated total time: ~{estimated_minutes:.0f} minutes.")

    results = {"success": 0, "failed": 0, "skipped": 0}

    with requests.Session() as session:
        for batch_num, batch_start in enumerate(range(0, len(pending), BATCH_SIZE), start=1):
            batch = pending[batch_start : batch_start + BATCH_SIZE]

            logger.info(f"── Batch {batch_num}/{total_batches} ({len(batch)} uploads) ──")

            for item in batch:
                result = upload_file(session, item, api_key, logger)

                progress[progress_key(item)] = {
                    **result,
                    "document_name": item["document_name"],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                save_progress(PROGRESS_FILE, progress)
                results[result["status"]] = results.get(result["status"], 0) + 1

            if batch_num < total_batches:
                logger.info(f"Rate limit pause: waiting {BATCH_DELAY_SECONDS}s before next batch...")
                time.sleep(BATCH_DELAY_SECONDS)

    logger.info("── Upload complete ──────────────────────────────────────────")
    logger.info(f"  Successful : {results['success']}")
    logger.info(f"  Skipped    : {results['skipped']}  (file size > 100 MB)")
    logger.info(f"  Failed     : {results['failed']}")
    logger.info(f"  Progress   : {PROGRESS_FILE}")
    logger.info(f"  Log        : {LOG_FILE}")


if __name__ == "__main__":
    main()
