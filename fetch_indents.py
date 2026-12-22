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

print("🚀 Rista Indents & Item Activity Pipeline Started")

# =========================================================
# CONFIG
# =========================================================
API_KEY = os.environ["API_KEY"]
SECRET_KEY = os.environ["SECRET_KEY"]

BASE_URL = "https://api.ristaapps.com/v1"
INDENTS_URL = f"{BASE_URL}/inventory/indents/page"
ITEM_ACTIVITY_URL = f"{BASE_URL}/inventory/item/activity/page"
INV_STORE_LIST_URL = f"{BASE_URL}/inventory/store/list"
BRANCH_LIST_URL = f"{BASE_URL}/branch/list"

SPREADSHEET_ID = "1ldgnNMdeubDx_ImtCC1uCD7FGz8gt_edmWEkmO_xRNk"
SALES_HELP_SHEET_ID = "1CVUS-BSBfDIoQI4Yk2GB4_Zp1CIJRF-9YRfpvCih-FM"

WAREHOUSE_CODES = [
    "90003-2221",
    "90003-2216",
    "90003-2218",
    "90003-2214",
    "90003-2215"
]

IST = ZoneInfo("Asia/Kolkata")
now = datetime.now(IST)
business_date = now.date() - timedelta(days=1) if now.hour < 9 else now.date()

# Last 4 Months Backfill (Sep 1, 2026 to Today)
# Once complete, switch back to: START_DATE = business_date - timedelta(days=7)
START_DATE = datetime(2026, 9, 1).date()

INDENTS_DIR = os.path.join("data", "indents")
ACTIVITY_DIR = os.path.join("data", "inventory_activity")
os.makedirs(INDENTS_DIR, exist_ok=True)
os.makedirs(ACTIVITY_DIR, exist_ok=True)


# =========================================================
# AUTHENTICATION
# =========================================================
def get_token():
    return jwt.encode({"iss": API_KEY, "iat": int(time.time())}, SECRET_KEY, algorithm="HS256")


def api_headers():
    return {
        "x-api-key": API_KEY,
        "x-api-token": get_token(),
        "content-type": "application/json",
    }


