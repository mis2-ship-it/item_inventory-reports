import os
import json
import time
import requests
import jwt
import gspread
import pandas as pd
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor, as_completed
from google.oauth2.service_account import Credentials

print("🚀 Rista Inventory Indents Pipeline Started")

# =========================================================
# CONFIG
# =========================================================
API_KEY = os.environ["API_KEY"]
SECRET_KEY = os.environ["SECRET_KEY"]

BASE_URL = "https://api.ristaapps.com/v1"
INDENTS_URL = f"{BASE_URL}/inventory/indents/page"
BRANCH_LIST_URL = f"{BASE_URL}/branch/list"

# Workbook containing 'Help Sheet' with COCO branchCodes
SPREADSHEET_ID = "1ldgnNMdeubDx_ImtCC1uCD7FGz8gt_edmWEkmO_xRNk"

# Regional Warehouse Branch Codes
WAREHOUSE_CODES = [
    "90003-2221",
    "DW",
    "90003-2216",
    "90003-2218",
    "90003-2214",
    "90003-2215"
]

IST = ZoneInfo("Asia/Kolkata")
now = datetime.now(IST)
business_date = now.date() - timedelta(days=1) if now.hour < 9 else now.date()

# Incremental window: fetches last 7 days (indents stay open/updated across days)
START_DATE = business_date - timedelta(days=7)

DATA_DIR = os.path.join("data", "indents")
os.makedirs(DATA_DIR, exist_ok=True)


# =========================================================
# AUTHENTICATION
# =========================================================
def get_token():
    payload = {
        "iss": API_KEY,
        "iat": int(time.time())
    }
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")


def api_headers():
    return {
        "x-api-key": API_KEY,
        "x-api-token": get_token(),
        "content-type": "application/json",
    }


# =========================================================
# LOAD COCO STORES & WAREHOUSES
# =========================================================
def load_target_branches():
    creds = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_CREDENTIALS"]),
        scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive"
        ],
    )
    client = gspread.authorize(creds)
    ss = client.open_by_key(SPREADSHEET_ID)
    help_ws = ss.worksheet("Help Sheet")
    help_vals = help_ws.get_all_values()

    if not help_vals or len(help_vals) < 2:
        raise RuntimeError("Help Sheet is empty")

    branch_records = []
    seen_codes = set()

    # 1. Extract COCO Stores from Help Sheet
    # Col A (0): branchCode | Col B (1): Store Name | Col C (2): Ownership | Col D (3): Region
    for row in help_vals[1:]:
        b_code = str(row[0]).strip() if len(row) > 0 else ""
        s_name = str(row[1]).strip() if len(row) > 1 else ""
        ownership = str(row[2]).strip().upper() if len(row) > 2 else ""
        reg = str(row[3]).strip() if len(row) > 3 else "KA"

        if ownership == "COCO" and b_code and b_code not in seen_codes:
            seen_codes.add(b_code)
            branch_records.append({
                "branchCode": b_code,
                "Location Name": s_name if s_name else b_code,
                "Location Type": "COCO Store",
                "Region": reg if reg else "KA"
            })

    # 2. Fetch Rista Branch Master to enrich Warehouse Names/Regions
    rista_branch_map = {}
    try:
        res = requests.get(BRANCH_LIST_URL, headers=api_headers(), timeout=30)
        if res.status_code == 200:
            b_list = res.json() if isinstance(res.json(), list) else res.json().get("data", [])
            for b in b_list:
                code = str(b.get("branchCode") or b.get("code") or "").strip()
                if code:
                    rista_branch_map[code] = {
                        "name": str(b.get("branchName") or b.get("name") or code).strip(),
                        "state": str(b.get("state") or b.get("region") or "Warehouse").strip()
                    }
    except Exception as e:
        print(f"⚠ Could not fetch Rista branch master for warehouse names: {e}")

    # 3. Append Warehouses
    for wh_code in WAREHOUSE_CODES:
        if wh_code not in seen_codes:
            seen_codes.add(wh_code)
            wh_meta = rista_branch_map.get(wh_code, {})
            branch_records.append({
                "branchCode": wh_code,
                "Location Name": wh_meta.get("name", f"Warehouse ({wh_code})"),
                "Location Type": "Warehouse",
                "Region": wh_meta.get("state", "Warehouse")
            })

    return pd.DataFrame(branch_records)


meta_df = load_target_branches()
target_branches = meta_df["branchCode"].tolist()
coco_count = len(meta_df[meta_df["Location Type"] == "COCO Store"])
wh_count = len(meta_df[meta_df["Location Type"] == "Warehouse"])

