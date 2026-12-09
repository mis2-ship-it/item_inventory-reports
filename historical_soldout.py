
import os
import io
import csv
import json
import time
import hashlib
import logging

from datetime import date, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import jwt
import requests
import gspread

# IMPORTANT: Import the USER OAuth Credentials class.
# Do not import Credentials from google.oauth2.service_account.
from google.oauth2.credentials import Credentials as OAuthCredentials
from google.auth.transport.requests import Request

from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload, MediaIoBaseDownload


# ============================================================
# CONFIGURATION
# ============================================================

API_BASE = "https://api.ristaapps.com/v1"

SOLDOUT_HISTORY_URL = (
    f"{API_BASE}/items/soldout/history"
)

SPREADSHEET_ID = (
    "19z6KkVBFoLC33_wcNqVhDLyQEC2dDQ8YQE0gE38BhVg"
)

HELP_SHEET_NAME = "Help Sheet"

DRIVE_FOLDER_ID = (
    "14PS2S_0VXoyjbsR00jFh9-wNuD5a00WL"
)

API_KEY = os.environ["API_KEY"]
SECRET_KEY = os.environ["SECRET_KEY"]

# OAuth token from GitHub repository secret
GOOGLE_TOKEN_JSON = os.environ["GOOGLE_TOKEN_JSON"]

MAX_WORKERS = int(os.getenv("MAX_WORKERS", "5"))

REQUEST_TIMEOUT = 60

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets"
]


# ============================================================
# DATE RANGE
# ============================================================

TODAY = date.today()

# Six calendar months including current month.
# Example: December 2026 = July 1 to December 8.

month_index = TODAY.year * 12 + TODAY.month - 1 - 5

DEFAULT_START = date(
    month_index // 12,
    month_index % 12 + 1,
    1
)

DEFAULT_END = TODAY - timedelta(days=1)

START_DATE = date.fromisoformat(
    os.getenv(
        "HISTORY_START_DATE",
        DEFAULT_START.isoformat()
    )
)

END_DATE = date.fromisoformat(
    os.getenv(
        "HISTORY_END_DATE",
        DEFAULT_END.isoformat()
    )
)


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


# ============================================================
# GOOGLE OAUTH AUTHENTICATION
# ============================================================

def google_authentication():

    logging.info("Starting Google OAuth authentication")

    token_info = json.loads(GOOGLE_TOKEN_JSON)

    # Correct OAuth Credentials class
    credentials = OAuthCredentials.from_authorized_user_info(
        token_info,
        scopes=SCOPES
    )

    # Refresh expired access token
    if not credentials.valid:

        if credentials.expired and credentials.refresh_token:

            logging.info("Refreshing Google access token")

            credentials.refresh(Request())

        else:

            raise RuntimeError(
                "Google OAuth credentials are invalid or missing "
                "a refresh token. Generate a new token.json."
            )

    # Google Sheets connection
    gc = gspread.authorize(credentials)

    # Create a fresh Drive connection after the long API fetch.
    logging.info("Reconnecting to Google Drive before upload")
    
    drive = build(
        "drive",
        "v3",
        credentials=credentials,
        cache_discovery=False
    )
    
    verify_drive_folder(drive)
    
    logging.info("Google Drive reconnected successfully")

    return gc, drive, credentials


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
# LOAD COCO STORES FROM HELP SHEET
# ============================================================

def load_stores(gc):

    logging.info("Loading store mapping")

    spreadsheet = gc.open_by_key(SPREADSHEET_ID)

    worksheet = spreadsheet.worksheet(
        HELP_SHEET_NAME
    )

    records = worksheet.get_all_records()

    stores = []

    for row in records:

        ownership = str(
            row.get("Ownership", "")
        ).strip().upper()

        branch_code = str(
            row.get("branchCode", "")
        ).strip()

        if ownership != "COCO":
            continue

        if not branch_code:
            continue

        stores.append({

            "branchCode": branch_code,

            "Store Name": row.get(
                "Store Name", ""
            ),

            "Ownership": ownership,

            "AM Email": row.get(
                "AM Email", ""
            ),

            "RM Email": row.get(
                "RM Email", ""
            ),

            "AM Name": row.get(
                "AM Name", ""
            ),

            "CC Mail": row.get(
                "CC Mail", ""
            ),

            "Region": row.get(
                "Region", ""
            )

        })

    logging.info(
        "COCO stores loaded: %s",
        len(stores)
    )

    return stores


# ============================================================
# NORMALIZE RISTA RESPONSE
# ============================================================