# =========================================================
# LOAD ALL COCO STORES & WAREHOUSES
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

    # 1. Fetch Rista Branch & Inventory Store Master to map Store Name -> branchCode
    rista_code_to_meta = {}
    rista_name_to_code = {}

    for url in [BRANCH_LIST_URL, INV_STORE_LIST_URL]:
        try:
            res = requests.get(url, headers=api_headers(), timeout=30)
            if res.status_code == 200:
                payload = res.json()
                b_list = payload if isinstance(payload, list) else payload.get("data", [])
                for b in b_list:
                    code = str(b.get("branchCode") or b.get("storeCode") or b.get("code") or "").strip()
                    name = str(b.get("branchName") or b.get("storeName") or b.get("name") or "").strip()
                    state = str(b.get("state") or b.get("region") or "").strip()
                    if code:
                        rista_code_to_meta[code] = {"name": name or code, "state": state}
                    if name and code:
                        rista_name_to_code[name.lower()] = code
        except Exception as e:
            print(f"⚠ Warning fetching {url}: {e}")

    # 2. Parse Help Sheet (checks both Col A-D and Col G-L layouts)
    coco_name_to_reg = {}
    direct_code_records = {}

    for ss_id in [SPREADSHEET_ID, SALES_HELP_SHEET_ID]:
        try:
            ss = client.open_by_key(ss_id)
            help_ws = ss.worksheet("Help Sheet")
            vals = help_ws.get_all_values()
            if not vals or len(vals) < 2:
                continue

            for row in vals[1:]:
                # Layout A: Col A (0)=branchCode, Col B (1)=Store Name, Col C (2)=Ownership, Col D (3)=Region
                c0 = str(row[0]).strip() if len(row) > 0 else ""
                c1 = str(row[1]).strip() if len(row) > 1 else ""
                c2 = str(row[2]).strip().upper() if len(row) > 2 else ""
                c3 = str(row[3]).strip() if len(row) > 3 else ""

                if "COCO" in c2 and (c0 or c1):
                    if c0:
                        direct_code_records[c0] = {
                            "branchCode": c0,
                            "Store Name": c1 or rista_code_to_meta.get(c0, {}).get("name", c0),
                            "Location Type": "COCO Store",
                            "Region": c3 or "KA"
                        }
                    if c1:
                        coco_name_to_reg[c1.lower()] = (c1, c3 or "KA")

                # Layout B: Col G (6)=Store Name, Col H (7)=Ownership, Col I (8)=Region
                c6 = str(row[6]).strip() if len(row) > 6 else ""
                c7 = str(row[7]).strip().upper() if len(row) > 7 else ""
                c8 = str(row[8]).strip() if len(row) > 8 else ""

                if "COCO" in c7 and c6:
                    coco_name_to_reg[c6.lower()] = (c6, c8 or "KA")
        except Exception as e:
            print(f"⚠ Could not read Help Sheet from {ss_id}: {e}")

    # Resolve all COCO Store names against Rista branch/store list
    branch_records = list(direct_code_records.values())
    seen_codes = set(direct_code_records.keys())

    for norm_name, (orig_name, reg) in coco_name_to_reg.items():
        matched_code = rista_name_to_code.get(norm_name)
        if not matched_code:
            # Partial match fallback (e.g., "Indiranagar - CKB" vs "FB Indiranagar")
            for r_name, r_code in rista_name_to_code.items():
                if norm_name in r_name or r_name in norm_name:
                    matched_code = r_code
                    break
        if matched_code and matched_code not in seen_codes and matched_code not in WAREHOUSE_CODES:
            seen_codes.add(matched_code)
            branch_records.append({
                "branchCode": matched_code,
                "Store Name": orig_name,
                "Location Type": "COCO Store",
                "Region": reg
            })

    # Fallback: If Help Sheet only resolved <10 COCO stores, include all non-warehouse branches from Rista
    if len(branch_records) < 10 and rista_code_to_meta:
        print("ℹ Adding active Rista branches to ensure full store coverage...")
        for code, meta in rista_code_to_meta.items():
            if code not in seen_codes and code not in WAREHOUSE_CODES:
                seen_codes.add(code)
                branch_records.append({
                    "branchCode": code,
                    "Store Name": meta["name"],
                    "Location Type": "COCO Store",
                    "Region": meta["state"] or "KA"
                })

    # 3. Append Regional Warehouses
    for wh_code in WAREHOUSE_CODES:
        if wh_code not in seen_codes:
            seen_codes.add(wh_code)
            wh_meta = rista_code_to_meta.get(wh_code, {})
            branch_records.append({
                "branchCode": wh_code,
                "Store Name": wh_meta.get("name", f"Warehouse ({wh_code})"),
                "Location Type": "Warehouse",
                "Region": wh_meta.get("state") or "Warehouse"
            })

    return pd.DataFrame(branch_records)


meta_df = load_target_branches()
target_branches = meta_df["branchCode"].tolist()
coco_count = len(meta_df[meta_df["Location Type"] == "COCO Store"])
wh_count = len(meta_df[meta_df["Location Type"] == "Warehouse"])

print(f"🏪 Loaded {coco_count} COCO Stores + {wh_count} Warehouses = {len(target_branches)} total locations")


# =========================================================
# CURSOR-PAGINATED FETCHER (SUPPORTS lastKey)
# =========================================================
logged_act_error = False


def fetch_paginated_endpoint(url, branch_code, d_str, is_activity=False):
    global logged_act_error
    all_items = []
    last_key = None

    while True:
        params = {"branch": branch_code, "day": d_str}
        if last_key:
            params["lastKey"] = last_key

        try:
            res = requests.get(url, headers=api_headers(), params=params, timeout=45)
            if res.status_code != 200:
                if is_activity and not logged_act_error:
                    print(f"⚠ Activity API Sample Status {res.status_code} ({branch_code} | {d_str}): {res.text[:200]}")
                    logged_act_error = True
                break

            payload = res.json()
            if isinstance(payload, list):
                all_items.extend(payload)
                break

            records = payload.get("data", [])
            if records:
                all_items.extend(records)

            last_key = payload.get("lastKey")
            if not last_key or not records:
                break
        except Exception as e:
            if is_activity and not logged_act_error:
                print(f"⚠ Activity API Exception: {e}")
                logged_act_error = True
            break

    return all_items


def fetch_branch_day_combined(branch_code, d_str):
    indents_raw = fetch_paginated_endpoint(INDENTS_URL, branch_code, d_str, is_activity=False)
    activity_raw = fetch_paginated_endpoint(ITEM_ACTIVITY_URL, branch_code, d_str, is_activity=True)

    df_ind = None
    df_act = None

    if indents_raw:
        df_ind = pd.json_normalize(indents_raw)
        df_ind["queriedBranchCode"] = branch_code
        df_ind["queriedDate"] = d_str

    if activity_raw:
        df_act = pd.json_normalize(activity_raw)
        df_act["queriedBranchCode"] = branch_code
        df_act["queriedDate"] = d_str

    return df_ind, df_act


