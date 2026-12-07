import os
import json
import time
import jwt
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

# =========================================================
# CONFIGURATION
# =========================================================
RISTA_API_KEY = os.environ.get("API_KEY") or os.environ["RISTA_API_KEY"]
RISTA_SECRET_KEY = os.environ.get("SECRET_KEY") or os.environ["RISTA_SECRET_KEY"]
GSHEET_KEY = "1PhVeFoPERJODrGPW68ORAO0kJjToB5ZYMY-yOkGTWDk"

BASE_URL = "https://api.ristaapps.com/v1"
BRANCH_LIST_URL = f"{BASE_URL}/branch/list"
SALES_PAGE_URL = f"{BASE_URL}/sales/page"

DATA_DIR = "historical_data"
os.makedirs(DATA_DIR, exist_ok=True)

# Reusable connection-pooled HTTP session (eliminates repeated SSL handshakes)
session = requests.Session()
retries = Retry(
    total=4,
    backoff_factor=0.6,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET"]
)
adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=retries)
session.mount("https://", adapter)

_TOKEN_CACHE = {"token": "", "exp": 0}


def get_headers():
    now = int(time.time())
    if now >= _TOKEN_CACHE["exp"] - 30:
        exp = now + 600
        _TOKEN_CACHE["token"] = jwt.encode(
            {"iss": RISTA_API_KEY, "iat": now, "exp": exp},
            RISTA_SECRET_KEY,
            algorithm="HS256"
        )
        _TOKEN_CACHE["exp"] = exp
    return {
        "x-api-key": RISTA_API_KEY,
        "x-api-token": _TOKEN_CACHE["token"],
        "Content-Type": "application/json"
    }


def load_stores_and_mappings():
    creds = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_CREDENTIALS"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
    )
    client = gspread.authorize(creds)
    ws = client.open_by_key(GSHEET_KEY).worksheet("Help Sheet")
    all_values = ws.get_all_values()

    store_rows = [row[:3] for row in all_values if len(row) >= 3 and any(c.strip() for c in row[:3])]
    helpsheet_meta = {}
    for row in store_rows[1:]:
        b_code = str(row[0]).strip()
        if b_code and b_code.lower() != "branchcode":
            helpsheet_meta[b_code] = {
                "Store Name": str(row[1]).strip(),
                "Ownership": str(row[2]).strip() or "COCO",
                "Region": ""
            }

    channel_map = {}
    for row in all_values[3:]:
        if len(row) >= 7:
            ch = str(row[5]).strip()
            sg = str(row[6]).strip()
            if ch and sg and ch.lower() != "channel":
                channel_map[ch.lower()] = sg

    all_stores = {}
    res = session.get(BRANCH_LIST_URL, headers=get_headers(), timeout=25)
    if res.status_code == 200:
        payload = res.json()
        branches = payload if isinstance(payload, list) else payload.get("data", [])
        for b in branches:
            code = str(b.get("branchCode") or b.get("code") or "").strip()
            if not code:
                continue
            name = str(b.get("branchName") or b.get("name") or "").strip()
            state = str(b.get("state") or b.get("branchState") or "").strip()
            raw_labels = b.get("branchLabels") or b.get("labels") or []
            labels_str = (
                " ".join(str(lbl.get("name") if isinstance(lbl, dict) else lbl) for lbl in raw_labels).upper()
                if isinstance(raw_labels, list) else str(raw_labels).upper()
            )

            hs_info = helpsheet_meta.get(code, {})
            ownership = hs_info.get("Ownership") or (
                "FOFO" if "FOFO" in labels_str else
                ("FOCO" if "FOCO" in labels_str else
                 ("COCO" if "COCO" in labels_str else "Others"))
            )
            all_stores[code] = {
                "Store Name": name or hs_info.get("Store Name") or code,
                "Ownership": ownership,
                "Region": state
            }

    for code, info in helpsheet_meta.items():
        if code not in all_stores:
            all_stores[code] = info

    print(f"✅ Loaded {len(all_stores)} stores and {len(channel_map)} channel mappings.")
    return all_stores, channel_map


