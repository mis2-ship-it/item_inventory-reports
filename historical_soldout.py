
import os
import json
import csv
import io
import time
import hashlib
import logging
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import jwt
import requests
import gspread

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload, MediaIoBaseDownload
from google.auth.transport.requests import Request



# ============================================================
# CONFIGURATION
# ============================================================

API_BASE = "https://api.ristaapps.com/v1"
SOLDOUT_HISTORY_URL = f"{API_BASE}/items/soldout/history"

SPREADSHEET_ID = "19z6KkVBFoLC33_wcNqVhDLyQEC2dDQ8YQE0gE38BhVg"
HELP_SHEET_NAME = "Help Sheet"

DRIVE_FOLDER_ID = "14PS2S_0VXoyjbsR00jFh9-wNuD5a00WL"

API_KEY = os.environ["API_KEY"]
SECRET_KEY = os.environ["SECRET_KEY"]
GOOGLE_CREDENTIALS = os.environ["GOOGLE_CREDENTIALS"]

# Default: six calendar months including the current month.
# For December 2026, this means July 1 to December 8.
TODAY = date.today()

DEFAULT_START = date(
    TODAY.year if TODAY.month > 6 else TODAY.year - 1,
    ((TODAY.month - 6 - 1) % 12) + 1,
    1
)

START_DATE = date.fromisoformat(
    os.getenv("HISTORY_START_DATE", DEFAULT_START.isoformat())
)

END_DATE = date.fromisoformat(
    os.getenv("HISTORY_END_DATE", (TODAY - timedelta(days=1)).isoformat())
)

MAX_WORKERS = int(os.getenv("MAX_WORKERS", "5"))
REQUEST_TIMEOUT = 60

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


# ============================================================
# GOOGLE AUTHENTICATION
# ============================================================

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets"
]

# Load OAuth token from GitHub Secret
token_info = json.loads(
    os.environ["GOOGLE_TOKEN_JSON"]
)

credentials = Credentials.from_authorized_user_info(
    token_info,
    scopes=SCOPES
)

# Refresh access token when required
if credentials.expired:

    if not credentials.refresh_token:
        raise RuntimeError(
            "OAuth refresh token missing. "
            "Run authorize_google.py again."
        )

    credentials.refresh(Request())

# Google Sheets
gc = gspread.authorize(credentials)

# Google Drive
drive = build(
    "drive",
    "v3",
    credentials=credentials,
    cache_discovery=False
)

logging.info("Google OAuth authentication successful")

# ============================================================
# RISTA JWT AUTHENTICATION
# ============================================================

def rista_headers():

    payload = {
        "iss": API_KEY,
        "iat": int(time.time())
    }

    token = jwt.encode(
        payload,
        SECRET_KEY,
        algorithm="HS256"
    )

    return {
        "x-api-key": API_KEY,
        "x-api-token": token,
        "content-type": "application/json"
    }


# ============================================================
# LOAD COCO STORE MAPPING
# ============================================================

def load_stores():

    spreadsheet = gc.open_by_key(SPREADSHEET_ID)
    worksheet = spreadsheet.worksheet(HELP_SHEET_NAME)

    records = worksheet.get_all_records()

    stores = []

    for row in records:

        ownership = str(row.get("Ownership", "")).strip().upper()

        branch_code = str(row.get("branchCode", "")).strip()

        if ownership != "COCO" or not branch_code:
            continue

        stores.append({
            "branchCode": branch_code,
            "Store Name": row.get("Store Name", ""),
            "Ownership": ownership,
            "AM Email": row.get("AM Email", ""),
            "RM Email": row.get("RM Email", ""),
            "AM Name": row.get("AM Name", ""),
            "CC Mail": row.get("CC Mail", ""),
            "Region": row.get("Region", "")
        })

    logging.info("COCO stores loaded: %s", len(stores))

    return stores


# ============================================================
# API RESPONSE NORMALIZATION
# ============================================================

def extract_records(response_json):

    if isinstance(response_json, list):
        return response_json

    if isinstance(response_json, dict):

        for key in (
            "data",
            "history",
            "records",
            "soldOutHistory",
            "soldoutHistory",
            "items"
        ):

            value = response_json.get(key)

            if isinstance(value, list):
                return value

        # A single event record
        if any(
            key in response_json
            for key in ("itemName", "itemType", "eventDate")
        ):
            return [response_json]

    return []


# ============================================================
# FETCH ONE STORE / ONE BUSINESS DAY
# ============================================================

def fetch_store_day(store, business_day):

    params = {
        "branch": store["branchCode"],
        "day": business_day.isoformat()
    }

    for attempt in range(1, 5):

        try:

            response = requests.get(
                SOLDOUT_HISTORY_URL,
                headers=rista_headers(),
                params=params,
                timeout=REQUEST_TIMEOUT
            )

            if response.status_code == 429:
                time.sleep(attempt * 5)
                continue

            response.raise_for_status()

            payload = response.json()

            records = extract_records(payload)

            output = []

            for record in records:

                if not isinstance(record, dict):
                    continue

                row = dict(record)

                # Add Help Sheet mapping
                row["branchCode"] = (
                    row.get("branchCode")
                    or store["branchCode"]
                )

                row["branchName"] = (
                    row.get("branchName")
                    or store["Store Name"]
                )

                row["Store Name"] = store["Store Name"]
                row["Ownership"] = store["Ownership"]
                row["Region"] = store["Region"]
                row["AM Name"] = store["AM Name"]
                row["AM Email"] = store["AM Email"]
                row["RM Email"] = store["RM Email"]
                row["CC Mail"] = store["CC Mail"]

                row["eventBusinessDay"] = (
                    row.get("eventBusinessDay")
                    or business_day.isoformat()
                )

                # Preserve the complete original API record.
                row["Raw_JSON"] = json.dumps(
                    record,
                    ensure_ascii=False,
                    sort_keys=True
                )

                output.append(row)

            return output

        except Exception as error:

            logging.warning(
                "Retry %s | %s | %s | %s",
                attempt,
                store["Store Name"],
                business_day,
                error
            )

            if attempt == 4:
                raise

            time.sleep(attempt * 3)

    return []