date_range = [START_DATE + timedelta(days=x) for x in range((business_date - START_DATE).days + 1)]
tasks = [(b, dt.strftime("%Y-%m-%d")) for dt in date_range for b in target_branches]

print(f"⚡ Dispatching {len(tasks)} location-days across {len(date_range)} days ({START_DATE} to {business_date})...")
start_clock = time.time()

indent_batches = []
activity_batches = []

with ThreadPoolExecutor(max_workers=15) as executor:
    future_to_task = {executor.submit(fetch_branch_day_combined, b, d): (b, d) for b, d in tasks}
    completed = 0
    for future in as_completed(future_to_task):
        df_i, df_a = future.result()
        if df_i is not None and not df_i.empty:
            indent_batches.append(df_i)
        if df_a is not None and not df_a.empty:
            activity_batches.append(df_a)
        completed += 1
        if completed % 500 == 0 or completed == len(tasks):
            print(f"   Progress: {completed}/{len(tasks)} ({(completed / len(tasks)) * 100:.1f}%)")

print(f"⏱ Extraction finished in {round((time.time() - start_clock) / 60, 2)} minutes.")
print(f"📊 Batches collected -> Indents: {len(indent_batches)} | Item Activity: {len(activity_batches)}")


def get_col(df, candidates, default=""):
    for col in candidates:
        if col in df.columns:
            return df[col].fillna(default)
    return pd.Series(default, index=df.index)


# =========================================================
# 1. PROCESS INVENTORY ITEM ACTIVITY (/v1/inventory/item/activity/page)
# =========================================================
act_lookup = {}  # (Date, branchCode, skuCode) -> {received_qty, issued_qty, unit_cost, op_bal, cl_bal}

if activity_batches:
    raw_act_df = pd.concat(activity_batches, ignore_index=True)
    raw_act_df = raw_act_df.merge(meta_df, left_on="queriedBranchCode", right_on="branchCode", how="left")

    act_rows = []
    for _, row in raw_act_df.iterrows():
        dt = str(row.get("queriedDate", ""))[:10]
        b_code = str(row.get("queriedBranchCode", "")).strip()
        s_name = row.get("Store Name", b_code)
        l_type = row.get("Location Type", "Unknown")
        reg = row.get("Region", "Unknown")

        sku = str(row.get("skuCode", "")).strip()
        item_name = str(row.get("itemName", "")).strip()
        item_type = str(row.get("itemType", "")).strip()
        uom = str(row.get("measuringUnit", "")).strip()
        cat = str(row.get("categoryName", "")).strip()

        op_bal = float(row.get("openingBalance") or 0)
        op_cost = float(row.get("openingCost") or 0)
        cl_bal = float(row.get("closingBalance") or 0)
        cl_cost = float(row.get("closingCost") or 0)

        activities = row.get("activities")
        if not isinstance(activities, list):
            activities = []

        t_in_qty = t_in_cost = 0.0
        t_out_qty = t_out_cost = 0.0
        sales_qty = sales_cost = 0.0
        wastage_qty = wastage_cost = 0.0
        grn_qty = grn_cost = 0.0

        for act in activities:
            if not isinstance(act, dict):
                continue
            a_type = str(act.get("type", "")).strip().lower()
            qty = float(act.get("quantity") or 0)
            cost = float(act.get("cost") or 0)

            if "transfer in" in a_type or "indent in" in a_type or "stock in" in a_type:
                t_in_qty += abs(qty)
                t_in_cost += abs(cost)
            elif "transfer out" in a_type or "indent out" in a_type or "issue" in a_type or "dispatch" in a_type:
                t_out_qty += abs(qty)
                t_out_cost += abs(cost)
            elif "purchase" in a_type or "grn" in a_type:
                grn_qty += abs(qty)
                grn_cost += abs(cost)
            elif "sale" in a_type or "consumption" in a_type:
                sales_qty += abs(qty)
                sales_cost += abs(cost)
            elif "wastage" in a_type or "damage" in a_type or "spoilage" in a_type:
                wastage_qty += abs(qty)
                wastage_cost += abs(cost)

        received_val = t_in_qty + grn_qty
        issued_val = t_out_qty

        act_lookup[(dt, b_code, sku)] = {
            "received_qty": received_val,
            "issued_qty": issued_val,
            "op_bal": op_bal,
            "cl_bal": cl_bal,
            "unit_cost": (t_in_cost / t_in_qty) if t_in_qty > 0 else ((t_out_cost / t_out_qty) if t_out_qty > 0 else 0.0)
        }

        act_rows.append({
            "Date": dt,
            "Branch Code": b_code,
            "Store Name": s_name,
            "Location Type": l_type,
            "Region": reg,
            "skuCode": sku,
            "itemName": item_name,
            "itemType": item_type,
            "measuringUnit": uom,
            "categoryName": cat,
            "openingBalance": op_bal,
            "openingCost": op_cost,
            "closingBalance": cl_bal,
            "closingCost": cl_cost,
            "Transfer In Qty": t_in_qty,
            "Transfer In Cost": t_in_cost,
            "Transfer Out Qty": t_out_qty,
            "Transfer Out Cost": t_out_cost,
            "GRN Qty": grn_qty,
            "Sales Qty": sales_qty,
            "Wastage Qty": wastage_qty
        })

    act_df = pd.DataFrame(act_rows)
    act_df["YearMonth"] = act_df["Date"].str.slice(0, 7)
    for ym, m_df in act_df.groupby("YearMonth"):
        if len(ym) == 7:
            m_file = os.path.join(ACTIVITY_DIR, f"{ym}.csv")
            chunk = m_df.drop(columns=["YearMonth"])
            if os.path.exists(m_file):
                ex = pd.read_csv(m_file, dtype={"Branch Code": str, "skuCode": str})
                ret = ex[~ex["Date"].astype(str).isin(chunk["Date"].unique())]
                chunk = pd.concat([ret, chunk], ignore_index=True)
            chunk.sort_values(by=["Date", "Location Type", "Store Name", "skuCode"]).to_csv(m_file, index=False)
            print(f"💾 Saved {len(chunk)} activity rows to {m_file}")


