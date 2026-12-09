
"""
historical_soldout.py

Historical Soldout collection:
1. December 2026 first (1st through yesterday).
2. After December is successfully collected and uploaded, backfill July-November 2026.
3. One CSV per month in the configured Google Drive folder.
4. COCO stores only.
5. Duplicate-safe: existing monthly CSV records are retained and merged.

Required GitHub Actions secrets:
    API_KEY
    SECRET_KEY
    GOOGLE_TOKEN_JSON

Dependencies:
    requests
    PyJWT
    gspread
    google-auth
    google-api-python-client
    google-auth-httplib2
"""

import os
import io
import csv
import json
import time
import hashlib
import logging
import calendar
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from zoneinfo import ZoneInfo
from typing import Any

import jwt
import requests
import gspread

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request as GoogleAuthRequest
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload


# ============================================================
# CONFIGURATION
# ============================================================

API_URL = "https://api.ristaapps.com/v1/items/soldout/history"

SPREADSHEET_ID = "19z6KkVBFoLC33_wcNqVhDLyQEC2dDQ8YQE0gE38BhVg"
HELP_SHEET_NAME = "Help Sheet"

DRIVE_FOLDER_ID = "14PS2S_0VXoyjbsR00jFh9-wNuD5a00WL"

TIMEZONE = ZoneInfo("Asia/Kolkata")

# Six-month reporting window: July to December 2026.
TARGET_YEAR = 2026
TARGET_MONTH = 12

# December is collected first. The remaining months are then
# collected in chronological order.
BACKFILL_MONTHS = [7, 8, 9, 10, 11]

MAX_WORKERS = 5
REQUEST_TIMEOUT = (20, 90)
MAX_RETRIES = 5

# Google OAuth scopes. The GOOGLE_TOKEN_JSON OAuth token must
# have been authorized with these scopes.
GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive",
]

# Mapping fields added to each API record.
MAPPING_FIELDS = [
    "branchCode",
    "Store Name",
    "Ownership",
    "AM/RM Name/Email",
    "CC Mail",
    "Region",
]

BASE_FIELDS = [
    "eventBusinessDay",
    "branchCode",
    "Store Name",
    "Ownership",
    "AM/RM Name/Email",
    "CC Mail",
    "Region",
    "Raw_JSON",
    "record_hash",
]


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

log = logging.getLogger("historical_soldout")


# ============================================================
# ENVIRONMENT VARIABLES
# ============================================================

API_KEY = os.environ.get("API_KEY", "").strip()
SECRET_KEY = os.environ.get("SECRET_KEY", "").strip()
GOOGLE_TOKEN_JSON = os.environ.get("GOOGLE_TOKEN_JSON", "").strip()


def validate_environment():
    missing = []

    if not API_KEY:
        missing.append("API_KEY")

    if not SECRET_KEY:
        missing.append("SECRET_KEY")

    if not GOOGLE_TOKEN_JSON:
        missing.append("GOOGLE_TOKEN_JSON")

    if missing:
        raise RuntimeError(
            "Missing GitHub Actions secrets: " + ", ".join(missing)
        )


# ============================================================
# GOOGLE AUTHENTICATION
# ============================================================

def get_google_credentials():
    """
    GOOGLE_TOKEN_JSON should contain the OAuth authorized-user
    token JSON, including refresh_token, client_id and client_secret.
    """

    try:
        token_info = json.loads(GOOGLE_TOKEN_JSON)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "GOOGLE_TOKEN_JSON is not valid JSON. "
            "Store the complete OAuth token JSON as the GitHub secret."
        ) from exc

    credentials = Credentials.from_authorized_user_info(
        token_info,
        scopes=GOOGLE_SCOPES,
    )

    if credentials.expired and credentials.refresh_token:
        log.info("Refreshing Google OAuth token...")
        credentials.refresh(GoogleAuthRequest())

    if not credentials.valid:
        raise RuntimeError(
            "Google credentials are not valid. "
            "Check the OAuth token and its Drive/Sheets permissions."
        )

    return credentials