def resolve_source_group(raw_channel, channel_map, tags_str):
    if "toing" in tags_str.lower():
        return "Toing"
    if not raw_channel:
        return "Others"
    key = raw_channel.lower().strip()
    if key in channel_map:
        return channel_map[key]
    if "swiggy" in key:
        return "Swiggy"
    if "zomato" in key:
        return "Zomato"
    if any(k in key for k in ["in-store", "instore", "pick-up", "pickup"]):
        return "In Store"
    if "ownly" in key:
        return "Ownly"
    if "magicpin" in key:
        return "Magicpin"
    if "website" in key or "delivery" in key:
        return "Website"
    if "hogr" in key:
        return "HOGR"
    return "Others"


def fetch_branch_day(branch_code, store_info, date_str, channel_map):
    rows = []
    page = 1
    while True:
        try:
            res = session.get(
                SALES_PAGE_URL,
                headers=get_headers(),
                params={"branch": branch_code, "day": date_str, "page": page, "limit": 500},
                timeout=30
            )
            if res.status_code != 200:
                break

            data = res.json()
            invoices = data if isinstance(data, list) else data.get("data", [])
            if not invoices:
                break

            for inv in invoices:
                status = str(inv.get("status", "")).strip()
                if status.lower() in ["cancelled", "void", "voided"]:
                    continue

                inv_no = str(inv.get("invoiceNumber", "")).strip()
                brand = str(inv.get("brandName") or "Frozen Bottle").strip()
                session_lbl = str(inv.get("sessionLabel") or "All Day").strip()
                channel = str(inv.get("channel") or "").strip()
                tags_raw = inv.get("tags") or []
                tags_str = (
                    ", ".join(str(t.get("name") if isinstance(t, dict) else t) for t in tags_raw)
                    if isinstance(tags_raw, list) else str(tags_raw)
                )
                source_group = resolve_source_group(channel, channel_map, tags_str)

                charges = inv.get("charges") or []
                total_charge = (
                    sum(float(c.get("amount", 0) or 0) for c in charges)
                    if isinstance(charges, list) else float(inv.get("chargeAmount", 0) or 0)
                )

                items = inv.get("items") or []
                total_inv_qty = sum(float(i.get("quantity", 0) or 0) for i in items)
                is_alacart = total_inv_qty <= 1.0
                order_type = "Alacart" if is_alacart else "Clubbed"

                for idx_i, itm in enumerate(items):
                    rows.append({
                        "Business Date": date_str,
                        "branchCode": branch_code,
                        "Store Name": store_info["Store Name"],
                        "Ownership": store_info["Ownership"],
                        "Region": store_info["Region"],
                        "brandName": brand,
                        "invoiceNumber": inv_no,
                        "sessionLabel": session_lbl,
                        "channel": channel,
                        "Source Group": source_group,
                        "tags": tags_str,
                        "status": status or "Closed",
                        "item_longName": str(itm.get("longName") or itm.get("name") or "Unknown").strip(),
                        "item_categoryName": str(itm.get("categoryName") or "Uncategorized").strip(),
                        "item_quantity": float(itm.get("quantity", 0) or 0),
                        "item_grossAmount": float(itm.get("grossAmount", 0) or 0),
                        "item_netDiscountAmount": float(itm.get("netDiscountAmount", itm.get("discountAmount", 0)) or 0),
                        "item_netAmount": float(itm.get("netAmount", 0) or 0),
                        "chargeAmount": total_charge if idx_i == 0 else 0.0,
                        "item_itemCost": float(itm.get("itemCost", 0) or 0),
                        "order_type": order_type,
                        "alacart_orders": 1 if is_alacart else 0,
                        "clubbed_orders": 0 if is_alacart else 1
                    })

            if len(invoices) < 500:
                break
            page += 1
        except Exception as e:
            print(f"⚠️ Error {branch_code} on {date_str}: {e}")
            break

    return rows


