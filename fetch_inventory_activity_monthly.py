import os
import ast
import json
import time
import random
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import jwt
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import pandas as pd

# =========================================================
# CONFIGURATION
# =========================================================
API_KEY = (os.getenv("API_KEY") or os.getenv("RISTA_API_KEY") or "").strip().strip('"').strip("'")
SECRET_KEY = (os.getenv("SECRET_KEY") or os.getenv("RISTA_SECRET_KEY") or "").strip().strip('"').strip("'")
BASE_URL = "https://api.ristaapps.com/v1"

HELP_SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/"
    "1CVUS-BSBfDIoQI4Yk2GB4_Zp1CIJRF-9YRfpvCih-FM/export?format=csv&gid=1217602119"
)

WAREHOUSE_KEYWORDS = ["WAREHOUSE"]
COCO_CODE_PREFIXES = ["FZB", "CFI"]
EXTRA_COCO_CODES = {"610750_FB", "46094"}
EXCLUDED_CODES = {"a", "..", "tes", "Test", "T3PLW", "DND", "DND1", "ROM"}

IST = timezone(timedelta(hours=5, minutes=30))
YESTERDAY = datetime.now(IST).date() - timedelta(days=1)

# Date window: defaults to 2026-09-01 through yesterday (override via env vars)
START_DATE_STR = (os.getenv("START_DATE") or "2026-09-01").strip()
END_DATE_STR = (os.getenv("END_DATE") or YESTERDAY.strftime("%Y-%m-%d")).strip()

# FETCH_MODE:
#   "full"         -> fetches all 82 COCO stores + Warehouses for the date range (default)
#   "missing_only" -> for months that already have raw_activity_YYYY_MM.csv.gz, fetches only
#                     stores missing from that file (e.g. the 9 CFI/numeric outlets) and
#                     rebuilds dashboard_agg_YYYY_MM.json in ~2 mins instead of a full re-pull
FETCH_MODE = (os.getenv("FETCH_MODE") or "full").strip().lower()

BASE_DATA_DIR = "inventory_activity_data"
os.makedirs(BASE_DATA_DIR, exist_ok=True)

MAX_WORKERS = 20

METRIC_COLS = [
    "Sale Qty", "Sale Cost",
    "Transfer Out Qty", "Transfer Out Cost",
    "Transfer In Qty", "Transfer In Cost",
    "Variance Qty", "Variance Cost",
    "Shrinkage Qty", "Shrinkage Cost",
]