print(f"🏪 Loaded {coco_count} COCO Stores + {wh_count} Warehouses = {len(target_branches)} total locations")


# =========================================================
# CONCURRENT PAGINATED FETCH (/v1/inventory/indents/page)
# =========================================================
logged_sample_error = False


def fetch_branch_day_indents(branch_code, d_str):
    global logged_sample_error
    page = 1
    limit = 500
    branch_records = []

    while True:
        params = {
            "branch": branch_code,
            "day": d_str,
            "page": page,
            "limit": limit
        }
        try:
            res = requests.get(INDENTS_URL, headers=api_headers(), params=params, timeout=45)

            # Fallback if endpoint expects 'branchCode' instead of 'branch'
            if res.status_code == 400 and "branch" in res.text.lower():
                params.pop("branch")
                params["branchCode"] = branch_code
                res = requests.get(INDENTS_URL, headers=api_headers(), params=params, timeout=45)

            if res.status_code != 200:
                if not logged_sample_error:
                    print(f"\n⚠ Sample API Error -> Branch: '{branch_code}' | Day: '{d_str}' | Status: {res.status_code}")
                    print(f"   Response: {res.text[:250]}\n")
                    logged_sample_error = True
                break

            payload = res.json()
            records = payload.get("data", []) if isinstance(payload, dict) else payload

            if not records:
                break

            branch_records.extend(records)

            if len(records) < limit:
                break
            page += 1

        except Exception as e:
            if not logged_sample_error:
                print(f"❌ Exception on branch '{branch_code}' ({d_str}): {e}")
                logged_sample_error = True
            break

    if not branch_records:
        return None

    df_batch = pd.json_normalize(branch_records)
    df_batch["queriedBranchCode"] = branch_code
    df_batch["queriedDate"] = d_str
    return df_batch


date_range = [START_DATE + timedelta(days=x) for x in range((business_date - START_DATE).days + 1)]
tasks = [(b, dt.strftime("%Y-%m-%d")) for dt in date_range for b in target_branches]

print(f"⚡ Dispatching {len(tasks)} requests across {len(date_range)} days ({START_DATE} to {business_date})...")
start_clock = time.time()
all_batches = []

with ThreadPoolExecutor(max_workers=15) as executor:
    future_to_task = {executor.submit(fetch_branch_day_indents, b, d): (b, d) for b, d in tasks}
    completed = 0
    for future in as_completed(future_to_task):
        df_res = future.result()
        if df_res is not None and not df_res.empty:
            all_batches.append(df_res)
        completed += 1
        if completed % 250 == 0 or completed == len(tasks):
            print(f"   Progress: {completed}/{len(tasks)} ({(completed / len(tasks)) * 100:.1f}%)")

print(f"⏱ Extraction finished in {round((time.time() - start_clock) / 60, 2)} minutes.")

if not all_batches:
    print("ℹ No indent records returned for this date range.")
    exit(0)

raw_df = pd.concat(all_batches, ignore_index=True)

# =========================================================
# FLATTEN NESTED ITEMS & STANDARDIZE COLUMNS
# =========================================================
# Detect nested item list column ('items', 'indentItems', or 'lineItems')
item_list_col = next((c for c in ["items", "indentItems", "lineItems"] if c in raw_df.columns), None)

if item_list_col:
    exploded = raw_df.explode(item_list_col)
    has_items = exploded[exploded[item_list_col].notna()].copy()
    no_items = exploded[exploded[item_list_col].isna()].drop(columns=[item_list_col]).copy()

    if not has_items.empty:
        items_norm = pd.json_normalize(has_items[item_list_col])
        items_norm.columns = [c if c.startswith("item_") else f"item_{c}" for c in items_norm.columns]
        has_items = has_items.drop(columns=[item_list_col]).reset_index(drop=True)
        items_norm = items_norm.reset_index(drop=True)
        flat_df = pd.concat([pd.concat([has_items, items_norm], axis=1), no_items], ignore_index=True)
    else:
        flat_df = no_items
else:
    flat_df = raw_df.copy()

# Merge Location Metadata (Store Name, Location Type, Region)
flat_df = flat_df.merge(
    meta_df,
    left_on="queriedBranchCode",
    right_on="branchCode",
    how="left"
)


def get_col(df, candidates, default=""):
    for col in candidates:
        if col in df.columns:
            return df[col].fillna(default)
    return pd.Series(default, index=df.index)


