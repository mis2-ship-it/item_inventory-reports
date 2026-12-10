import os
import json
import glob
import pandas as pd
from datetime import datetime, timedelta

DATA_DIR = "historical_data"
OUT_FILE = os.path.join(DATA_DIR, "dashboard_cube.json")


def resolve_source_group(row):
    tags = str(row.get("tags", "") or "").lower()
    if "toing" in tags:
        return "Toing"
    sg = str(row.get("Source Group", "") or "").strip()
    if sg and sg != "Others":
        return sg
    ch = str(row.get("channel", "") or "").lower()
    if not ch:
        return "Others"
    if "swiggy" in ch:
        return "Swiggy"
    if "zomato" in ch:
        return "Zomato"
    if any(k in ch for k in ["in-store", "instore", "pick-up", "pickup"]):
        return "In Store"
    if "ownly" in ch:
        return "Ownly"
    if "magicpin" in ch:
        return "Magicpin"
    if "website" in ch or "delivery" in ch:
        return "Website"
    if "hogr" in ch:
        return "HOGR"
    return "Others"


def main():
    csv_files = sorted(glob.glob(os.path.join(DATA_DIR, "daily_item_level_history_*.csv")))
    if not csv_files:
        print("No historical CSV files found.")
        return

    time_frames = []
    prod_frames = []
    cat_prod_daily_frames = []

    use_cols = [
        "Business Date", "branchCode", "Ownership", "Region", "brandName", "invoiceNumber",
        "sessionLabel", "channel", "Source Group", "tags", "status",
        "item_longName", "item_categoryName", "item_quantity",
        "item_grossAmount", "item_netDiscountAmount", "item_netAmount",
        "chargeAmount", "item_itemCost", "order_type"
    ]

    for fp in csv_files:
        print(f"Processing {os.path.basename(fp)}...")
        df = pd.read_csv(fp, usecols=lambda c: c in use_cols, low_memory=False)
        if df.empty:
            continue

        if "status" in df.columns:
            st = df["status"].fillna("").astype(str).str.strip().str.lower()
            df = df[~st.isin(["cancelled", "void", "voided"])]

        df["d"] = df["Business Date"].astype(str).str.strip().str.slice(0, 10)
        df = df[df["d"].str.len() == 10]

        df["b"] = df["brandName"].fillna("Frozen Bottle").astype(str).str.strip() if "brandName" in df.columns else "Frozen Bottle"
        df["st"] = df["Ownership"].fillna("COCO").astype(str).str.strip() if "Ownership" in df.columns else "COCO"
        df["r"] = df["Region"].fillna("Unknown").astype(str).str.strip() if "Region" in df.columns else "Unknown"
        df["ses"] = df["sessionLabel"].fillna("All Day").astype(str).str.strip() if "sessionLabel" in df.columns else "All Day"
        df["src"] = df.apply(resolve_source_group, axis=1)
        df["cat"] = df["item_categoryName"].fillna("Uncategorized").astype(str).str.strip() if "item_categoryName" in df.columns else "Uncategorized"
        df["itm"] = df["item_longName"].fillna("Unknown Item").astype(str).str.strip() if "item_longName" in df.columns else "Unknown Item"
        df["inv"] = df["invoiceNumber"].fillna("").astype(str).str.strip() if "invoiceNumber" in df.columns else ""
        df["br"] = df["branchCode"].fillna("").astype(str).str.strip() if "branchCode" in df.columns else ""

        for col in ["item_quantity", "item_grossAmount", "item_netDiscountAmount", "item_netAmount", "chargeAmount", "item_itemCost"]:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0) if col in df.columns else 0.0

        df["g"] = df["item_grossAmount"]
        df["dsc"] = df["item_netDiscountAmount"].abs()
        df["n"] = df["item_netAmount"] + df["chargeAmount"]
        df["fc"] = df["item_itemCost"]
        df["q"] = df["item_quantity"]

        df["inv_uid"] = df["d"] + "|" + df["br"] + "|" + df["inv"]

        if "order_type" in df.columns:
            is_alacart = df["order_type"].astype(str).str.strip().str.lower() == "alacart"
        else:
            inv_qty_map = df.groupby("inv_uid")["q"].sum()
            alacart_invs = set(inv_qty_map[inv_qty_map <= 1.0].index)
            is_alacart = df["inv_uid"].isin(alacart_invs)

        df["ala_inv"] = df["inv_uid"].where(is_alacart, None)
        df["clb_inv"] = df["inv_uid"].where(~is_alacart, None)

        # 1. Main Time Cube (all dates)
        t_grp = df.groupby(["d", "b", "st", "r", "src", "ses"], as_index=False).agg(
            g=("g", "sum"),
            n=("n", "sum"),
            dsc=("dsc", "sum"),
            fc=("fc", "sum"),
            q=("q", "sum"),
            ord=("inv_uid", "nunique")
        )
        time_frames.append(t_grp)

        # 2. Category & Product Cube (daily for last 45 days, monthly for older months to stay < 5 MB)
        cp_grp = df.groupby(["d", "b", "st", "r", "src", "cat", "itm"], as_index=False).agg(
            g=("g", "sum"),
            n=("n", "sum"),
            dsc=("dsc", "sum"),
            fc=("fc", "sum"),
            q=("q", "sum"),
            ord=("inv_uid", "nunique"),
            ala=("ala_inv", "nunique"),
            clb=("clb_inv", "nunique")
        )
        cat_prod_daily_frames.append(cp_grp)

    full_time = pd.concat(time_frames, ignore_index=True)
    full_cp = pd.concat(cat_prod_daily_frames, ignore_index=True)

    max_date_str = full_time["d"].max()
    max_dt = datetime.strptime(max_date_str, "%Y-%m-%d")
    daily_cutoff = (max_dt - timedelta(days=45)).strftime("%Y-%m-%d")
    week_cutoff = (max_dt - timedelta(days=21)).strftime("%Y-%m-%d")

    # Compact catProdDaily: keep exact daily rows for last 45 days (covers Yesterday, WoW & full current MTD),
    # and roll older months to 1st of month (YYYY-MM-01) so historical month filters stay 100% accurate under ~4 MB
    full_cp["d_bucket"] = full_cp["d"].where(full_cp["d"] >= daily_cutoff, full_cp["d"].str.slice(0, 7) + "-01")
    compact_cp = full_cp.groupby(["d_bucket", "b", "st", "r", "src", "cat", "itm"], as_index=False).agg(
        g=("g", "sum"),
        n=("n", "sum"),
        dsc=("dsc", "sum"),
        q=("q", "sum"),
        ord=("ord", "sum"),
        ala=("ala", "sum"),
        clb=("clb", "sum")
    ).rename(columns={"d_bucket": "d"})

    # Build lightweight products array from compact_cp
    def bucket_period(d_str):
        if d_str >= week_cutoff:
            return d_str
        dt = datetime.strptime(d_str, "%Y-%m-%d")
        monday = dt - timedelta(days=dt.weekday())
        return "Wk " + monday.strftime("%Y-%m-%d")

    prod_df = full_cp.copy()
    prod_df["p"] = prod_df["d"].apply(bucket_period)
    prod_df["m"] = prod_df["d"].str.slice(0, 7)
    merged_prod = prod_df.groupby(["p", "m", "b", "st", "r", "src", "cat", "itm"], as_index=False).agg(
        g=("g", "sum"),
        n=("n", "sum"),
        dsc=("dsc", "sum"),
        fc=("fc", "sum"),
        q=("q", "sum"),
        ord=("ord", "sum")
    )

    for col in ["g", "n", "dsc", "fc", "q"]:
        full_time[col] = full_time[col].round(2)
        merged_prod[col] = merged_prod[col].round(2)
    for col in ["g", "n", "dsc", "q"]:
        compact_cp[col] = compact_cp[col].round(2)

    session_order = ["Breakfast", "Lunch", "Snacks", "Dinner", "Post Dinner (Closing / Late Night)", "Late Night", "All Day"]
    sessions = sorted(
        full_time["ses"].unique().tolist(),
        key=lambda x: (session_order.index(x) if x in session_order else 999, x)
    )

    payload = {
        "records": full_time.to_dict(orient="records"),
        "products": merged_prod.to_dict(orient="records"),
        "catProdDaily": compact_cp.to_dict(orient="records"),
        "maxDate": max_date_str,
        "filters": {
            "brands": sorted(full_time["b"].unique().tolist()),
            "storeTypes": sorted(full_time["st"].unique().tolist()),
            "regions": sorted(full_time["r"].unique().tolist()),
            "sources": sorted(full_time["src"].unique().tolist()),
            "sessions": sessions,
            "categories": sorted(compact_cp["cat"].unique().tolist()),
            "months": sorted(full_time["d"].str.slice(0, 7).unique().tolist(), reverse=True)
        },
        "lastUpdated": f"Data through {max_date_str}"
    }

    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"))

    size_mb = os.path.getsize(OUT_FILE) / (1024 * 1024)
    print(f"✅ Saved {OUT_FILE} ({size_mb:.2f} MB) | Latest Date: {max_date_str}")


if __name__ == "__main__":
    main()