# =========================================================
# PERSISTENT HTTP SESSION & JWT CACHE
# =========================================================
def build_session():
    session = requests.Session()
    retry_strategy = Retry(
        total=2,
        backoff_factor=0.4,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False
    )
    adapter = HTTPAdapter(
        pool_connections=MAX_WORKERS + 6,
        pool_maxsize=MAX_WORKERS + 6,
        max_retries=retry_strategy
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session

SESSION = build_session()
_token_lock = threading.Lock()
_cached_token = None
_cached_token_iat = 0

def get_auth_headers():
    global _cached_token, _cached_token_iat
    now = int(time.time())
    with _token_lock:
        if _cached_token is None or (now - _cached_token_iat) >= 25:
            payload = {"iss": API_KEY, "iat": now}
            tok = jwt.encode(payload, SECRET_KEY, algorithm="HS256")
            if isinstance(tok, bytes):
                tok = tok.decode("utf-8")
            _cached_token = tok
            _cached_token_iat = now
        token = _cached_token

    return {
        "x-api-key": API_KEY,
        "x-api-token": token,
        "Content-Type": "application/json",
        "Connection": "keep-alive"
    }

def rista_get(path, params=None, retries=3):
    url = f"{BASE_URL}{path}"
    for attempt in range(1, retries + 1):
        try:
            resp = SESSION.get(url, headers=get_auth_headers(), params=params, timeout=(6, 15))
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 401:
                global _cached_token
                with _token_lock:
                    _cached_token = None
                time.sleep(0.3)
                continue
            if resp.status_code == 429:
                time.sleep((1.0 * attempt) + random.uniform(0.1, 0.5))
                continue
            print(f"  [HTTP {resp.status_code}] {path} params={params}", flush=True)
            return None
        except requests.RequestException as exc:
            if attempt == retries:
                print(f"  [Skip after {retries} tries] {params}: {exc}", flush=True)
                return None
            time.sleep((0.8 * attempt) + random.uniform(0.1, 0.4))
    return None

# =========================================================
# STEP 1: DISCOVER ALL 82 HELP-SHEET COCO OUTLETS & WAREHOUSES
# =========================================================
def load_helpsheet_codes():
    try:
        hs_df = pd.read_csv(HELP_SHEET_CSV_URL)
        col_map = {str(c).strip().lower(): c for c in hs_df.columns}
        if "branchcode" in col_map:
            codes = {
                str(x).strip().upper()
                for x in hs_df[col_map["branchcode"]].dropna()
                if str(x).strip()
            }
            if codes:
                print(f"Loaded {len(codes)} active branch codes from Help Sheet.", flush=True)
                return codes
    except Exception as exc:
        print(f"Help Sheet CSV fallback to prefix/code list ({exc})", flush=True)
    return set()

def get_target_stores():
    print("Fetching store list from /inventory/store/list...", flush=True)
    stores_resp = rista_get("/inventory/store/list")
    if not stores_resp:
        raise RuntimeError("Failed to fetch store list. Check API_KEY and SECRET_KEY.")

    hs_codes = load_helpsheet_codes()
    store_list = stores_resp if isinstance(stores_resp, list) else stores_resp.get("stores", stores_resp.get("data", []))
    matched_stores = []

    for store in store_list:
        code = str(store.get("storeCode") or store.get("code") or "").strip()
        name = str(store.get("storeName") or store.get("name") or "").strip()
        code_up = code.upper()

        if not code or code in EXCLUDED_CODES:
            continue

        is_warehouse = any(kw in name.upper() for kw in WAREHOUSE_KEYWORDS)
        if hs_codes:
            is_coco = code_up in hs_codes
        else:
            is_coco = (
                any(code_up.startswith(pfx) for pfx in COCO_CODE_PREFIXES)
                or (code_up in EXTRA_COCO_CODES)
            )

        if is_warehouse or is_coco:
            matched_stores.append({
                "storeCode": code,
                "storeName": name,
                "category": "WAREHOUSE" if is_warehouse else "COCO"
            })

    wh_count = sum(1 for s in matched_stores if s["category"] == "WAREHOUSE")
    coco_count = sum(1 for s in matched_stores if s["category"] == "COCO")
    print(f"Selected {len(matched_stores)} stores ({wh_count} Warehouses, {coco_count} COCO outlets).", flush=True)
    return matched_stores

# =========================================================
# STEP 2: FETCH SINGLE STORE-DAY & EXTRACT METRICS + STOCKOUTS
# =========================================================
def parse_stockout_timings(raw_timings):
    if not raw_timings:
        return 0, ""
    if isinstance(raw_timings, str):
        if raw_timings.strip() in ("", "[]", "None", "nan"):
            return 0, ""
        try:
            timings = ast.literal_eval(raw_timings)
        except (ValueError, SyntaxError):
            timings = [raw_timings]
    elif isinstance(raw_timings, list):
        timings = raw_timings
    else:
        return 0, ""

    clean_ts = sorted([str(t).strip() for t in timings if t])
    if not clean_ts:
        return 0, ""

    first_ts = clean_ts[0]
    first_time = first_ts[11:16] if "T" in first_ts and len(first_ts) >= 16 else first_ts
    return len(clean_ts), first_time

def fetch_store_day(store_code, store_name, category, day_str):
    all_records = []
    last_key = None

    while True:
        params = {"branch": store_code, "day": day_str}
        if last_key:
            params["lastKey"] = last_key

        data = rista_get("/inventory/item/activity/page", params=params)
        if not data:
            break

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
            sale_qty = sale_cost = 0.0
            tout_qty = tout_cost = 0.0
            tin_qty = tin_cost = 0.0
            var_qty = var_cost = 0.0
            shrink_qty = shrink_cost = 0.0

            for act in (row.get("activities") or []):
                if not isinstance(act, dict):
                    continue
                act_type = str(act.get("type", "")).strip().lower()
                raw_qty = float(act.get("quantity") or 0.0)
                raw_cost = float(act.get("cost") or 0.0)

                if act_type == "sales":
                    sale_qty += abs(raw_qty)
                    sale_cost += abs(raw_cost)
                elif act_type == "transfer out":
                    tout_qty += abs(raw_qty)
                    tout_cost += abs(raw_cost)
                elif act_type in ("transfer in", "transferin"):
                    tin_qty += abs(raw_qty)
                    tin_cost += abs(raw_cost)
                elif act_type in ("variance", "audit", "adjustment"):
                    var_qty += raw_qty
                    var_cost += raw_cost
                elif act_type == "shrinkage":
                    shrink_qty += abs(raw_qty)
                    shrink_cost += abs(raw_cost)

            so_count, first_so_time = parse_stockout_timings(row.get("stockOutTimings"))
            closing_bal = float(row.get("closingBalance") or 0.0)
            opening_bal = float(row.get("openingBalance") or 0.0)

            is_stockout = 1 if (so_count > 0 or (closing_bal <= 0 and (opening_bal > 0 or sale_qty > 0))) else 0

            row["Sale Qty"] = round(sale_qty, 4)
            row["Sale Cost"] = round(sale_cost, 4)
            row["Transfer Out Qty"] = round(tout_qty, 4)
            row["Transfer Out Cost"] = round(tout_cost, 4)
            row["Transfer In Qty"] = round(tin_qty, 4)
            row["Transfer In Cost"] = round(tin_cost, 4)
            row["Variance Qty"] = round(var_qty, 4)
            row["Variance Cost"] = round(var_cost, 4)
            row["Shrinkage Qty"] = round(shrink_qty, 4)
            row["Shrinkage Cost"] = round(shrink_cost, 4)
            row["isStockOut"] = is_stockout
            row["stockOutCount"] = so_count
            row["firstStockOutTime"] = first_so_time

            row["storeCode"] = store_code
            row["storeName"] = store_name
            row["storeCategory"] = category
            row["businessDate"] = day_str
            all_records.append(row)

        if not next_key or next_key == last_key:
            break
        last_key = next_key

    return all_records

# =========================================================
# STEP 3: BUILD DASHBOARD JSON & SAVE MONTHLY PARTITION
# =========================================================
def compute_max_streak(dates_sorted, so_flags):
    max_s = cur_s = 0
    prev_dt = None
    for d_str, flag in zip(dates_sorted, so_flags):
        dt = datetime.strptime(d_str, "%Y-%m-%d").date()
        if flag == 1:
            if prev_dt and (dt - prev_dt).days == 1:
                cur_s += 1
            else:
                cur_s = 1
            if cur_s > max_s:
                max_s = cur_s
        else:
            cur_s = 0
        prev_dt = dt
    return max_s

def order_columns(df):
    priority_cols = [
        "businessDate", "storeCategory", "storeCode", "storeName",
        "skuCode", "itemName", "itemType", "measuringUnit", "categoryName",
        "activity", "activities", *METRIC_COLS,
        "isStockOut", "stockOutCount", "firstStockOutTime", "stockOutTimings",
        "openingBalance", "openingCost", "closingBalance", "closingCost"
    ]
    ordered = [c for c in priority_cols if c in df.columns] + [
        c for c in df.columns if c not in priority_cols
    ]
    return df[ordered].sort_values(["businessDate", "storeCode", "skuCode"])

def get_sku_last_sale_dates(base_dir, current_month_key, df_current):
    """Finds the latest COCO sale date per SKU across current + up to 3 prior months."""
    last_sale = {}
    sales_cur = df_current[(df_current["storeCategory"] == "COCO") & (df_current["Sale Qty"] > 0)]
    if not sales_cur.empty:
        for sku, dt in sales_cur.groupby("skuCode")["businessDate"].max().items():
            last_sale[str(sku)] = str(dt)

    prev_months = sorted([
        d for d in os.listdir(base_dir)
        if os.path.isdir(os.path.join(base_dir, d)) and d < current_month_key
    ], reverse=True)[:3]

    for m in prev_months:
        gz_path = os.path.join(base_dir, m, f"raw_activity_{m}.csv.gz")
        if not os.path.exists(gz_path):
            continue
        try:
            prev_df = pd.read_csv(
                gz_path,
                compression="gzip",
                usecols=lambda c: c in {"businessDate", "storeCategory", "skuCode", "Sale Qty"},
                low_memory=False
            )
            prev_sales = prev_df[
                (prev_df["storeCategory"] == "COCO")
                & (pd.to_numeric(prev_df["Sale Qty"], errors="coerce") > 0)
            ]
            if not prev_sales.empty:
                for sku, dt in prev_sales.groupby("skuCode")["businessDate"].max().items():
                    s_key = str(sku)
                    if s_key not in last_sale or str(dt) > last_sale[s_key]:
                        last_sale[s_key] = str(dt)
        except Exception:
            continue

    return last_sale

def build_dashboard_json(month_key, df_month):
    num_cols = METRIC_COLS + [
        "openingBalance", "openingCost", "closingBalance", "closingCost",
        "isStockOut", "stockOutCount"
    ]
    for col in num_cols:
        if col not in df_month.columns:
            df_month[col] = 0.0
        df_month[col] = pd.to_numeric(df_month[col], errors="coerce").fillna(0.0)

    df_month["skuCode"] = df_month["skuCode"].astype(str)
    df_month["itemName"] = df_month.get("itemName", pd.Series("", index=df_month.index)).fillna("").astype(str)
    df_month["categoryName"] = df_month.get("categoryName", pd.Series("Uncategorized", index=df_month.index)).fillna("Uncategorized").astype(str)
    df_month["measuringUnit"] = df_month.get("measuringUnit", pd.Series("", index=df_month.index)).fillna("").astype(str)
    df_month["firstStockOutTime"] = df_month.get("firstStockOutTime", pd.Series("", index=df_month.index)).fillna("").astype(str)

    min_date = df_month["businessDate"].min()
    max_date = df_month["businessDate"].max()
    max_dt_obj = datetime.strptime(max_date, "%Y-%m-%d").date()
    total_days = int(df_month["businessDate"].nunique())

    # Live SKU last-sale lookup across current + prior 3 months
    last_sale_map = get_sku_last_sale_dates(BASE_DATA_DIR, month_key, df_month)

    df_sorted = df_month.sort_values("businessDate")
    first_day_df = (
        df_sorted[df_sorted["businessDate"] == min_date]
        .groupby(["storeCode", "skuCode"], as_index=False)[["openingBalance", "openingCost"]]
        .first()
    )
    last_day_df = (
        df_sorted[df_sorted["businessDate"] == max_date]
        .groupby(["storeCode", "skuCode"], as_index=False)[["closingBalance", "closingCost"]]
        .last()
    )

    latest_df = df_sorted[df_sorted["businessDate"] == max_date].copy()
    wh_sku_latest = (
        latest_df[latest_df["storeCategory"] == "WAREHOUSE"]
        .groupby("skuCode", as_index=False)["closingBalance"]
        .sum()
    )
    wh_sku_map = dict(zip(wh_sku_latest["skuCode"], wh_sku_latest["closingBalance"]))

    # 1. Store x SKU Aggregations + Streak + Live SKU Metadata
    grp_cols = ["storeCategory", "storeCode", "storeName", "categoryName", "skuCode", "itemName", "measuringUnit"]
    agg_df = (
        df_month.groupby(grp_cols, as_index=False)[METRIC_COLS + ["isStockOut"]]
        .sum()
        .rename(columns={"isStockOut": "stockOutDays"})
    )
    agg_df = agg_df.merge(first_day_df, on=["storeCode", "skuCode"], how="left")
    agg_df = agg_df.merge(last_day_df, on=["storeCode", "skuCode"], how="left")
    agg_df = agg_df.fillna(0.0)

    streak_rows = []
    for (s_code, sku), grp in df_sorted.groupby(["storeCode", "skuCode"]):
        streak = compute_max_streak(grp["businessDate"].tolist(), grp["isStockOut"].astype(int).tolist())
        so_times = [t for t in grp["firstStockOutTime"].tolist() if t]
        avg_so_time = sorted(so_times)[len(so_times) // 2] if so_times else ""
        streak_rows.append({
            "storeCode": s_code,
            "skuCode": sku,
            "maxConsecutiveSoDays": streak,
            "medianStockOutTime": avg_so_time
        })

    if streak_rows:
        agg_df = agg_df.merge(pd.DataFrame(streak_rows), on=["storeCode", "skuCode"], how="left")
    else:
        agg_df["maxConsecutiveSoDays"] = 0
        agg_df["medianStockOutTime"] = ""

    agg_df["whLatestClosingQty"] = agg_df["skuCode"].map(wh_sku_map).fillna(0.0).round(2)
    agg_df["lastSaleDate"] = agg_df["skuCode"].map(last_sale_map).fillna("")
    agg_df["daysSinceLastSale"] = agg_df["lastSaleDate"].apply(
        lambda d: (max_dt_obj - datetime.strptime(d, "%Y-%m-%d").date()).days if d else 999
    )

    active_mask = (
        (agg_df[METRIC_COLS].abs().sum(axis=1) > 0)
        | (agg_df["openingBalance"] != 0)
        | (agg_df["closingBalance"] != 0)
        | (agg_df["stockOutDays"] > 0)
    )
    agg_df = agg_df[active_mask].copy()

    for col in METRIC_COLS + ["openingBalance", "openingCost", "closingBalance", "closingCost"]:
        agg_df[col] = agg_df[col].round(3)

    # 2. Daily Trend (Sales, Transfer Out, Transfer In, Stockouts)
    daily_df = (
        df_month.groupby(["businessDate", "storeCategory"], as_index=False)[METRIC_COLS + ["isStockOut"]]
        .sum()
        .rename(columns={"isStockOut": "stockOutSkuCount"})
        .sort_values("businessDate")
    )
    for col in METRIC_COLS:
        daily_df[col] = daily_df[col].round(2)

    # 3. Daily Transfer-In & Transfer-Out Store/Warehouse Breakup
    tr_df = df_month[(df_month["Transfer Out Qty"] > 0) | (df_month["Transfer In Qty"] > 0)].copy()
    if not tr_df.empty:
        tr_df["trOutSkuFlag"] = (tr_df["Transfer Out Qty"] > 0).astype(int)
        tr_df["trInSkuFlag"] = (tr_df["Transfer In Qty"] > 0).astype(int)
        daily_transfers_df = (
            tr_df.groupby(["businessDate", "storeCategory", "storeCode", "storeName"], as_index=False)
            .agg(
                transferOutSkus=("trOutSkuFlag", "sum"),
                transferOutQty=("Transfer Out Qty", "sum"),
                transferOutCost=("Transfer Out Cost", "sum"),
                transferInSkus=("trInSkuFlag", "sum"),
                transferInQty=("Transfer In Qty", "sum"),
                transferInCost=("Transfer In Cost", "sum")
            )
            .sort_values(["businessDate", "transferOutCost", "transferInCost"], ascending=[False, False, False])
        )
        for c in ["transferOutQty", "transferOutCost", "transferInQty", "transferInCost"]:
            daily_transfers_df[c] = daily_transfers_df[c].round(2)
    else:
        daily_transfers_df = pd.DataFrame(columns=[
            "businessDate", "storeCategory", "storeCode", "storeName",
            "transferOutSkus", "transferOutQty", "transferOutCost",
            "transferInSkus", "transferInQty", "transferInCost"
        ])

    # 4. Latest Day SKU-level Transfer Breakup for Drilldown
    latest_tr_df = latest_df[(latest_df["Transfer Out Qty"] > 0) | (latest_df["Transfer In Qty"] > 0)].copy()
    if not latest_tr_df.empty:
        latest_sku_tr = latest_tr_df[[
            "storeCategory", "storeCode", "storeName", "categoryName",
            "skuCode", "itemName", "measuringUnit",
            "Transfer Out Qty", "Transfer Out Cost", "Transfer In Qty", "Transfer In Cost"
        ]].sort_values(["Transfer Out Cost", "Transfer In Cost"], ascending=False)
    else:
        latest_sku_tr = pd.DataFrame(columns=[
            "storeCategory", "storeCode", "storeName", "categoryName",
            "skuCode", "itemName", "measuringUnit",
            "Transfer Out Qty", "Transfer Out Cost", "Transfer In Qty", "Transfer In Cost"
        ])

    # 5. Exact Hourly Stockout Timeline (from firstStockOutTime HH:MM)
    so_time_df = df_month[
        (df_month["storeCategory"] == "COCO") & (df_month["firstStockOutTime"].str.len() >= 2)
    ].copy()
    if not so_time_df.empty:
        so_time_df["hour"] = so_time_df["firstStockOutTime"].str.slice(0, 2)
        so_time_df = so_time_df[so_time_df["hour"].str.isdigit()]
        hourly_df = (
            so_time_df.groupby(["businessDate", "hour"], as_index=False)
            .size()
            .rename(columns={"size": "stockOutEvents"})
            .sort_values(["businessDate", "hour"])
        )
    else:
        hourly_df = pd.DataFrame(columns=["businessDate", "hour", "stockOutEvents"])

    # 6. Daily Store Impact Matrix (COCO)
    coco_daily = (
        df_month[df_month["storeCategory"] == "COCO"]
        .groupby(["businessDate", "storeCode", "storeName"], as_index=False)
        .agg(
            stockOutSkus=("isStockOut", "sum"),
            totalTrackedSkus=("skuCode", "count"),
            saleCost=("Sale Cost", "sum"),
            transferInQty=("Transfer In Qty", "sum")
        )
        .sort_values(["businessDate", "stockOutSkus"], ascending=[True, False])
    )
    coco_daily["stockOutPct"] = ((coco_daily["stockOutSkus"] / coco_daily["totalTrackedSkus"].replace(0, 1)) * 100).round(1)
    coco_daily["saleCost"] = coco_daily["saleCost"].round(2)

    return {
        "month": month_key,
        "dateFrom": min_date,
        "dateTo": max_date,
        "totalDays": total_days,
        "generatedAt": datetime.now(IST).isoformat(),
        "dailyTrend": daily_df.to_dict(orient="records"),
        "dailyTransfers": daily_transfers_df.to_dict(orient="records"),
        "latestDaySkuTransfers": latest_sku_tr.to_dict(orient="records"),
        "hourlyStockouts": hourly_df.to_dict(orient="records"),
        "dailyStoreStockouts": coco_daily.to_dict(orient="records"),
        "storeSkuRows": agg_df.to_dict(orient="records")
    }

def save_month_partition(month_key, new_records, merge_missing_only=False):
    month_dir = os.path.join(BASE_DATA_DIR, month_key)
    os.makedirs(month_dir, exist_ok=True)

    raw_gz_path = os.path.join(month_dir, f"raw_activity_{month_key}.csv.gz")
    dash_json_path = os.path.join(month_dir, f"dashboard_agg_{month_key}.json")

    df_new = order_columns(pd.json_normalize(new_records)) if new_records else pd.DataFrame()

    if os.path.exists(raw_gz_path):
        df_old = pd.read_csv(raw_gz_path, compression="gzip", low_memory=False)
        if not df_new.empty:
            if merge_missing_only:
                # Upsert only the newly fetched (businessDate, storeCode) pairs
                new_keys = set(zip(df_new["businessDate"].astype(str), df_new["storeCode"].astype(str)))
                old_mask = [
                    (str(d), str(s)) not in new_keys
                    for d, s in zip(df_old["businessDate"], df_old["storeCode"])
                ]
                df_combined = order_columns(pd.concat([df_old[old_mask], df_new], ignore_index=True))
            else:
                # Full mode: replace all fetched businessDates cleanly
                fetched_dates = set(df_new["businessDate"].unique())
                df_old = df_old[~df_old["businessDate"].isin(fetched_dates)]
                df_combined = order_columns(pd.concat([df_old, df_new], ignore_index=True))
        else:
            df_combined = order_columns(df_old)
    else:
        if df_new.empty:
            print(f"  No records to save for {month_key}.", flush=True)
            return
        df_combined = df_new

    df_combined.to_csv(raw_gz_path, index=False, compression="gzip")

    dash_payload = build_dashboard_json(month_key, df_combined)
    with open(dash_json_path, "w", encoding="utf-8") as jf:
        json.dump(dash_payload, jf, separators=(",", ":"))

    coco_cnt = df_combined[df_combined["storeCategory"] == "COCO"]["storeCode"].nunique()
    wh_cnt = df_combined[df_combined["storeCategory"] == "WAREHOUSE"]["storeCode"].nunique()
    print(
        f"  [Saved {month_key}] Stores: {coco_cnt} COCO + {wh_cnt} WH | "
        f"Raw rows: {len(df_combined):,} | "
        f"Dashboard SKU rows: {len(dash_payload['storeSkuRows']):,}",
        flush=True
    )

def update_manifest():
    months = sorted([
        d for d in os.listdir(BASE_DATA_DIR)
        if os.path.isdir(os.path.join(BASE_DATA_DIR, d))
        and os.path.exists(os.path.join(BASE_DATA_DIR, d, f"dashboard_agg_{d}.json"))
    ])
    manifest = {
        "updatedAt": datetime.now(IST).isoformat(),
        "availableMonths": months
    }
    with open(os.path.join(BASE_DATA_DIR, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    print(f"Updated manifest.json with months: {months}", flush=True)

# =========================================================
# MAIN EXECUTION
# =========================================================
def main():
    if not API_KEY or not SECRET_KEY:
        raise RuntimeError("API_KEY and SECRET_KEY environment variables are required.")

    start_dt = datetime.strptime(START_DATE_STR, "%Y-%m-%d").date()
    end_dt = datetime.strptime(END_DATE_STR, "%Y-%m-%d").date()
    if start_dt > end_dt:
        raise ValueError(f"START_DATE ({start_dt}) cannot be after END_DATE ({end_dt}).")

    stores = get_target_stores()

    dates_by_month = defaultdict(list)
    curr = start_dt
    while curr <= end_dt:
        dates_by_month[curr.strftime("%Y_%m")].append(curr.strftime("%Y-%m-%d"))
        curr += timedelta(days=1)

    print(
        f"\nMonthly sync: {start_dt} to {end_dt} across {len(dates_by_month)} month(s) "
        f"[FETCH_MODE={FETCH_MODE}]\n",
        flush=True
    )

    for month_key in sorted(dates_by_month.keys()):
        m_dates = dates_by_month[month_key]
        t_m = time.time()
        raw_gz_path = os.path.join(BASE_DATA_DIR, month_key, f"raw_activity_{month_key}.csv.gz")

        target_stores = stores
        merge_missing_only = False

        if FETCH_MODE == "missing_only" and os.path.exists(raw_gz_path):
            existing_codes = set(
                pd.read_csv(raw_gz_path, compression="gzip", usecols=["storeCode"], low_memory=False)["storeCode"]
                .dropna().astype(str).str.strip().str.upper().unique()
            )
            target_stores = [s for s in stores if s["storeCode"].upper() not in existing_codes]
            merge_missing_only = True
            print(
                f"=== Month {month_key}: {len(target_stores)} missing store(s) to fetch "
                f"({len(existing_codes)} already in raw archive) ===",
                flush=True
            )
        else:
            print(
                f"=== Month {month_key}: {m_dates[0]} to {m_dates[-1]} "
                f"({len(m_dates)} days x {len(target_stores)} stores) ===",
                flush=True
            )

        month_records = []
        if target_stores:
            tasks = [(s["storeCode"], s["storeName"], s["category"], d) for s in target_stores for d in m_dates]
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                futures = [executor.submit(fetch_store_day, *t) for t in tasks]
                completed = 0
                for future in as_completed(futures):
                    completed += 1
                    rows = future.result()
                    if rows:
                        month_records.extend(rows)
                    if completed % 100 == 0 or completed == len(futures):
                        print(
                            f"  Progress {month_key}: {completed}/{len(futures)} store-days "
                            f"({len(month_records):,} rows)",
                            flush=True
                        )

        save_month_partition(month_key, month_records, merge_missing_only=merge_missing_only)
        print(f"  Month {month_key} completed in {(time.time() - t_m):.1f}s\n", flush=True)

    update_manifest()

if __name__ == "__main__":
    main()