def extract_records(data):

    if isinstance(data, list):
        return data

    if isinstance(data, dict):

        possible_keys = [
            "data",
            "history",
            "records",
            "soldOutHistory",
            "soldoutHistory",
            "items"
        ]

        for key in possible_keys:

            value = data.get(key)

            if isinstance(value, list):
                return value

        # Single record response
        if any(
            key in data
            for key in [
                "itemName",
                "itemType",
                "eventDate"
            ]
        ):
            return [data]

    return []


# ============================================================
# FETCH STORE / BUSINESS DAY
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

                wait_time = attempt * 10

                logging.warning(
                    "Rate limit | Waiting %s seconds",
                    wait_time
                )

                time.sleep(wait_time)

                continue

            response.raise_for_status()

            response_data = response.json()

            records = extract_records(
                response_data
            )

            output = []

            for record in records:

                if not isinstance(record, dict):
                    continue

                row = dict(record)

                # Branch mapping
                row["branchCode"] = (
                    row.get("branchCode")
                    or store["branchCode"]
                )

                row["branchName"] = (
                    row.get("branchName")
                    or store["Store Name"]
                )

                # Help Sheet mapping
                row["Store Name"] = store["Store Name"]
                row["Ownership"] = store["Ownership"]
                row["Region"] = store["Region"]

                row["AM Name"] = store["AM Name"]
                row["AM Email"] = store["AM Email"]
                row["RM Email"] = store["RM Email"]
                row["CC Mail"] = store["CC Mail"]

                # Business date
                row["eventBusinessDay"] = (
                    row.get("eventBusinessDay")
                    or business_day.isoformat()
                )

                # Preserve original API record
                row["Raw_JSON"] = json.dumps(
                    record,
                    ensure_ascii=False,
                    sort_keys=True
                )

                output.append(row)

            return output

        except Exception as error:

            logging.warning(
                "Attempt %s failed | Store: %s | Date: %s | %s",
                attempt,
                store["Store Name"],
                business_day,
                error
            )

            if attempt == 4:
                raise

            time.sleep(attempt * 5)

    return []


# ============================================================
# FIND MONTHLY FILE IN GOOGLE DRIVE
# ============================================================


def find_monthly_file(drive, filename, credentials):

    query = (
        f"name='{filename}' "
        f"and '{DRIVE_FOLDER_ID}' in parents "
        "and trashed=false"
    )

    for attempt in range(1, 6):

        try:

            result = drive.files().list(
                q=query,
                fields="files(id,name)",
                pageSize=100
            ).execute(num_retries=5)

            files = result.get("files", [])

            return files[0] if files else None

        except (BrokenPipeError, ConnectionError, TimeoutError, OSError) as error:

            logging.warning(
                "Drive list retry %s/5 | %s | %s",
                attempt,
                filename,
                error
            )

            if attempt == 5:
                raise

            time.sleep(attempt * 5)

            # Rebuild the Drive connection
            drive = build(
                "drive",
                "v3",
                credentials=credentials,
                cache_discovery=False
            )

    return None



# ============================================================
# DOWNLOAD EXISTING CSV
# ============================================================

def download_existing_csv(drive, file_id):

    request = drive.files().get_media(
        fileId=file_id
    )

    buffer = io.BytesIO()

    downloader = MediaIoBaseDownload(
        buffer,
        request
    )

    done = False

    while not done:

        _, done = downloader.next_chunk()

    buffer.seek(0)

    content = buffer.getvalue().decode(
        "utf-8-sig"
    )

    return list(
        csv.DictReader(
            io.StringIO(content)
        )
    )


# ============================================================
# UPLOAD / UPDATE MONTHLY CSV
# ============================================================