clean_df = pd.DataFrame()
clean_df["Date"] = get_col(flat_df, ["indentDate", "createdDate", "queriedDate"]).astype(str).str.slice(0, 10)
clean_df["Branch Code"] = flat_df["queriedBranchCode"]
clean_df["Location Name"] = flat_df["Location Name"].fillna(flat_df["queriedBranchCode"])
clean_df["Location Type"] = flat_df["Location Type"].fillna("Unknown")
clean_df["Region"] = flat_df["Region"].fillna("Unknown")

clean_df["Indent Number"] = get_col(flat_df, ["indentNumber", "number", "documentNumber", "id"]).astype(str).str.strip()
clean_df["Status"] = get_col(flat_df, ["status", "indentStatus"]).astype(str).str.strip()
clean_df["From Branch"] = get_col(flat_df, ["fromBranchCode", "fromBranchName", "sourceBranchCode", "sourceBranch"]).astype(str).str.strip()
clean_df["To Branch"] = get_col(flat_df, ["toBranchCode", "toBranchName", "targetBranchCode", "targetBranch"]).astype(str).str.strip()
clean_df["Delivery Date"] = get_col(flat_df, ["deliveryDate", "expectedDeliveryDate"]).astype(str).str.slice(0, 10)

clean_df["SKU Code"] = get_col(flat_df, ["item_skuCode", "item_sku", "item_code", "item_itemCode"]).astype(str).str.strip()
clean_df["Item Name"] = get_col(flat_df, ["item_name", "item_itemName", "item_shortName"]).astype(str).str.strip()
clean_df["Category Name"] = get_col(flat_df, ["item_categoryName", "item_category"]).astype(str).str.strip()
clean_df["UOM"] = get_col(flat_df, ["item_measuringUnit", "item_uom", "item_unit"]).astype(str).str.strip()

clean_df["Requested Qty"] = pd.to_numeric(get_col(flat_df, ["item_requestedQuantity", "item_indentQuantity", "item_quantity"], 0), errors="coerce").fillna(0)
clean_df["Issued Qty"] = pd.to_numeric(get_col(flat_df, ["item_issuedQuantity", "item_dispatchedQuantity", "item_approvedQuantity"], 0), errors="coerce").fillna(0)
clean_df["Received Qty"] = pd.to_numeric(get_col(flat_df, ["item_receivedQuantity", "item_inwardQuantity"], 0), errors="coerce").fillna(0)
clean_df["Unit Cost"] = pd.to_numeric(get_col(flat_df, ["item_unitPrice", "item_costPrice", "item_rate"], 0), errors="coerce").fillna(0)
clean_df["Total Amount"] = pd.to_numeric(get_col(flat_df, ["item_totalAmount", "item_netAmount", "item_amount"], 0), errors="coerce").fillna(0)

# Deduplicate exact records
clean_df.drop_duplicates(
    subset=["Date", "Branch Code", "Indent Number", "SKU Code", "Requested Qty", "Issued Qty", "Received Qty"],
    inplace=True
)

# =========================================================
# SAVE MONTHLY CSV PARTITIONS IN GITHUB
# =========================================================
clean_df["YearMonth"] = clean_df["Date"].str.slice(0, 7)

for ym, month_df in clean_df.groupby("YearMonth"):
    if not ym or len(ym) < 7:
        continue
    month_file = os.path.join(DATA_DIR, f"{ym}.csv")
    new_chunk = month_df.drop(columns=["YearMonth"])

    if os.path.exists(month_file):
        existing_df = pd.read_csv(month_file, dtype={"Branch Code": str, "Indent Number": str, "SKU Code": str})
        fresh_dates = new_chunk["Date"].unique().tolist()
        retained = existing_df[~existing_df["Date"].astype(str).isin(fresh_dates)]
        final_df = pd.concat([retained, new_chunk], ignore_index=True)
    else:
        final_df = new_chunk

    final_df = final_df.sort_values(by=["Date", "Location Type", "Location Name", "Indent Number"])
    final_df.to_csv(month_file, index=False)
    print(f"💾 Saved {len(final_df)} rows to {month_file}")

index_payload = {
    "updated_at": datetime.now(IST).isoformat(),
    "months": sorted([m for m in clean_df["YearMonth"].unique().tolist() if len(m) == 7]),
    "locations_tracked": len(target_branches),
    "coco_stores": coco_count,
    "warehouses": wh_count
}
with open(os.path.join(DATA_DIR, "index.json"), "w") as f:
    json.dump(index_payload, f, indent=2)

print("✅ Inventory Indents sync completed successfully.")
