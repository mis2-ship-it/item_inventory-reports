import os
import json
import time
import jwt
import requests
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

# =========================================================
# CONFIGURATION
# =========================================================
RISTA_API_KEY = os.environ["RISTA_API_KEY"]
RISTA_SECRET_KEY = os.environ["RISTA_SECRET_KEY"]
GSHEET_KEY = "1PhVeFoPERJODrGPW68ORAO0kJjToB5ZYMY-yOkGTWDk"

BASE_URL = "https://api.ristaapps.com/v1"
BRANCH_LIST_URL = f"{BASE_URL}/branch/list"
SALES_PAGE_URL = f"{BASE_URL}/sales/page"

DATA_DIR = "historical_data"
os.makedirs(DATA_DIR, exist_ok=True)


def get_headers():
    payload = {
        "iss": RISTA_API_KEY,
        "iat": int(time.time()),
        "exp": int(time.time()) + 300
    }
    token = jwt.encode(payload, RISTA_SECRET_KEY, algorithm="HS256")
    return {
        "x-api-key": RISTA_API_KEY,
        "x-api-token": token,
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

    store_rows = [row[:3] for row in all_rows if len(row) >= 3 and any(c.strip() for c in row[:3])] if (all_rows := all_values) else []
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
    res = requests.get(BRANCH_LIST_URL, headers=get_headers(), timeout=30)
    if res.status_code == 200:
        payload = res.json()
        branches = payload if isinstance(payload, list) else payload.get("data", [])
        for b in branches:
            code = str(b.get("branchCode") or b.get("code") or "").strip()
            name = str(b.get("branchName") or b.get("name") or "").strip()
            state = str(b.get("state") or b.get("branchState") or "").strip()
            raw_labels = b.get("branchLabels") or b.get("labels") or []
            labels_str = " ".join(str(lbl.get("name") if isinstance(lbl, dict) else lbl) for lbl in raw_labels).upper() if isinstance(raw_labels, list) else str(raw_labels).upper()

            if not code:
                continue

            hs_info = helpsheet_meta.get(code, {})
            ownership = hs_info.get("Ownership") or ("FOFO" if "FOFO" in labels_str else ("FOCO" if "FOCO" in labels_str else ("COCO" if "COCO" in labels_str else "Others")))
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
        params = {
            "branch": branch_code,
            "day": date_str,
            "page": page,
            "limit": 250
        }
        try:
            res = requests.get(SALES_PAGE_URL, headers=get_headers(), params=params, timeout=45)
            if res.status_code == 429:
                time.sleep(2)
                continue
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
                session = str(inv.get("sessionLabel") or "All Day").strip()
                channel = str(inv.get("channel") or "").strip()
                tags_raw = inv.get("tags") or []
                tags_str = ", ".join(str(t.get("name") if isinstance(t, dict) else t) for t in tags_raw) if isinstance(tags_raw, list) else str(tags_raw)
                source_group = resolve_source_group(channel, channel_map, tags_str)

                charges = inv.get("charges") or []
                total_charge = sum(float(c.get("amount", 0) or 0) for c in charges) if isinstance(charges, list) else float(inv.get("chargeAmount", 0) or 0)

                items = inv.get("items") or []
                for idx_i, itm in enumerate(items):
                    qty = float(itm.get("quantity", 0) or 0)
                    gross = float(itm.get("grossAmount", 0) or 0)
                    disc = float(itm.get("netDiscountAmount", itm.get("discountAmount", 0)) or 0)
                    net = float(itm.get("netAmount", 0) or 0)
                    cost = float(itm.get("itemCost", 0) or 0)
                    item_charge = total_charge if idx_i == 0 else 0.0

                    rows.append({
                        "Business Date": date_str,
                        "branchCode": branch_code,
                        "Store Name": store_info["Store Name"],
                        "Ownership": store_info["Ownership"],
                        "Region": store_info["Region"],
                        "brandName": brand,
                        "invoiceNumber": inv_no,
                        "sessionLabel": session,
                        "channel": channel,
                        "Source Group": source_group,
                        "tags": tags_str,
                        "status": status or "Closed",
                        "item_longName": str(itm.get("longName") or itm.get("name") or "Unknown").strip(),
                        "item_categoryName": str(itm.get("categoryName") or "Uncategorized").strip(),
                        "item_quantity": qty,
                        "item_grossAmount": gross,
                        "item_netDiscountAmount": disc,
                        "item_netAmount": net,
                        "chargeAmount": item_charge,
                        "item_itemCost": cost
                    })

            if len(invoices) < 250:
                break
            page += 1
        except Exception as e:
            print(f"⚠️ Error {branch_code} on {date_str}: {e}")
            break

    return rows


def main():
    # Default to missing Nov 26 - Nov 30, 2026 range if env vars not passed
    start_str = os.environ.get("START_DATE", "").strip() or "2026-11-26"
    end_str = os.environ.get("END_DATE", "").strip() or "2026-11-30"

    start_dt = datetime.strptime(start_str, "%Y-%m-%d")
    end_dt = datetime.strptime(end_str, "%Y-%m-%d")

    date_list = []
    cur = start_dt
    while cur <= end_dt:
        date_list.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)

    print(f"🚀 Running Backfill for {len(date_list)} days: {date_list[0]} to {date_list[-1]}")
    stores, channel_map = load_stores_and_mappings()

    all_fetched_rows = []
    tasks = [(b_code, s_info, d_str) for d_str in date_list for b_code, s_info in stores.items()]

    with ThreadPoolExecutor(max_workers=12) as executor:
        futures = {executor.submit(fetch_branch_day, b, s, d, channel_map): (b, d) for b, s, d in tasks}
        done_count = 0
        for future in as_completed(futures):
            done_count += 1
            res_rows = future.result()
            if res_rows:
                all_fetched_rows.extend(res_rows)
            if done_count % 200 == 0 or done_count == len(tasks):
                print(f"Progress: {done_count}/{len(tasks)} branch-days | Rows collected: {len(all_fetched_rows):,}")

    if not all_fetched_rows:
        print("⚠️ No records returned from Rista for this date range.")
        return

    new_df = pd.DataFrame(all_fetched_rows)
    new_df["MonthTag"] = pd.to_datetime(new_df["Business Date"]).dt.strftime("%b-%Y")

    for month_tag, m_df in new_df.groupby("MonthTag"):
        m_df = m_df.drop(columns=["MonthTag"])
        csv_path = os.path.join(DATA_DIR, f"daily_item_level_history_{month_tag}.csv")

        if os.path.exists(csv_path):
            existing_df = pd.read_csv(csv_path, low_memory=False)
            # Remove any existing rows for the backfilled dates to prevent duplicates
            existing_df = existing_df[~existing_df["Business Date"].astype(str).str.slice(0, 10).isin(date_list)]
            combined_df = pd.concat([existing_df, m_df], ignore_index=True)
        else:
            combined_df = m_df

        combined_df = combined_df.sort_values(["Business Date", "branchCode", "invoiceNumber"])
        combined_df.to_csv(csv_path, index=False)
        print(f"✅ Updated {csv_path} -> Total rows: {len(combined_df):,}")

    # Update daily_history_index.json
    csv_files = sorted([f for f in os.listdir(DATA_DIR) if f.startswith("daily_item_level_history_") and f.endswith(".csv")])
    with open(os.path.join(DATA_DIR, "daily_history_index.json"), "w") as jf:
        json.dump({"updatedAt": datetime.utcnow().isoformat() + "Z", "files": csv_files}, jf, indent=2)


if __name__ == "__main__":
    main()