def upload_monthly_csv(drive, credentials, filename, new_rows):

    logging.info(
        "Preparing monthly file: %s",
        filename
    )

    existing_file = find_monthly_file(
        drive,
        filename,
        credentials
    )

    existing_rows = []

    if existing_file:

        logging.info(
            "Existing monthly file found: %s",
            filename
        )

        existing_rows = download_existing_csv(
            drive,
            existing_file["id"]
        )

    # Merge old and new records
    combined_rows = existing_rows + new_rows

    if not combined_rows:

        logging.info(
            "No records available: %s",
            filename
        )

        return

    # Preserve all API columns
    columns = sorted({
        key
        for row in combined_rows
        for key in row.keys()
    })

    # Duplicate prevention
    unique_records = {}

    for row in combined_rows:

        canonical = json.dumps(
            row,
            ensure_ascii=False,
            sort_keys=True
        )

        record_hash = hashlib.sha256(
            canonical.encode("utf-8")
        ).hexdigest()

        unique_records[record_hash] = row

    final_rows = list(
        unique_records.values()
    )

    # Generate CSV
    output = io.StringIO()

    writer = csv.DictWriter(
        output,
        fieldnames=columns,
        extrasaction="ignore"
    )

    writer.writeheader()

    writer.writerows(final_rows)

    csv_content = output.getvalue().encode(
        "utf-8-sig"
    )

    media = MediaIoBaseUpload(
        io.BytesIO(csv_content),
        mimetype="text/csv",
        resumable=True
    )

    # Update existing file
    if existing_file:

        drive.files().update(
            fileId=existing_file["id"],
            media_body=media
        ).execute(num_retries=5)

        action = "UPDATED"

    # Create new file
    else:

        drive.files().create(
            body={
                "name": filename,
                "mimeType": "text/csv",
                "parents": [DRIVE_FOLDER_ID]
            },
            media_body=media,
            fields="id,name"
        ).execute(num_retries=5)

        action = "CREATED"

    logging.info(
        "%s | %s | Existing: %s | Fetched: %s | Final: %s",
        action,
        filename,
        len(existing_rows),
        len(new_rows),
        len(final_rows)
    )


# ============================================================
# VERIFY DRIVE FOLDER ACCESS
# ============================================================

def verify_drive_folder(drive):

    folder = drive.files().get(
        fileId=DRIVE_FOLDER_ID,
        fields="id,name,mimeType"
    ).execute()

    if folder.get("mimeType") != "application/vnd.google-apps.folder":

        raise RuntimeError(
            "Configured Drive ID is not a folder"
        )

    logging.info(
        "Drive folder access successful: %s",
        folder.get("name")
    )


# ============================================================
# MAIN HISTORICAL BACKFILL
# ============================================================

def main():

    logging.info("======================================")
    logging.info("HISTORICAL SOLDOUT BACKFILL STARTED")
    logging.info("======================================")

    logging.info(
        "Start date: %s",
        START_DATE
    )

    logging.info(
        "End date: %s",
        END_DATE
    )

    if START_DATE > END_DATE:

        raise ValueError(
            "Start date cannot be after end date"
        )

    # Step 1: Google authentication
    gc, drive, credentials = google_authentication()

    # Step 2: Verify folder before fetching
    verify_drive_folder(drive)

    # Step 3: Load COCO stores
    stores = load_stores(gc)

    if not stores:

        raise RuntimeError(
            "No COCO stores found in Help Sheet"
        )

    # Step 4: Prepare dates
    all_dates = []

    current_day = START_DATE

    while current_day <= END_DATE:

        all_dates.append(current_day)

        current_day += timedelta(days=1)

    # Step 5: Prepare API jobs
    jobs = [
        (store, business_day)
        for store in stores
        for business_day in all_dates
    ]

    logging.info(
        "Total stores: %s",
        len(stores)
    )

    logging.info(
        "Total days: %s",
        len(all_dates)
    )

    logging.info(
        "Total API jobs: %s",
        len(jobs)
    )

    # Step 6: Collect monthly records
    monthly_records = {}

    completed = 0
    failed = 0

    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = {

            executor.submit(
                fetch_store_day,
                store,
                business_day
            ): (store, business_day)

            for store, business_day in jobs

        }

        for future in as_completed(futures):

            store, business_day = futures[future]

            try:

                records = future.result()

                month_key = business_day.strftime(
                    "%Y_%m"
                )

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

    # Step 7: Do not upload incomplete backfill
    if failed:

        raise RuntimeError(
            f"{failed} API jobs failed. "
            "Review logs before uploading monthly files. "
            "Rerun after resolving the errors."
        )

    # Step 8: Upload monthly CSV files
    for month_key in sorted(monthly_records):

        filename = f"Soldout_{month_key}.csv"

        records = monthly_records[month_key]

        upload_monthly_csv(
            drive,
            credentials,
            filename,
            records
        )

    # Step 9: Final report
    logging.info("======================================")
    logging.info("HISTORICAL BACKFILL COMPLETED")
    logging.info("Total API jobs: %s", len(jobs))
    logging.info("Failed jobs: %s", failed)
    logging.info(
        "Monthly files: %s",
        len(monthly_records)
    )
    logging.info("======================================")


if __name__ == "__main__":

    main()