def resolve_date_list():
    mode = os.environ.get("BACKFILL_MODE", "").strip().upper()
    target_date = os.environ.get("TARGET_DATE", "").strip()
    start_str = os.environ.get("START_DATE", "").strip()
    end_str = os.environ.get("END_DATE", "").strip()

    yesterday_ist = (datetime.utcnow() + timedelta(hours=5, minutes=30) - timedelta(days=1)).strftime("%Y-%m-%d")

    if mode == "SINGLE_DATE" and target_date:
        return [target_date]
    if mode == "APR_2026_TO_DATE":
        start_str = "2026-04-01"
        end_str = end_str or yesterday_ist
    elif mode == "FROM_NOV_26_TO_DATE":
        start_str = target_date or "2026-11-26"
        end_str = end_str or yesterday_ist
    else:
        start_str = start_str or target_date or "2026-01-01"
        end_str = end_str or "2026-03-31"

    start_dt = datetime.strptime(start_str, "%Y-%m-%d")
    end_dt = datetime.strptime(end_str, "%Y-%m-%d")
    return [(start_dt + timedelta(days=i)).strftime("%Y-%m-%d") for i in range((end_dt - start_dt).days + 1)]


def main():
    t0 = time.time()
    date_list = resolve_date_list()
    if not date_list:
        print("⚠️ Empty date range.")
        return

    print(f"🚀 Running Fast Backfill for {len(date_list)} days: {date_list[0]} to {date_list[-1]}")
    stores, channel_map = load_stores_and_mappings()

    # Group dates by MonthTag so each month is saved to disk immediately after completion
    month_groups = {}
    for d_str in date_list:
        m_tag = datetime.strptime(d_str, "%Y-%m-%d").strftime("%b-%Y")
        month_groups.setdefault(m_tag, []).append(d_str)

    for month_tag, m_dates in month_groups.items():
        m_start = time.time()
        tasks = [(b_code, s_info, d_str) for d_str in m_dates for b_code, s_info in stores.items()]
        print(f"\n📅 Processing {month_tag} ({len(m_dates)} days, {len(tasks):,} branch-days)...")

        month_rows = []
        with ThreadPoolExecutor(max_workers=24) as executor:
            futures = [executor.submit(fetch_branch_day, b, s, d, channel_map) for b, s, d in tasks]
            done_count = 0
            for future in as_completed(futures):
                done_count += 1
                res_rows = future.result()
                if res_rows:
                    month_rows.extend(res_rows)
                if done_count % 500 == 0 or done_count == len(tasks):
                    print(f"   [{month_tag}] {done_count:,}/{len(tasks):,} branch-days | Rows: {len(month_rows):,} ({time.time() - m_start:.1f}s)")

        if not month_rows:
            print(f"⚠️ No records returned for {month_tag}.")
            continue

        new_df = pd.DataFrame(month_rows)
        csv_path = os.path.join(DATA_DIR, f"daily_item_level_history_{month_tag}.csv")

        if os.path.exists(csv_path):
            existing_df = pd.read_csv(csv_path, low_memory=False)
            existing_df = existing_df[~existing_df["Business Date"].astype(str).str.slice(0, 10).isin(m_dates)]
            combined_df = pd.concat([existing_df, new_df], ignore_index=True)
        else:
            combined_df = new_df

        combined_df = combined_df.sort_values(["Business Date", "branchCode", "invoiceNumber"])
        combined_df.to_csv(csv_path, index=False)
        print(f"✅ Saved {csv_path} -> Total rows: {len(combined_df):,} (took {time.time() - m_start:.1f}s)")

    # Update daily_history_index.json
    csv_files = sorted([f for f in os.listdir(DATA_DIR) if f.startswith("daily_item_level_history_") and f.endswith(".csv")])
    with open(os.path.join(DATA_DIR, "daily_history_index.json"), "w") as jf:
        json.dump({"updatedAt": datetime.utcnow().isoformat() + "Z", "files": csv_files}, jf, indent=2)

    print(f"\n🎉 All done in {(time.time() - t0) / 60:.1f} minutes!")


if __name__ == "__main__":
    main()