def get_google_clients():
    credentials = get_google_credentials()

    sheets_client = gspread.authorize(credentials)

    drive_service = build(
        "drive",
        "v3",
        credentials=credentials,
        cache_discovery=False,
    )

    return sheets_client, drive_service


# ============================================================
# HELP SHEET / COCO STORE MAPPING
# ============================================================

def normalize_header(value: Any) -> str:
    return "".join(
        ch.lower()
        for ch in str(value or "").strip()
        if ch.isalnum()
    )


def get_value(row: dict, *possible_names):
    normalized = {
        normalize_header(key): value
        for key, value in row.items()
    }

    for name in possible_names:
        key = normalize_header(name)
        if key in normalized:
            return normalized[key]

    return ""


def load_coco_stores(sheets_client):
    log.info("Reading COCO store mapping from Help Sheet...")

    spreadsheet = sheets_client.open_by_key(SPREADSHEET_ID)
    worksheet = spreadsheet.worksheet(HELP_SHEET_NAME)

    rows = worksheet.get_all_records()

    if not rows:
        raise RuntimeError("Help Sheet has no store mapping rows.")

    stores = {}

    for row in rows:
        branch_code = str(
            get_value(
                row,
                "branchCode",
                "Branch Code",
                "BranchCode",
            )
        ).strip()

        ownership = str(
            get_value(
                row,
                "Ownership",
                "Store Type",
                "Store Ownership",
            )
        ).strip()

        if not branch_code:
            continue

        if ownership.upper() != "COCO":
            continue

        store = {
            "branchCode": branch_code,
            "Store Name": str(
                get_value(row, "Store Name", "Branch Name")
            ).strip(),
            "Ownership": ownership,
            "AM/RM Name/Email": str(
                get_value(row, "AM/RM Name/Email", "AM RM Name Email")
            ).strip(),
            "CC Mail": str(
                get_value(row, "CC Mail", "CC Email")
            ).strip(),
            "Region": str(
                get_value(row, "Region")
            ).strip(),
        }

        stores[branch_code] = store

    if not stores:
        raise RuntimeError(
            "No COCO stores found. Check branchCode and Ownership "
            "columns in the Help Sheet."
        )

    log.info("COCO stores loaded: %s", len(stores))

    return stores


# ============================================================
# RISTA AUTHENTICATION
# ============================================================

def create_r ista_token():
    """
    Generate the Rista JWT using the same HS256 authentication
    approach used by the existing Rista automation.
    """

    payload = {
        "iss": API_KEY,
        "iat": int(time.time()),
    }

    token = jwt.encode(
        payload,
        SECRET_KEY,
        algorithm="HS256",
    )

    if isinstance(token, bytes):
        token = token.decode("utf-8")

    return token


