import os
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
import jwt
import requests
import pandas as pd

# =========================================================
# CONFIGURATION
# =========================================================
# Supports both API_KEY (from your GitHub Actions) and RISTA_API_KEY
API_KEY = (os.getenv("API_KEY") or os.getenv("RISTA_API_KEY") or "YOUR_API_KEY").strip()
SECRET_KEY = (os.getenv("SECRET_KEY") or os.getenv("RISTA_SECRET_KEY") or "YOUR_SECRET_KEY").strip()
BASE_URL = "https://api.ristaapps.com/v1"

# Keywords to filter COCO outlets and Warehouses from /inventory/store/list
# Adjust these keywords if your Rista store names use specific prefixes/tags
STORE_FILTER_KEYWORDS = ["COCO", "WAREHOUSE", "WH-", "CENTRAL KITCHEN", "COMMISSARY"]

# Or hardcode exact store codes here to bypass auto-discovery:
# EXPLICIT_STORE_CODES = ["FZBBLR023", "WHBLR001"]
EXPLICIT_STORE_CODES = []

# Date range: Last 3 months (90 days) in IST
IST = timezone(timedelta(hours=5, minutes=30))
END_DATE = datetime.now(IST).date() - timedelta(days=1)   # Up to yesterday (closed day)
START_DATE = END_DATE - timedelta(days=89)                # 90-day window

OUTPUT_DIR = "inventory_activity_3m"
os.makedirs(OUTPUT_DIR, exist_ok=True)

# =========================================================
# AUTHENTICATION & HTTP HELPER
# =========================================================
def get_auth_headers():
    """Generates a fresh HS256 JWT per Rista API spec."""
    iat = int(time.time())
    payload = {
        "iss": API_KEY,
        "iat": iat
    }
    token = jwt.encode(
        payload,
        SECRET_KEY,
        algorithm="HS256",
        headers={"typ": "JWT", "alg": "HS256"}
    )
    if isinstance(token, bytes):
        token = token.decode("utf-8")

    return {
        "x-api-key": API_KEY,
        "x-api-token": token,
        "Content-Type": "application/json"
    }

def rista_get(path, params=None, retries=3):
    """GET wrapper with retry/backoff for rate limits (429) or transient 5xx."""
    url = f"{BASE_URL}{path}"
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=get_auth_headers(), params=params, timeout=25)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 429:
                wait = 2 * attempt
                print(f"  [Rate Limit 429] Sleeping {wait}s before retry...")
                time.sleep(wait)
                continue
            print(f"  [HTTP {resp.status_code}] {path} params={params} -> {resp.text[:200]}")
            return None
        except requests.RequestException as exc:
            print(f"  [Network Error] Attempt {attempt}/{retries}: {exc}")
            time.sleep(2 * attempt)
    return None

# =========================================================
# STEP 1: DISCOVER COCO OUTLETS & WAREHOUSES
# =========================================================
def get_target_stores():
    """Fetches all inventory stores and filters for COCO outlets & Warehouses."""
    if EXPLICIT_STORE_CODES:
        return [{"storeCode": code, "storeName": code} for code in EXPLICIT_STORE_CODES]

    print("Fetching store list from /inventory/store/list...")
    stores_resp = rista_get("/inventory/store/list")
    if not stores_resp:
        raise RuntimeError("Failed to fetch store list. Verify API_KEY / SECRET_KEY.")

    store_list = stores_resp if isinstance(stores_resp, list) else stores_resp.get("stores", stores_resp.get("data", []))
    matched_stores = []

    for store in store_list:
        code = str(store.get("storeCode") or store.get("code") or "").strip()
        name = str(store.get("storeName") or store.get("name") or "").strip()
        store_type = str(store.get("storeType") or store.get("type") or "").strip()
        searchable = f"{code} {name} {store_type}".upper()

        if any(kw.upper() in searchable for kw in STORE_FILTER_KEYWORDS):
            matched_stores.append({
                "storeCode": code,
                "storeName": name,
                "storeType": store_type
            })

    print(f"Found {len(matched_stores)} matching COCO / Warehouse stores out of {len(store_list)} total stores:")
    for s in matched_stores:
        print(f"  - {s['storeCode']} | {s['storeName']} ({s['storeType']})")

    return matched_stores

# =========================================================
# STEP 2: FETCH PAGINATED ITEM ACTIVITY FOR A STORE & DAY
# =========================================================
def fetch_day_activity(store_code, store_name, day_str):
    """Fetches all pages of /inventory/item/activity/page for a single store & date."""
    all_records = []
    last_key = None
    page_num = 1

    while True:
        params = {
            "storeCode": store_code,
            "date": day_str
        }
        if last_key:
            params["lastKey"] = last_key

        data = rista_get("/inventory/item/activity/page", params=params)
        if not data:
            break

        # Extract items list from Rista ItemActivityPageResult schema
        if isinstance(data, list):
            items = data
            next_key = None
        else:
            items = (
                data.get("items")
                or data.get("data")
                or data.get("activities")
                or data.get("records")
                or []
            )
            next_key = data.get("lastKey") or data.get("nextPageKey")

        for row in items:
            row["storeCode"] = store_code
            row["storeName"] = store_name
            row["businessDate"] = day_str
            all_records.append(row)

        if not next_key or next_key == last_key:
            break

        last_key = next_key
        page_num += 1
        time.sleep(0.1)

    return all_records

# =========================================================
# MAIN EXECUTION
# =========================================================
def main():
    stores = get_target_stores()
    if not stores:
        print("No stores matched STORE_FILTER_KEYWORDS. Update keywords or set EXPLICIT_STORE_CODES.")
        return

    # Generate list of dates for the last 3 months
    date_list = []
    curr = START_DATE
    while curr <= END_DATE:
        date_list.append(curr.strftime("%Y-%m-%d"))
        curr += timedelta(days=1)

    print(f"\nFetching activity from {START_DATE} to {END_DATE} ({len(date_list)} days)...\n")

    master_records = []

    for store in stores:
        s_code = store["storeCode"]
        s_name = store["storeName"]
        store_records = []

        print(f"=== Processing Store: {s_code} ({s_name}) ===")
        for day_str in date_list:
            day_rows = fetch_day_activity(s_code, s_name, day_str)
            if day_rows:
                store_records.extend(day_rows)
                print(f"  {day_str}: {len(day_rows)} activity rows")
            time.sleep(0.12)  # Gentle pacing across 90 days

        # Save per-store JSON & CSV
        if store_records:
            safe_code = s_code.replace("/", "_")
            json_path = os.path.join(OUTPUT_DIR, f"item_activity_{safe_code}_3m.json")
            with open(json_path, "w", encoding="utf-8") as jf:
                json.dump(store_records, jf, indent=2)

            df_store = pd.json_normalize(store_records)
            csv_path = os.path.join(OUTPUT_DIR, f"item_activity_{safe_code}_3m.csv")
            df_store.to_csv(csv_path, index=False)
            print(f"Saved {len(store_records)} total rows for {s_code} -> {csv_path}\n")
            master_records.extend(store_records)
        else:
            print(f"No activity records returned for {s_code} in this 3-month window.\n")

    # Save consolidated master CSV across all COCO + Warehouse stores
    if master_records:
        master_csv = os.path.join(
            OUTPUT_DIR,
            f"ALL_COCO_WAREHOUSE_item_activity_{START_DATE}_to_{END_DATE}.csv"
        )
        pd.json_normalize(master_records).to_csv(master_csv, index=False)
        print(f"Done! Consolidated master file ({len(master_records)} rows) saved at:\n  {master_csv}")

if __name__ == "__main__":
    main()