# ============================================================
# DRIVE FILE OPERATIONS
# ============================================================

def find_monthly_file(filename):

    query = (
        f"name='{filename}' "
        f"and '{DRIVE_FOLDER_ID}' in parents "
        "and trashed=false"
    )

    result = drive.files().list(
        q=query,
        fields="files(id,name)",
        pageSize=100
    ).execute()

    files = result.get("files", [])

    return files[0] if files else None


def download_existing_csv(file_id):

    request = drive.files().get_media(fileId=file_id)

    buffer = io.BytesIO()

    downloader = MediaIoBaseDownload(buffer, request)

    done = False

    while not done:
        _, done = downloader.next_chunk()

    buffer.seek(0)

    text_data = buffer.getvalue().decode("utf-8-sig")

    return list(csv.DictReader(io.StringIO(text_data)))


def upload_monthly_csv(filename, rows):

    if not rows:
        logging.info("No records to upload: %s", filename)
        return

    existing_file = find_monthly_file(filename)

    existing_rows = []

    if existing_file:

        logging.info("Existing monthly file found: %s", filename)

        existing_rows = download_existing_csv(
            existing_file["id"]
        )

    # Combine existing and newly fetched records.
    combined = existing_rows + rows

    # Dynamic column list to retain all API fields.
    columns = sorted({
        key
        for row in combined
        for key in row.keys()
    })

    # Deduplicate using the complete normalized row.
    unique = {}

    for row in combined:

        canonical = json.dumps(
            row,
            ensure_ascii=False,
            sort_keys=True
        )

        record_hash = hashlib.sha256(
            canonical.encode("utf-8")
        ).hexdigest()

        unique[record_hash] = row

    final_rows = list(unique.values())

    output = io.StringIO()

    writer = csv.DictWriter(
        output,
        fieldnames=columns,
        extrasaction="ignore"
    )

    writer.writeheader()
    writer.writerows(final_rows)

    csv_bytes = output.getvalue().encode("utf-8-sig")

    media = MediaIoBaseUpload(
        io.BytesIO(csv_bytes),
        mimetype="text/csv",
        resumable=True
    )

    if existing_file:

        drive.files().update(
            fileId=existing_file["id"],
            media_body=media
        ).execute()

    else:

        drive.files().create(
            body={
                "name": filename,
                "mimeType": "text/csv",
                "parents": [DRIVE_FOLDER_ID]
            },
            media_body=media,
            fields="id,name"
        ).execute()

    logging.info(
        "%s | Existing: %s | Fetched: %s | Final unique: %s",
        filename,
        len(existing_rows),
        len(rows),
        len(final_rows)
    )


# ============================================================
# MAIN HISTORICAL BACKFILL
# ============================================================

def main():

    logging.info("HISTORICAL SOLDOUT BACKFILL STARTED")

    logging.info("Start date: %s", START_DATE)
    logging.info("End date: %s", END_DATE)

    if START_DATE > END_DATE:
        raise ValueError("Start date cannot be after end date")

    stores = load_stores()

    if not stores:
        raise RuntimeError("No COCO stores found in Help Sheet")

    all_dates = []

    current_day = START_DATE

    while current_day <= END_DATE:
        all_dates.append(current_day)
        current_day += timedelta(days=1)

    # Monthly grouping
    monthly_records = {}

    # Build all store/date jobs
    jobs = [
        (store, business_day)
        for store in stores
        for business_day in all_dates
    ]

    logging.info("Total API jobs: %s", len(jobs))

    completed = 0
    failed = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:

        futures = {
            executor.submit(fetch_store_day, store, day): (store, day)
            for store, day in jobs
        }

        for future in as_completed(futures):

            store, business_day = futures[future]

            try:

                records = future.result()

                month_key = business_day.strftime("%Y_%m")

                monthly_records.setdefault(
                    month_key,
                    []
                ).extend(records)

            except Exception as error:

                failed += 1

                logging.error(
                    "FAILED | %s | %s | %s",
                    store["Store Name"],
                    business_day,
                    error
                )

            completed += 1

            if completed % 100 == 0:

                logging.info(
                    "Progress: %s / %s | Failed: %s",
                    completed,
                    len(jobs),
                    failed
                )

    # Upload monthly CSVs only after all API jobs finish.
    for month_key, records in sorted(monthly_records.items()):

        filename = f"Soldout_{month_key}.csv"

        upload_monthly_csv(filename, records)

    logging.info("--------------------------------")
    logging.info("HISTORICAL BACKFILL COMPLETED")
    logging.info("Total jobs: %s", len(jobs))
    logging.info("Failed jobs: %s", failed)
    logging.info("Months created/updated: %s", len(monthly_records))
    logging.info("--------------------------------")

    if failed:
        raise RuntimeError(
            f"{failed} API jobs failed. Review logs and rerun."
        )


if __name__ == "__main__":
    main()