def get_r ista_headers():
    return {
        "x-api-key": API_KEY,
        "x-api-token": create_r ista_token(),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


# ============================================================
# API RESPONSE HANDLING
# ============================================================

def extract_records(payload: Any):
    """
    Supports common Rista response shapes:
      - [...]
      - {"data": [...]}
      - {"items": [...]}
      - {"result": [...]}
      - {"data": {"items": [...]}}
    """

    if isinstance(payload, list):
        return payload

    if not isinstance(payload, dict):
        raise ValueError(
            f"Unexpected API response type: {type(payload).__name__}"
        )

    preferred_keys = [
        "data",
        "items",
        "results",
        "result",
        "records",
        "soldout",
        "soldOut",
    ]

    for key in preferred_keys:
        value = payload.get(key)

        if isinstance(value, list):
            return value

        if isinstance(value, dict):
            try:
                return extract_records(value)
            except ValueError:
                pass

    # Some APIs return a single record as an object.
    record_indicators = {
        "item",
        "itemName",
        "itemId",
        "branch",
        "branchCode",
        "quantity",
        "soldOut",
        "date",
    }

    if any(key in payload for key in record_indicators):
        return [payload]

    raise ValueError(
        "Could not identify the records array in the Rista response. "
        "Response keys: " + ", ".join(map(str, payload.keys()))
    )


# ============================================================
# FETCH ONE BRANCH / BUSINESS DAY
# ============================================================

def fetch_branch_day(branch_code: str, business_day: date):
    """
    Calls the Rista soldout history endpoint for one branch and day.
    """

    params = {
        "branch": branch_code,
        "day": business_day.isoformat(),
    }

    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = requests.get(
                API_URL,
                headers=get_r ista_headers(),
                params=params,
                timeout=REQUEST_TIMEOUT,
            )

            if response.status_code == 429 or response.status_code >= 500:
                raise requests.HTTPError(
                    f"HTTP {response.status_code}: {response.text[:500]}"
                )

            response.raise_for_status()

            try:
                payload = response.json()
            except ValueError as exc:
                raise ValueError(
                    "Rista returned a non-JSON response: "
                    + response.text[:500]
                ) from exc

            records = extract_records(payload)

            output = []

            for record in records:
                if not isinstance(record, dict):
                    record = {"API_Value": record}

                output.append({
                    "branchCode": branch_code,
                    "eventBusinessDay": business_day.isoformat(),
                    "record": record,
                })

            return output

        except Exception as exc:
            last_error = exc

            if attempt < MAX_RETRIES:
                wait_seconds = min(2 ** attempt, 30)

                log.warning(
                    "Retry %s/%s | Branch %s | %s | %s | Waiting %ss",
                    attempt,
                    MAX_RETRIES,
                    branch_code,
                    business_day,
                    exc,
                    wait_seconds,
                )

                time.sleep(wait_seconds)

    raise RuntimeError(
        f"API failed after {MAX_RETRIES} attempts | "
        f"Branch={branch_code} | Day={business_day} | "
        f"Error={last_error}"
    )


# ============================================================
# RECORD NORMALIZATION
# ============================================================

def make_record_hash(branch_code, business_day, api_record):
    canonical = json.dumps(
        {
            "branchCode": branch_code,
            "eventBusinessDay": business_day,
            "record": api_record,
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
        separators=(",", ":"),
    )

    return hashlib.sha256(
        canonical.encode("utf-8")
    ).hexdigest()


def normalize_api_record(
    item,
    store_mapping,
):
    branch_code = str(item["branchCode"]).strip()
    business_day = str(item["eventBusinessDay"])
    api_record = item["record"]

    mapping = store_mapping[branch_code]

    row = {}

    # Preserve all original API fields.
    for key, value in api_record.items():
        if isinstance(value, (dict, list)):
            row[str(key)] = json.dumps(
                value,
                ensure_ascii=False,
                default=str,
            )
        elif value is None:
            row[str(key)] = ""
        else:
            row[str(key)] = value

    # Add requested business date and store mapping.
    row["eventBusinessDay"] = business_day

    for field in MAPPING_FIELDS:
        row[field] = mapping.get(field, "")

    row["Raw_JSON"] = json.dumps(
        api_record,
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )

    row["record_hash"] = make_record_hash(
        branch_code,
        business_day,
        api_record,
    )

    return row


# ============================================================
# MONTH DATE RANGE
# ============================================================

def month_dates(year: int, month: int):
    first_day = date(year, month, 1)

    last_day_number = calendar.monthrange(year, month)[1]
    last_day = date(year, month, last_day_number)

    today = datetime.now(TIMEZONE).date()
    yesterday = today - timedelta(days=1)

    # Never request future dates or today's incomplete data.
    if first_day.year == today.year and first_day.month == today.month:
        last_day = min(last_day, yesterday)

    if last_day < first_day:
        return []

    dates = []
    current = first_day

    while current <= last_day:
        dates.append(current)
        current += timedelta(days=1)

    return dates


# ============================================================
# FETCH A COMPLETE MONTH
# ============================================================

def collect_month(
    year: int,
    month: int,
    store_mapping: dict,
):
    dates = month_dates(year, month)

    if not dates:
        raise RuntimeError(
            f"No completed dates available for {year}-{month:02d}."
        )

    branches = list(store_mapping.keys())

    tasks = [
        (branch_code, business_day)
        for business_day in dates
        for branch_code in branches
    ]

    log.info("=" * 65)
    log.info(
        "START MONTH COLLECTION: %04d-%02d",
        year,
        month,
    )
    log.info("Date range: %s to %s", dates[0], dates[-1])
    log.info("COCO stores: %s", len(branches))
    log.info("API requests planned: %s", len(tasks))
    log.info("=" * 65)

    all_rows = []
    errors = []

    completed = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_map = {
            executor.submit(
                fetch_branch_day,
                branch_code,
                business_day,
            ): (branch_code, business_day)
            for branch_code, business_day in tasks
        }

        for future in as_completed(future_map):
            branch_code, business_day = future_map[future]
            completed += 1

            try:
                result = future.result()

                for item in result:
                    all_rows.append(
                        normalize_api_record(item, store_mapping)
                    )

            except Exception as exc:
                errors.append(
                    f"{branch_code} | {business_day} | {exc}"
                )

            if completed % 100 == 0 or completed == len(tasks):
                log.info(
                    "Progress: %s/%s | Records collected: %s | Errors: %s",
                    completed,
                    len(tasks),
                    len(all_rows),
                    len(errors),
                )

    if errors:
        log.error(
            "Month %04d-%02d failed. %s API requests had errors.",
            year,
            month,
            len(errors),
        )

        for error in errors[:30]:
            log.error("FAILED: %s", error)

        raise RuntimeError(
            f"Month {year}-{month:02d} was not completed. "
            f"{len(errors)} API requests failed. "
            "The next month will not start."
        )

    log.info(
        "Collection successful for %04d-%02d. Records: %s",
        year,
        month,
        len(all_rows),
    )

    return all_rows


# ============================================================
# GOOGLE DRIVE FILE OPERATIONS
# ============================================================

def find_drive_file(drive_service, file_name):
    escaped_name = file_name.replace("'", "\\'")

    query = (
        f"name = '{escaped_name}' "
        f"and '{DRIVE_FOLDER_ID}' in parents "
        "and trashed = false"
    )

    result = drive_service.files().list(
        q=query,
        pageSize=100,
        fields="files(id,name,mimeType,modifiedTime)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()

    files = result.get("files", [])

    if not files:
        return None

    # If an accidental duplicate exists, use the most recently modified.
    files.sort(
        key=lambda item: item.get("modifiedTime", ""),
        reverse=True,
    )

    return files[0]


def download_drive_csv(drive_service, file_id):
    request = drive_service.files().get_media(
        fileId=file_id,
        supportsAllDrives=True,
    )

    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, request)

    done = False

    while not done:
        _, done = downloader.next_chunk()

    buffer.seek(0)

    text_data = buffer.read().decode("utf-8-sig")

    if not text_data.strip():
        return []

    reader = csv.DictReader(io.StringIO(text_data))

    return [
        dict(row)
        for row in reader
    ]


def merge_existing_and_new(existing_rows, new_rows):
    """
    Retain existing data and add only records not already present.
    record_hash is the primary duplicate key.
    """

    merged = []
    seen = set()

    for row in existing_rows + new_rows:
        record_hash = str(row.get("record_hash", "")).strip()

        if not record_hash:
            # Fallback for older CSVs without record_hash.
            fallback = json.dumps(
                row,
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            )
            record_hash = hashlib.sha256(
                fallback.encode("utf-8")
            ).hexdigest()

        if record_hash in seen:
            continue

        seen.add(record_hash)

        row["record_hash"] = record_hash
        merged.append(row)

    return merged


def upload_month_csv(
    drive_service,
    year: int,
    month: int,
    new_rows: list,
):
    file_name = f"Soldout_{year}_{month:02d}.csv"

    log.info("Preparing Drive file: %s", file_name)

    existing_file = find_drive_file(
        drive_service,
        file_name,
    )

    existing_rows = []

    if existing_file:
        log.info(
            "Existing monthly file found. Merging: %s",
            file_name,
        )

        existing_rows = download_drive_csv(
            drive_service,
            existing_file["id"],
        )

    merged_rows = merge_existing_and_new(
        existing_rows,
        new_rows,
    )

    # Keep standard fields first, then append dynamic API fields.
    columns = list(BASE_FIELDS)

    for row in merged_rows:
        for key in row.keys():
            if key not in columns:
                columns.append(key)

    output = io.StringIO(newline="")

    writer = csv.DictWriter(
        output,
        fieldnames=columns,
        extrasaction="ignore",
        lineterminator="\n",
    )

    writer.writeheader()

    for row in merged_rows:
        writer.writerow(row)

    csv_bytes = output.getvalue().encode("utf-8-sig")

    media = MediaIoBaseUpload(
        io.BytesIO(csv_bytes),
        mimetype="text/csv",
        resumable=True,
    )

    metadata = {
        "name": file_name,
        "mimeType": "text/csv",
    }

    if existing_file:
        uploaded = drive_service.files().update(
            fileId=existing_file["id"],
            media_body=media,
            supportsAllDrives=True,
            fields="id,name,size,modifiedTime",
        ).execute()
    else:
        metadata["parents"] = [DRIVE_FOLDER_ID]

        uploaded = drive_service.files().create(
            body=metadata,
            media_body=media,
            supportsAllDrives=True,
            fields="id,name,size,modifiedTime",
        ).execute()

    log.info(
        "Drive upload successful | %s | Rows: %s | File ID: %s",
        file_name,
        len(merged_rows),
        uploaded.get("id"),
    )

    return uploaded


# ============================================================
# RUN ONE MONTH: COLLECT + UPLOAD
# ============================================================

def run_month(
    drive_service,
    store_mapping,
    year,
    month,
):
    rows = collect_month(
        year,
        month,
        store_mapping,
    )

    # The month is considered successful only after upload succeeds.
    uploaded_file = upload_month_csv(
        drive_service,
        year,
        month,
        rows,
    )

    log.info(
        "MONTH COMPLETED: %04d-%02d | API records: %s | Drive ID: %s",
        year,
        month,
        len(rows),
        uploaded_file.get("id"),
    )

    return uploaded_file


# ============================================================
# MAIN EXECUTION
# ============================================================

def main():
    validate_environment()

    log.info("=" * 65)
    log.info("HISTORICAL SOLDOUT COLLECTION STARTED")
    log.info("Execution time: %s", datetime.now(TIMEZONE))
    log.info("=" * 65)

    sheets_client, drive_service = get_google_clients()

    store_mapping = load_coco_stores(sheets_client)

    # --------------------------------------------------------
    # PHASE 1: DECEMBER FIRST
    # --------------------------------------------------------

    log.info("")
    log.info("PHASE 1: DECEMBER %s COLLECTION", TARGET_YEAR)

    # If this collection or Drive upload fails, the exception
    # stops the script. July-November will NOT begin.
    run_month(
        drive_service=drive_service,
        store_mapping=store_mapping,
        year=TARGET_YEAR,
        month=TARGET_MONTH,
    )

    log.info("December collection and Drive upload successful.")

    # --------------------------------------------------------
    # PHASE 2: BACKFILL JULY-NOVEMBER
    # --------------------------------------------------------

    log.info("")
    log.info("PHASE 2: HISTORICAL BACKFILL")

    for month in BACKFILL_MONTHS:
        log.info(
            "Starting backfill month: %04d-%02d",
            TARGET_YEAR,
            month,
        )

        # If any month fails, execution stops.
        # Later months will not run until the failed month is fixed.
        run_month(
            drive_service=drive_service,
            store_mapping=store_mapping,
            year=TARGET_YEAR,
            month=month,
        )

    # --------------------------------------------------------
    # COMPLETION
    # --------------------------------------------------------

    log.info("")
    log.info("=" * 65)
    log.info("HISTORICAL SOLDOUT COLLECTION COMPLETED")
    log.info("Expected monthly files: July to December 2026")
    log.info("Drive folder: %s", DRIVE_FOLDER_ID)
    log.info("=" * 65)


if __name__ == "__main__":
    main()