# =========================================================
# 2. PROCESS INDENTS & MERGE OPENING/CLOSING + ISSUED/RECEIVED
# =========================================================
if indent_batches:
    raw_ind_df = pd.concat(indent_batches, ignore_index=True)
    item_list_col = next((c for c in ["items", "indentItems", "lineItems"] if c in raw_ind_df.columns), None)

    if item_list_col:
        exploded = raw_ind_df.explode(item_list_col)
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
        flat_df = raw_ind_df.copy()

    flat_df = flat_df.merge(meta_df, left_on="queriedBranchCode", right_on="branchCode", how="left")

    clean_df = pd.DataFrame()
    clean_df["Date"] = get_col(flat_df, ["indentDate", "createdDate", "queriedDate"]).astype(str).str.slice(0, 10)
    clean_df["Branch Code"] = flat_df["queriedBranchCode"]
    clean_df["Store Name"] = flat_df["Store Name"].fillna(flat_df["queriedBranchCode"])
    clean_df["Location Type"] = flat_df["Location Type"].fillna("Unknown")
    clean_df["Region"] = flat_df["Region"].fillna("Unknown")

    clean_df["Indent Number"] = get_col(flat_df, ["indentNumber", "number", "documentNumber", "id"]).astype(str).str.strip()
    clean_df["Status"] = get_col(flat_df, ["status", "indentStatus"]).astype(str).str.strip()
    clean_df["From Branch"] = get_col(flat_df, [
        "fromBranch.name", "fromBranch.code", "fromBranchCode", "fromBranchName", "sourceBranchCode", "supplierBranchCode"
    ]).astype(str).str.strip()
    clean_df["To Branch"] = get_col(flat_df, [
        "toBranch.name", "toBranch.code", "toBranchCode", "toBranchName", "targetBranchCode", "deliveryBranchCode"
    ]).astype(str).str.strip()
    clean_df["Delivery Date"] = get_col(flat_df, ["deliveryDate", "expectedDeliveryDate"]).astype(str).str.slice(0, 10)

    clean_df["skuCode"] = get_col(flat_df, ["item_skuCode", "item_sku", "item_code", "item_itemCode"]).astype(str).str.strip()
    clean_df["itemName"] = get_col(flat_df, ["item_itemName", "item_name", "item_shortName"]).astype(str).str.strip()
    clean_df["categoryName"] = get_col(flat_df, ["item_categoryName", "item_category"]).astype(str).str.strip()
    clean_df["measuringUnit"] = get_col(flat_df, ["item_measuringUnit", "item_uom", "item_unit"]).astype(str).str.strip()

    clean_df["Requested Qty"] = pd.to_numeric(get_col(flat_df, ["item_requestedQuantity", "item_indentQuantity", "item_quantity"], 0), errors="coerce").fillna(0)
    raw_issued = pd.to_numeric(get_col(flat_df, ["item_issuedQuantity", "item_dispatchedQuantity", "item_approvedQuantity"], 0), errors="coerce").fillna(0)
    raw_received = pd.to_numeric(get_col(flat_df, ["item_receivedQuantity", "item_inwardQuantity"], 0), errors="coerce").fillna(0)
    raw_cost = pd.to_numeric(get_col(flat_df, ["item_unitPrice", "item_costPrice", "item_rate"], 0), errors="coerce").fillna(0)
    clean_df["Total Amount"] = pd.to_numeric(get_col(flat_df, ["item_totalAmount", "item_netAmount", "item_amount"], 0), errors="coerce").fillna(0)

    enriched_issued, enriched_received, enriched_cost, enriched_open, enriched_close = [], [], [], [], []

    for idx, r in clean_df.iterrows():
        dt = r["Date"]
        del_dt = r["Delivery Date"] if len(r["Delivery Date"]) == 10 else dt
        b_code = r["Branch Code"]
        sku = r["skuCode"]

        act_same = act_lookup.get((dt, b_code, sku), {})
        act_del = act_lookup.get((del_dt, b_code, sku), {})

        iss = raw_issued.iloc[idx] or act_same.get("issued_qty", 0) or act_del.get("issued_qty", 0)
        rec = raw_received.iloc[idx] or act_del.get("received_qty", 0) or act_same.get("received_qty", 0)
        uc = raw_cost.iloc[idx] or ((r["Total Amount"] / r["Requested Qty"]) if r["Requested Qty"] > 0 else 0)
        op_b = act_same.get("op_bal", 0)
        cl_b = act_same.get("cl_bal", 0)

        enriched_issued.append(round(iss, 3))
        enriched_received.append(round(rec, 3))
        enriched_cost.append(round(uc, 2))
        enriched_open.append(round(op_b, 3))
        enriched_close.append(round(cl_b, 3))

    clean_df["Issued Qty"] = enriched_issued
    clean_df["Received Qty"] = enriched_received
    clean_df["Opening Stock"] = enriched_open
    clean_df["Closing Stock"] = enriched_close
    clean_df["Unit Cost"] = enriched_cost

    clean_df = clean_df.drop_duplicates(
        subset=["Date", "Branch Code", "Indent Number", "skuCode", "Requested Qty"]
    )

    clean_df["YearMonth"] = clean_df["Date"].str.slice(0, 7)
    for ym, month_df in clean_df.groupby("YearMonth"):
        if len(ym) < 7:
            continue
        month_file = os.path.join(INDENTS_DIR, f"{ym}.csv")
        new_chunk = month_df.drop(columns=["YearMonth"])

        if os.path.exists(month_file):
            existing_df = pd.read_csv(month_file, dtype={"Branch Code": str, "Indent Number": str, "skuCode": str})
            # Drop legacy duplicate columns if present from earlier schema
            legacy_cols = [c for c in ["Location Name", "SKU Code", "Item Name", "Category Name", "UOM"] if c in existing_df.columns]
            if legacy_cols:
                existing_df = existing_df.drop(columns=legacy_cols)
            fresh_dates = new_chunk["Date"].unique().tolist()
            retained = existing_df[~existing_df["Date"].astype(str).isin(fresh_dates)]
            final_df = pd.concat([retained, new_chunk], ignore_index=True)
        else:
            final_df = new_chunk

        final_df = final_df.sort_values(by=["Date", "Location Type", "Store Name", "Indent Number"])
        final_df.to_csv(month_file, index=False)
        print(f"💾 Saved {len(final_df)} indent rows to {month_file}")

all_months = sorted([f.replace(".csv", "") for f in os.listdir(INDENTS_DIR) if f.endswith(".csv") and len(f) == 11])
index_payload = {
    "updated_at": datetime.now(IST).isoformat(),
    "months": all_months,
    "locations_tracked": len(target_branches),
    "coco_stores": coco_count,
    "warehouses": wh_count
}
with open(os.path.join(INDENTS_DIR, "index.json"), "w") as f:
    json.dump(index_payload, f, indent=2)

print("✅ Indents & Item Activity sync completed successfully.")
